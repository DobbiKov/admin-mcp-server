"""Hot reload of MCP tools and custom views from a config source (database, file...).

Independent of where the config comes from and how a reload is triggered,
so it can be reused if the admin is later split into its own service.
"""
import json
import logging
import threading
from typing import Callable

import view_factory
from tool_factory import ToolDefinitionError, build_tool_function, tool_options

logger = logging.getLogger(__name__)


class ToolReloader:
    def __init__(self, mcp, load_config: Callable[[], dict], on_change: Callable[[], None] | None = None):
        self.mcp = mcp
        self.load_config = load_config
        self.on_change = on_change  # called after a reload that changed the tool or view list
        self._lock = threading.Lock()
        self._registered: dict[str, str] = {}  # tool name -> fingerprint of its definition
        self._views: dict[str, str] = {}  # custom view name -> ui:// address currently served

    # ------------------------------------------------------------------ core
    def reload(self) -> dict:
        """Apply the stored config. All-or-nothing: on any error the current tools and views stay untouched."""
        with self._lock:
            try:
                config = self.load_config()
                variables = config.get("variables", {})
                views = {}
                for view in config.get("views", []):
                    view_factory.validate_view(view)
                    if view["name"] in views:
                        raise ToolDefinitionError(f"Duplicate view name {view['name']!r}")
                    views[view["name"]] = view
                desired_views = {name: view_factory.view_uri(name, views) for name in views}

                desired = {}  # name -> (fingerprint, function, definition)
                for defn in config.get("tools", []):
                    if not defn.get("enabled", True):
                        continue
                    fn = build_tool_function(defn, variables, views)  # validates
                    if defn["name"] in desired:
                        raise ToolDefinitionError(f"Duplicate tool name {defn['name']!r}")
                    # The view's address is part of the fingerprint: an edited view re-links its tools.
                    ui = defn.get("ui") or {}
                    uri = view_factory.view_uri(ui["view"], views) if ui.get("view") else None
                    fp = json.dumps([defn, variables, uri], sort_keys=True)
                    desired[defn["name"]] = (fp, fn, defn)
            except (OSError, ValueError, KeyError) as e:  # bad source or invalid definition (ToolDefinitionError and ViewError are ValueErrors)
                logger.error("Reload aborted, keeping current tools: %s", e)
                return {"ok": False, "error": str(e), "tools": sorted(self._registered), "views": sorted(self._views)}

            failures = []

            # 1. Serve new or changed views first, so tools never point to a missing page.
            views_added, views_updated, stale_uris = [], [], []
            for name, uri in desired_views.items():
                old = self._views.get(name)
                if old == uri:
                    continue
                try:
                    view_factory.register_view(self.mcp, name, views)
                except Exception as e:
                    logger.error("Could not serve view %s: %s", name, e)
                    failures.append(f"view {name}: {e}")
                    continue
                self._views[name] = uri
                (views_updated if old else views_added).append(name)
                if old:
                    stale_uris.append(old)

            # 2. Tools.
            removed = [n for n in self._registered if n not in desired]
            added = [n for n in desired if n not in self._registered]
            updated = [n for n in desired if n in self._registered and self._registered[n] != desired[n][0]]

            applied_removed, applied_updated = [], []
            for name in removed + updated:
                try:
                    self._remove(name)
                except Exception as e:  # keep the registry equal to reality: the tool is still exposed
                    logger.error("Could not remove tool %s: %s", name, e)
                    failures.append(f"{name}: {e}")
                    continue
                (applied_removed if name in removed else applied_updated).append(name)
            for name in added + applied_updated:
                fp, fn, defn = desired[name]
                try:
                    self.mcp.tool(**tool_options(defn, views))(fn)
                except Exception as e:
                    logger.error("Could not register tool %s: %s", name, e)
                    failures.append(f"{name}: {e}")
                    continue
                self._registered[name] = fp

            # 3. Retire old pages: deleted views and previous addresses of edited ones.
            views_removed = []
            for name in [n for n in self._views if n not in desired_views]:
                stale_uris.append(self._views.pop(name))
                views_removed.append(name)
            for uri in stale_uris:
                try:
                    view_factory.remove_view(self.mcp, uri)
                except Exception as e:  # harmless: an unused page stays readable until restart
                    logger.warning("Could not remove old view page %s: %s", uri, e)

            changed = added or applied_updated or applied_removed or views_added or views_updated or views_removed
            logger.info("Reload done: added=%s updated=%s removed=%s views(+%s ~%s -%s) failures=%s",
                        added, applied_updated, applied_removed, views_added, views_updated, views_removed, failures)
            if changed and self.on_change:
                try:
                    self.on_change()
                except Exception as e:
                    logger.warning("on_change callback failed: %s", e)
            result = {
                "ok": not failures,
                "added": added,
                "updated": applied_updated,
                "removed": applied_removed,
                "tools": sorted(self._registered),
                "views": sorted(self._views),
            }
            if failures:
                result["error"] = "Some tools or views could not be applied: " + "; ".join(failures)
            return result

    def _remove(self, name: str) -> None:
        """Unregister a tool. Raises if FastMCP could not do it."""
        self.mcp.local_provider.remove_tool(name)
        self._registered.pop(name, None)

    def live_tools(self) -> list[str]:
        """What an MCP client really gets from tools/list right now (not our bookkeeping)."""
        import asyncio
        from fastmcp import Client

        async def _list():
            async with Client(self.mcp) as c:
                return sorted(t.name for t in await c.list_tools())

        return asyncio.run(_list())
