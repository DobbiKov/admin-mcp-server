"""MCP Apps views: HTML pages a tool's result can be shown in, inside clients that support MCP Apps.

A tool opts in with a `ui` block in its definition:

    "ui": {
        "view": "table",                       # a built-in view, or a custom view's name
        "data_path": "items",                  # optional: which part of the API response the page gets
        "options": {"title": "Events in {{city}}", "columns": ["name", "date:Date"]}
    }

The model still gets the tool's usual text result. The page gets `structuredContent`:
{"view", "data", "options", "args", "error"?}. Options may use {{params}} but never
{{VARIABLES}}: variables can hold secrets and the page is readable in the browser.

Two kinds of views:
- built-in: files in views/ declared in BUILTIN_VIEWS (read-only in the admin);
- custom: written by admins, stored in the database (see store.py), shaped like
      {"name", "label", "description", "html", "options": {key: {"type", "label"}},
       "csp": {"resource_domains": [...], "connect_domains": [...]}, "sample": {...}}

Functions that need custom views take them as `custom` ({name: definition}).
Each view is served as a `ui://` resource whose address contains a hash of its HTML and
CSP, so a changed page gets a new address and clients cannot keep showing a cached copy.
"""
import hashlib
import json
import os
import re
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

VIEWS_DIR = Path(__file__).parent / "views"
DEFAULT_SDK_URL = "https://unpkg.com/@modelcontextprotocol/ext-apps@2.0.4/app-with-deps"
URI_PREFIX = "ui://adm/views/"
# Tools link to their view with _meta.ui.resourceUri; hosts built on earlier MCP Apps drafts read
# this flat key instead. The official ext-apps server SDK (registerAppTool) sends both.
LEGACY_RESOURCE_URI_KEY = "ui/resourceUri"

MAX_HTML_BYTES = 512 * 1024
MAX_SAMPLE_BYTES = 256 * 1024
VIEW_NAME = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
OPTION_NAME = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
OPTION_TYPES = ("string", "list")
# https origins (optionally *.domain), or http on localhost for development
ORIGIN = re.compile(r"^(https://(\*\.)?[A-Za-z0-9.-]+|http://(localhost|127\.0\.0\.1))(:\d{1,5})?$")

_TEMPLATE = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")
_DATA_PATH = re.compile(r"^[A-Za-z0-9_\-]+(\.[A-Za-z0-9_\-]+)*$")

# Built-in views. `options` describes what the admin form shows; types: "string" or "list" (of strings).
BUILTIN_VIEWS: dict[str, dict] = {
    "table": {
        "label": {"fr": "Tableau", "en": "Table"},
        "description": {
            "fr": "Une liste d’objets en tableau, triable et filtrable.",
            "en": "A list of objects as a sortable, filterable table.",
        },
        "options": {
            "title": {"type": "string", "label": {"fr": "Titre", "en": "Title"},
                      "hint": {"fr": "Peut contenir des paramètres, ex. Résultats pour {{nom}}.",
                               "en": "May use parameters, e.g. Results for {{name}}."}},
            "columns": {"type": "list", "label": {"fr": "Colonnes", "en": "Columns"},
                        "hint": {"fr": "Une par ligne : chemin ou chemin:Libellé (ex. adresse.ville:Ville). Vide = automatique.",
                                 "en": "One per line: path or path:Label (e.g. address.city:City). Empty = automatic."}},
            "empty_text": {"type": "string", "label": {"fr": "Texte si vide", "en": "Text when empty"}},
        },
    },
    "detail": {
        "label": {"fr": "Fiche", "en": "Detail card"},
        "description": {
            "fr": "Un objet (ou chaque objet d’une liste) en fiche libellé / valeur.",
            "en": "One object (or each object of a list) as a card of label / value pairs.",
        },
        "options": {
            "title": {"type": "string", "label": {"fr": "Titre", "en": "Title"},
                      "hint": {"fr": "Peut contenir des paramètres, ex. Agent {{matricule}}.",
                               "en": "May use parameters, e.g. Agent {{id}}."}},
            "fields": {"type": "list", "label": {"fr": "Champs", "en": "Fields"},
                       "hint": {"fr": "Un par ligne : chemin ou chemin:Libellé. Vide = tous les champs.",
                                "en": "One per line: path or path:Label. Empty = every field."}},
            "empty_text": {"type": "string", "label": {"fr": "Texte si vide", "en": "Text when empty"}},
        },
    },
}


