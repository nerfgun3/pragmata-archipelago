"""Strict parser for the observer.json ``acquisitions`` block (``pragmata.acquisitions/1`` and ``/2``).

Read by the acquisition matcher and check sources. Shape of the block::

    {"schema":"pragmata.acquisitions/2","enabled":bool,"known":bool,"truncated":bool,
     "boot_id":str,"next_aseq":int,"spawn_id_ready":bool,"spawn_read_errors":int,
     "events":[{"aseq":int,"kind":"container_acquire"|"treasure_drop","method":str,
                "game_timestamp":int,"position":[x,y,z],
                "position_source":"pre_call_gameobject_transform",
                "phase":int|null,"is_playable":bool|null,"scene_hashes":[uint32,...],
                "object_type":str,"items":[{"item_id":uint32,"count":int}]|null,
                "spawn_id":str|null}]}

``/2`` adds the event key ``spawn_id`` (canonical lowercase nonzero GUID or null) and the block keys
``spawn_id_ready`` and ``spawn_read_errors``; ``/1`` has none of them. Key sets are exact per schema. ``aseq`` is
0-based and increasing per boot; the ring holds at most 64 events and ``truncated`` means the producer dropped
events, so ring eviction shows up as an ``aseq`` gap between reads.

The block is untrusted: :func:`parse_acquisitions` returns a frozen :class:`AcquisitionBlock` or raises
:class:`AcquisitionBlockError`, and any anomaly rejects the whole block.
"""

from __future__ import annotations

import dataclasses
import math
import re
from typing import Any, Mapping, Optional

from .snapshot_checks import bounded_int

__all__ = [
    "SCHEMA",
    "SCHEMA_V1",
    "SCHEMA_V2",
    "SCHEMAS",
    "KIND_CONTAINER_ACQUIRE",
    "KIND_TREASURE_DROP",
    "EVENT_KINDS",
    "POSITION_SOURCE",
    "MAX_EVENTS",
    "AcquisitionBlockError",
    "AcquisitionItem",
    "AcquisitionEvent",
    "AcquisitionBlock",
    "parse_acquisitions",
    "acquisitions_from_observer",
]

SCHEMA_V1 = "pragmata.acquisitions/1"
SCHEMA_V2 = "pragmata.acquisitions/2"
SCHEMAS = (SCHEMA_V1, SCHEMA_V2)
SCHEMA = SCHEMA_V2  # the schema the Lua producer writes
KIND_CONTAINER_ACQUIRE = "container_acquire"
KIND_TREASURE_DROP = "treasure_drop"
EVENT_KINDS = (KIND_CONTAINER_ACQUIRE, KIND_TREASURE_DROP)
POSITION_SOURCE = "pre_call_gameobject_transform"

MAX_EVENTS = 64
MAX_SCENE_HASHES = 64
MAX_ITEMS = 32
MAX_ITEM_COUNT = 1_000_000
MAX_BOOT_ID_LEN = 256
MAX_TEXT_LEN = 128
MAX_COORD = 1.0e6
JSON_INT_MAX = 2**53 - 1
INT32_MIN, INT32_MAX = -(2**31), 2**31 - 1
UINT32_MAX = 0xFFFFFFFF

_BLOCK_KEYS_V1 = frozenset({"schema", "enabled", "known", "truncated", "boot_id", "next_aseq", "events"})
_BLOCK_KEYS = {SCHEMA_V1: _BLOCK_KEYS_V1,
               SCHEMA_V2: _BLOCK_KEYS_V1 | {"spawn_id_ready", "spawn_read_errors"}}
# /2 may also carry spawn_read_reasons ({reason: count}); optional.
_OPTIONAL_BLOCK_KEYS = frozenset({"spawn_read_reasons"})
MAX_REASON_KEYS = 32
_EVENT_KEYS_V1 = frozenset({"aseq", "kind", "method", "game_timestamp", "position", "position_source",
                            "phase", "is_playable", "scene_hashes", "object_type", "items"})
_EVENT_KEYS = {SCHEMA_V1: _EVENT_KEYS_V1, SCHEMA_V2: _EVENT_KEYS_V1 | {"spawn_id"}}
_ITEM_KEYS = frozenset({"item_id", "count"})
_GUID_RE = re.compile(r"\A[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z")
_ZERO_GUID = "00000000-0000-0000-0000-000000000000"


class AcquisitionBlockError(ValueError):
    """The ``acquisitions`` block is malformed; the whole block is rejected."""


@dataclasses.dataclass(frozen=True)
class AcquisitionItem:
    item_id: int
    count: int


