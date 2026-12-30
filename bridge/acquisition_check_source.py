"""Check source for hook-detectable locations: observer ``acquisitions`` block -> matcher -> Journal.

Each event is decided by :func:`bridge.acquisition_matcher.match_event` and persisted under the scope
``slot:<seed>:<slot>``. A MATCH in the slot's ``location_ids`` becomes a pending check; a MATCH to a StageItem box
only counts as corroboration (the StageItem flip is that box's check); BOX_DROP, ENEMY_DROP and out-of-slot matches
are counted, never written; UNMATCHED / AMBIGUOUS / NOT_PLAYABLE become :data:`UNATTRIBUTED_KIND` quarantine
entries that only :func:`release_unattributed` can turn into checks. The ring is non-draining, so events repeat on
every poll; the event key ``(scope, boot_id, aseq)`` makes that idempotent. Containers have no got-state, so a lost
event cannot be reconciled: ``truncated``, ``gap`` and ``gap_unknown`` in :class:`AcqStep` report it.
"""

from __future__ import annotations

import collections
import dataclasses
import json
import math
import time
from typing import Any, AbstractSet, Iterable, Optional

from .acquisition_events import (
    KIND_CONTAINER_ACQUIRE,
    AcquisitionBlock,
    AcquisitionEvent,
    acquisitions_from_observer,
)
from .acquisition_matcher import (
    ACQUISITION_METHOD,
    BOX_DROP,
    BOX_TYPE,
    BURST_WINDOW_MS,
    DEFAULT_RADIUS,
    ENEMY_DROP_TYPES,
    ENEMY_DROP,
    MATCH,
    REASON_NEAR_HOOK,
    UNMATCHED,
    AcqLocationTable,
    BoxOpen,
    MatchDecision,
    box_open_of,
    check_radius,
    match_event,
)
from .catalog import Catalog, SlotAgreement
from .journal import Journal
from .stage_item_check_source import slot_scope

__all__ = [
    "EVENT_DOMAIN",
    "UNATTRIBUTED_KIND",
    "MAX_RELEASE_BATCH",
    "NotQuarantinedError",
    "ReleaseLocationMismatch",
    "AcqStep",
    "event_key_for",
    "unattributed_entries",
    "release_unattributed",
    "AcquisitionCheckSource",
]

EVENT_DOMAIN = "pragmata.acquisition_check/1"
UNATTRIBUTED_KIND = "pragmata.acquisition_unattributed/1"
MAX_RELEASE_BATCH = 64
MAX_BOX_OPENS = 32  # treasure drops retained per boot as BOX_DROP context
MAX_OPERATOR_LEN = 128
MAX_OPERATOR_NOTE_LEN = 1024
RECENT_SCENE_WINDOW_S = 10.0  # observer scene hashes kept as scene-boundary-lag context
MAX_RECENT_SCENES = 128
MAX_SCENE_SAMPLES = 256
BURST_HOLD_S = 2.0  # max wait for a DropFilament burst partner near a hook row


class NotQuarantinedError(ValueError):
    """A release names an event key that is not a current unattributed entry."""


class ReleaseLocationMismatch(ValueError):
    """A release names a location outside the slot or outside the recorded candidates."""


class _BadSceneHashes(ValueError):
    """``observe(scene_hashes=...)`` is not a list of at most 64 uint32 ints."""


@dataclasses.dataclass(frozen=True)
class AcqStep:
    """One observed block. ``ignored``: ``disabled`` / ``unknown`` / ``aseq_regression``."""

    boot_id: str
    next_aseq: int
    stale: bool
    ignored: Optional[str]
    truncated: bool
    gap: bool
    decisions: tuple[MatchDecision, ...]   # new (not yet journalled) events only
    counts: dict
    gap_unknown: bool = False  # informational; see module docstring


