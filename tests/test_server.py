"""End-to-end tests: real HTTP server (uvicorn in a thread), real MCP client, real admin API.

Run with:  .venv/bin/python -m pytest tests -q
"""
import asyncio
import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
import requests
import uvicorn
from fastmcp import Client

import server


# ------------------------------------------------------------------ fixtures
def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class _EchoAPI(BaseHTTPRequestHandler):
    """Fake target API: echoes method, path and body as JSON."""

    def _reply(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length).decode() if length else None
        payload = {"method": self.command, "path": self.path, "body": json.loads(body) if body else None}
        data = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST = _reply

    def log_message(self, *args):
        pass


@pytest.fixture(scope="module")
def monkeypatch_module():
    mp = pytest.MonkeyPatch()
    yield mp
    mp.undo()


@pytest.fixture(scope="module")
def echo_api():
    httpd = HTTPServer(("127.0.0.1", 0), _EchoAPI)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_port}"
    httpd.shutdown()


@pytest.fixture(scope="module")
def base_url(tmp_path_factory, monkeypatch_module):
    monkeypatch_module.delenv("ADMIN_PASSWORD", raising=False)
    monkeypatch_module.delenv("ADMIN_TOKEN", raising=False)
    monkeypatch_module.setattr(server, "SEED_FILE", tmp_path_factory.mktemp("seed") / "none.json")
    app = server.build_app(tmp_path_factory.mktemp("db") / "tools.db")
    port = _free_port()
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    t = threading.Thread(target=srv.run, daemon=True)
    t.start()
    deadline = time.time() + 10
    while not srv.started:
        if time.time() > deadline:
            raise RuntimeError("server did not start")
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}"
    srv.should_exit = True
    t.join(5)


def admin(base_url, method, path, **kw):
    r = requests.request(method, f"{base_url}/admin/api{path}", timeout=10, **kw)
    assert r.ok, f"{method} {path} -> {r.status_code} {r.text}"
    return r.json()


async def list_tools(base_url):
    async with Client(f"{base_url}/mcp") as c:
        return {t.name: t for t in await c.list_tools()}


async def call(base_url, name, args):
    async with Client(f"{base_url}/mcp") as c:
        res = await c.call_tool(name, args)
        return res.content[0].text if res.content else ""


# ------------------------------------------------------------------- tests
def test_admin_crud_is_reflected_over_mcp(base_url, echo_api):
    admin(base_url, "PUT", "/variables", json={"API": echo_api})
    tool = {
        "name": "echo_post",
        "description": "Echo a POST",
        "params": [
            {"name": "q", "type": "string", "required": True},
            {"name": "n", "type": "integer", "required": False},
        ],
        "http": {"method": "POST", "url": "{{API}}/search", "body": {"query": "{{q}}", "count": "{{n}}"}},
    }
    admin(base_url, "POST", "/tools", json=tool)

    tools = asyncio.run(list_tools(base_url))
    assert "echo_post" in tools
    schema = tools["echo_post"].input_schema
    assert schema["required"] == ["q"]
    assert set(schema["properties"]) == {"q", "n"}

    # optional param left out -> key dropped; an int keeps its type
    out = json.loads(asyncio.run(call(base_url, "echo_post", {"q": "paris"})))
    assert out == {"method": "POST", "path": "/search", "body": {"query": "paris"}}
    out = json.loads(asyncio.run(call(base_url, "echo_post", {"q": "paris", "n": 3})))
    assert out["body"] == {"query": "paris", "count": 3}

    # update
    admin(base_url, "PUT", "/tools/echo_post", json={**tool, "description": "Echo v2"})
    assert asyncio.run(list_tools(base_url))["echo_post"].description == "Echo v2"

    # disable / enable
    admin(base_url, "POST", "/tools/echo_post/enabled", json={"enabled": False})
    assert "echo_post" not in asyncio.run(list_tools(base_url))
    admin(base_url, "POST", "/tools/echo_post/enabled", json={"enabled": True})
    assert "echo_post" in asyncio.run(list_tools(base_url))

    # rename
    admin(base_url, "PUT", "/tools/echo_post", json={**tool, "name": "echo_renamed"})
    names = asyncio.run(list_tools(base_url))
    assert "echo_renamed" in names and "echo_post" not in names

    # delete
    admin(base_url, "DELETE", "/tools/echo_renamed")
    assert "echo_renamed" not in asyncio.run(list_tools(base_url))
    assert "echo_renamed" not in admin(base_url, "GET", "/status")["exposed_over_mcp"]


