"""Id ranges and URL validation of the AP client.

* ``ITEM_ID_BASE`` .. ``LOCATION_ID_MAX``: the AP id space of this world, checked by ``bridge.catalog``.
* ``validate_loopback_url`` / ``validate_remote_url``: decide which WebSocket URLs the client may open
  (loopback, or the archipelago.gg hosts in ``REMOTE_HOSTS``). There is no flag to bypass them.
"""

from __future__ import annotations

import ipaddress
from urllib.parse import urlsplit

__all__ = [
    "ConfigError",
    "ITEM_ID_BASE",
    "ITEM_ID_MAX",
    "LOCATION_ID_BASE",
    "LOCATION_ID_MAX",
    "is_loopback_url",
    "validate_loopback_url",
    "REMOTE_HOSTS",
    "validate_remote_url",
]

ITEM_ID_BASE = 9_900_000
ITEM_ID_MAX = 9_900_999
LOCATION_ID_BASE = 9_900_100
LOCATION_ID_MAX = 9_900_999

# Loopback hostnames accepted for --url, besides loopback IP literals.
_LOOPBACK_HOSTNAMES = frozenset({"localhost", "ip6-localhost", "ip6-loopback"})
_ALLOWED_SCHEMES = frozenset({"ws", "wss"})


class ConfigError(ValueError):
    """Raised for invalid CLI configuration (bad URL, missing files, ...)."""


def is_loopback_url(url: str) -> bool:
    """Return True iff ``url`` is a ws/wss URL for 127.0.0.0/8, ::1 or localhost (and its ip6 aliases)."""

    if not isinstance(url, str) or not url:
        return False
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    if parts.scheme not in _ALLOWED_SCHEMES:
        return False
    host = parts.hostname
    if not host:
        return False
    if host.lower() in _LOOPBACK_HOSTNAMES:
        return True
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return False
    return addr.is_loopback


REMOTE_HOSTS = ("archipelago.gg",)


def validate_remote_url(url: str) -> str:
    """Return ``url`` unchanged if it is ``wss://<REMOTE_HOSTS>:<port 1-65535>``, else raise.

    TLS only, an allowlisted host, an explicit port, and no userinfo / path / query / fragment.
    """

    bad = ConfigError(
        f"refusing remote WebSocket URL {url!r}: only wss://{'|'.join(REMOTE_HOSTS)}:<port> is allowed"
    )
    if not isinstance(url, str) or not url:
        raise bad
    # urlsplit strips whitespace and control characters but the raw string goes to websockets, so refuse them.
    if url != url.strip() or any(ord(ch) < 0x21 or ord(ch) == 0x7F for ch in url):
        raise bad
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise bad from None
    if (
        parts.scheme != "wss"
        or parts.hostname not in REMOTE_HOSTS
        or port is None
        or not 0 < port < 65536
        or parts.username is not None
        or parts.password is not None
        or parts.path not in ("", "/")
        or parts.query
        or parts.fragment
        or parts.netloc != f"{parts.hostname}:{port}"
    ):
        raise bad
    return url


def validate_loopback_url(url: str) -> str:
    """Return ``url`` unchanged if it is a loopback ws/wss URL, else raise."""

    if not is_loopback_url(url):
        raise ConfigError(
            f"refusing non-loopback WebSocket URL {url!r}: only "
            f"ws(s)://127.0.0.1, ::1 or localhost are allowed"
        )
    return url
