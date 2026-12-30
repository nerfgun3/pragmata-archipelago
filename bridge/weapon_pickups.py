"""Strict parser for the observer.json ``weapon_pickups`` block (``pragmata.weapon_pickups/1``).

Producer: ``lua/autorun/pragmata_ap/weapon_pickup_observer.lua``; consumer: the weapon rack check source::

    {"schema":"pragmata.weapon_pickups/1","enabled":bool,"known":bool,
     "state":"off"|"pending"|"armed"|"partial"|"failed"|"faulted","blocker":str|null,
     "truncated":bool,"boot_id":str,"next_wseq":int,"dropped":int,
     "hooks":{"rack_get":S,"pick_drop_item":S,"acquire_weapon_item":S},
     "position_ready":bool,"spawn_id_ready":bool,"spawn_read_errors":int,"last_error":str|null,
     "events":[{"wseq":int,"kind":K,"method":str,"weapon_id":uint32|null,
                "config_trigger_hash":uint32|null,"trigger_hash":uint32|null,
                "is_get_before":bool|null,"is_get_after":bool|null,
                "position":[x,y,z]|null,"position_source":"driver_gameobject"|"trigger_owner"|null,
                "spawn_id":guid|null,"object_type":str|null,"arg_type":str|null,
                "ap_grant_flag":bool,"game_timestamp":int,"phase":int32|null,
                "is_playable":bool|null,"scene_hashes":[uint32,...]}]}

``S`` is one of :data:`HOOK_STATES`; ``K`` one of :data:`EVENT_KINDS`, and ``method`` must be the kind's hooked
method. Only ``rack_get`` events carry the rack fields; ``position`` and ``position_source`` are null together.
``wseq`` is 0-based, strictly increasing and below ``next_wseq``. The optional ``rack_suppress`` decision log is
parsed separately. Any anomaly rejects the whole block with :class:`WeaponPickupBlockError`.
"""

from __future__ import annotations

import dataclasses
import math
import re
from typing import Any, Mapping, Optional

from .snapshot_checks import bounded_int

__all__ = [
    "SCHEMA", "KIND_RACK_GET", "KIND_RACK_INSPECT", "KIND_PICK_DROP_ITEM", "KIND_ACQUIRE_WEAPON_ITEM", "EVENT_KINDS",
    "METHODS", "HOOK_STATES", "BLOCK_STATES", "POSITION_SOURCES", "MAX_EVENTS",
    "WeaponPickupBlockError", "WeaponPickupEvent", "WeaponPickupBlock",
    "parse_weapon_pickups", "weapon_pickups_from_observer",
]

SCHEMA = "pragmata.weapon_pickups/1"
KIND_RACK_GET = "rack_get"
KIND_RACK_INSPECT = "rack_inspect"      # optional extra event: first inspect of a rack instance per boot
KIND_PICK_DROP_ITEM = "pick_drop_item"
KIND_ACQUIRE_WEAPON_ITEM = "acquire_weapon_item"
EVENT_KINDS = (KIND_RACK_GET, KIND_PICK_DROP_ITEM, KIND_ACQUIRE_WEAPON_ITEM)
METHODS = {
    KIND_RACK_GET: "app.sm90_112PropDriver.onTriggerEvent",
    KIND_PICK_DROP_ITEM: "app.InventoryManager.pickDropItem",
    KIND_ACQUIRE_WEAPON_ITEM: "app.InventoryManager.acquireWeaponItem",
}
HOOK_STATES = ("off", "pending", "not_installed", "armed", "unverified", "hook_failed")
BLOCK_STATES = ("off", "pending", "armed", "partial", "failed", "faulted")
POSITION_SOURCES = ("driver_gameobject", "trigger_owner")
MAX_EVENTS = 64
MAX_SCENE_HASHES = 64
MAX_BOOT_ID_LEN = 256
MAX_TEXT_LEN = 128
MAX_COORD = 1.0e6
JSON_INT_MAX = 2**53 - 1
INT32_MIN, INT32_MAX = -(2**31), 2**31 - 1
UINT32_MAX = 0xFFFFFFFF

_BLOCK_KEYS = frozenset({"schema", "enabled", "known", "state", "blocker", "truncated", "boot_id",
                         "next_wseq", "dropped", "hooks", "position_ready", "spawn_id_ready",
                         "spawn_read_errors", "last_error", "events"})
_EVENT_KEYS = frozenset({"wseq", "kind", "method", "weapon_id", "config_trigger_hash", "trigger_hash",
                         "is_get_before", "is_get_after", "position", "position_source", "spawn_id",
                         "object_type", "arg_type", "ap_grant_flag", "game_timestamp", "phase",
                         "is_playable", "scene_hashes"})
