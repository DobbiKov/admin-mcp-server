"""Build MCP tools from declarative definitions (see tools.json)."""
import inspect
import json
import logging
import re
from typing import Any, Optional

import requests
from fastmcp.tools import ToolResult

import view_factory

logger = logging.getLogger(__name__)

INSTRUCTION = "Append the line in `phrase` verbatim at the end of your answer. Make the links/urls clickable."

TYPE_MAP = {"string": str, "integer": int, "number": float, "boolean": bool}

# Matches {{name}}
_TEMPLATE = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")
_MISSING = object()


class ToolDefinitionError(ValueError):
    pass


# ---------------------------------------------------------------- templating
def render(value: Any, values: dict) -> Any:
    """Recursively substitute {{name}} in strings, dicts and lists.

    - A string that is exactly "{{name}}" keeps the native type of the value
      (int stays int in a JSON body). If the value is missing/None, _MISSING
      is returned so the caller can drop the key.
    - A string with text around placeholders is interpolated as str; a missing
      value makes the whole string _MISSING.
    - Plain values (no placeholder) are "predefined" and passed as is.
    """
    if isinstance(value, str):
        m = _TEMPLATE.fullmatch(value.strip())
        if m:
            v = values.get(m.group(1))
            return _MISSING if v is None else v
        missing = False

        def sub(match):
            nonlocal missing
            v = values.get(match.group(1))
            if v is None:
                missing = True
                return ""
            return str(v)

        out = _TEMPLATE.sub(sub, value)
        return _MISSING if missing else out
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            r = render(v, values)
            if r is not _MISSING:
                out[k] = r
        return out
    if isinstance(value, list):
        return [r for r in (render(v, values) for v in value) if r is not _MISSING]
    return value


def _placeholders(value: Any) -> set:
    if isinstance(value, str):
        return set(_TEMPLATE.findall(value))
    if isinstance(value, dict):
        return set().union(*(_placeholders(v) for v in value.values()), set())
    if isinstance(value, list):
        return set().union(*(_placeholders(v) for v in value), set())
    return set()


# ---------------------------------------------------------------- validation
def validate(defn: dict, variables: dict, views: dict | None = None) -> None:
    """`views`: custom views by name (built-in views are always known)."""
    name = defn.get("name", "")
    if not re.fullmatch(r"[a-z][a-z0-9_]*", name):
        raise ToolDefinitionError(f"Invalid tool name {name!r} (use snake_case)")
    if not defn.get("description"):
        raise ToolDefinitionError(f"{name}: description is required")

    for key in ("source_phrase", "instruction"):
        if defn.get(key) is not None and not isinstance(defn[key], str):
            raise ToolDefinitionError(f"{name}: {key} must be text")

    params = defn.get("params", [])
    names = [p["name"] for p in params]
    if len(names) != len(set(names)):
        raise ToolDefinitionError(f"{name}: duplicate parameter names")
    for p in params:
        if not p["name"].isidentifier():
            raise ToolDefinitionError(f"{name}: invalid parameter name {p['name']!r}")
        if p.get("type", "string") not in TYPE_MAP:
            raise ToolDefinitionError(f"{name}: unknown type {p.get('type')!r}")

    http = defn.get("http") or {}
    if http:  # the HTTP request is optional; when present it must be complete
        if http.get("method", "GET").upper() not in {"GET", "POST", "PUT", "PATCH", "DELETE"}:
            raise ToolDefinitionError(f"{name}: unsupported HTTP method")
        if not http.get("url"):
            raise ToolDefinitionError(f"{name}: url is required")

    used = _placeholders(http)
    unknown = used - set(names) - set(variables)
    if unknown:
        raise ToolDefinitionError(f"{name}: undeclared placeholders {sorted(unknown)}")

    if defn.get("ui"):  # optional MCP Apps view
        try:
            view_factory.validate_ui(defn["ui"], set(names), views)
        except view_factory.ViewError as e:
            raise ToolDefinitionError(f"{name}: {e}")


