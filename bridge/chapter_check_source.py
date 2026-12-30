"""Check source for ``chapter_clear`` locations and the provisional chapter goal.

Input is the observer ``chapter_state`` block via :func:`bridge.chapter_state.diff_chapter_state`.

* A persistent per-(seed, slot) baseline of ``cleared`` counts (bound chapters plus goal chapters) is taken at the
  first mode-qualified fresh step, so chapters already cleared then are never sent. The caller persists
  :attr:`ChapterStep.baseline` when it is not None.
* A bound chapter's ``cleared`` increase in a mode-qualified, non-parked step becomes an accepted event (key kind
  :data:`KIND`) with a pending check, if the location is in the slot's ``location_ids``.
* A PARK step (load, title, discontinuity, bulk) never sends. A bound increase seen there, or while the runner was
  offline, is quarantined once (:data:`PARK_KIND`) and the baseline moves on.
* The goal fires (``goal_triggered``) on the same kind of step for a goal chapter's ``cleared`` increase, or for a
  ``goal_started`` chapter going Inactive -> Started while armed. A chapter is armed at bind only if it is Inactive
  and is disarmed for good once a step shows it otherwise, so a title reload never fires it.
* A ``goal_flags`` entry (chapter_hash, flag_index, boss_end_object_id) fires once
  (:attr:`ChapterStep.goal_flag_evidence`) when the flag goes 0 -> 1 on an ok, mode-qualified LOG step while armed,
  and a boss_battle ``end`` edge of that boss with ``is_player_dead`` not true was seen in the same boot (edges are
  remembered per boot). ``boss_end_object_id`` None means no edge is needed.

An accepted event is not proof of a save write.
"""

from __future__ import annotations

import dataclasses
import json
from typing import Any, Iterable, Mapping, Optional

from .catalog import Catalog, SlotAgreement
from .chapter_state import (LOG, STATUS_RESET, STATUS_START, block_from_snapshot, diff_chapter_state,
                            is_fresh)
from .ipc import ObserverSnapshot
from .journal import Journal
from .stage_item_check_source import slot_scope
from .snapshot_checks import is_strict_int

__all__ = ["KIND", "FLAG_KIND", "STARTED_KIND", "chapter_started_event_key", "PARK_KIND", "chapter_flag_event_key",
           "CLIENT_GOAL", "chapter_event_key", "ChapterStep",
           "ChapterCheckSource", "send_goal"]

KIND = "pragmata.chapter_clear/1"
PARK_KIND = "pragmata.chapter_clear_park/1"
FLAG_KIND = "pragmata.chapter_flag/1"
STARTED_KIND = "pragmata.chapter_started/1"
CLIENT_GOAL = 30
MAX_LOGGED_TRANSITIONS = 8


def chapter_event_key(scope: str, chapter_hash: int) -> str:
    return json.dumps({"domain": KIND, "scope": scope, "hash": chapter_hash},
                      sort_keys=True, separators=(",", ":"))


def chapter_started_event_key(scope: str, chapter_hash: int) -> str:
    return json.dumps({"domain": STARTED_KIND, "scope": scope, "hash": chapter_hash},
                      sort_keys=True, separators=(",", ":"))


def chapter_flag_event_key(scope: str, chapter_hash: int, flag_index: int) -> str:
    return json.dumps({"domain": FLAG_KIND, "scope": scope, "hash": chapter_hash, "flag": flag_index},
                      sort_keys=True, separators=(",", ":"))


@dataclasses.dataclass(frozen=True)
class ChapterStep:
    skipped: Optional[str] = None
    action: str = ""
    reason: str = ""
    transitions: tuple = ()
    accepted: tuple = ()            # (chapter_hash, ap_location_id) newly accepted this step
    accepted_started: tuple = ()    # (chapter_hash, ap_location_id) chapter_started locations accepted
    accepted_flags: tuple = ()      # (chapter_hash, flag_index, ap_location_id) newly accepted flags
    repeats: int = 0
    parked: tuple = ()              # (chapter_hash, old, new) increases parked, never sent
    goal_triggered: bool = False
    goal_flag_evidence: tuple = ()  # dicts: chapter_hash, flag_index, boss_end_tseq, boss_end_game_timestamp, boot_id
    baseline: Optional[dict] = None  # new baseline to persist (None: unchanged)
    bound_now: bool = False         # this step captured / reconciled the baseline


