"""Strict parser for the observer's optional ``state_units`` block.

Producer: ``lua/autorun/pragmata_ap/state_units_observer.lua``; consumer: the state-unit detector. Shape::

    {"schema": "pragmata.state_units/2", "known": bool, "version": int|null,
     "read_sequence": int,
     "units": [{"hash": uint32, "bits": uint32|null}, ...]}   # strictly ascending hash

``known`` false means ``version`` and every ``bits`` are null (unknown, never 0); ``known`` true with ``bits`` null
means the hash is not a unit in the current list. ``read_sequence`` (int >= 1) is the sequence of the poll that
read the block; the detector checks freshness against its snapshot. Raw bits are evidence only. The only I/O is
the bounded read in :func:`load_watch_mapping`.

A watched unit binds one AP location on its own ``mask`` (key = the uint32 hash). ``extra_bindings`` bind other
single-bit masks of the same unit (e.g. an Earth Memory: pickup 0x80, hand-in 0x200) under the key
:func:`binding_key` ``(mask << 32) | hash``; :func:`unit_of` maps a key back to its hash.
"""

from __future__ import annotations

import dataclasses
import json
from typing import Any, Mapping, Optional

from .ipc import ObserverSnapshot
from .snapshot_checks import is_strict_int, reject_duplicate_keys

__all__ = [
    "SCHEMA",
    "BLOCK_KEY",
    "WATCH_SCHEMA",
    "MAX_UNITS",
    "ALLOWED_MASKS",
    "ANY_MASK",
    "SHARED_HASH_FLAG",
    "GIFT_MASK",
    "EXTRA_MASKS",
    "binding_key",
    "unit_of",
    "StateUnitsError",
    "StateUnit",
    "StateUnitsBlock",
    "parse_state_units",
    "block_from_snapshot",
    "load_watch_mapping",
]

SCHEMA = "pragmata.state_units/2"
BLOCK_KEY = "state_units"
WATCH_SCHEMA = "pragmata.state_units_watch/1"
MAX_UNITS = 512          # Keep equal to MAX_WATCH in state_units_observer.lua.
UINT32_MAX = 0xFFFFFFFF
INT32_MAX = 0x7FFFFFFF
SEQ_MAX = 2**53 - 1      # Keep equal to SEQ_MAX in state_units_observer.lua.
ANY_MASK = UINT32_MAX    # Ability units: the real bit is unknown, any nonzero StateBits counts (unbound only).
GIFT_MASK = 0x200        # Earth Memory handed in to Diana (e.g. Basketball 0x80 -> 0x280).
EXTRA_MASKS = frozenset({0x80, 0x01, GIFT_MASK})  # Single-bit masks an extra binding may use.
GATE_OPENED_MASK = 0x02   # Red Gate unit: key used / gate opened (bit 0x1 only means inspected, never a check).
ALLOWED_MASKS = frozenset({0x80, 0x01, GIFT_MASK, GATE_OPENED_MASK, ANY_MASK})
KEY_SHIFT = 32
MAX_WATCH_BYTES = 4 * 1024 * 1024
SHARED_HASH_FLAG = "shared_hash_unbindable"
_BLOCK_KEYS = frozenset({"schema", "known", "version", "read_sequence", "units"})
_UNIT_KEYS = frozenset({"hash", "bits"})


class StateUnitsError(ValueError):
    """A ``state_units`` block or watch mapping is malformed."""


@dataclasses.dataclass(frozen=True)
class StateUnit:
    hash: int
    bits: Optional[int]


@dataclasses.dataclass(frozen=True)
class StateUnitsBlock:
    known: bool
    version: Optional[int]
    units: tuple[StateUnit, ...]
    read_sequence: int

    def bits_map(self) -> dict[int, Optional[int]]:
        return {u.hash: u.bits for u in self.units}


def binding_key(unit_hash: int, mask: int) -> int:
    """Key of an EXTRA binding of ``unit_hash`` on ``mask`` (a uint32 key is the unit's own mask)."""
    if not is_strict_int(unit_hash) or not 0 <= unit_hash <= UINT32_MAX or mask not in EXTRA_MASKS:
        raise StateUnitsError("extra binding needs a uint32 hash and a single-bit extra mask")
    return (mask << KEY_SHIFT) | unit_hash


def unit_of(key: int) -> int:
    """The watched unit hash of a binding key."""
    return key & UINT32_MAX


def parse_state_units(raw: Any) -> StateUnitsBlock:
    """Strictly validate one decoded block; raise :class:`StateUnitsError`."""
    if not isinstance(raw, dict) or set(raw) != _BLOCK_KEYS:
        raise StateUnitsError("state_units must be an object with exactly "
                              "schema/known/version/read_sequence/units")
    if raw["schema"] != SCHEMA:
        raise StateUnitsError(f"state_units schema must be {SCHEMA!r}")
    known = raw["known"]
    if not isinstance(known, bool):
        raise StateUnitsError("state_units.known must be a bool")
    version = raw["version"]
    if known:
        if not is_strict_int(version) or not 0 <= version <= INT32_MAX:
            raise StateUnitsError("known state_units needs an int32 >= 0 version")
    elif version is not None:
        raise StateUnitsError("unknown state_units must have a null version")
    read_sequence = raw["read_sequence"]
    if not is_strict_int(read_sequence) or not 1 <= read_sequence <= SEQ_MAX:
        raise StateUnitsError("state_units.read_sequence must be an int >= 1")
    units_raw = raw["units"]
    if not isinstance(units_raw, list) or len(units_raw) > MAX_UNITS:
        raise StateUnitsError(f"state_units.units must be a list of <= {MAX_UNITS}")
    units: list[StateUnit] = []
    last = -1
    for idx, row in enumerate(units_raw):
        where = f"state_units.units[{idx}]"
        if not isinstance(row, dict) or set(row) != _UNIT_KEYS:
            raise StateUnitsError(f"{where} must be an object with exactly hash/bits")
        h, bits = row["hash"], row["bits"]
        if not is_strict_int(h) or not 0 <= h <= UINT32_MAX:
            raise StateUnitsError(f"{where}.hash must be a uint32")
        if h <= last:
            raise StateUnitsError("state_units.units must be strictly ascending by hash")
        last = h
        if bits is not None and (not is_strict_int(bits) or not 0 <= bits <= UINT32_MAX):
            raise StateUnitsError(f"{where}.bits must be a uint32 or null")
        if not known and bits is not None:
            raise StateUnitsError(f"{where}.bits must be null when known is false")
        units.append(StateUnit(h, bits))
    return StateUnitsBlock(known, version if known else None, tuple(units), read_sequence)