def test_phrase_and_instruction_wrapping(base_url):
    admin(base_url, "POST", "/tools", json={
        "name": "phrase_only", "description": "No HTTP, only a phrase",
        "source_phrase": "Source: test", "params": [],
    })
    try:
        out = json.loads(asyncio.run(call(base_url, "phrase_only", {})))
        assert out["phrase"] == "Source: test"
        assert out["data"] == ""
        assert out["instruction"]
    finally:
        admin(base_url, "DELETE", "/tools/phrase_only")


def test_invalid_tool_is_refused_and_nothing_changes(base_url):
    before = set(asyncio.run(list_tools(base_url)))
    r = requests.post(f"{base_url}/admin/api/tools", json={"name": "Bad Name", "description": "x"}, timeout=10)
    assert r.status_code == 422
    assert set(asyncio.run(list_tools(base_url))) == before


def _add_then_delete(base_url, name):
    return asyncio.to_thread(admin, base_url, "POST", "/tools", json={"name": name, "description": "x", "params": []})


def test_listen_stream_gets_list_changed(base_url):
    """2026-07-28 clients: an admin edit is pushed on their subscriptions/listen stream."""

    async def scenario():
        async with Client(f"{base_url}/mcp") as c:
            async with c.listen(tools_list_changed=True) as sub:
                await _add_then_delete(base_url, "notify_modern")
                try:
                    event = await asyncio.wait_for(sub.__aiter__().__anext__(), 5)
                    assert event is not None
                    assert "notify_modern" in {t.name for t in await c.list_tools()}
                finally:
                    await asyncio.to_thread(admin, base_url, "DELETE", "/tools/notify_modern")

    asyncio.run(scenario())


def test_handshake_era_session_gets_list_changed(base_url):
    """Older-protocol clients: an admin edit sends notifications/tools/list_changed on their session."""

    async def scenario():
        received = asyncio.Event()

        async def handler(message):
            root = getattr(message, "root", message)
            if getattr(root, "method", "") == "notifications/tools/list_changed" or type(root).__name__ == "ToolListChangedNotification":
                received.set()

        async with Client(f"{base_url}/mcp", mode="legacy", message_handler=handler) as c:
            await c.list_tools()  # the server learns about this session
            await _add_then_delete(base_url, "notify_legacy")
            try:
                await asyncio.wait_for(received.wait(), 5)
            finally:
                await asyncio.to_thread(admin, base_url, "DELETE", "/tools/notify_legacy")

    asyncio.run(scenario())