def _compact(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"))


def event_key_for(scope: str, boot_id: str, aseq: int) -> str:
    """Deterministic event identity for one ``(scope, boot_id, aseq)``."""
    if not isinstance(scope, str) or not scope.strip():
        raise ValueError("scope must be a nonblank string")
    if not isinstance(boot_id, str) or not boot_id:
        raise ValueError("boot_id must be a nonempty string")
    if type(aseq) is not int or aseq < 0:
        raise ValueError("aseq must be an int >= 0")  # 0-based, matching the Lua producer
    return _compact({"domain": EVENT_DOMAIN, "scope": scope, "boot_id": boot_id, "aseq": aseq})


def _event_detail(event: AcquisitionEvent) -> dict:
    return {
        "kind": event.kind, "method": event.method, "object_type": event.object_type,
        "game_timestamp": event.game_timestamp, "position": list(event.position),
        "position_source": event.position_source, "phase": event.phase,
        "is_playable": event.is_playable, "scene_hashes": sorted(event.scene_hashes),
        "items": None if event.items is None else [
            {"item_id": i.item_id, "count": i.count} for i in event.items],
        "spawn_id": event.spawn_id,
    }


# Quarantine index (reads the public Journal API only)
def unattributed_entries(journal: Any, scope: str) -> dict[str, list[dict[str, Any]]]:
    """``{event_key: [entries]}`` of parseable :data:`UNATTRIBUTED_KIND` entries in ``scope``.

    Each entry: ``id``, ``event_key``, ``outcome``, ``reason``, ``candidates``
    (tuple of ints), ``boot_id``, ``aseq``. Accepted (released) keys are included;
    callers check ``journal.is_event_accepted``.
    """
    out: dict[str, list[dict[str, Any]]] = {}
    for entry in journal.quarantine_entries():
        if entry.get("kind") != UNATTRIBUTED_KIND or not isinstance(entry.get("detail"), str):
            continue
        try:
            data = json.loads(entry["detail"])
        except ValueError:
            continue
        if not isinstance(data, dict) or data.get("scope") != scope:
            continue
        key, cands = data.get("event_key"), data.get("candidates")
        if (not isinstance(key, str) or not isinstance(cands, list)
                or any(type(c) is not int for c in cands)):
            continue
        out.setdefault(key, []).append({
            "id": int(entry["id"]), "event_key": key, "outcome": data.get("outcome"),
            "reason": data.get("reason"), "candidates": tuple(cands),
            "boot_id": data.get("boot_id"), "aseq": data.get("aseq")})
    return out


def _bounded_text(value: object, name: str, max_len: int) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > max_len:
        raise ValueError(f"{name} must be a nonblank string of at most {max_len} chars")
    return value


def release_unattributed(
    journal: Any,
    scope: str,
    releases: Iterable[tuple[str, int]],
    *,
    allowed_location_ids: AbstractSet[int],
    operator: str,
    operator_note: str,
    allow_uncandidated: bool = False,
) -> dict[str, int]:
    """Operator release of unattributed events into accepted events (whole batch).

    ``releases`` is ``[(event_key, location_id), ...]``, validated as a whole before any write. The key must be
    an unaccepted unattributed entry in ``scope`` (:class:`NotQuarantinedError`); the location must be in
    ``allowed_location_ids`` and one of the entry's recorded candidates (:class:`ReleaseLocationMismatch`). An
    entry with no candidates needs ``allow_uncandidated=True``. Returns ``{"released", "repeat"}``.
    """
    if type(allow_uncandidated) is not bool:
        raise ValueError("allow_uncandidated must be a bool")
    _bounded_text(operator, "operator", MAX_OPERATOR_LEN)
    _bounded_text(operator_note, "operator_note", MAX_OPERATOR_NOTE_LEN)
    batch = list(releases)
    if not batch or len(batch) > MAX_RELEASE_BATCH:
        raise ValueError(f"releases must hold 1..{MAX_RELEASE_BATCH} pairs")
    allowed = frozenset(allowed_location_ids)
    index = unattributed_entries(journal, scope)
    plan: list[tuple[str, int, list[int]]] = []
    seen: set[str] = set()
    for pair in batch:
        if not isinstance(pair, tuple) or len(pair) != 2:
            raise ValueError("each release must be an (event_key, location_id) tuple")
        key, loc = pair
        if not isinstance(key, str) or type(loc) is not int:
            raise ValueError("each release must be an (event_key, location_id) tuple")
        if key in seen:
            raise ValueError("duplicate event_key in release batch")
        seen.add(key)
        entries = index.get(key)
        if not entries:
            raise NotQuarantinedError("event_key is not an unattributed entry in this scope")
        if journal.is_event_accepted(key):
            raise NotQuarantinedError("event_key is already accepted")
        if loc not in allowed:
            raise ReleaseLocationMismatch("location is not an acquisition location of this slot")
        cands = {c for e in entries for c in e["candidates"]}
        if cands and loc not in cands:
            raise ReleaseLocationMismatch("location is not one of the recorded candidates")
        if not cands and not allow_uncandidated:
            raise ReleaseLocationMismatch(
                "entry has no recorded candidates; pass allow_uncandidated=True to release it")
        plan.append((key, loc, sorted(e["id"] for e in entries)))
    counts = {"released": 0, "repeat": 0}
    for key, loc, ids in plan:
        detail = _compact({"reason": "operator_release", "operator": operator,
                           "operator_note": operator_note, "location_id": loc,
                           "quarantine_entry_ids": ids})
        if journal.accept_event_and_mark_pending(key, loc, detail=detail):
            counts["released"] += 1
        else:
            counts["repeat"] += 1
    return counts


# Source
class AcquisitionCheckSource:
    """Feeds acquisition blocks for one slot into one Journal (single writer for its scope)."""

    def __init__(self, journal: Journal, catalog: Catalog, slot: SlotAgreement,
                 table: AcqLocationTable, *, seed: str, slot_name: str,
                 radius: float = DEFAULT_RADIUS) -> None:
        if not isinstance(journal, Journal):
            raise ValueError("journal must be a bridge.journal.Journal")
        if not isinstance(catalog, Catalog) or not isinstance(slot, SlotAgreement):
            raise ValueError("a Catalog and a validated SlotAgreement are required")
        if not isinstance(table, AcqLocationTable):
            raise ValueError("table must be an AcqLocationTable")
        if slot.catalog_sha256 != catalog.sha256 or table.catalog_sha256 != catalog.sha256:
            raise ValueError("slot agreement / location table built from a different catalog")
        for loc in table.locations:
            cat_loc = catalog.location_by_ap_id(loc.ap_id)
            if (cat_loc is None or cat_loc.detection_method != loc.detection_method
                    or cat_loc.type != loc.type
                    or not (cat_loc.detection_method == ACQUISITION_METHOD or cat_loc.type == BOX_TYPE)):
                raise ValueError(f"table location {loc.ap_id} is not a catalog acquisition_hook or box row")
        identity = journal.get_identity()
        if identity is None or identity.seed != seed or identity.slot != slot_name:
            raise ValueError("journal identity does not match this seed/slot")
        self._radius = check_radius(radius)
        self._journal = journal
        self._catalog = catalog
        self._slot = slot
        self._table = table
        self._scope = slot_scope(seed, slot_name)
        self._slot_ids = frozenset(table.ap_ids & slot.location_ids)
        self._prev: Optional[tuple[str, int]] = None
        self._index = unattributed_entries(journal, self._scope)
        # Per boot, in memory only: treasure drops (BOX_DROP context) and the aseqs whose outcome writes nothing.
        self._ctx_boot: Optional[str] = None
        self._claims: dict[int, int] = {}      # location id -> aseq of the event that matched it (this boot)
        self._box_opens: dict[int, BoxOpen] = {}
        self._settled: set[int] = set()
        # Per boot: scene history of (now, hashes) per block, and held aseqs.
        self._scene_boot: Optional[str] = None
        self._scene_hist: collections.deque = collections.deque(maxlen=MAX_SCENE_SAMPLES)
        self._held: dict[int, float] = {}

    @property
    def scope(self) -> str:
        return self._scope

    @property
    def slot_location_ids(self) -> frozenset[int]:
        """Acquisition locations of this slot (table ap ids that are in ``location_ids``)."""
        return self._slot_ids

    def unattributed(self) -> list[dict[str, Any]]:
        """Current (unreleased) unattributed entries in this scope, by entry id."""
        return sorted((e for key, entries in self._index.items()
                       if not self._journal.is_event_accepted(key) for e in entries),
                      key=lambda e: e["id"])

    def observe_observer(self, observer: object) -> Optional[AcqStep]:
        """Parse a decoded observer.json's ``acquisitions`` block and observe it (None if absent)."""
        block = acquisitions_from_observer(observer)
        if block is None:
            return None
        scene = observer.get("scene") if isinstance(observer, dict) else None
        hashes = scene.get("current_hashes") if isinstance(scene, dict) else None
        try:
            return self.observe(block, scene_hashes=hashes)
        except _BadSceneHashes:   # malformed observer scene section: no history from it
            return self.observe(block)

    def _note_scenes(self, boot_id: str, scene_hashes: Optional[Iterable[int]], now: float) -> frozenset[int]:
        """Record this block's observer scene hashes; return the recent set (newest first, capped)."""
        if self._scene_boot != boot_id:
            self._scene_boot, self._held = boot_id, {}
            self._scene_hist.clear()
        if scene_hashes is not None:
            hs = list(scene_hashes)
            if len(hs) > 64 or any(type(h) is not int or not 0 <= h <= 0xFFFFFFFF for h in hs):
                raise _BadSceneHashes("scene_hashes must be at most 64 uint32 ints")
            if hs:
                self._scene_hist.append((now, frozenset(hs)))
        while self._scene_hist and now - self._scene_hist[0][0] > RECENT_SCENE_WINDOW_S:
            self._scene_hist.popleft()
        recent: set[int] = set()
        for t, hs_ in reversed(self._scene_hist):
            if now - t > RECENT_SCENE_WINDOW_S:
                continue
            for h in sorted(hs_):
                if len(recent) >= MAX_RECENT_SCENES:
                    return frozenset(recent)
                recent.add(h)
        return frozenset(recent)

    def observe(self, block: AcquisitionBlock, *, scene_hashes: Optional[Iterable[int]] = None,
                now: Optional[float] = None) -> AcqStep:
        """Decide and persist one block (idempotent against the Journal).

        ``scene_hashes`` is the observer's ``scene.current_hashes`` read with this block; the last
        :data:`RECENT_SCENE_WINDOW_S` s of them (per boot, capped) become the matcher's ``recent_scene_hashes``,
        so pass every poll, stale ones included. ``now`` is monotonic seconds (default ``time.monotonic()``).
        """
        if not isinstance(block, AcquisitionBlock):
            raise ValueError("block must be an AcquisitionBlock")
        if now is None:
            now = time.monotonic()
        elif type(now) not in (int, float) or not math.isfinite(now):
            raise ValueError("now must be a finite number")
        recent = self._note_scenes(block.boot_id, scene_hashes, float(now))
        prev = self._prev
        same_boot = prev is not None and prev[0] == block.boot_id

        def step(**kw: Any) -> AcqStep:
            base = dict(boot_id=block.boot_id, next_aseq=block.next_aseq, stale=False,
                        ignored=None, truncated=block.truncated, gap=False, decisions=(),
                        counts={})
            base.update(kw)
            return AcqStep(**base)

        if not block.enabled:
            return step(ignored="disabled")
        if not block.known:
            return step(ignored="unknown")
        if same_boot and block.next_aseq < prev[1]:  # type: ignore[index]
            return step(ignored="aseq_regression")
        if same_boot and block.next_aseq == prev[1] and not self._held:  # type: ignore[index]
            return step(stale=True)
        gap = bool(same_boot and block.events and block.events[0].aseq > prev[1])  # type: ignore[index]
        gap_unknown = bool(not same_boot and block.events and block.events[0].aseq > 0
                           and not self._journal_has_earlier(block.boot_id, block.events[0].aseq))

        # Every treasure drop in the ring, journalled or not, is BOX_DROP context for later containers.
        if self._ctx_boot != block.boot_id:
            self._ctx_boot, self._box_opens, self._settled = block.boot_id, {}, set()
            self._claims = {}
        if block.events:   # evicted aseqs never come back: keep the settled set ring-sized
            first = block.events[0].aseq
            self._settled = {a for a in self._settled if a >= first}
            self._held = {a: t for a, t in self._held.items() if a >= first}
        for ev in block.events:
            if ev.aseq not in self._box_opens:
                bo = box_open_of(ev, match_event(ev, self._table, radius=self._radius))
                if bo is not None:
                    self._box_opens[ev.aseq] = bo
        for old in sorted(self._box_opens)[:-MAX_BOX_OPENS]:
            del self._box_opens[old]
        opens = tuple(self._box_opens.values())

        counts = {"events": len(block.events), "repeat": 0, "accept_new": 0, "accept_repeat": 0,
                  "match_not_in_slot": 0, "quarantine_new": 0, "stage_item_corroboration": 0,
                  "box_drop": 0, "enemy_drop": 0, "held": 0}
        plan: list[tuple[str, AcquisitionEvent, MatchDecision]] = []
        decisions: list[MatchDecision] = []
        peers = list(block.events)   # DropFilament burst + PropFilament burst rules filter by type
        newest_ts = max((e.game_timestamp for e in block.events), default=0)
        for ev in block.events:
            key = event_key_for(self._scope, block.boot_id, ev.aseq)
            if (ev.aseq in self._settled or self._journal.is_event_accepted(key)
                    or key in self._index):
                counts["repeat"] += 1
                continue
            d = match_event(ev, self._table, radius=self._radius, box_opens=opens,
                            recent_scene_hashes=recent, peers=peers, claimed=self._claims)
            if d.outcome == MATCH and d.location_id is not None:
                self._claims.setdefault(d.location_id, ev.aseq)
            if d.outcome == UNMATCHED and d.reason == REASON_NEAR_HOOK:
                # A lone DropFilament near a hook row waits up to BURST_HOLD_S for a burst partner.
                first_seen = self._held.setdefault(ev.aseq, float(now))
                if newest_ts - ev.game_timestamp <= BURST_WINDOW_MS and now - first_seen < BURST_HOLD_S:
                    counts["held"] += 1
                    continue
            self._held.pop(ev.aseq, None)
            decisions.append(d)
            if d.outcome in (BOX_DROP, ENEMY_DROP):
                counts["box_drop" if d.outcome == BOX_DROP else "enemy_drop"] += 1
                self._settled.add(ev.aseq)
                continue
            if d.outcome == MATCH and d.location_id not in self._slot_ids:
                counts["match_not_in_slot"] += 1
                self._settled.add(ev.aseq)
                continue
            if d.outcome == MATCH and d.also_stage_item:  # the StageItem flip sends this one
                counts["stage_item_corroboration"] += 1
                self._settled.add(ev.aseq)
                continue
            plan.append((key, ev, d))

        for key, ev, d in plan:
            if d.outcome == MATCH:
                detail = _compact(dict(_event_detail(ev), reason=f"{d.match_basis}_match",
                                       location_id=d.location_id, guid=d.guid,
                                       distance=d.distance, radius=self._radius,
                                       boot_id=block.boot_id, aseq=ev.aseq))
                if self._journal.accept_event_and_mark_pending(
                        key, d.location_id, detail=detail):  # type: ignore[arg-type]
                    counts["accept_new"] += 1
                else:
                    counts["accept_repeat"] += 1
            else:
                self._journal.quarantine(UNATTRIBUTED_KIND, _compact(dict(
                    _event_detail(ev), schema=UNATTRIBUTED_KIND, scope=self._scope,
                    event_key=key, boot_id=block.boot_id, aseq=ev.aseq, outcome=d.outcome,
                    reason=d.reason, candidates=list(d.candidates),
                    other_scene_in_radius=d.other_scene_in_radius, radius=self._radius)))
                counts["quarantine_new"] += 1
        if counts["quarantine_new"]:
            self._index = unattributed_entries(self._journal, self._scope)
        self._prev = (block.boot_id, block.next_aseq)
        return step(gap=gap, gap_unknown=gap_unknown, decisions=tuple(decisions), counts=counts)

    def _journal_has_earlier(self, boot_id: str, first_aseq: int) -> bool:
        """True if this scope's Journal keys (accepted or quarantined) hold ``boot_id`` below ``first_aseq``."""
        for entries in self._index.values():
            for e in entries:
                if e["boot_id"] == boot_id and type(e["aseq"]) is int and e["aseq"] < first_aseq:
                    return True
        for acc in self._journal.iter_accepted_events():
            try:
                k = json.loads(acc.event_key)
            except ValueError:
                continue
            if (isinstance(k, dict) and k.get("domain") == EVENT_DOMAIN and k.get("scope") == self._scope
                    and k.get("boot_id") == boot_id and type(k.get("aseq")) is int
                    and k["aseq"] < first_aseq):
                return True
        return False

    def release_unattributed(self, releases: Iterable[tuple[str, int]], *, operator: str,
                             operator_note: str, allow_uncandidated: bool = False) -> dict[str, int]:
        """:func:`release_unattributed` restricted to this slot's acquisition locations."""
        counts = release_unattributed(self._journal, self._scope, releases,
                                      allowed_location_ids=self._slot_ids,
                                      operator=operator, operator_note=operator_note,
                                      allow_uncandidated=allow_uncandidated)
        self._index = unattributed_entries(self._journal, self._scope)
        return counts

    def sendable_checks(self) -> list[int]:
        """Pending checks in the catalog and the slot's location_ids (sorted)."""
        return [loc for loc in self._journal.pending_checks()
                if self._catalog.is_known_location(loc) and loc in self._slot.location_ids]

    async def send_checks(self, conn: Any) -> list[int]:
        """Send :meth:`sendable_checks` as one LocationChecks (nothing if empty)."""
        ids = self.sendable_checks()
        if ids:
            await conn.send_location_checks(ids)
        return ids
