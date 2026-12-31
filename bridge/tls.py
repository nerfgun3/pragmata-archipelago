"""Client TLS context for wss://: certifi's CA bundle (as in Archipelago's client), not the Windows store."""

from __future__ import annotations

import functools
import ssl


@functools.cache
def _context() -> tuple[ssl.SSLContext, str]:
    try:
        import certifi
    except ImportError:
        return ssl.create_default_context(ssl.Purpose.SERVER_AUTH), "system"
    return ssl.create_default_context(ssl.Purpose.SERVER_AUTH, cafile=certifi.where()), "certifi"


def client_context() -> ssl.SSLContext:
    """The shared client context, built once per process."""
    return _context()[0]


def source() -> str:
    """Where the trusted CA certificates come from: "certifi", or "system" when certifi is not installed."""
    return _context()[1]


def ssl_for(url: str) -> ssl.SSLContext | None:
    """The client context for a wss:// URL, None for anything else."""
    return client_context() if url.lower().startswith("wss://") else None
