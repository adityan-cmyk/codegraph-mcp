"""Structured logging with trace IDs.

Adds request ID middleware that generates a unique trace ID per request,
injects it into the logging context, and returns it in response headers.
All log entries include the trace ID for correlation across services.
"""

import json
import logging
import re
import uuid
from contextvars import ContextVar

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response

_trace_id: ContextVar[str] = ContextVar("trace_id", default="-")

# Client-supplied trace ids are echoed into every log line and the response
# header — accept only a short token, never arbitrary text.
_TRACE_ID_RE = re.compile(r"^[A-Za-z0-9-]{1,64}$")


def sanitize_trace_id(value: str | None) -> str:
    """The client's X-Trace-Id if well-formed, else a fresh one."""
    if value and _TRACE_ID_RE.match(value):
        return value
    return uuid.uuid4().hex[:16]


class TraceIdMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        trace_id = sanitize_trace_id(request.headers.get("X-Trace-Id"))
        _trace_id.set(trace_id)

        response: Response = await call_next(request)
        response.headers["X-Trace-Id"] = trace_id
        return response


class TraceIdFilter(logging.Filter):
    def filter(self, record):
        record.trace_id = _trace_id.get("-")
        return True


class JsonFormatter(logging.Formatter):
    """One JSON object per line, built with json.dumps — a message containing
    quotes or newlines (client ids, query text) can't break or forge fields."""

    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "time": self.formatTime(record, self.datefmt),
            "level": record.levelname,
            "trace_id": getattr(record, "trace_id", "-"),
            "logger": record.name,
            "msg": record.getMessage(),
        }
        if record.exc_info:
            entry["exc"] = self.formatException(record.exc_info)
        if record.stack_info:
            entry["stack"] = self.formatStack(record.stack_info)
        return json.dumps(entry, ensure_ascii=False, default=str)


def setup_structured_logging():
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter(datefmt="%Y-%m-%dT%H:%M:%S"))
    handler.addFilter(TraceIdFilter())

    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(logging.INFO)


def get_trace_id() -> str:
    return _trace_id.get("-")