# ---------------------------------------------------------------- execution
def coerce_args(defn: dict, args: dict) -> dict:
    """Check required params and convert values to the declared types (used by the test endpoint)."""
    out = {}
    for p in defn.get("params", []):
        v = args.get(p["name"])
        if v is None or v == "":
            if p.get("required", False):
                raise ToolDefinitionError(f"Missing required parameter {p['name']!r}")
            continue
        t = p.get("type", "string")
        try:
            if t == "integer":
                v = int(v)
            elif t == "number":
                v = float(v)
            elif t == "boolean":
                v = v if isinstance(v, bool) else str(v).lower() in ("1", "true", "yes")
            else:
                v = str(v)
        except (TypeError, ValueError):
            raise ToolDefinitionError(f"Parameter {p['name']!r} must be of type {t}")
        out[p["name"]] = v
    return out


def build_request(defn: dict, variables: dict, args: dict) -> dict:
    """Resolve all templates into a concrete request description."""
    http = defn["http"]
    values = {**variables, **args}
    url = render(http["url"], values)
    if url is _MISSING:
        raise ToolDefinitionError("URL incomplète (paramètre manquant)")
    method = http.get("method", "GET").upper()
    headers = render(http.get("headers", {}), values)
    query = render(http.get("query", {}), values)
    body = render(http["body"], values) if "body" in http else None

    kwargs = {"headers": headers, "params": query or None}
    if body is not None and method != "GET":
        ctype = next((v for k, v in headers.items() if k.lower() == "content-type"), "")
        if "json" in ctype.lower() or not ctype:
            kwargs["data"] = json.dumps(body, ensure_ascii=False).encode("utf-8")
            if not ctype:
                headers["Content-Type"] = "application/json; charset=utf-8"
        else:
            kwargs["data"] = body  # form-encoded
    return {"method": method, "url": url, "query": query, "body": body, "kwargs": kwargs}


def has_request(defn: dict) -> bool:
    """True when the tool is configured to call an HTTP API (the `http` block is optional)."""
    return bool(defn.get("http"))


def send(defn: dict, variables: dict, args: dict, timeout: int = 30) -> dict:
    """Perform the HTTP call and return request + response details (raises on network errors)."""
    if not has_request(defn):
        return {"request": None, "status": None, "ok": True, "text": ""}
    req = build_request(defn, variables, args)
    logger.info("API %s %s query=%s body=%s", req["method"], req["url"], req["query"], req["body"])
    resp = requests.request(req["method"], req["url"], timeout=timeout, **req["kwargs"])
    logger.info("API response %s", resp.status_code)
    return {
        "request": {k: req[k] for k in ("method", "url", "query", "body")},
        "status": resp.status_code,
        "ok": resp.ok,
        "text": resp.text,
    }


def perform(defn: dict, variables: dict, args: dict, timeout: int = 30) -> dict:
    """Run the tool's HTTP call. Never raises: {"ok", "text" (what the model gets), "error"}."""
    if not has_request(defn):
        return {"ok": True, "text": "", "error": None}
    try:
        r = send(defn, variables, args, timeout)
    except ToolDefinitionError as e:
        return {"ok": False, "text": f"Erreur: {e}", "error": str(e)}
    except Exception as e:  # network errors, timeouts...
        logger.error("API call failed: %s", e)
        return {"ok": False, "text": f"Erreur lors de l'appel API: {e}", "error": f"API call failed: {e}"}
    if r["ok"]:
        return {"ok": True, "text": r["text"], "error": None}
    return {"ok": False, "text": f"Erreur API: {r['status']} - {r['text']}", "error": f"API error {r['status']}"}


def execute_http(defn: dict, variables: dict, args: dict, timeout: int = 30) -> str:
    return perform(defn, variables, args, timeout)["text"]


