"""Hot reload of MCP tools from a config source (database, file...).

Independent of where the config comes from and how a reload is triggered,
so it can be reused if the admin is later split into its own service.
"""
import json
import logging
import threading
from typing import Callable

from tool_factory import ToolDefinitionError, build_tool_function

logger = logging.getLogger(__name__)


class ToolReloader:
    def __init__(self, mcp, load_config: Callable[[], dict], on_change: Callable[[], None] | None = None):
        self.mcp = mcp
        self.load_config = load_config
        self.on_change = on_change  # called after a reload that changed the tool list
        self._lock = threading.Lock()
        self._registered: dict[str, str] = {}  # tool name -> fingerprint of its definition

    # ------------------------------------------------------------------ core
    def reload(self) -> dict:
        """Apply tools.json. All-or-nothing: on any error the current tools stay untouched."""
        with self._lock:
            try:
                config = self.load_config()
                variables = config.get("variables", {})
                desired = {}  # name -> (fingerprint, function, definition)
                for defn in config.get("tools", []):
                    if not defn.get("enabled", True):
                        continue
                    fn = build_tool_function(defn, variables)  # validates
                    if defn["name"] in desired:
                        raise ToolDefinitionError(f"Duplicate tool name {defn['name']!r}")
                    fp = json.dumps([defn, variables], sort_keys=True)
                    desired[defn["name"]] = (fp, fn, defn)
            except (OSError, ValueError, KeyError) as e:  # bad source or invalid definition  # ToolDefinitionError is a ValueError
                logger.error("Reload aborted, keeping current tools: %s", e)
                return {"ok": False, "error": str(e), "tools": sorted(self._registered)}

            removed = [n for n in self._registered if n not in desired]
            added = [n for n in desired if n not in self._registered]
            updated = [n for n in desired if n in self._registered and self._registered[n] != desired[n][0]]

            failures = []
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
                    self.mcp.tool(name=name, description=defn["description"])(fn)
                except Exception as e:
                    logger.error("Could not register tool %s: %s", name, e)
                    failures.append(f"{name}: {e}")
                    continue
                self._registered[name] = fp

            logger.info("Reload done: added=%s updated=%s removed=%s failures=%s", added, applied_updated, applied_removed, failures)
            if (added or applied_updated or applied_removed) and self.on_change:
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
            }
            if failures:
                result["error"] = "Some tools could not be applied: " + "; ".join(failures)
            return result

    def _remove(self, name: str) -> None:
        """Unregister a tool. Raises if FastMCP could not do it.

        FastMCP 2.x: mcp.remove_tool(name). FastMCP 3+/4: mcp.local_provider.remove_tool(name).
        """
        provider = getattr(self.mcp, "local_provider", None)
        remover = provider.remove_tool if provider is not None else self.mcp.remove_tool
        remover(name)
        self._registered.pop(name, None)

    def live_tools(self) -> list[str]:
        """What an MCP client really gets from tools/list right now (not our bookkeeping)."""
        import asyncio
        from fastmcp import Client

        async def _list():
            async with Client(self.mcp) as c:
                return sorted(t.name for t in await c.list_tools())

        return asyncio.run(_list())