class ViewError(ValueError):
    pass


# ---------------------------------------------------------------- SDK
def sdk_url() -> str:
    """Where pages load the MCP Apps SDK from. Set APPS_SDK_URL to use a self-hosted copy."""
    return os.environ.get("APPS_SDK_URL", "").strip() or DEFAULT_SDK_URL


def sdk_origin() -> str | None:
    parts = urlsplit(sdk_url())
    return f"{parts.scheme}://{parts.netloc}" if parts.scheme in ("http", "https") and parts.netloc else None


# ---------------------------------------------------------------- catalog
def _both(text: str) -> dict:
    return {"fr": text, "en": text}


def get_view(name: str, custom: dict | None = None) -> dict | None:
    """A view in one shape, built-in or custom:
    {"name", "builtin", "label": {fr,en}, "description": {fr,en}, "options": {key: {"type", "label": {fr,en}, "hint"?}},
     "body", "csp": {"resource_domains", "connect_domains"}, "sample"}"""
    if name in BUILTIN_VIEWS:
        meta = BUILTIN_VIEWS[name]
        return {"name": name, "builtin": True, "label": meta["label"], "description": meta["description"],
                "options": meta["options"], "body": _read(f"{name}.html"), "csp": {}, "sample": None}
    defn = (custom or {}).get(name)
    if defn is None:
        return None
    return {
        "name": name, "builtin": False,
        "label": _both(defn.get("label") or name),
        "description": _both(defn.get("description") or ""),
        "options": {k: {"type": o.get("type", "string"), "label": _both(o.get("label") or k)}
                    for k, o in (defn.get("options") or {}).items()},
        "body": defn.get("html", ""),
        "csp": {"resource_domains": list((defn.get("csp") or {}).get("resource_domains") or []),
                "connect_domains": list((defn.get("csp") or {}).get("connect_domains") or [])},
        "sample": defn.get("sample"),
    }


def list_views(custom: dict | None = None) -> list[dict]:
    """Every view without its HTML (built-in first), for menus."""
    names = list(BUILTIN_VIEWS) + sorted(custom or {})
    return [{k: v for k, v in get_view(n, custom).items() if k != "body"} for n in names]


# ---------------------------------------------------------------- HTML
def _read(name: str) -> str:
    return (VIEWS_DIR / name).read_text(encoding="utf-8")


def _script_json(value: Any) -> str:
    """JSON that is safe inside a <script> element."""
    return json.dumps(value, ensure_ascii=False).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


def wrap_html(body: str, preview: dict | None = None) -> str:
    """A complete page: base styles + the `adm` helper + the view's body + the bridge to the client."""
    preview_tag = f"<script>window.__ADM_PREVIEW__ = {_script_json(preview)};</script>\n" if preview is not None else ""
    bridge = _read("_bridge.js").replace("__SDK_URL__", sdk_url().replace("\\", "\\\\").replace('"', '\\"'))
    return (
        "<!doctype html>\n<html>\n<head>\n"
        '<meta charset="utf-8">\n<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f"<style>\n{_read('_runtime.css')}</style>\n"
        f"<script>\n{_read('_runtime.js')}</script>\n"
        f"{preview_tag}"
        "</head>\n<body>\n"
        f"{body}\n"
        f'<script type="module">\n{bridge}</script>\n'
        "</body>\n</html>\n"
    )


@lru_cache(maxsize=256)
def _wrapped(body: str) -> str:
    return wrap_html(body)


def _require(name: str, custom: dict | None) -> dict:
    view = get_view(name, custom)
    if view is None:
        raise ViewError(f"unknown view {name!r}")
    return view


