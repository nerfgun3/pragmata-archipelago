"""Slot names: what a player may type, and the filesystem-safe key derived from one.

Archipelago accepts any name of 1-16 characters, so the launcher, profiles, the runner and the YAML generator accept
the same. The real name goes to the server (Connect packet) and the UI. Every file or folder name uses
:func:`slot_key` instead, which is deterministic and safe on Windows. Stdlib only.
"""

from __future__ import annotations

import hashlib
import re

SLOT_MAX = 16
RESERVED_NAME = "Archipelago"  # Archipelago refuses exactly this name (case-sensitive)
SLOT_RULE_TEXT = ("Slot names can be up to 16 characters (any letters, digits, spaces or symbols), "
                  "but not empty, not \"Archipelago\" and without control characters.")
_LEGACY = re.compile(r"[A-Za-z0-9_-]{1,16}\Z")  # the 0.1.0 rule: such names are their own key
_UNSAFE = re.compile(r"[^A-Za-z0-9_-]+")
_BAD_CHAR = re.compile("[\x00-\x1f\x7f\ud800-\udfff]")


def slot_name_error(name) -> str | None:
    """None when ``name`` is an acceptable slot name exactly as given (callers strip first), else a player message."""
    if not isinstance(name, str):
        return "The slot name must be text."
    if name != name.strip():
        return "The slot name must not start or end with spaces."
    if not name:
        return "Enter your slot name."
    if len(name) > SLOT_MAX:
        return f"{SLOT_RULE_TEXT} \"{name[:20]}...\" has {len(name)} characters."
    if name == RESERVED_NAME:
        return "Archipelago does not allow the slot name \"Archipelago\"."
    if _BAD_CHAR.search(name):
        return "The slot name must not contain control characters (tabs, line breaks)."
    return None


def check_slot_name(name) -> str:
    """The name unchanged when valid, else ``ValueError`` with the player message."""
    err = slot_name_error(name)
    if err:
        raise ValueError(err)
    return name


def slot_key(name: str) -> str:
    """Filesystem-safe, deterministic key for a slot name (journal dir, profile id, session dir).

    A name that fits the 0.1.0 rule ``[A-Za-z0-9_-]{1,16}`` is its own key, so existing journals and profiles keep
    working. Any other name becomes an ASCII slug plus the first 8 hex digits of the SHA-256 of its UTF-8 bytes. A
    key never ends in '.' or a space and is only ever used behind the ``<seed>-`` prefix (so no device names)."""
    if not isinstance(name, str) or not name:
        raise ValueError("slot name must be a non-empty string")
    if _LEGACY.match(name):
        return name
    slug = _UNSAFE.sub("_", name)[:SLOT_MAX]
    return f"{slug}-{hashlib.sha256(name.encode('utf-8', 'surrogatepass')).hexdigest()[:8]}"