_OPT_BLOCK_KEYS = frozenset({"rack_suppress"})   # decision log: tolerated, parsed separately
_RACK_ONLY = ("config_trigger_hash", "trigger_hash", "is_get_before", "is_get_after", "position",
              "position_source", "spawn_id")
_GUID_RE = re.compile(r"\A[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z")
_ZERO_GUID = "00000000-0000-0000-0000-000000000000"


class WeaponPickupBlockError(ValueError):
    """The ``weapon_pickups`` block is malformed; the whole block is rejected."""


@dataclasses.dataclass(frozen=True)
class WeaponPickupEvent:
    wseq: int
    kind: str
    method: str
    weapon_id: Optional[int]
    config_trigger_hash: Optional[int]
    trigger_hash: Optional[int]
    is_get_before: Optional[bool]
    is_get_after: Optional[bool]
    position: Optional[tuple[float, float, float]]
    position_source: Optional[str]
    spawn_id: Optional[str]
    object_type: Optional[str]
    arg_type: Optional[str]
    ap_grant_flag: bool
    game_timestamp: int
    phase: Optional[int]
    is_playable: Optional[bool]
    scene_hashes: frozenset[int]
    rack_weapon_id: Optional[int] = None    # rack_inspect only: the rack's own weapon
    shown_as: Optional[int] = None          # rack_inspect only: the weapon shown instead, or None


@dataclasses.dataclass(frozen=True)
class RackSuppressDecision:
    """One entry of the observer ``rack_suppress.decisions`` log (a pickDropItem decision)."""
    weapon_id: int
    spawn_id: Optional[str]
    skipped: bool
    reason: str
    game_timestamp: int
    replaced_with: Optional[int] = None     # the owned weapon a rack replacement gave instead
    replace_reason: Optional[str] = None    # why a replacement fell back to suppression


@dataclasses.dataclass(frozen=True)
class WeaponPickupBlock:
    enabled: bool
    known: bool
    state: str
    blocker: Optional[str]
    truncated: bool
    boot_id: str
    next_wseq: int
    dropped: int
    hooks: Mapping[str, str]
    position_ready: bool
    spawn_id_ready: bool
    spawn_read_errors: int
    last_error: Optional[str]
    events: tuple[WeaponPickupEvent, ...]
    rack_suppress: tuple = ()           # RackSuppressDecision entries; empty when absent or malformed


def _fail(msg: str) -> None:
    raise WeaponPickupBlockError(msg)


def _bounded_int(v: object, where: str, lo: int, hi: int) -> int:
    return bounded_int(v, lo, hi, where + ":", WeaponPickupBlockError)


def _opt_int(v: object, where: str, lo: int, hi: int) -> Optional[int]:
    return None if v is None else _bounded_int(v, where, lo, hi)


def _bool(v: object, where: str) -> bool:
    if type(v) is not bool:
        _fail(f"{where}: must be a bool")
    return v  # type: ignore[return-value]


def _opt_bool(v: object, where: str) -> Optional[bool]:
    return None if v is None else _bool(v, where)


def _text(v: object, where: str, max_len: int) -> str:
    if (not isinstance(v, str) or not v or len(v) > max_len
            or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in v)):
        _fail(f"{where}: must be a nonempty printable string of at most {max_len} chars")
    return v  # type: ignore[return-value]


def _opt_text(v: object, where: str, max_len: int = MAX_TEXT_LEN) -> Optional[str]:
    return None if v is None else _text(v, where, max_len)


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


def _parse_inspect(raw: object) -> Optional[WeaponPickupEvent]:
    """Tolerant ``rack_inspect`` parse: a malformed event is dropped (None), never fatal to the block."""
    if not isinstance(raw, dict):
        return None
    try:
        wseq = _bounded_int(raw.get("wseq"), "wseq", 0, JSON_INT_MAX)
        wid = _bounded_int(raw.get("weapon_id"), "weapon_id", 0, UINT32_MAX)
        rwid = _opt_int(raw.get("rack_weapon_id"), "rack_weapon_id", 0, UINT32_MAX)
        shown = _opt_int(raw.get("shown_as"), "shown_as", 0, UINT32_MAX)
        ts = raw.get("game_timestamp")
        ts = _bounded_int(ts, "game_timestamp", 0, JSON_INT_MAX) if ts is not None else 0
        pos = raw.get("position")
        position = None
        if isinstance(pos, dict) and all(k in pos for k in "xyz"):
            position = tuple(_coord(pos[k], "position." + k) for k in "xyz")
        elif isinstance(pos, list) and len(pos) == 3:
            position = tuple(_coord(v, "position[]") for v in pos)
        ctx = raw.get("context_id")
        ctx = (ctx.lower()
               if isinstance(ctx, str) and _GUID_RE.match(ctx.lower()) and ctx.lower() != _ZERO_GUID else None)
    except WeaponPickupBlockError:
        return None
    return WeaponPickupEvent(
        wseq=wseq, kind=KIND_RACK_INSPECT, method="", weapon_id=wid, config_trigger_hash=None, trigger_hash=None,
        is_get_before=None, is_get_after=None, position=position,  # type: ignore[arg-type]
        position_source=None, spawn_id=ctx, object_type=None, arg_type=None, ap_grant_flag=False,
        game_timestamp=ts, phase=None, is_playable=None, scene_hashes=frozenset(),
        rack_weapon_id=rwid, shown_as=shown)