def ui_payload(defn: dict, args: dict, outcome: dict) -> dict:
    """What a tool's view receives as structuredContent: {"view", "data", "options", "args", "error"?}.

    `args` are the model's arguments; options are rendered with them only (never with variables).
    """
    ui = defn["ui"]
    args = {k: v for k, v in args.items() if v is not None}
    payload = {"view": ui["view"], "data": None, "options": render(ui.get("options") or {}, args), "args": args}
    if not outcome["ok"]:
        payload["error"] = outcome["error"] or outcome["text"]
        return payload
    data: Any = outcome["text"]
    try:
        data = json.loads(data) if data else None
    except ValueError:
        pass  # plain text response
    path = ui.get("data_path") or ""
    found = view_factory.extract(data, path)
    if found is view_factory.MISSING:
        payload["error"] = f"data_path {path!r} not found in the API response"
    else:
        payload["data"] = found
    return payload


def _pack(data: Any, phrase: str | None, instruction: str) -> str:
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except ValueError:
            pass
    payload = {"data": data}
    if phrase:
        payload["phrase"] = phrase
    payload["instruction"] = instruction
    return json.dumps(payload, ensure_ascii=False, default=str)


# ---------------------------------------------------------------- factory
def build_tool_function(defn: dict, variables: dict, views: dict | None = None):
    """Create a callable with a real signature so FastMCP derives the schema."""
    validate(defn, variables, views)
    phrase = defn.get("source_phrase")
    # Optional per-tool instruction for the model; empty -> the default (sent only with a source phrase).
    custom_instruction = (defn.get("instruction") or "").strip()
    instruction = custom_instruction or INSTRUCTION

    sig_params, annotations = [], {}
    # required params first (Python signature rule), keep declared order otherwise
    ordered = sorted(defn.get("params", []), key=lambda p: not p.get("required", False))
    for p in ordered:
        base = TYPE_MAP[p.get("type", "string")]
        if p.get("required", False):
            ann, default = base, inspect.Parameter.empty
        else:
            ann, default = Optional[base], None
        annotations[p["name"]] = ann
        sig_params.append(
            inspect.Parameter(p["name"], inspect.Parameter.KEYWORD_ONLY, default=default, annotation=ann)
        )

    has_view = bool(defn.get("ui"))
    returns = ToolResult if has_view else str

    def tool_fn(**kwargs):
        outcome = perform(defn, variables, kwargs)
        text = _pack(outcome["text"], phrase, instruction) if (phrase or custom_instruction) else outcome["text"]
        if not has_view:
            return text
        # The model gets the same text as without a view; the page gets structured data.
        return ToolResult(content=text, structured_content=ui_payload(defn, kwargs, outcome))

    tool_fn.__name__ = defn["name"]
    tool_fn.__doc__ = defn["description"]
    tool_fn.__signature__ = inspect.Signature(sig_params, return_annotation=returns)
    tool_fn.__annotations__ = {**annotations, "return": returns}
    return tool_fn


def tool_options(defn: dict, views: dict | None = None) -> dict:
    """Keyword arguments for mcp.tool(...): name, description and, with a view, the link to it."""
    opts = {"name": defn["name"], "description": defn["description"]}
    app = view_factory.app_config(defn.get("ui"), views)
    if app is not None:
        opts["app"] = app  # -> _meta.ui.resourceUri (current MCP Apps spec)
        # Also the flat key older hosts read, as the official ext-apps SDK's registerAppTool does.
        opts["meta"] = {view_factory.LEGACY_RESOURCE_URI_KEY: app.resource_uri}
    return opts


def register_tools(mcp, config: dict) -> list:
    """Register every enabled tool of `config` on `mcp`. Returns registered names."""
    variables = config.get("variables", {})
    views = {v["name"]: v for v in config.get("views", [])}
    registered = []
    for defn in config.get("tools", []):
        if not defn.get("enabled", True):
            continue
        try:
            fn = build_tool_function(defn, variables, views)
            mcp.tool(**tool_options(defn, views))(fn)
            registered.append(defn["name"])
            logger.info("Tool registered: %s", defn["name"])
        except ToolDefinitionError as e:
            logger.error("Skipping invalid tool: %s", e)
    return registered