class ChapterCheckSource:
    def __init__(self, journal: Journal, catalog: Catalog, slot: SlotAgreement, *,
                 seed: str, slot_name: str, baseline: Optional[Mapping[int, int]] = None,
                 goal_chapter: Any = None, goal_started: Optional[Iterable[int]] = None,
                 goal_flags: Optional[Iterable[tuple]] = None) -> None:
        identity = journal.get_identity()
        if identity is None or identity.seed != seed or identity.slot != slot_name:
            raise ValueError("journal identity does not match this seed/slot")
        if slot.catalog_sha256 != catalog.sha256:
            raise ValueError("slot agreement was validated against a different catalog")
        self._journal = journal
        self._scope = slot_scope(seed, slot_name)
        self._bindings = {h: loc for h, loc in catalog.chapter_bindings().items()
                          if loc in slot.location_ids}
        self._flag_bindings = {k: loc for k, loc in catalog.chapter_flag_bindings().items()
                               if loc in slot.location_ids}
        self._started_bindings = {h: loc for h, loc in catalog.chapter_started_bindings().items()
                                  if loc in slot.location_ids}
        self._goals = frozenset([goal_chapter] if isinstance(goal_chapter, int) else (goal_chapter or ()))
        self._started_goals = frozenset(goal_started or ()) | frozenset(self._started_bindings)
        self._goal_started = frozenset(goal_started or ())
        self._armed: dict[int, bool] = {}
        self._goal_flags = tuple(dict.fromkeys((int(h), int(i), b) for h, i, b in (goal_flags or ())))
        self._flag_armed: dict[tuple[int, int], bool] = {}
        self._flag_fired: set[tuple[int, int]] = set()
        self._boss_ends: dict[tuple[str, int], tuple] = {}   # (boot_id, boss_object_id) -> (tseq, game_timestamp)
        self._boss_ids = frozenset(b for _h, _i, b in self._goal_flags if b is not None)
        self._base: Optional[dict[int, int]] = dict(baseline) if baseline is not None else None
        self._prev: Optional[ObserverSnapshot] = None
        self._bound = False
        self._parked_seen: set[tuple[int, int]] = set()

    @property
    def bindings(self) -> dict[int, int]:
        return dict(self._bindings)

    @property
    def active(self) -> bool:
        return (bool(self._bindings) or bool(self._flag_bindings) or bool(self._goals)
                or bool(self._started_goals) or bool(self._goal_flags))

    @property
    def flag_bindings(self) -> dict[tuple[int, int], int]:
        return dict(self._flag_bindings)

    def _watched(self) -> set[int]:
        return set(self._bindings) | set(self._goals)

    def _note_boss_ends(self, snap: ObserverSnapshot) -> None:
        """Remember (per boot) the newest non-death ``end`` edge of each goal boss, even on skipped steps."""
        if not self._boss_ids or not isinstance(snap.boot_id, str) or not snap.boot_id:
            return
        bb = snap.raw.get("boss_battle") if isinstance(snap.raw, dict) else None
        tr = bb.get("transitions") if isinstance(bb, dict) else None
        for t in tr if isinstance(tr, list) else ():
            if not (isinstance(t, dict) and t.get("edge") == "end" and t.get("boss_object_id") in self._boss_ids
                    and t.get("is_player_dead") is not True):
                continue
            tseq = t.get("tseq")
            if not is_strict_int(tseq):
                continue
            key = (snap.boot_id, t["boss_object_id"])
            if key not in self._boss_ends or tseq > self._boss_ends[key][0]:
                self._boss_ends[key] = (tseq, t.get("game_timestamp"))

    def _update_flag_arming(self, cur: Any) -> None:
        """Arm a goal flag the first time it is seen 0; a flag seen 1 is disarmed for good."""
        ctx = cur.by_chapter()
        for h, i, _b in self._goal_flags:
            c = ctx.get(h)
            if c is None or i >= len(c.flags):
                continue
            if c.flags[i] == "1":
                self._flag_armed[(h, i)] = False
            elif (h, i) not in self._flag_armed:
                self._flag_armed[(h, i)] = True

    def observe(self, snap: ObserverSnapshot) -> ChapterStep:
        if not isinstance(snap, ObserverSnapshot):
            raise ValueError("snapshot must be an ObserverSnapshot")
        if not self.active:
            return ChapterStep(skipped="inactive")
        self._note_boss_ends(snap)
        if not is_fresh(snap):
            return ChapterStep(skipped="stale_block")
        cur = block_from_snapshot(snap)
        if cur is None or not cur.known:
            self._prev = None
            return ChapterStep(skipped="untrusted_current")
        prev, self._prev = self._prev, snap
        res = diff_chapter_state(prev, snap)
        if res.skipped:
            self._prev = None if res.skipped == "untrusted_current" else prev
            return ChapterStep(skipped=res.skipped)
        now = {h: c.cleared for h, c in cur.by_chapter().items() if h in self._watched()}
        if not self._bound:
            # Bind at the first mode-qualified step: baseline (fresh) or offline reconcile (resume).
            if not res.mode_qualified or cur.incomplete or cur.truncated:
                return ChapterStep(action=res.action, reason=res.reason, transitions=res.transitions)
            self._bound = True
            self._update_flag_arming(cur)
            self._armed = {h: c.status_hash == STATUS_RESET for h, c in cur.by_chapter().items()
                           if h in self._started_goals}
            parked = self._parked_increases(now) if self._base is not None else ()
            new_base = dict(self._base or {})
            new_base.update(now)
            changed = new_base != self._base
            self._base = new_base
            return ChapterStep(action=res.action, reason=res.reason, transitions=res.transitions,
                               parked=self._quarantine(parked), baseline=dict(new_base) if changed else None,
                               bound_now=True)
        accepted: list[tuple[int, int]] = []
        accepted_flags: list[tuple[int, int, int]] = []
        accepted_started: list[tuple[int, int]] = []
        repeats = 0
        goal = False
        goal_ev: list[dict] = []
        parked: tuple = ()
        if res.action == LOG and res.reason == "ok" and res.mode_qualified:
            for t in res.transitions:
                if t.kind == "flag" and (t.chapter_hash, t.index) in self._flag_bindings:
                    loc = self._flag_bindings[(t.chapter_hash, t.index)]
                    key = chapter_flag_event_key(self._scope, t.chapter_hash, t.index)
                    detail = json.dumps({"boot_id": snap.boot_id, "sequence": snap.sequence},
                                        sort_keys=True, separators=(",", ":"))
                    if self._journal.accept_event_and_mark_pending(key, loc, detail=detail):
                        accepted_flags.append((t.chapter_hash, t.index, loc))
                    else:
                        repeats += 1
                    continue
                if t.kind != "cleared":
                    continue
                if t.chapter_hash in self._bindings and t.old < 1 <= t.new:   # first clear only
                    loc = self._bindings[t.chapter_hash]
                    key = chapter_event_key(self._scope, t.chapter_hash)
                    detail = json.dumps({"boot_id": snap.boot_id, "sequence": snap.sequence,
                                         "old": t.old, "new": t.new}, sort_keys=True,
                                        separators=(",", ":"))
                    if self._journal.accept_event_and_mark_pending(key, loc, detail=detail):
                        accepted.append((t.chapter_hash, loc))
                    else:
                        repeats += 1
                if t.chapter_hash in self._goals:
                    goal = True
            for t in res.transitions:
                if t.kind != "flag":
                    continue
                for h, i, boss in self._goal_flags:
                    if ((h, i) != (t.chapter_hash, t.index) or not self._flag_armed.get((h, i))
                            or (h, i) in self._flag_fired):
                        continue
                    edge = self._boss_ends.get((snap.boot_id, boss)) if boss is not None else (None, None)
                    if edge is None:
                        continue
                    self._flag_fired.add((h, i))
                    goal_ev.append({"chapter_hash": h, "flag_index": i, "boss_end_tseq": edge[0],
                                    "boss_end_game_timestamp": edge[1], "boot_id": snap.boot_id})
            for t in res.transitions:
                if (t.kind == "status" and t.chapter_hash in self._started_goals and self._armed.get(t.chapter_hash)
                        and t.old == STATUS_RESET and t.new == STATUS_START):
                    if t.chapter_hash in self._goal_started:
                        goal = True
                    loc = self._started_bindings.get(t.chapter_hash)
                    if loc is not None:
                        detail = json.dumps({"boot_id": snap.boot_id, "sequence": snap.sequence},
                                            sort_keys=True, separators=(",", ":"))
                        if self._journal.accept_event_and_mark_pending(
                                chapter_started_event_key(self._scope, t.chapter_hash), loc, detail=detail):
                            accepted_started.append((t.chapter_hash, loc))
                        else:
                            repeats += 1
        else:
            parked = self._quarantine(self._parked_increases(now))
        for h, c in cur.by_chapter().items():
            if h in self._started_goals and c.status_hash != STATUS_RESET:
                self._armed[h] = False
        self._update_flag_arming(cur)
        base = dict(self._base or {})
        base.update(now)
        changed = base != self._base
        self._base = base
        return ChapterStep(action=res.action, reason=res.reason, transitions=res.transitions,
                           accepted=tuple(accepted), accepted_flags=tuple(accepted_flags),
                           accepted_started=tuple(accepted_started),
                           goal_flag_evidence=tuple(goal_ev),
                           repeats=repeats, parked=parked, goal_triggered=goal,
                           baseline=dict(base) if changed else None)

    def _parked_increases(self, now: Mapping[int, int]) -> list[tuple[int, int, int]]:
        base = self._base or {}
        return [(h, base[h], n) for h, n in sorted(now.items()) if h in base and n > base[h]]

    def _quarantine(self, rows: Any) -> tuple:
        out = []
        for h, old, new in rows:
            if (h, new) in self._parked_seen:
                continue
            self._parked_seen.add((h, new))
            self._journal.quarantine(PARK_KIND, json.dumps(
                {"schema": PARK_KIND, "scope": self._scope, "chapter_hash": h, "old": old, "new": new,
                 "ap_location_id": self._bindings.get(h)}, sort_keys=True, separators=(",", ":")))
            out.append((h, old, new))
        return tuple(out)


async def send_goal(conn: Any) -> None:
    """AP StatusUpdate CLIENT_GOAL (server-idempotent, safe to resend)."""
    fn = getattr(conn, "send_status_update", None)
    if fn is not None:
        await fn(CLIENT_GOAL)
    else:
        await conn.send_commands([{"cmd": "StatusUpdate", "status": CLIENT_GOAL}])