@dataclasses.dataclass(frozen=True)
class AcquisitionEvent:
    aseq: int
    kind: str
    method: str
    game_timestamp: int
    position: tuple[float, float, float]
    position_source: str
    phase: Optional[int]
    is_playable: Optional[bool]
    scene_hashes: frozenset[int]
    object_type: str
    items: Optional[tuple[AcquisitionItem, ...]]
    spawn_id: Optional[str] = None       # /2 only; None for /1 or when the producer read none


@dataclasses.dataclass(frozen=True)
class AcquisitionBlock:
    enabled: bool
    known: bool
    truncated: bool
    boot_id: str
    next_aseq: int
    events: tuple[AcquisitionEvent, ...]
    schema: str = SCHEMA_V1
    spawn_id_ready: Optional[bool] = None    # /2 only
    spawn_read_errors: Optional[int] = None  # /2 only (sticky count)
    spawn_read_reasons: Optional[Mapping[str, int]] = None  # /2, optional: reason -> count of null spawn ids


def _fail(msg: str) -> None:
    raise AcquisitionBlockError(msg)


def _plain_int(v: object) -> bool:
    return type(v) is int


def _bounded_int(v: object, where: str, lo: int, hi: int) -> int:
    return bounded_int(v, lo, hi, where + ":", AcquisitionBlockError)


def _bool(v: object, where: str) -> bool:
    if type(v) is not bool:
        _fail(f"{where}: must be a bool")
    return v  # type: ignore[return-value]


def _text(v: object, where: str, max_len: int) -> str:
    if (not isinstance(v, str) or not v or len(v) > max_len
            or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in v)):
        _fail(f"{where}: must be a nonempty printable string of at most {max_len} chars")
    return v  # type: ignore[return-value]


def _keys(obj: object, expected: frozenset[str], where: str) -> Mapping[str, Any]:
    if not isinstance(obj, dict):
        _fail(f"{where}: must be an object")
    if set(obj) != expected:  # type: ignore[arg-type]
        _fail(f"{where}: keys must be exactly {sorted(expected)}")
    return obj  # type: ignore[return-value]


def _coord(v: object, where: str) -> float:
    if type(v) not in (int, float):
        _fail(f"{where}: must be a number")
    if type(v) is int and abs(v) > MAX_COORD:  # type: ignore[arg-type]
        _fail(f"{where}: must be finite with |v| <= {MAX_COORD:g}")
    f = float(v)  # type: ignore[arg-type]
    if not math.isfinite(f) or abs(f) > MAX_COORD:
        _fail(f"{where}: must be finite with |v| <= {MAX_COORD:g}")
    return f


def _parse_item(raw: object, where: str) -> AcquisitionItem:
    obj = _keys(raw, _ITEM_KEYS, where)
    return AcquisitionItem(item_id=_bounded_int(obj["item_id"], where + ".item_id", 0, UINT32_MAX),
                           count=_bounded_int(obj["count"], where + ".count", 0, MAX_ITEM_COUNT))


def _parse_spawn_id(v: object, where: str) -> Optional[str]:
    if v is None:
        return None
    if not isinstance(v, str) or not _GUID_RE.match(v) or v == _ZERO_GUID:
        _fail(f"{where}: must be null or a canonical nonzero lowercase guid")
    return v  # type: ignore[return-value]


def _parse_event(raw: object, where: str, schema: str) -> AcquisitionEvent:
    obj = _keys(raw, _EVENT_KEYS[schema], where)
    kind = obj["kind"]
    if kind not in EVENT_KINDS:
        _fail(f"{where}.kind: must be one of {EVENT_KINDS}")
    if obj["position_source"] != POSITION_SOURCE:
        _fail(f"{where}.position_source: must be {POSITION_SOURCE!r}")
    pos = obj["position"]
    if not isinstance(pos, list) or len(pos) != 3:
        _fail(f"{where}.position: must be a list of 3 numbers")
    position = tuple(_coord(v, f"{where}.position[{i}]") for i, v in enumerate(pos))
    phase = obj["phase"]
    if phase is not None:
        phase = _bounded_int(phase, where + ".phase", INT32_MIN, INT32_MAX)
    playable = obj["is_playable"]
    if playable is not None:
        playable = _bool(playable, where + ".is_playable")
    hashes = obj["scene_hashes"]
    if not isinstance(hashes, list) or len(hashes) > MAX_SCENE_HASHES:
        _fail(f"{where}.scene_hashes: must be a list of at most {MAX_SCENE_HASHES} uint32")
    hash_set = frozenset(_bounded_int(h, f"{where}.scene_hashes[]", 0, UINT32_MAX) for h in hashes)
    if len(hash_set) != len(hashes):
        _fail(f"{where}.scene_hashes: duplicate hash")
    items_raw = obj["items"]
    items: Optional[tuple[AcquisitionItem, ...]] = None
    if items_raw is not None:
        if not isinstance(items_raw, list) or len(items_raw) > MAX_ITEMS:
            _fail(f"{where}.items: must be null or a list of at most {MAX_ITEMS} items")
        items = tuple(_parse_item(it, f"{where}.items[{i}]") for i, it in enumerate(items_raw))
    return AcquisitionEvent(
        aseq=_bounded_int(obj["aseq"], where + ".aseq", 0, JSON_INT_MAX),
        kind=kind, method=_text(obj["method"], where + ".method", MAX_TEXT_LEN),
        game_timestamp=_bounded_int(obj["game_timestamp"], where + ".game_timestamp", 0, JSON_INT_MAX),
        position=position,  # type: ignore[arg-type]
        position_source=POSITION_SOURCE, phase=phase, is_playable=playable,
        scene_hashes=hash_set,
        object_type=_text(obj["object_type"], where + ".object_type", MAX_TEXT_LEN),
        items=items,
        spawn_id=_parse_spawn_id(obj["spawn_id"], where + ".spawn_id") if schema == SCHEMA_V2 else None,
    )


