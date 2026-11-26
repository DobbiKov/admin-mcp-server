"""Admin REST API (mounted under /admin/api). The visual admin site will sit on top of it."""
import hashlib
import hmac
import logging
import os
import secrets
import time
from pathlib import Path

from typing import Any

from fastapi import Body, Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse

from codegen import generate_python
from reloader import ToolReloader
from store import Store
import view_factory
from tool_factory import INSTRUCTION, ToolDefinitionError, coerce_args, send, ui_payload, validate

logger = logging.getLogger(__name__)

LOCAL_HOSTS = ("127.0.0.1", "::1", "localhost", "testclient")
STATIC_DIR = Path(__file__).parent / "static"

COOKIE = "admin_session"
SESSION_TTL = 8 * 3600
# Sessions are signed with SESSION_SECRET; without it they end when the server restarts.
_SECRET = (os.environ.get("SESSION_SECRET") or secrets.token_hex(32)).encode()


def _sign(exp: str) -> str:
    return hmac.new(_SECRET, exp.encode(), hashlib.sha256).hexdigest()


def _session_valid(request: Request) -> bool:
    exp, _, sig = request.cookies.get(COOKIE, "").partition(".")
    return bool(sig) and exp.isdigit() and int(exp) > time.time() and hmac.compare_digest(sig, _sign(exp))


