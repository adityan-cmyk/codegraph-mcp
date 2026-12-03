"""Per-request caller identity for code that never sees the HTTP request.

MCP tool handlers are dispatched as handler(**arguments) — they get the tool
arguments, not the Request. Anything that must attribute an action to a
caller (feedback votes: dedupe and per-identity daily caps) reads the
identity from this ContextVar instead of trusting a self-asserted client_id.

The MCP server sets it right before dispatching a tool call. asyncio.to_thread
copies the current context into the worker thread, so sync handlers see the
value set by the awaiting coroutine.

Unset means "anonymous": every unattributed caller shares one bucket, so the
caps still bound total anonymous influence instead of being skipped.
"""

from contextvars import ContextVar

ANONYMOUS = "anonymous"

request_identity: ContextVar[str] = ContextVar("request_identity", default=ANONYMOUS)


def current_identity() -> str:
    """Caller identity for the current request — 'anonymous' when unset."""
    return request_identity.get() or ANONYMOUS
