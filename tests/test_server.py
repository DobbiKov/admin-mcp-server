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