def view_html(name: str, custom: dict | None = None) -> str:
    return _wrapped(_require(name, custom)["body"])


def resource_csp(view: dict) -> dict:
    """Domains the page may use: the SDK's origin plus what the view declares."""
    origin = sdk_origin()
    resources = ([origin] if origin else []) + [d for d in view["csp"].get("resource_domains", []) if d != origin]
    return {"resource_domains": resources, "connect_domains": list(view["csp"].get("connect_domains", []))}


def view_uri(name: str, custom: dict | None = None) -> str:
    view = _require(name, custom)
    fingerprint = view_html(name, custom) + json.dumps(resource_csp(view), sort_keys=True)
    digest = hashlib.sha256(fingerprint.encode("utf-8")).hexdigest()[:10]
    return f"{URI_PREFIX}{name}@{digest}.html"


def preview_html(payload: dict, context: dict | None = None, *, name: str | None = None,
                 body: str | None = None, custom: dict | None = None) -> str:
    """The page as the admin preview shows it: data injected directly, no client connection.
    Give a saved view's `name`, or the `body` of an unsaved one."""
    if body is None:
        body = _require(name or "", custom)["body"]
    args = payload.get("args") if isinstance(payload.get("args"), dict) else {}
    return wrap_html(body, preview={"payload": payload, "context": context or {}, "input": args})


# ---------------------------------------------------------------- MCP registration
def register_view(mcp, name: str, custom: dict | None = None) -> str:
    """Serve one view as a ui:// resource. Returns its address."""
    from fastmcp.apps import AppConfig, ResourceCSP

    view = _require(name, custom)
    uri = view_uri(name, custom)
    csp = resource_csp(view)
    html = view_html(name, custom)

    def read() -> str:  # no parameters: FastMCP would treat it as a resource template
        return html

    mcp.resource(uri, name=f"view_{name}", description=view["description"]["en"] or f"View {name}",
                 app=AppConfig(csp=ResourceCSP(resource_domains=csp["resource_domains"] or None,
                                               connect_domains=csp["connect_domains"] or None),
                               prefers_border=False))(read)
    return uri


def register_views(mcp) -> list[str]:
    """Serve every built-in view (they never change while the server runs)."""
    return [register_view(mcp, name) for name in BUILTIN_VIEWS]


def remove_view(mcp, uri: str) -> None:
    mcp.local_provider.remove_resource(uri)


def app_config(ui: dict | None, custom: dict | None = None):
    """AppConfig linking a tool to its view (None when the tool has no view)."""
    if not ui or not ui.get("view"):
        return None
    from fastmcp.apps import AppConfig

    return AppConfig(resource_uri=view_uri(ui["view"], custom))


# ---------------------------------------------------------------- validation
def _check_origins(key: str, value: Any) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(d, str) for d in value):
        raise ViewError(f"csp {key} must be a list of origins")
    for d in value:
        if not ORIGIN.fullmatch(d.strip()):
            raise ViewError(f"csp {key}: {d!r} is not an origin like https://cdn.example.org")
    return [d.strip() for d in value]


