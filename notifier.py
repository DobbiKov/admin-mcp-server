"""Tell connected MCP clients that the tool list changed (tools/list_changed).

FastMCP only sends this notification from inside a request, so after an admin
change we push it ourselves to every session we have seen.
"""
import asyncio
import logging
import weakref

from fastmcp.server.middleware import Middleware

logger = logging.getLogger(__name__)


class ToolListNotifier(Middleware):
    def __init__(self):
        self._sessions = weakref.WeakSet()
        self._loop = None

    async def on_message(self, context, call_next):
        # Remember each client session (and the server's event loop) as requests come in.
        fctx = context.fastmcp_context
        if fctx is not None:
            try:
                self._sessions.add(fctx.session)
                self._loop = asyncio.get_running_loop()
            except Exception as e:  # never break a request because of bookkeeping
                logger.debug("Could not track session: %s", e)
        return await call_next(context)

    def notify(self) -> None:
        """Thread-safe: called from the admin API thread after a reload that changed tools."""
        if self._loop is None or not self._sessions:
            return
        asyncio.run_coroutine_threadsafe(self._notify_all(), self._loop)

    async def _notify_all(self) -> None:
        for session in list(self._sessions):
            try:
                await session.send_tool_list_changed()
            except Exception as e:  # closed session etc.
                logger.info("Dropping session after failed notification: %s", e)
                self._sessions.discard(session)
