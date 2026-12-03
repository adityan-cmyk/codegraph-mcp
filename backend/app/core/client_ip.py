"""Real client identity behind a trusted reverse proxy.

Shared by every per-IP control (MCP brute-force lockout + token buckets, the
admin login bucket, the REST RateLimitMiddleware) so they all agree on who
the caller is. X-Forwarded-For is believed ONLY when the socket peer sits in
settings.trusted_proxy_cidrs — any other client could spoof XFF per request
and walk around every per-IP limit.
"""

import ipaddress
from functools import lru_cache

from starlette.requests import HTTPConnection


@lru_cache(maxsize=16)
def _parse_cidrs(cidrs: tuple[str, ...]) -> tuple:
    networks = []
    for cidr in cidrs:
        try:
            networks.append(ipaddress.ip_network(cidr, strict=False))
        except ValueError:
            continue
    return tuple(networks)


def is_trusted_proxy(peer: str) -> bool:
    """True when the socket peer may assert X-Forwarded-For."""
    from app.core.config import settings

    try:
        addr = ipaddress.ip_address(peer)
    except ValueError:
        return False
    return any(addr in net for net in _parse_cidrs(tuple(settings.trusted_proxy_cidrs)))


def client_ip(request: HTTPConnection) -> str:
    """Leftmost XFF entry when the peer is a trusted proxy, else the peer."""
    xff = request.headers.get("x-forwarded-for", "")
    peer = request.client.host if request.client else "unknown"
    if xff and is_trusted_proxy(peer):
        return xff.split(",")[0].strip() or peer
    return peer