def validate_view(defn: Any) -> None:
    """Check a custom view definition. Raises ViewError with a readable message."""
    if not isinstance(defn, dict):
        raise ViewError("a view must be an object")
    unknown = set(defn) - {"name", "label", "description", "html", "options", "csp", "sample", "updated_at"}
    if unknown:
        raise ViewError(f"unknown view keys {sorted(unknown)}")
    name = defn.get("name")
    if not isinstance(name, str) or not VIEW_NAME.fullmatch(name):
        raise ViewError(f"invalid view name {name!r} (lowercase letters, digits and _, starting with a letter)")
    if name in BUILTIN_VIEWS:
        raise ViewError(f"{name!r} is a built-in view name")
    for key in ("label", "description"):
        if defn.get(key) is not None and not isinstance(defn[key], str):
            raise ViewError(f"{name}: {key} must be text")
    html = defn.get("html")
    if not isinstance(html, str) or not html.strip():
        raise ViewError(f"{name}: html is required")
    if len(html.encode("utf-8")) > MAX_HTML_BYTES:
        raise ViewError(f"{name}: html is larger than {MAX_HTML_BYTES // 1024} KB")

    options = defn.get("options") or {}
    if not isinstance(options, dict):
        raise ViewError(f"{name}: options must be an object")
    for key, spec in options.items():
        if not OPTION_NAME.fullmatch(key):
            raise ViewError(f"{name}: invalid option name {key!r}")
        if not isinstance(spec, dict) or spec.get("type", "string") not in OPTION_TYPES:
            raise ViewError(f"{name}: option {key!r} needs a type: {' or '.join(OPTION_TYPES)}")
        if spec.get("label") is not None and not isinstance(spec["label"], str):
            raise ViewError(f"{name}: option {key!r} label must be text")

    csp = defn.get("csp") or {}
    if not isinstance(csp, dict) or set(csp) - {"resource_domains", "connect_domains"}:
        raise ViewError(f"{name}: csp only accepts resource_domains and connect_domains")
    for key in ("resource_domains", "connect_domains"):
        _check_origins(key, csp.get(key))

    sample = defn.get("sample")
    if sample is not None:
        if not isinstance(sample, dict):
            raise ViewError(f"{name}: sample must be an object like {{\"data\": ..., \"options\": ..., \"args\": ...}}")
        if len(json.dumps(sample, ensure_ascii=False).encode("utf-8")) > MAX_SAMPLE_BYTES:
            raise ViewError(f"{name}: sample is larger than {MAX_SAMPLE_BYTES // 1024} KB")


def validate_ui(ui: Any, param_names: set[str], custom: dict | None = None) -> None:
    """Check a tool's `ui` block. Raises ViewError with a readable message."""
    if not isinstance(ui, dict):
        raise ViewError("ui must be an object")
    unknown = set(ui) - {"view", "data_path", "options"}
    if unknown:
        raise ViewError(f"unknown ui keys {sorted(unknown)}")
    view = get_view(ui.get("view") or "", custom) if isinstance(ui.get("view"), str) else None
    if view is None:
        available = ", ".join(list(BUILTIN_VIEWS) + sorted(custom or {}))
        raise ViewError(f"unknown view {ui.get('view')!r} (available: {available})")

    path = ui.get("data_path") or ""
    if not isinstance(path, str) or (path and not _DATA_PATH.fullmatch(path)):
        raise ViewError("data_path must look like items or result.items.0")

    options = ui.get("options") or {}
    if not isinstance(options, dict):
        raise ViewError("ui options must be an object")
    schema = view["options"]
    for key, value in options.items():
        if key not in schema:
            raise ViewError(f"view {view['name']!r} has no option {key!r}")
        kind = schema[key]["type"]
        if kind == "string" and not isinstance(value, str):
            raise ViewError(f"option {key!r} must be text")
        if kind == "list" and not (isinstance(value, list) and all(isinstance(v, str) for v in value)):
            raise ViewError(f"option {key!r} must be a list of text")
        used = set(_TEMPLATE.findall(json.dumps(value)))
        if used - param_names:
            raise ViewError(
                f"option {key!r} uses {sorted(used - param_names)}: options can only use the tool's parameters "
                "(variables may hold secrets and the page is readable by the user)"
            )


def tools_using(view_name: str, tools: list[dict]) -> list[str]:
    return sorted(t["name"] for t in tools if (t.get("ui") or {}).get("view") == view_name)


# ---------------------------------------------------------------- data
MISSING = object()


def extract(data: Any, path: str) -> Any:
    """Follow a dotted path ("result.items.0"). Returns MISSING when it does not exist."""
    if not path:
        return data
    cur = data
    for part in path.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        elif isinstance(cur, list) and part.lstrip("-").isdigit() and -len(cur) <= int(part) < len(cur):
            cur = cur[int(part)]
        else:
            return MISSING
    return cur
