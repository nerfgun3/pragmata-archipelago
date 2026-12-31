"""Pragmata Archipelago bridge: AP client, journal, check sources and native grant transport for live_session.py."""

from __future__ import annotations

__all__ = [
    "__version__",
    "SCHEMA_VERSION",
    "AP_GAME",
]

__version__ = "0.1.2"

# Catalog and journal schema version; bumped on breaking changes to either.
SCHEMA_VERSION = 1

# Must match the registered world's game name.
AP_GAME = "Pragmata Prototype"
