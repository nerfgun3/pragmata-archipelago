"""Read-only Archipelago RoomInfo probe.

Opens a websocket, reads the first RoomInfo packet and closes without sending Connect: no auth, no credentials.
archipelago.gg uses ``wss://`` only (no ws fallback, mirroring ``bridge.config.validate_remote_url``); loopback uses
``ws://``. The Archipelago client tries ws then wss; remote hosts skip that on purpose.
"""

from __future__ import annotations

import asyncio
import json
import re
import socket
import ssl

from bridge.config import REMOTE_HOSTS, ConfigError, validate_remote_url
from bridge.tls import ssl_for

LOOPBACK_HOSTS = ("localhost", "127.0.0.1")
_SEED_RE = re.compile(r"[A-Za-z0-9._-]{1,64}\Z")  # the runner's --seed pattern (tools/live_session.py)
MAX_FRAME = 4 * 1024 * 1024


class RoomUnavailable(Exception):
    """The room could not be read; the message is safe to show to the player."""


def _version(v) -> str:
    if isinstance(v, dict) and all(isinstance(v.get(k), int) for k in ("major", "minor", "build")):
        return f"{v['major']}.{v['minor']}.{v['build']}"
    return ""


def parse_room_info(raw) -> dict:
    try:
        packets = json.loads(raw)
    except (TypeError, ValueError):
        raise RoomUnavailable("The server sent data that is not Archipelago JSON.") from None
    if not isinstance(packets, list):
        raise RoomUnavailable("The server did not answer like an Archipelago room.")
    info = next((p for p in packets if isinstance(p, dict) and p.get("cmd") == "RoomInfo"), None)
    if info is None:
        raise RoomUnavailable("The server did not send RoomInfo first.")
    seed = info.get("seed_name")
    if not isinstance(seed, str) or not _SEED_RE.match(seed):
        raise RoomUnavailable("The room's seed name is missing or has unsupported characters.")
    games = info.get("games", [])
    tags = info.get("tags", [])
    if not isinstance(games, list) or not isinstance(tags, list):
        raise RoomUnavailable("The room sent malformed information.")
    return {
        "seed_name": seed,
        "version": _version(info.get("version")),
        "generator_version": _version(info.get("generator_version")),
        "games": [g for g in games if isinstance(g, str)],
        "password": bool(info.get("password", False)),
        "tags": [t for t in tags if isinstance(t, str)],
    }


def build_url(host: str, port: int) -> str:
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise RoomUnavailable("The port must be a number from 1 to 65535.")
    host = (host or "").lower()
    if host in REMOTE_HOSTS:
        url = f"wss://{host}:{port}"
        try:
            return validate_remote_url(url)
        except ConfigError as exc:
            raise RoomUnavailable(str(exc)) from None
    if host in LOOPBACK_HOSTS:
        return f"ws://{host}:{port}"
    raise RoomUnavailable(f"Host {host!r} is not allowed. Use {' or '.join(REMOTE_HOSTS + LOOPBACK_HOSTS)}.")


async def afetch_room_info(host: str, port: int, timeout: float = 8) -> dict:
    import websockets

    url = build_url(host, port)
    where = f"{host}:{port}"

    async def _probe():
        async with websockets.connect(url, open_timeout=timeout, max_size=MAX_FRAME, proxy=None,
                                      ping_interval=None, ssl=ssl_for(url)) as ws:
            return await ws.recv()

    try:
        raw = await asyncio.wait_for(_probe(), timeout + 2)
    except (asyncio.TimeoutError, TimeoutError):
        raise RoomUnavailable(f"{where} did not answer in time. The room may be asleep or the port changed.") from None
    except socket.gaierror:
        raise RoomUnavailable(f"Could not find {host}. Check the address and your internet connection.") from None
    except ConnectionRefusedError:
        raise RoomUnavailable(
            f"{where} refused the connection. The server may not be running or the port changed.") from None
    except websockets.exceptions.WebSocketException as exc:
        raise RoomUnavailable(f"{where} is not an Archipelago room ({type(exc).__name__}).") from None
    except ssl.SSLCertVerificationError as exc:
        raise RoomUnavailable(f"Could not connect to {where}: the server's certificate could not be checked "
                              f"({exc.verify_message or exc.reason}).") from None
    except OSError as exc:
        raise RoomUnavailable(f"Could not connect to {where}: {exc.strerror or type(exc).__name__}.") from None
    return parse_room_info(raw)


def fetch_room_info(host: str, port: int, timeout: float = 8) -> dict:
    """Blocking wrapper (do not call from a running event loop; use ``afetch_room_info`` there)."""
    return asyncio.run(afetch_room_info(host, port, timeout))