def parse_acquisitions(raw: object) -> AcquisitionBlock:
    """Validate one decoded ``acquisitions`` block. Raises :class:`AcquisitionBlockError`."""
    if not isinstance(raw, dict):
        _fail("acquisitions: must be an object")
    schema = raw.get("schema")  # type: ignore[union-attr]
    if not isinstance(schema, str) or schema not in SCHEMAS:
        _fail(f"acquisitions.schema: must be one of {SCHEMAS!r}")
    reasons = None
    if schema == SCHEMA_V2 and "spawn_read_reasons" in raw:
        rr = raw["spawn_read_reasons"]
        if not isinstance(rr, dict) or len(rr) > MAX_REASON_KEYS:
            _fail(f"acquisitions.spawn_read_reasons: must be an object of at most {MAX_REASON_KEYS} reasons")
        reasons = {_text(k, "acquisitions.spawn_read_reasons key", MAX_TEXT_LEN):
                   _bounded_int(v, "acquisitions.spawn_read_reasons value", 0, JSON_INT_MAX) for k, v in rr.items()}
        raw = {k: v for k, v in raw.items() if k not in _OPTIONAL_BLOCK_KEYS}
    obj = _keys(raw, _BLOCK_KEYS[schema], "acquisitions")  # type: ignore[index]
    v2 = schema == SCHEMA_V2
    # 0-based like the Lua producer: an armed block with no events has next_aseq 0.
    next_aseq = _bounded_int(obj["next_aseq"], "acquisitions.next_aseq", 0, JSON_INT_MAX)
    events_raw = obj["events"]
    if not isinstance(events_raw, list) or len(events_raw) > MAX_EVENTS:
        _fail(f"acquisitions.events: must be a list of at most {MAX_EVENTS} events")
    events = tuple(_parse_event(e, f"acquisitions.events[{i}]", schema) for i, e in enumerate(events_raw))
    if any(a.aseq >= b.aseq for a, b in zip(events, events[1:])):
        _fail("acquisitions.events: aseq must be strictly increasing")
    if events and events[-1].aseq >= next_aseq:
        _fail("acquisitions.events: aseq must be below next_aseq")
    return AcquisitionBlock(
        enabled=_bool(obj["enabled"], "acquisitions.enabled"),
        known=_bool(obj["known"], "acquisitions.known"),
        truncated=_bool(obj["truncated"], "acquisitions.truncated"),
        boot_id=_text(obj["boot_id"], "acquisitions.boot_id", MAX_BOOT_ID_LEN),
        next_aseq=next_aseq, events=events, schema=schema,  # type: ignore[arg-type]
        spawn_id_ready=_bool(obj["spawn_id_ready"], "acquisitions.spawn_id_ready") if v2 else None,
        spawn_read_errors=(_bounded_int(obj["spawn_read_errors"], "acquisitions.spawn_read_errors", 0, JSON_INT_MAX)
                           if v2 else None),
        spawn_read_reasons=reasons,
    )


def acquisitions_from_observer(observer: object) -> Optional[AcquisitionBlock]:
    """The parsed ``acquisitions`` block of a decoded observer.json, or ``None`` if absent.

    A present but malformed block raises :class:`AcquisitionBlockError` (never
    silently treated as absent).
    """
    if not isinstance(observer, dict):
        _fail("observer must be an object")
    if "acquisitions" not in observer:  # type: ignore[operator]
        return None
    return parse_acquisitions(observer["acquisitions"])  # type: ignore[index]