def test_codegen_output_runs_on_fastmcp4(base_url, echo_api, tmp_path):
    admin(base_url, "PUT", "/variables", json={"API": echo_api})
    admin(base_url, "POST", "/tools", json={
        "name": "gen_get", "description": "GET via generated code",
        "params": [{"name": "city", "type": "string", "required": True}],
        "http": {"method": "GET", "url": "{{API}}/events", "query": {"city": "{{city}}"}},
        "source_phrase": "Source: gen",
    })
    try:
        code = requests.get(f"{base_url}/admin/api/export.py", timeout=10).text
    finally:
        admin(base_url, "DELETE", "/tools/gen_get")
    path = tmp_path / "generated.py"
    path.write_text(code)

    import importlib.util
    spec = importlib.util.spec_from_file_location("generated", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    async def run():
        async with Client(mod.mcp) as c:
            res = await c.call_tool("gen_get", {"city": "paris"})
            return json.loads(res.content[0].text)

    out = asyncio.run(run())
    assert out["data"]["path"] == "/events?city=paris"
    assert out["phrase"] == "Source: gen"


# ------------------------------------------------------------- MCP Apps views
VIEW_TOOL = {
    "name": "events_table",
    "description": "Events shown in a table",
    "source_phrase": "Source: events",
    "params": [{"name": "city", "type": "string", "required": True},
               {"name": "limit", "type": "integer", "required": False}],
    # The echo API returns {"method", "path", "body"}: body.items is the list the view gets.
    "http": {"method": "POST", "url": "{{API}}/events",
             "body": {"items": [{"name": "Concert", "city": "{{city}}"}, {"name": "Expo", "city": "{{city}}"}]}},
    "ui": {"view": "table", "data_path": "body.items",
           "options": {"title": "Events in {{city}}", "columns": ["name:Event", "city"]}},
}


async def _tool_and_view(base_url, name):
    async with Client(f"{base_url}/mcp") as c:
        tool = {t.name: t for t in await c.list_tools()}[name]
        uri = tool.meta["ui"]["resourceUri"]
        contents = await c.read_resource(uri)
        res = await c.call_tool(name, {"city": "paris"})
        return tool, uri, contents[0], res


def test_view_tool_links_view_and_returns_page_data(base_url, echo_api):
    import view_factory

    admin(base_url, "PUT", "/variables", json={"API": echo_api})
    admin(base_url, "POST", "/tools", json=VIEW_TOOL)
    try:
        tool, uri, page, res = asyncio.run(_tool_and_view(base_url, "events_table"))
    finally:
        admin(base_url, "DELETE", "/tools/events_table")

    # the tool points at the built-in table view, whose address changes with its HTML,
    # under both keys the official ext-apps SDK sends (current spec + flat key for older hosts)
    assert uri == view_factory.view_uri("table")
    assert tool.meta["ui/resourceUri"] == uri
    assert uri.startswith("ui://adm/views/table@")
    # the view is served as an MCP App page that loads the SDK from an allowed domain
    assert page.mime_type == "text/html;profile=mcp-app"
    assert "window.adm" in page.text and view_factory.sdk_url() in page.text
    assert page.meta["ui"]["csp"]["resourceDomains"] == [view_factory.sdk_origin()]
    # the model's text is unchanged (phrase wrapping included)
    model = json.loads(res.content[0].text)
    assert model["phrase"] == "Source: events"
    assert model["data"]["body"]["items"][0]["city"] == "paris"
    # the page gets only the selected data, options rendered with the arguments
    assert res.structured_content == {
        "view": "table",
        "data": [{"name": "Concert", "city": "paris"}, {"name": "Expo", "city": "paris"}],
        "options": {"title": "Events in paris", "columns": ["name:Event", "city"]},
        "args": {"city": "paris"},
    }


def test_tool_without_view_is_unchanged(base_url):
    admin(base_url, "POST", "/tools", json={"name": "plain", "description": "x", "params": []})
    try:
        tools = asyncio.run(list_tools(base_url))
        assert "ui" not in (tools["plain"].meta or {})
    finally:
        admin(base_url, "DELETE", "/tools/plain")


@pytest.mark.parametrize("ui, message", [
    ({"view": "nope"}, "unknown view"),
    ({"view": "table", "options": {"colour": "red"}}, "has no option"),
    ({"view": "table", "options": {"title": "Key {{API}}"}}, "only use the tool's parameters"),
    ({"view": "table", "options": {"columns": "name"}}, "list of text"),
    ({"view": "table", "data_path": "a..b"}, "data_path"),
    ({"view": "table", "extra": 1}, "unknown ui keys"),
])
def test_invalid_ui_is_refused(base_url, echo_api, ui, message):
    admin(base_url, "PUT", "/variables", json={"API": echo_api})
    r = requests.post(f"{base_url}/admin/api/tools", json={**VIEW_TOOL, "name": "bad_ui", "ui": ui}, timeout=10)
    assert r.status_code == 422, r.text
    assert message in r.json()["detail"]


def test_missing_data_path_is_reported_to_the_page(base_url, echo_api):
    admin(base_url, "PUT", "/variables", json={"API": echo_api})
    tool = {**VIEW_TOOL, "name": "bad_path", "ui": {**VIEW_TOOL["ui"], "data_path": "body.nothing"}}
    admin(base_url, "POST", "/tools", json=tool)
    try:
        _, _, _, res = asyncio.run(_tool_and_view(base_url, "bad_path"))
    finally:
        admin(base_url, "DELETE", "/tools/bad_path")
    assert res.structured_content["data"] is None
    assert "body.nothing" in res.structured_content["error"]


def test_admin_test_and_preview(base_url, echo_api):
    admin(base_url, "PUT", "/variables", json={"API": echo_api})
    r = admin(base_url, "POST", "/test", json={"definition": VIEW_TOOL, "args": {"city": "lyon", "limit": "5"}})
    assert r["ui"]["data"][0] == {"name": "Concert", "city": "lyon"}
    assert r["ui"]["options"]["title"] == "Events in lyon"
    assert r["ui"]["args"] == {"city": "lyon", "limit": 5}

    views = admin(base_url, "GET", "/views")
    assert {v["name"] for v in views} == {"table", "detail"}

    html = admin(base_url, "POST", "/views/preview", json={"payload": r["ui"], "context": {"theme": "dark"}})["html"]
    assert "window.__ADM_PREVIEW__" in html
    assert "Events in lyon" in html
    # injected JSON cannot close the script element
    evil = {**r["ui"], "options": {"title": "</script><script>alert(1)</script>"}}
    html = admin(base_url, "POST", "/views/preview", json={"payload": evil})["html"]
    assert "</script><script>alert(1)" not in html

    bad = requests.post(f"{base_url}/admin/api/views/preview", json={"payload": {"view": "nope"}}, timeout=10)
    assert bad.status_code == 422


# ------------------------------------------------ databases from older versions
OLD_SCHEMA = """
CREATE TABLE tools (name TEXT PRIMARY KEY, definition TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE variables (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""  # store.py before result views (commits b72c206..a1c00d3): no views tables, tools without `ui`


def test_database_from_before_views_still_works(tmp_path, echo_api, monkeypatch):
    """A tools.db written by an older version starts as is: tables are added, tools keep working."""
    import sqlite3

    db = tmp_path / "old_tools.db"
    old_tool = {"name": "old_search", "description": "Tool saved by an older version", "enabled": True,
                "source_phrase": "Source: old",
                "params": [{"name": "q", "type": "string", "required": True, "description": "query"}],
                "http": {"method": "POST", "url": "{{API}}/search", "body": {"query": "{{q}}"}}}
    con = sqlite3.connect(db)
    con.executescript(OLD_SCHEMA)
    con.execute("INSERT INTO tools VALUES (?, ?, ?)", ("old_search", json.dumps(old_tool), "2025-01-01T00:00:00+00:00"))
    con.execute("INSERT INTO variables VALUES (?, ?)", ("API", echo_api))
    con.commit()
    con.close()

    monkeypatch.delenv("ADMIN_PASSWORD", raising=False)
    monkeypatch.delenv("ADMIN_TOKEN", raising=False)
    monkeypatch.setattr(server, "SEED_FILE", tmp_path / "none.json")
    port = _free_port()
    srv = uvicorn.Server(uvicorn.Config(server.build_app(db), host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=srv.run, daemon=True)
    thread.start()
    while not srv.started:
        time.sleep(0.05)
    url = f"http://127.0.0.1:{port}"
    try:
        # the old tool is served and called exactly as before
        tools = asyncio.run(list_tools(url))
        assert "old_search" in tools and "ui" not in (tools["old_search"].meta or {})
        out = json.loads(asyncio.run(call(url, "old_search", {"q": "paris"})))
        assert out["data"]["body"] == {"query": "paris"} and out["phrase"] == "Source: old"

        # the admin works on it, views included (the new tables were created on start)
        assert admin(url, "GET", "/views")[0]["name"] == "table"
        admin(url, "POST", "/views", json=CUSTOM_VIEW)
        admin(url, "PUT", "/tools/old_search", json={**old_tool, "ui": {"view": "event_badges", "data_path": "body"}})
        assert asyncio.run(list_tools(url))["old_search"].meta["ui"]["resourceUri"].startswith("ui://adm/views/event_badges@")

        # an export made by an older version (no "views" key) imports into the new one
        old_export = {"variables": {"API": echo_api}, "tools": [{**old_tool, "name": "old_imported"}]}
        assert admin(url, "POST", "/import", json=old_export)["created"] == ["old_imported"]
        assert "old_imported" in asyncio.run(list_tools(url))
    finally:
        srv.should_exit = True
        thread.join(5)

    tables = {r[0] for r in sqlite3.connect(db).execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"tools", "variables", "views", "view_versions"} <= tables


# ----------------------------------------------------------------- custom views
CUSTOM_VIEW = {
    "name": "event_badges",
    "label": "Badges",
    "description": "One badge per event",
    "html": "<div id='out'></div><script>adm.onData(({data, options}) => {"
            "document.getElementById('out').textContent = (options.prefix || '') + data.length;});</script>",
    "options": {"prefix": {"type": "string", "label": "Préfixe"}},
    "csp": {"resource_domains": ["https://cdn.example.org"], "connect_domains": ["https://api.example.org"]},
    "sample": {"data": [1, 2], "options": {"prefix": "n="}},
}


async def _view_state(base_url, tool_name):
    """(tool's view address, page HTML at that address, every ui:// address served)."""
    async with Client(f"{base_url}/mcp") as c:
        tool = {t.name: t for t in await c.list_tools()}[tool_name]
        uri = tool.meta["ui"]["resourceUri"]
        page = (await c.read_resource(uri))[0]
        uris = sorted(str(r.uri) for r in await c.list_resources() if str(r.uri).startswith("ui://"))
        return uri, page, uris


def test_custom_view_lifecycle(base_url, echo_api):
    admin(base_url, "PUT", "/variables", json={"API": echo_api})
    admin(base_url, "POST", "/views", json=CUSTOM_VIEW)
    tool = {**VIEW_TOOL, "name": "badges_tool", "ui": {"view": "event_badges", "data_path": "body.items",
                                                         "options": {"prefix": "{{city}}: "}}}
    admin(base_url, "POST", "/tools", json=tool)
    try:
        # listed with its options and users
        listed = {v["name"]: v for v in admin(base_url, "GET", "/views")}
        assert listed["event_badges"]["builtin"] is False
        assert listed["event_badges"]["used_by"] == ["badges_tool"]
        assert listed["event_badges"]["options"]["prefix"]["label"] == {"fr": "Préfixe", "en": "Préfixe"}

        # served over MCP with its own HTML and allowed domains (plus the SDK's)
        uri1, page, uris = asyncio.run(_view_state(base_url, "badges_tool"))
        assert uri1.startswith("ui://adm/views/event_badges@")
        assert "options.prefix" in page.text and "window.adm" in page.text
        csp = page.meta["ui"]["csp"]
        assert "https://cdn.example.org" in csp["resourceDomains"]
        assert csp["connectDomains"] == ["https://api.example.org"]

        # editing the view gives a new address; the tool follows it and the old page is gone
        edited = {**CUSTOM_VIEW, "html": CUSTOM_VIEW["html"].replace("data.length", "data.length * 10")}
        assert admin(base_url, "PUT", "/views/event_badges", json=edited)["version"] == 2
        uri2, page, uris = asyncio.run(_view_state(base_url, "badges_tool"))
        assert uri2 != uri1 and "data.length * 10" in page.text
        assert uri2 in uris and uri1 not in uris

        # history and restore (restoring records a new version)
        assert [v["version"] for v in admin(base_url, "GET", "/views/event_badges/versions")] == [2, 1]
        assert admin(base_url, "POST", "/views/event_badges/restore/1")["version"] == 3
        uri3, _, _ = asyncio.run(_view_state(base_url, "badges_tool"))
        assert uri3 == uri1

        # a view in use cannot be deleted, nor lose an option a tool uses
        r = requests.delete(f"{base_url}/admin/api/views/event_badges", timeout=10)
        assert r.status_code == 409 and "badges_tool" in r.json()["detail"]
        r = requests.put(f"{base_url}/admin/api/views/event_badges", json={**CUSTOM_VIEW, "options": {}}, timeout=10)
        assert r.status_code == 422 and "badges_tool" in r.json()["detail"]
    finally:
        admin(base_url, "DELETE", "/tools/badges_tool")
    admin(base_url, "DELETE", "/views/event_badges")
    _, _, uris = asyncio.run(_view_state_any(base_url))
    assert not any("event_badges" in u for u in uris)


async def _view_state_any(base_url):
    async with Client(f"{base_url}/mcp") as c:
        return None, None, sorted(str(r.uri) for r in await c.list_resources())


@pytest.mark.parametrize("change, message", [
    ({"name": "table"}, "built-in view name"),
    ({"name": "Bad Name"}, "invalid view name"),
    ({"html": "  "}, "html is required"),
    ({"options": {"x": {"type": "number"}}}, "needs a type"),
    ({"csp": {"resource_domains": ["http://evil.example.org"]}}, "not an origin"),
    ({"csp": {"script_domains": []}}, "csp only accepts"),
    ({"extra": 1}, "unknown view keys"),
])
def test_invalid_custom_view_is_refused(base_url, change, message):
    r = requests.post(f"{base_url}/admin/api/views", json={**CUSTOM_VIEW, "name": "bad_view", **change}, timeout=10)
    assert r.status_code == 422, r.text
    assert message in r.json()["detail"]


def test_builtin_views_are_read_only(base_url):
    view = admin(base_url, "GET", "/views/table")
    assert view["builtin"] is True and "adm.onData" in view["html"]
    assert requests.delete(f"{base_url}/admin/api/views/table", timeout=10).status_code == 400
    assert requests.put(f"{base_url}/admin/api/views/table", json={**CUSTOM_VIEW, "name": "table"},
                        timeout=10).status_code == 404


def test_preview_of_unsaved_html(base_url):
    html = admin(base_url, "POST", "/views/preview", json={
        "html": "<p id='x'></p>", "payload": {"data": [1], "options": {}, "args": {}}})["html"]
    assert "<p id='x'></p>" in html and "window.__ADM_PREVIEW__" in html


def test_export_import_carries_custom_views(base_url, echo_api):
    admin(base_url, "PUT", "/variables", json={"API": echo_api})
    admin(base_url, "POST", "/views", json=CUSTOM_VIEW)
    tool = {**VIEW_TOOL, "name": "badges_export", "ui": {"view": "event_badges"}}
    admin(base_url, "POST", "/tools", json=tool)
    exported = admin(base_url, "GET", "/export")
    assert [v["name"] for v in exported["views"]] == ["event_badges"]
    admin(base_url, "DELETE", "/tools/badges_export")
    admin(base_url, "DELETE", "/views/event_badges")

    # a file whose tool uses a view defined in the same file imports in one go
    r = admin(base_url, "POST", "/import", json={"views": exported["views"],
                                                  "tools": [t for t in exported["tools"] if t["name"] == "badges_export"]})
    assert r["views"] == ["event_badges"] and r["created"] == ["badges_export"]
    uri, _, _ = asyncio.run(_view_state(base_url, "badges_export"))
    assert uri.startswith("ui://adm/views/event_badges@")
    admin(base_url, "DELETE", "/tools/badges_export")
    admin(base_url, "DELETE", "/views/event_badges")

    # a tool pointing at an unknown custom view is refused with nothing saved
    bad = requests.post(f"{base_url}/admin/api/import", json={"tools": [tool]}, timeout=10)
    assert bad.status_code == 422 and "unknown view" in bad.json()["detail"]
