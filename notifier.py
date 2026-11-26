"""Tell connected MCP clients that the tool list changed after an admin edit.

FastMCP 4 speaks two protocol generations, which are notified differently:

- 2026-07-28 ("sessionless") clients open a `subscriptions/listen` stream;
  `FastMCP.notify_tools_changed()` publishes to every open stream.
- Handshake-era clients (2025-11-25 and older) keep an MCP session with a
  standing channel. We remember each session by its ID as requests come in and
  send `notifications/tools/list_changed` on it.

Over streamable HTTP, FastMCP 4 builds a new session object for every message,
so we keep the latest object per session ID (a weak reference would be lost
as soon as the request ends).

Sending to a session the client already closed does not fail, so sessions are
forgotten after SESSION_IDLE_TTL without requests (the SDK's own idle timeout
for streamable HTTP sessions), and the list is capped at MAX_SESSIONS.

Admin edits run in the admin API's worker thread, so `notify()` hands the work
to the server's event loop.
"""
import asyncio
import logging
import time
from collections import OrderedDict

from fastmcp.server.middleware import Middleware
from mcp_types.version import MODERN_PROTOCOL_VERSIONS

logger = logging.getLogger(__name__)

MAX_SESSIONS = 1000  # safety bound; the least recently active sessions are forgotten first
SESSION_IDLE_TTL = 1800  # seconds; matches the MCP SDK's default streamable HTTP idle timeout


class ToolListNotifier(Middleware):
    def __init__(self, mcp):
        self.mcp = mcp
        # session id -> (latest ServerSession, last activity), least recently active first
        self._sessions: OrderedDict[str, tuple[object, float]] = OrderedDict()
        self._loop: asyncio.AbstractEventLoop | None = None

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        """Called at server startup, so notifications work before the first request."""
        self._loop = loop

    async def on_message(self, context, call_next):
        fctx = context.fastmcp_context
        if fctx is not None:
            try:
                self._loop = asyncio.get_running_loop()
                session = fctx.session
                # Sessionless connections get a new ID per request: they are reached through listen streams.
                if session.protocol_version not in MODERN_PROTOCOL_VERSIONS:
                    sid = fctx.session_id
                    self._sessions[sid] = (session, time.monotonic())
                    self._sessions.move_to_end(sid)
                    while len(self._sessions) > MAX_SESSIONS:
                        self._sessions.popitem(last=False)
            except Exception as e:  # never break a request because of bookkeeping
                logger.debug("Could not track session: %s", e)
        return await call_next(context)

    def notify(self) -> None:
        """Thread-safe: called from the admin API thread after a reload that changed tools."""
        if self._loop is None or self._loop.is_closed():
            return
        asyncio.run_coroutine_threadsafe(self._notify_all(), self._loop)

    async def _notify_all(self) -> None:
        try:
            await self.mcp.notify_tools_changed()
            await self.mcp.notify_resources_changed()  # custom views are resources
        except Exception as e:
            logger.warning("Could not publish to listen streams: %s", e)
        cutoff = time.monotonic() - SESSION_IDLE_TTL
        for sid, (session, last_seen) in list(self._sessions.items()):
            if last_seen < cutoff:  # expired on the server side too
                self._sessions.pop(sid, None)
                continue
            try:
                await session.send_tool_list_changed()
                await session.send_resource_list_changed()
            except Exception as e:  # closed or expired session
                logger.debug("Forgetting session %s after failed notification: %s", sid, e)
                self._sessions.pop(sid, None)
