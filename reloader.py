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
    def __init__(self, mcp, load_config: Callable[[], dict]):
        self.mcp = mcp
        self.load_config = load_config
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

            for name in removed + updated:
                self._remove(name)
            for name in added + updated:
                fp, fn, defn = desired[name]
                self.mcp.tool(name=name, description=defn["description"])(fn)
                self._registered[name] = fp

            logger.info("Reload done: added=%s updated=%s removed=%s", added, updated, removed)
            return {
                "ok": True,
                "added": added,
                "updated": updated,
                "removed": removed,
                "tools": sorted(self._registered),
            }

    def _remove(self, name: str) -> None:
        try:
            self.mcp.remove_tool(name)
        except Exception as e:  # already gone
            logger.warning("Could not remove tool %s: %s", name, e)
        self._registered.pop(name, None)