def block_from_snapshot(snapshot: Optional[ObserverSnapshot]) -> Optional[StateUnitsBlock]:
    """The snapshot's parsed block, or ``None`` if absent or malformed (fail closed)."""
    if snapshot is None or not isinstance(snapshot.raw, dict):
        return None
    raw = snapshot.raw.get(BLOCK_KEY)
    if raw is None:
        return None
    try:
        return parse_state_units(raw)
    except StateUnitsError:
        return None


def load_watch_mapping(source: "str | Mapping[str, Any]") -> tuple[dict[int, int], dict[int, int]]:
    """``(masks, bindings)`` from a ``pragmata.state_units_watch/1`` mapping.

    ``masks`` maps every watched hash and extra binding key to its single-bit mask; ``bindings`` maps bound keys
    one-to-one to ``ap_location_id``. ``source`` is a path or a decoded mapping. A binding on a unit flagged
    :data:`SHARED_HASH_FLAG` is rejected, and an ``extra_bindings`` mask must be in :data:`EXTRA_MASKS`, differ from
    the unit's own mask and appear once per unit.
    """
    if isinstance(source, str):
        with open(source, "rb") as handle:
            data = handle.read(MAX_WATCH_BYTES + 1)
        if len(data) > MAX_WATCH_BYTES:
            raise StateUnitsError("watch mapping too large")
        try:
            mapping = json.loads(
                data.decode("utf-8"),
                object_pairs_hook=lambda pairs: reject_duplicate_keys(pairs, StateUnitsError))
        except (UnicodeDecodeError, ValueError) as exc:
            if isinstance(exc, StateUnitsError):
                raise
            raise StateUnitsError("watch mapping is not valid UTF-8 JSON") from None
    else:
        mapping = source
    if not isinstance(mapping, Mapping) or mapping.get("schema") != WATCH_SCHEMA:
        raise StateUnitsError(f"watch mapping schema must be {WATCH_SCHEMA!r}")
    units = mapping.get("units")
    if not isinstance(units, list) or len(units) > MAX_UNITS:
        raise StateUnitsError("watch mapping units invalid or too many")
    masks: dict[int, int] = {}
    bindings: dict[int, int] = {}
    for unit in units:
        if not isinstance(unit, Mapping):
            raise StateUnitsError("watch mapping unit must be an object")
        h, mask, ap_id = unit.get("hash"), unit.get("mask"), unit.get("ap_location_id")
        if not is_strict_int(h) or not 0 <= h <= UINT32_MAX or h in masks:
            raise StateUnitsError(f"watch mapping hash invalid or repeated: {h!r}")
        if mask not in ALLOWED_MASKS or not is_strict_int(mask):
            raise StateUnitsError(f"watch mapping mask invalid for {h}")
        masks[h] = mask
        flags = unit.get("flags", [])
        if not isinstance(flags, list):
            raise StateUnitsError(f"watch mapping flags invalid for {h}")
        if ap_id is not None:
            if mask == ANY_MASK:
                raise StateUnitsError(f"watch mapping binds any-bit (ability) unit {h}")
            if SHARED_HASH_FLAG in flags:
                raise StateUnitsError(f"watch mapping binds shared hash {h}")
            if not is_strict_int(ap_id) or not 1 <= ap_id <= 2**53 - 1 or ap_id in bindings.values():
                raise StateUnitsError(f"watch mapping ap_location_id invalid or repeated for {h}")
            bindings[h] = ap_id
        extras = unit.get("extra_bindings", [])
        if not isinstance(extras, list):
            raise StateUnitsError(f"watch mapping extra_bindings invalid for {h}")
        for extra in extras:
            emask = extra.get("mask") if isinstance(extra, Mapping) else None
            eid = extra.get("ap_location_id") if isinstance(extra, Mapping) else None
            if not is_strict_int(emask) or emask not in EXTRA_MASKS or emask == mask:
                raise StateUnitsError(f"watch mapping extra binding mask invalid for {h}")
            if SHARED_HASH_FLAG in flags:
                raise StateUnitsError(f"watch mapping binds shared hash {h}")
            key = binding_key(h, emask)
            if key in masks:
                raise StateUnitsError(f"watch mapping extra binding repeated for {h}")
            if not is_strict_int(eid) or not 1 <= eid <= 2**53 - 1 or eid in bindings.values():
                raise StateUnitsError(f"watch mapping extra ap_location_id invalid or repeated for {h}")
            masks[key] = emask
            bindings[key] = eid
    return masks, bindings
