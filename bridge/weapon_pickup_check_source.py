"""Check source: observer ``weapon_pickups`` rack events -> Journal (weapon world pickups).

Binds each location with ``detection.world_pickup.method == "weapon_rack"`` to its weapon id and its campaign racks
(stages ``st12_NNN`` .. ``st60_NNN`` only; the rows must be in the slot's ``location_ids``). A rack's ``spawn_id``
is a lowercase GUID string, an int (never equals a GUID read in game) or null.

Each ``rack_get`` event gets one decision (:func:`decide_event`): ACCEPT, IGNORE or LOG_ONLY, or QUARANTINE when the
rack cannot be attributed (unreadable ``is_get_*``, not playable, no spawn id or position within
:data:`RACK_MATCH_RADIUS` m of a rack of that weapon). An ACCEPT becomes ALREADY_CHECKED when the location is
already confirmed or accepted. With ``check_on_inspect`` the first ``rack_inspect`` of a bound weapon sends the
same check; a later ``rack_get`` is then ALREADY_CHECKED.

Event key ``{"domain": "pragmata.weapon_rack_check/1", "scope", "boot_id", "wseq"}``. Ring baseline: the first block
of a boot not yet in ``baseline`` sets ``baseline[boot] = next_wseq`` and older events are never decided. Outcomes
that write nothing are remembered per boot in ``settled``; the caller persists ``baseline`` and ``settled`` so a
re-delivered ring is idempotent across restarts. A pending check is not a save write.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import math
import os
import re
from typing import Any, AbstractSet, Mapping, Optional

from .acquisition_matcher import GAMEPLAY_PHASE
from .catalog import Catalog, CatalogError, SlotAgreement
from .journal import CheckState, Journal
from .stage_item_check_source import slot_scope
from .weapon_pickups import KIND_RACK_GET, KIND_RACK_INSPECT, WeaponPickupBlock, WeaponPickupEvent

__all__ = [
    "EVENT_DOMAIN", "UNATTRIBUTED_KIND", "WORLD_PICKUP_METHOD", "RACK_MATCH_RADIUS",
    "ACCEPT", "ALREADY_CHECKED", "IGNORE", "QUARANTINE", "LOG_ONLY",
    "Rack", "RackBinding", "WeaponRackDecision", "WeaponRackStep",
    "rack_bindings_from_catalog_raw", "load_weapon_rack_bindings", "decide_event", "event_key_for",
    "WeaponRackCheckSource",
]

EVENT_DOMAIN = "pragmata.weapon_rack_check/1"
UNATTRIBUTED_KIND = "pragmata.weapon_rack_unattributed/1"
WORLD_PICKUP_METHOD = "weapon_rack"
RACK_MATCH_RADIUS = 3.5
CAMPAIGN_STAGE_MIN, CAMPAIGN_STAGE_MAX = 12, 60
MAX_RACKS_PER_WEAPON = 512
MAX_SETTLED_PER_BOOT = 256
MAX_SETTLED_BOOTS = 8
MAX_BASELINE_BOOTS = 4096
MAX_CATALOG_BYTES = 16 * 1024 * 1024
UINT32_MAX = 0xFFFFFFFF

ACCEPT, ALREADY_CHECKED, IGNORE, QUARANTINE, LOG_ONLY = (
    "accept", "already_checked", "ignore", "quarantine", "log_only")
R_LOG_ONLY, R_SIM, R_AP_GRANT, R_NOT_BOUND = "log_only_kind", "training_sim", "ap_grant_flag", "weapon_not_bound"
R_RETAKE, R_NOT_TAKEN = "retake", "take_not_confirmed"
R_BEFORE_UNKNOWN, R_AFTER_UNKNOWN, R_NOT_PLAYABLE, R_NO_RACK = (
    "before_unknown", "after_unknown", "not_playable", "no_rack_match")
R_ALREADY = "location_already_checked"

_STAGE_RE = re.compile(r"\Ast(\d\d)_\d{3}\Z")
_GUID_RE = re.compile(r"\A[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\Z")


@dataclasses.dataclass(frozen=True)
class Rack:
    spawn_id: Any                       # lowercase GUID str | int | None
    guid: Optional[str]
    stage: str
    position: tuple[float, float, float]


@dataclasses.dataclass(frozen=True)
class RackBinding:
    weapon_id: int
    ap_code: int
    racks: tuple[Rack, ...]

    @property
    def spawn_ids(self) -> frozenset:
        return frozenset(r.spawn_id for r in self.racks if r.spawn_id is not None)


@dataclasses.dataclass(frozen=True)
class WeaponRackDecision:
    wseq: int
    kind: str
    weapon_id: Optional[int]
    outcome: str
    reason: str
    location_id: Optional[int] = None
    match: Optional[str] = None         # "spawn_id" | "position"
    distance: Optional[float] = None    # nearest rack of the weapon (m), when a position was tried


@dataclasses.dataclass(frozen=True)
class WeaponRackStep:
    boot_id: str
    next_wseq: int
    ignored: Optional[str]              # disabled | unknown | wseq_regression
    stale: bool
    truncated: bool
    gap: bool
    decisions: tuple[WeaponRackDecision, ...]
    counts: dict
    baseline_changed: bool = False
    settled_changed: bool = False


class _CatalogShapeError(CatalogError):
    pass


def _bad(msg: str) -> None:
    raise _CatalogShapeError(msg)


def _u32(v: object) -> bool:
    return type(v) is int and 0 <= v <= UINT32_MAX  # type: ignore[operator]


def _parse_rack(raw: object, where: str) -> Rack:
    if not isinstance(raw, dict):
        _bad(f"{where}: rack must be an object")
    sid = raw.get("spawn_id")
    if isinstance(sid, str):
        if not _GUID_RE.match(sid):
            _bad(f"{where}.spawn_id: must be a GUID string, an int or null")
        sid = sid.lower()
    elif sid is not None and type(sid) is not int:
        _bad(f"{where}.spawn_id: must be a GUID string, an int or null")
    guid = raw.get("guid")
    if guid is not None and (not isinstance(guid, str) or len(guid) > 64):
        _bad(f"{where}.guid: must be a short string or null")
    stage = raw.get("stage")
    if not isinstance(stage, str) or not _STAGE_RE.match(stage):
        _bad(f"{where}.stage: must look like stNN_NNN")
    pos = raw.get("position")
    if (not isinstance(pos, list) or len(pos) != 3
            or any(type(c) not in (int, float) or not math.isfinite(float(c)) for c in pos)):
        _bad(f"{where}.position: must be 3 finite numbers")
    return Rack(spawn_id=sid, guid=guid, stage=stage,  # type: ignore[arg-type]
                position=tuple(float(c) for c in pos))  # type: ignore[arg-type]


def _campaign(stage: str) -> bool:
    m = _STAGE_RE.match(stage)
    return bool(m) and CAMPAIGN_STAGE_MIN <= int(m.group(1)) <= CAMPAIGN_STAGE_MAX


def rack_bindings_from_catalog_raw(raw: object, *, location_ids: Optional[AbstractSet[int]] = None
                                   ) -> dict[int, RackBinding]:
    """``{weapon_id: RackBinding}`` of a decoded catalog's implemented ``weapon_rack`` rows.

    Fails closed (:class:`CatalogError`) on a malformed bound row, a duplicate weapon id or a
    spawn id shared by two weapons. ``location_ids`` (the slot's) restricts the result."""
    if not isinstance(raw, dict) or not isinstance(raw.get("locations"), list):
        _bad("catalog: locations list missing")
    out: dict[int, RackBinding] = {}
    owner: dict = {}
    for i, loc in enumerate(raw["locations"]):
        det = loc.get("detection") if isinstance(loc, dict) else None
        wp = det.get("world_pickup") if isinstance(det, dict) else None
        if not isinstance(wp, dict) or wp.get("implemented") is not True or wp.get("method") != WORLD_PICKUP_METHOD:
            continue
        where = f"locations[{i}].detection.world_pickup"
        ap, wid = loc.get("ap_code"), wp.get("weapon_id")
        if type(ap) is not int or ap <= 0:
            _bad(f"locations[{i}]: ap_code must be a positive int")
        if not _u32(wid):
            _bad(f"{where}.weapon_id: must be a uint32")
        if det.get("unit_hash") is not None and det.get("unit_hash") != wid:
            _bad(f"{where}.weapon_id: differs from detection.unit_hash")
        racks_raw = wp.get("racks")
        if not isinstance(racks_raw, list) or not racks_raw or len(racks_raw) > MAX_RACKS_PER_WEAPON:
            _bad(f"{where}.racks: must be a nonempty list of at most {MAX_RACKS_PER_WEAPON}")
        racks = tuple(r for r in (_parse_rack(x, f"{where}.racks[{j}]") for j, x in enumerate(racks_raw))
                      if _campaign(r.stage))
        if location_ids is not None and ap not in location_ids:
            continue
        if not racks:
            continue
        if wid in out:
            _bad(f"{where}: weapon id {wid} bound twice")
        for r in racks:
            if r.spawn_id is not None and owner.setdefault(r.spawn_id, wid) != wid:
                _bad(f"{where}: rack spawn id bound to two weapons")
        out[wid] = RackBinding(weapon_id=wid, ap_code=ap, racks=racks)  # type: ignore[arg-type]
    return out


def load_weapon_rack_bindings(catalog: Catalog, location_ids: Optional[AbstractSet[int]] = None
                              ) -> dict[int, RackBinding]:
    """Read ``catalog.source_path`` (sha256 must equal ``catalog.sha256``) and bind its rack rows.

    Every bound ap code must be a location of ``catalog``. Raises :class:`CatalogError`."""
    path = getattr(catalog, "source_path", None)
    if not isinstance(path, str) or not path:
        _bad("catalog has no source_path")
    try:
        if os.path.getsize(path) > MAX_CATALOG_BYTES:
            _bad("catalog file too large")
        with open(path, "rb") as fh:
            data = fh.read(MAX_CATALOG_BYTES + 1)
    except OSError as exc:
        raise CatalogError(f"catalog unreadable: {exc}") from None
    if hashlib.sha256(data).hexdigest() != catalog.sha256:
        _bad("catalog file changed since it was loaded (sha256 mismatch)")
    try:
        raw = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise CatalogError("catalog is not valid UTF-8 JSON") from None
    out = rack_bindings_from_catalog_raw(raw, location_ids=location_ids)
    for b in out.values():
        if not catalog.is_known_location(b.ap_code):
            _bad(f"weapon_rack row {b.ap_code} is not a catalog location")
    return out


def _distance(a: tuple, b: tuple) -> float:
    return math.sqrt(sum((x - y) ** 2 for x, y in zip(a, b)))


def decide_event(ev: WeaponPickupEvent, bindings: Mapping[int, RackBinding], *, in_sim: bool,
                 radius: float = RACK_MATCH_RADIUS, check_on_inspect: bool = False) -> WeaponRackDecision:
    """The contract decision for one event, without Journal state (pure)."""
    def d(outcome: str, reason: str, **kw: Any) -> WeaponRackDecision:
        return WeaponRackDecision(wseq=ev.wseq, kind=ev.kind, weapon_id=ev.weapon_id,
                                  outcome=outcome, reason=reason, **kw)

    if ev.kind == KIND_RACK_INSPECT and check_on_inspect:
        return _decide_inspect(ev, bindings, d, in_sim, radius)
    if ev.kind != KIND_RACK_GET:
        return d(LOG_ONLY, R_LOG_ONLY)
    if in_sim:
        return d(IGNORE, R_SIM)
    if ev.ap_grant_flag:
        return d(IGNORE, R_AP_GRANT)
    b = bindings.get(ev.weapon_id) if ev.weapon_id is not None else None
    if b is None:
        return d(IGNORE, R_NOT_BOUND)
    loc = b.ap_code
    if ev.is_get_before is True:
        return d(IGNORE, R_RETAKE, location_id=loc)
    if ev.is_get_after is False:
        return d(IGNORE, R_NOT_TAKEN, location_id=loc)
    if ev.is_get_before is None:
        return d(QUARANTINE, R_BEFORE_UNKNOWN, location_id=loc)
    if ev.is_get_after is None:
        return d(QUARANTINE, R_AFTER_UNKNOWN, location_id=loc)
    if ev.is_playable is not True or ev.phase != GAMEPLAY_PHASE:
        return d(QUARANTINE, R_NOT_PLAYABLE, location_id=loc)
    if ev.spawn_id is not None:
        if ev.spawn_id in b.spawn_ids:
            return d(ACCEPT, "first_take", location_id=loc, match="spawn_id")
        return d(QUARANTINE, R_NO_RACK, location_id=loc)
    if ev.position is None:
        return d(QUARANTINE, R_NO_RACK, location_id=loc)
    near = min(_distance(ev.position, r.position) for r in b.racks)
    near = round(near, 3)
    if near <= radius:
        return d(ACCEPT, "first_take", location_id=loc, match="position", distance=near)
    return d(QUARANTINE, R_NO_RACK, location_id=loc, distance=near)


def _decide_inspect(ev: WeaponPickupEvent, bindings: Mapping[int, RackBinding], d: Any, in_sim: bool,
                    radius: float) -> WeaponRackDecision:
    if in_sim:
        return d(IGNORE, R_SIM)
    b = bindings.get(ev.weapon_id) if ev.weapon_id is not None else None
    if b is None:
        return d(IGNORE, R_NOT_BOUND)
    loc = b.ap_code
    if ev.rack_weapon_id is not None and ev.rack_weapon_id != ev.weapon_id:
        return d(IGNORE, "rack_weapon_mismatch", location_id=loc)
    if ev.spawn_id is not None and ev.spawn_id in b.spawn_ids:
        return d(ACCEPT, "first_inspect", location_id=loc, match="spawn_id")
    if ev.position is None:
        return d(QUARANTINE, R_NO_RACK, location_id=loc)
    near = round(min(_distance(ev.position, r.position) for r in b.racks), 3)
    if near <= radius:
        return d(ACCEPT, "first_inspect", location_id=loc, match="position", distance=near)
    return d(QUARANTINE, R_NO_RACK, location_id=loc, distance=near)


def _compact(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"))


def event_key_for(scope: str, boot_id: str, wseq: int) -> str:
    if not isinstance(scope, str) or not scope.strip():
        raise ValueError("scope must be a nonblank string")
    if not isinstance(boot_id, str) or not boot_id:
        raise ValueError("boot_id must be a nonempty string")
    if type(wseq) is not int or wseq < 0:
        raise ValueError("wseq must be an int >= 0")
    return _compact({"domain": EVENT_DOMAIN, "scope": scope, "boot_id": boot_id, "wseq": wseq})


def _event_detail(ev: WeaponPickupEvent) -> dict:
    return {"kind": ev.kind, "method": ev.method, "weapon_id": ev.weapon_id,
            "is_get_before": ev.is_get_before, "is_get_after": ev.is_get_after,
            "position": None if ev.position is None else list(ev.position),
            "position_source": ev.position_source, "spawn_id": ev.spawn_id,
            "trigger_hash": ev.trigger_hash, "config_trigger_hash": ev.config_trigger_hash,
            "ap_grant_flag": ev.ap_grant_flag, "game_timestamp": ev.game_timestamp,
            "phase": ev.phase, "is_playable": ev.is_playable, "scene_hashes": sorted(ev.scene_hashes)}


class WeaponRackCheckSource:
    """Feeds ``weapon_pickups`` blocks for one slot into one Journal (single writer of its keys)."""

    def __init__(self, journal: Journal, catalog: Catalog, slot: SlotAgreement, *, seed: str,
                 slot_name: str, bindings: Mapping[int, RackBinding],
                 baseline: Optional[Mapping[str, int]] = None,
                 settled: Optional[Mapping[str, list]] = None, check_on_inspect: bool = False) -> None:
        if not isinstance(journal, Journal):
            raise ValueError("journal must be a bridge.journal.Journal")
        if not isinstance(catalog, Catalog) or not isinstance(slot, SlotAgreement):
            raise ValueError("a Catalog and a validated SlotAgreement are required")
        if slot.catalog_sha256 != catalog.sha256:
            raise ValueError("slot agreement built from a different catalog")
        identity = journal.get_identity()
        if identity is None or identity.seed != seed or identity.slot != slot_name:
            raise ValueError("journal identity does not match this seed/slot")
        for wid, b in bindings.items():
            if not isinstance(b, RackBinding) or b.weapon_id != wid or not catalog.is_known_location(b.ap_code):
                raise ValueError("bindings must map weapon id -> RackBinding of a catalog location")
        self._journal, self._catalog, self._slot = journal, catalog, slot
        self._scope = slot_scope(seed, slot_name)
        self._bind = {w: b for w, b in bindings.items() if b.ap_code in slot.location_ids}
        self._baseline: dict[str, int] = dict(baseline or {})
        self._settled: dict[str, set[int]] = {k: set(v) for k, v in (settled or {}).items()}
        self.check_on_inspect = bool(check_on_inspect)
        self._first_read = True
        self._prev: Optional[tuple[str, int]] = None
        self._quarantined = self._quarantine_keys()
        self._rack_locs = self._accepted_rack_locations()

    # -- properties ---------------------------------------------------------
    @property
    def scope(self) -> str:
        return self._scope

    @property
    def bindings(self) -> dict[int, RackBinding]:
        return dict(self._bind)

    @property
    def baseline(self) -> dict[str, int]:
        return dict(self._baseline)

    @property
    def settled(self) -> dict[str, list[int]]:
        return {b: sorted(s) for b, s in self._settled.items()}

    # -- journal views --------------------------------------------------------
    def _quarantine_keys(self) -> set[str]:
        out: set[str] = set()
        for entry in self._journal.quarantine_entries():
            if entry.get("kind") != UNATTRIBUTED_KIND or not isinstance(entry.get("detail"), str):
                continue
            try:
                data = json.loads(entry["detail"])
            except ValueError:
                continue
            if isinstance(data, dict) and data.get("scope") == self._scope and isinstance(data.get("event_key"), str):
                out.add(data["event_key"])
        return out

    def _accepted_rack_locations(self) -> set[int]:
        out: set[int] = set()
        for acc in self._journal.iter_accepted_events():
            try:
                k = json.loads(acc.event_key)
            except ValueError:
                continue
            if isinstance(k, dict) and k.get("domain") == EVENT_DOMAIN and k.get("scope") == self._scope:
                out.add(int(acc.location_id))
        return out

    # -- observe --------------------------------------------------------------
    def observe(self, block: WeaponPickupBlock, *, in_sim: bool = False) -> WeaponRackStep:
        """Decide and persist one block (idempotent against the Journal and ``settled``)."""
        if not isinstance(block, WeaponPickupBlock):
            raise ValueError("block must be a WeaponPickupBlock")
        boot = block.boot_id
        baseline_changed = False
        if self._first_read:
            self._first_read = False
            if boot not in self._baseline:
                if len(self._baseline) >= MAX_BASELINE_BOOTS:
                    raise ValueError("weapon rack baseline boot limit reached")
                self._baseline[boot] = block.next_wseq
                baseline_changed = True
        prev, same_boot = self._prev, self._prev is not None and self._prev[0] == boot

        def step(**kw: Any) -> WeaponRackStep:
            base = dict(boot_id=boot, next_wseq=block.next_wseq, ignored=None, stale=False,
                        truncated=block.truncated, gap=False, decisions=(), counts={},
                        baseline_changed=baseline_changed)
            base.update(kw)
            return WeaponRackStep(**base)

        if not block.enabled:
            return step(ignored="disabled")
        if not block.known:
            return step(ignored="unknown")
        if same_boot and block.next_wseq < prev[1]:  # type: ignore[index]
            return step(ignored="wseq_regression")
        if same_boot and block.next_wseq == prev[1]:  # type: ignore[index]
            return step(stale=True)
        gap = bool(same_boot and block.events and block.events[0].wseq > prev[1])  # type: ignore[index]
        floor = self._baseline.get(boot, 0)
        settled = self._settled.setdefault(boot, set())
        before = set(settled)
        if block.events:                                  # evicted wseqs never come back
            first = block.events[0].wseq
            settled.intersection_update({w for w in settled if w >= first})
        counts = {k: 0 for k in ("events", "baseline", "repeat", "accept_new", "accept_repeat",
                                 "already_checked", "ignored", "log_only", "quarantine_new")}
        counts["events"] = len(block.events)
        decisions: list[WeaponRackDecision] = []
        for ev in block.events:
            if ev.wseq < floor:
                counts["baseline"] += 1
                continue
            key = event_key_for(self._scope, boot, ev.wseq)
            if ev.wseq in settled or key in self._quarantined or self._journal.is_event_accepted(key):
                counts["repeat"] += 1
                continue
            dec = decide_event(ev, self._bind, in_sim=in_sim, check_on_inspect=self.check_on_inspect)
            if dec.outcome == ACCEPT:
                loc = dec.location_id
                if (loc in self._rack_locs
                        or self._journal.check_state(loc) == CheckState.CONFIRMED):  # type: ignore[arg-type]
                    dec = dataclasses.replace(dec, outcome=ALREADY_CHECKED, reason=R_ALREADY)
            if dec.outcome == ACCEPT:
                detail = _compact(dict(_event_detail(ev), reason="weapon_rack_" + dec.reason, match=dec.match,
                                       distance=dec.distance, location_id=dec.location_id,
                                       boot_id=boot, wseq=ev.wseq))
                if self._journal.accept_event_and_mark_pending(
                        key, dec.location_id, detail=detail):  # type: ignore[arg-type]
                    counts["accept_new"] += 1
                else:
                    counts["accept_repeat"] += 1
                self._rack_locs.add(dec.location_id)  # type: ignore[arg-type]
            elif dec.outcome == QUARANTINE:
                self._journal.quarantine(UNATTRIBUTED_KIND, _compact(dict(
                    _event_detail(ev), schema=UNATTRIBUTED_KIND, scope=self._scope, event_key=key,
                    boot_id=boot, wseq=ev.wseq, reason=dec.reason, distance=dec.distance,
                    candidates=[] if dec.location_id is None else [dec.location_id])))
                self._quarantined.add(key)
                counts["quarantine_new"] += 1
            else:
                settled.add(ev.wseq)
                counts[{IGNORE: "ignored", LOG_ONLY: "log_only", ALREADY_CHECKED: "already_checked"}[dec.outcome]] += 1
            decisions.append(dec)
        if len(settled) > MAX_SETTLED_PER_BOOT:
            keep = sorted(settled)[-MAX_SETTLED_PER_BOOT:]
            settled.clear()
            settled.update(keep)
        while len(self._settled) > MAX_SETTLED_BOOTS:
            oldest = next(b for b in self._settled if b != boot)
            del self._settled[oldest]
        self._prev = (boot, block.next_wseq)
        return step(gap=gap, decisions=tuple(decisions), counts=counts,
                    settled_changed=settled != before)
