"""MCP Apps views: HTML pages a tool's result can be shown in, inside clients that support MCP Apps.

A tool opts in with a `ui` block in its definition:

    "ui": {
        "view": "table",                       # a built-in view (see BUILTIN_VIEWS)
        "data_path": "items",                  # optional: which part of the API response the page gets
        "options": {"title": "Events in {{city}}", "columns": ["name", "date:Date"]}
    }

The model still gets the tool's usual text result. The page gets `structuredContent`:
{"view", "data", "options", "args", "error"?}. Options may use {{params}} but never
{{VARIABLES}}: variables can hold secrets and the page is readable in the browser.

Each view is served as a `ui://` resource whose address contains a hash of its HTML, so a
changed page gets a new address and clients cannot keep showing a cached old one.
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


# ---------------------------------------------------------------- HTML
def sdk_url() -> str:
    """Where pages load the MCP Apps SDK from. Set APPS_SDK_URL to use a self-hosted copy."""
    return os.environ.get("APPS_SDK_URL", "").strip() or DEFAULT_SDK_URL


def sdk_origin() -> str | None:
    parts = urlsplit(sdk_url())
    return f"{parts.scheme}://{parts.netloc}" if parts.scheme in ("http", "https") and parts.netloc else None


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


@lru_cache(maxsize=None)
def view_html(name: str) -> str:
    if name not in BUILTIN_VIEWS:
        raise ViewError(f"unknown view {name!r}")
    return wrap_html(_read(f"{name}.html"))


def view_uri(name: str) -> str:
    digest = hashlib.sha256(view_html(name).encode("utf-8")).hexdigest()[:10]
    return f"{URI_PREFIX}{name}@{digest}.html"


def preview_html(name: str, payload: dict, context: dict | None = None, args: dict | None = None) -> str:
    """The page as the admin preview shows it: data injected directly, no client connection."""
    if name not in BUILTIN_VIEWS:
        raise ViewError(f"unknown view {name!r}")
    return wrap_html(_read(f"{name}.html"), preview={"payload": payload, "context": context or {}, "input": args or {}})


def list_views() -> list[dict]:
    return [{"name": n, **v} for n, v in BUILTIN_VIEWS.items()]


def register_views(mcp) -> list[str]:
    """Serve every built-in view as a ui:// resource. Returns their addresses."""
    from fastmcp.apps import AppConfig, ResourceCSP

    origin = sdk_origin()
    csp = ResourceCSP(resource_domains=[origin]) if origin else None
    uris = []
    def reader(html: str):
        def read() -> str:  # no parameters: FastMCP would treat it as a resource template
            return html
        return read

    for name, meta in BUILTIN_VIEWS.items():
        uri = view_uri(name)
        mcp.resource(uri, name=f"view_{name}", description=meta["description"]["en"],
                     app=AppConfig(csp=csp, prefers_border=False))(reader(view_html(name)))
        uris.append(uri)
    return uris


def app_config(ui: dict | None):
    """AppConfig linking a tool to its view (None when the tool has no view)."""
    if not ui or not ui.get("view"):
        return None
    from fastmcp.apps import AppConfig

    return AppConfig(resource_uri=view_uri(ui["view"]))


# ---------------------------------------------------------------- validation
def validate_ui(ui: Any, param_names: set[str]) -> None:
    """Check a tool's `ui` block. Raises ViewError with a readable message."""
    if not isinstance(ui, dict):
        raise ViewError("ui must be an object")
    unknown = set(ui) - {"view", "data_path", "options"}
    if unknown:
        raise ViewError(f"unknown ui keys {sorted(unknown)}")
    view = ui.get("view")
    if view not in BUILTIN_VIEWS:
        raise ViewError(f"unknown view {view!r} (available: {', '.join(BUILTIN_VIEWS)})")

    path = ui.get("data_path") or ""
    if not isinstance(path, str) or (path and not _DATA_PATH.fullmatch(path)):
        raise ViewError("data_path must look like items or result.items.0")

    options = ui.get("options") or {}
    if not isinstance(options, dict):
        raise ViewError("ui options must be an object")
    schema = BUILTIN_VIEWS[view]["options"]
    for key, value in options.items():
        if key not in schema:
            raise ViewError(f"view {view!r} has no option {key!r}")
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