def _parse_event(raw: object, where: str) -> WeaponPickupEvent:
    obj = _keys(raw, _EVENT_KEYS, where)
    kind = obj["kind"]
    if kind not in EVENT_KINDS:
        _fail(f"{where}.kind: must be one of {EVENT_KINDS}")
    if obj["method"] != METHODS[kind]:
        _fail(f"{where}.method: must be {METHODS[kind]!r} for kind {kind!r}")
    if kind != KIND_RACK_GET and any(obj[k] is not None for k in _RACK_ONLY):
        _fail(f"{where}: rack-only fields must be null for kind {kind!r}")
    pos_raw, source = obj["position"], obj["position_source"]
    if (pos_raw is None) != (source is None):
        _fail(f"{where}: position and position_source must be null together")
    position = None
    if pos_raw is not None:
        if not isinstance(pos_raw, list) or len(pos_raw) != 3:
            _fail(f"{where}.position: must be null or a list of 3 numbers")
        position = tuple(_coord(v, f"{where}.position[{i}]") for i, v in enumerate(pos_raw))
        if source not in POSITION_SOURCES:
            _fail(f"{where}.position_source: must be one of {POSITION_SOURCES}")
    spawn = obj["spawn_id"]
    if spawn is not None and (not isinstance(spawn, str) or not _GUID_RE.match(spawn) or spawn == _ZERO_GUID):
        _fail(f"{where}.spawn_id: must be null or a canonical nonzero lowercase guid")
    hashes = obj["scene_hashes"]
    if not isinstance(hashes, list) or len(hashes) > MAX_SCENE_HASHES:
        _fail(f"{where}.scene_hashes: must be a list of at most {MAX_SCENE_HASHES} uint32")
    hash_set = frozenset(_bounded_int(h, f"{where}.scene_hashes[]", 0, UINT32_MAX) for h in hashes)
    if len(hash_set) != len(hashes):
        _fail(f"{where}.scene_hashes: duplicate hash")
    return WeaponPickupEvent(
        wseq=_bounded_int(obj["wseq"], where + ".wseq", 0, JSON_INT_MAX), kind=kind, method=obj["method"],
        weapon_id=_opt_int(obj["weapon_id"], where + ".weapon_id", 0, UINT32_MAX),
        config_trigger_hash=_opt_int(obj["config_trigger_hash"], where + ".config_trigger_hash", 0, UINT32_MAX),
        trigger_hash=_opt_int(obj["trigger_hash"], where + ".trigger_hash", 0, UINT32_MAX),
        is_get_before=_opt_bool(obj["is_get_before"], where + ".is_get_before"),
        is_get_after=_opt_bool(obj["is_get_after"], where + ".is_get_after"),
        position=position, position_source=source, spawn_id=spawn,  # type: ignore[arg-type]
        object_type=_opt_text(obj["object_type"], where + ".object_type"),
        arg_type=_opt_text(obj["arg_type"], where + ".arg_type"),
        ap_grant_flag=_bool(obj["ap_grant_flag"], where + ".ap_grant_flag"),
        game_timestamp=_bounded_int(obj["game_timestamp"], where + ".game_timestamp", 0, JSON_INT_MAX),
        phase=_opt_int(obj["phase"], where + ".phase", INT32_MIN, INT32_MAX),
        is_playable=_opt_bool(obj["is_playable"], where + ".is_playable"),
        scene_hashes=hash_set,
    )


def _parse_rack_suppress(raw: object) -> tuple:
    """Tolerant parse: malformed entries are dropped, which can only mean no placeholder."""
    if not isinstance(raw, dict) or not isinstance(raw.get("decisions"), list):
        return ()
    out = []
    for e in raw["decisions"][:64]:
        if not isinstance(e, dict):
            continue
        w, sk, ts = e.get("weapon_id"), e.get("skipped"), e.get("game_timestamp")
        sp, rs = e.get("spawn_id"), e.get("reason")
        if (type(w) is not int or type(sk) is not bool or type(ts) is not int
                or not (sp is None or isinstance(sp, str)) or not isinstance(rs, str)):
            continue
        rw, rr = e.get("replaced_with"), e.get("replace_reason")
        rw = rw if type(rw) is int and 0 < rw <= UINT32_MAX else None
        rr = rr[:64] if isinstance(rr, str) else None
        out.append(RackSuppressDecision(w, sp, sk, rs[:64], ts, rw, rr))
    return tuple(out)


