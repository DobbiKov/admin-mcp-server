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

    # the tool points at the built-in table view, whose address changes with its HTML
    assert uri == view_factory.view_uri("table")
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