def make_admin_app(store: Store, reloader: ToolReloader) -> FastAPI:
    app = FastAPI(title="MCP tools admin")

    def require_auth(request: Request):
        """Bearer ADMIN_TOKEN or a login session (ADMIN_PASSWORD). With neither set: localhost only."""
        token, password = os.environ.get("ADMIN_TOKEN"), os.environ.get("ADMIN_PASSWORD")
        if token:
            given = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
            if hmac.compare_digest(given, token):
                return
        if password and _session_valid(request):
            return
        if token or password:
            raise HTTPException(401, "Authentication required")
        if not request.client or request.client.host not in LOCAL_HOSTS:
            raise HTTPException(403, "Set ADMIN_PASSWORD to allow remote access to the admin")

    api = Depends(require_auth)

    @app.exception_handler(ToolDefinitionError)
    async def _bad_definition(_, exc: ToolDefinitionError):
        return JSONResponse({"detail": str(exc)}, status_code=422)

    def apply_reload() -> dict:
        result = reloader.reload()
        if not result["ok"]:
            raise HTTPException(500, f"Saved but reload failed: {result['error']}")
        return result

    # ----------------------------------------------------------- site + login
    @app.get("/", include_in_schema=False)
    def index():
        return FileResponse(STATIC_DIR / "index.html", headers={"Cache-Control": "no-cache"})

    @app.get("/api/me")
    def me(request: Request):
        password = os.environ.get("ADMIN_PASSWORD")
        return {
            "login_required": bool(password),
            "authenticated": (not password) or _session_valid(request),
            "env": os.environ.get("APP_ENV", "prod").strip().lower() or "prod",
        }

    @app.post("/api/login")
    def login(body: dict, request: Request, response: Response):
        password = os.environ.get("ADMIN_PASSWORD")
        if not password:
            raise HTTPException(400, "Login is disabled (ADMIN_PASSWORD not set)")
        if not hmac.compare_digest(str(body.get("password", "")), password):
            time.sleep(1)  # slow down guessing
            raise HTTPException(401, "Wrong password")
        exp = str(int(time.time()) + SESSION_TTL)
        response.set_cookie(
            COOKIE, f"{exp}.{_sign(exp)}", max_age=SESSION_TTL, httponly=True,
            samesite="strict", secure=request.url.scheme == "https",
        )
        return {"ok": True}

    @app.post("/api/logout")
    def logout(response: Response):
        response.delete_cookie(COOKIE)
        return {"ok": True}

    # ---------------------------------------------------------------- tools
    @app.get("/api/tools", dependencies=[api])
    def list_tools():
        return store.list_tools()

    @app.get("/api/tools/{name}", dependencies=[api])
    def get_tool(name: str):
        tool = store.get_tool(name)
        if not tool:
            raise HTTPException(404, "Tool not found")
        return tool

    @app.post("/api/tools", status_code=201, dependencies=[api])
    def create_tool(defn: dict):
        validate(defn, store.get_variables())
        if store.get_tool(defn["name"]):
            raise HTTPException(409, f"Tool {defn['name']!r} already exists")
        store.save_tool(defn)
        return {"tool": store.get_tool(defn["name"]), "reload": apply_reload()}

    @app.put("/api/tools/{name}", dependencies=[api])
    def update_tool(name: str, defn: dict):
        if not store.get_tool(name):
            raise HTTPException(404, "Tool not found")
        validate(defn, store.get_variables())
        if defn["name"] != name and store.get_tool(defn["name"]):
            raise HTTPException(409, f"Tool {defn['name']!r} already exists")
        store.save_tool(defn, replace_name=name)
        return {"tool": store.get_tool(defn["name"]), "reload": apply_reload()}

    @app.delete("/api/tools/{name}", dependencies=[api])
    def delete_tool(name: str):
        if not store.delete_tool(name):
            raise HTTPException(404, "Tool not found")
        return {"reload": apply_reload()}

    @app.post("/api/tools/{name}/enabled", dependencies=[api])
    def set_enabled(name: str, body: dict):
        tool = store.get_tool(name)
        if not tool:
            raise HTTPException(404, "Tool not found")
        tool["enabled"] = bool(body.get("enabled"))
        store.save_tool(tool)
        return {"tool": store.get_tool(name), "reload": apply_reload()}

    # ------------------------------------------------------------ variables
    @app.get("/api/variables", dependencies=[api])
    def get_variables():
        return store.get_variables()

    @app.put("/api/variables", dependencies=[api])
    def put_variables(variables: dict):
        if not all(isinstance(k, str) and isinstance(v, str) for k, v in variables.items()):
            raise HTTPException(422, "Variables must be string -> string")
        for tool in store.list_tools():  # don't break tools that use a removed variable
            validate(tool, variables)
        store.set_variables(variables)
        return {"variables": variables, "reload": apply_reload()}

    # ----------------------------------------------------------------- misc
    @app.post("/api/test", dependencies=[api])
    def test_tool(body: dict):
        """Run an (unsaved) definition with sample values; returns request sent + raw response.

        With a view (`ui`), also returns `ui`: exactly what the page would receive.
        """
        defn, args = body.get("definition", {}), body.get("args", {})
        variables = store.get_variables()
        validate(defn, variables)
        coerced = coerce_args(defn, args)
        try:
            result = send(defn, variables, coerced)
        except ToolDefinitionError:
            raise
        except Exception as e:
            raise HTTPException(502, f"Request failed: {e}")
        if defn.get("ui"):
            outcome = {"ok": result["ok"], "text": result["text"],
                       "error": None if result["ok"] else f"API error {result['status']}"}
            result["ui"] = ui_payload(defn, coerced, outcome)
        return result

    # ---------------------------------------------------------------- views
    @app.get("/api/views", dependencies=[api])
    def list_views():
        """Built-in views a tool can show its result in, with the options each one accepts."""
        return view_factory.list_views()

    @app.post("/api/views/preview", dependencies=[api])
    def preview_view(body: dict):
        """HTML of a view with data injected, for the admin's sandboxed preview iframe."""
        payload = body.get("payload")
        if not isinstance(payload, dict):
            raise HTTPException(422, "payload must be an object (the `ui` field of /api/test)")
        try:
            html = view_factory.preview_html(
                str(body.get("view") or payload.get("view") or ""), payload,
                context=body.get("context") if isinstance(body.get("context"), dict) else None,
                args=payload.get("args") if isinstance(payload.get("args"), dict) else None,
            )
        except view_factory.ViewError as e:
            raise HTTPException(422, str(e))
        return {"html": html}

    @app.post("/api/reload", dependencies=[api])
    def reload_now():
        result = reloader.reload()
        return JSONResponse(result, status_code=200 if result["ok"] else 400)

    @app.post("/api/import", dependencies=[api])
    def import_config(payload: Any = Body(...)):
        """Merge a config into the database: tools with the same name are overwritten, others kept.

        Accepts the export format {"variables": {...}, "tools": [...]}, a list of tools, or one tool.
        All-or-nothing: nothing is saved unless every tool is valid.
        """
        if isinstance(payload, list):
            payload = {"tools": payload}
        elif not isinstance(payload, dict):
            raise HTTPException(422, "Expected a JSON object or list")
        elif "tools" not in payload and "variables" not in payload:
            payload = {"tools": [payload]}
        new_vars, tools = payload.get("variables", {}), payload.get("tools", [])
        if not isinstance(new_vars, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in new_vars.items()):
            raise HTTPException(422, "variables must be an object of string -> string")
        if not isinstance(tools, list) or not all(isinstance(t, dict) for t in tools):
            raise HTTPException(422, "tools must be a list of objects")

        variables = {**store.get_variables(), **new_vars}
        errors, seen = [], set()
        for i, defn in enumerate(tools):
            label = defn.get("name") or f"#{i + 1}"
            try:
                validate(defn, variables)
                if defn["name"] in seen:
                    raise ToolDefinitionError("duplicate name in the imported file")
                seen.add(defn["name"])
            except (ToolDefinitionError, KeyError, TypeError, AttributeError) as e:
                errors.append(f"{label}: {e}")
        if errors:
            raise HTTPException(422, "Import refused, nothing saved. " + " | ".join(errors))

        created = [t["name"] for t in tools if not store.get_tool(t["name"])]
        updated = [t["name"] for t in tools if t["name"] not in created]
        store.set_variables(variables)
        for defn in tools:
            store.save_tool(defn)
        return {"created": created, "updated": updated, "variables": sorted(new_vars), "reload": apply_reload()}

    @app.get("/api/defaults", dependencies=[api])
    def defaults():
        """Built-in values a tool falls back to when a field is left empty."""
        return {"instruction": INSTRUCTION}

    @app.get("/api/status", dependencies=[api])
    def status():
        """What this process really exposes over MCP vs what the database says (for debugging)."""
        db_tools = store.list_tools()
        return {
            "process_id": os.getpid(),
            "exposed_over_mcp": reloader.live_tools(),
            "enabled_in_db": sorted(t["name"] for t in db_tools if t.get("enabled", True)),
            "disabled_in_db": sorted(t["name"] for t in db_tools if not t.get("enabled", True)),
        }

    @app.get("/api/export", dependencies=[api])
    def export():
        return store.export_config()

    @app.get("/api/export.py", dependencies=[api])
    def export_python():
        return Response(
            generate_python(store.export_config()), media_type="text/x-python",
            headers={"Content-Disposition": 'attachment; filename="mcp_server.py"'},
        )

    return app