def parse_weapon_pickups(raw: object) -> WeaponPickupBlock:
    """Validate one decoded ``weapon_pickups`` block. Raises :class:`WeaponPickupBlockError`."""
    if isinstance(raw, dict):
        extra = {k: raw[k] for k in _OPT_BLOCK_KEYS if k in raw}
        raw = {k: v for k, v in raw.items() if k not in _OPT_BLOCK_KEYS}
    else:
        extra = {}
    obj = _keys(raw, _BLOCK_KEYS, "weapon_pickups")
    if obj["schema"] != SCHEMA:
        _fail(f"weapon_pickups.schema: must be {SCHEMA!r}")
    state = obj["state"]
    if state not in BLOCK_STATES:
        _fail(f"weapon_pickups.state: must be one of {BLOCK_STATES}")
    hooks_raw = _keys(obj["hooks"], frozenset(EVENT_KINDS), "weapon_pickups.hooks")
    hooks = {}
    for k in EVENT_KINDS:
        if hooks_raw[k] not in HOOK_STATES:
            _fail(f"weapon_pickups.hooks.{k}: must be one of {HOOK_STATES}")
        hooks[k] = hooks_raw[k]
    next_wseq = _bounded_int(obj["next_wseq"], "weapon_pickups.next_wseq", 0, JSON_INT_MAX)
    events_raw = obj["events"]
    if not isinstance(events_raw, list) or len(events_raw) > MAX_EVENTS:
        _fail(f"weapon_pickups.events: must be a list of at most {MAX_EVENTS} events")
    parsed = []
    for i, e in enumerate(events_raw):
        if isinstance(e, dict) and e.get("kind") == KIND_RACK_INSPECT:
            ev = _parse_inspect(e)                    # optional kind: malformed -> dropped
            if ev is not None:
                parsed.append(ev)
        else:
            parsed.append(_parse_event(e, f"weapon_pickups.events[{i}]"))
    events = tuple(parsed)
    if any(a.wseq >= b.wseq for a, b in zip(events, events[1:])):
        _fail("weapon_pickups.events: wseq must be strictly increasing")
    if events and events[-1].wseq >= next_wseq:
        _fail("weapon_pickups.events: wseq must be below next_wseq")
    enabled = _bool(obj["enabled"], "weapon_pickups.enabled")
    known = _bool(obj["known"], "weapon_pickups.known")
    if not enabled and (known or events or state != "off"):
        _fail("weapon_pickups: a disabled block must be state off, unknown and empty")
    if known and state not in ("armed", "partial"):
        _fail("weapon_pickups: known requires state armed or partial")
    return WeaponPickupBlock(
        enabled=enabled, known=known, state=state,
        blocker=_opt_text(obj["blocker"], "weapon_pickups.blocker"),
        truncated=_bool(obj["truncated"], "weapon_pickups.truncated"),
        boot_id=_text(obj["boot_id"], "weapon_pickups.boot_id", MAX_BOOT_ID_LEN),
        next_wseq=next_wseq,
        dropped=_bounded_int(obj["dropped"], "weapon_pickups.dropped", 0, JSON_INT_MAX),
        hooks=hooks,
        position_ready=_bool(obj["position_ready"], "weapon_pickups.position_ready"),
        spawn_id_ready=_bool(obj["spawn_id_ready"], "weapon_pickups.spawn_id_ready"),
        spawn_read_errors=_bounded_int(obj["spawn_read_errors"], "weapon_pickups.spawn_read_errors", 0, JSON_INT_MAX),
        last_error=_opt_text(obj["last_error"], "weapon_pickups.last_error", 256),
        events=events,
        rack_suppress=_parse_rack_suppress(extra.get("rack_suppress")),
    )


def weapon_pickups_from_observer(observer: object) -> Optional[WeaponPickupBlock]:
    """The parsed ``weapon_pickups`` block of a decoded observer.json, or ``None`` if absent.

    A present but malformed block raises :class:`WeaponPickupBlockError`."""
    if not isinstance(observer, dict):
        _fail("observer must be an object")
    if "weapon_pickups" not in observer:  # type: ignore[operator]
        return None
    return parse_weapon_pickups(observer["weapon_pickups"])  # type: ignore[index]
