"""Check source for ``mission_clear`` locations (training simulations).

State-based, like :mod:`bridge.chapter_check_source`, with the observer ``mission_state`` block read through
:func:`bridge.mission_state.diff_mission_state`:

* A persistent per-(seed, slot) baseline holds ``total_clear`` of the bound missions (never lowered). It is taken
  at the first strictly mode-qualified fresh step, so missions already cleared are never sent. The caller persists
  :attr:`MissionStep.baseline`.
* A bound mission's first clear (``total_clear`` 0 -> >=1) on a LOG step becomes an accepted event
  (:data:`KIND`, idempotent) with a pending check, if the baseline high-water is still 0. The tolerant same-boot
  step counts as LOG, so the Training Simulation exit works. A title reload restores counters without exceeding
  the high-water, so it never sends.
* A PARK step never sends; a bound increase seen there is quarantined once (:data:`PARK_KIND`). Exception: with
  ``sim_window`` (the step touches a Training Simulation) a ``not_mode_qualified`` step without discontinuity or
  bulk holds the increase for up to :data:`HOLD_STEPS` steps and accepts it at the next LOG step still showing
  ``total_clear >= 1``, because sim results are written while or after leaving the sim. A discontinuity, bulk
  change, boot change or timeout quarantines the held increase.

An accepted event is not proof of a save write.
"""

from __future__ import annotations

import dataclasses
import json
from typing import Any, Mapping, Optional

from .catalog import Catalog, SlotAgreement
from .ipc import ObserverSnapshot
from .journal import Journal
from .mission_state import LOG, block_from_snapshot, diff_mission_state, first_clears, is_fresh
from .stage_item_check_source import slot_scope

__all__ = ["KIND", "PARK_KIND", "HOLD_STEPS", "mission_event_key", "MissionStep", "MissionCheckSource"]

KIND = "pragmata.mission_clear/1"
PARK_KIND = "pragmata.mission_clear_park/1"
HOLD_STEPS = 30
MAX_LOGGED_TRANSITIONS = 8


def mission_event_key(scope: str, mission_id: int) -> str:
    return json.dumps({"domain": KIND, "scope": scope, "mission_id": mission_id},
                      sort_keys=True, separators=(",", ":"))


@dataclasses.dataclass(frozen=True)
class MissionStep:
    skipped: Optional[str] = None
    action: str = ""
    reason: str = ""
    transitions: tuple = ()
    accepted: tuple = ()             # (mission_id, ap_location_id) newly accepted this step
    repeats: int = 0
    parked: tuple = ()               # (mission_id, old, new) increases parked, never sent
    held: tuple = ()                 # mission ids newly held (sim window), not yet sent
    baseline: Optional[dict] = None  # new baseline to persist (None: unchanged)
    bound_now: bool = False


class MissionCheckSource:
    def __init__(self, journal: Journal, catalog: Catalog, slot: SlotAgreement, *,
                 seed: str, slot_name: str, baseline: Optional[Mapping[int, int]] = None) -> None:
        identity = journal.get_identity()
        if identity is None or identity.seed != seed or identity.slot != slot_name:
            raise ValueError("journal identity does not match this seed/slot")
        if slot.catalog_sha256 != catalog.sha256:
            raise ValueError("slot agreement was validated against a different catalog")
        self._journal = journal
        self._scope = slot_scope(seed, slot_name)
        self._bindings = {m: loc for m, loc in catalog.mission_bindings().items()
                          if loc in slot.location_ids}
        self._base: Optional[dict[int, int]] = dict(baseline) if baseline is not None else None
        self._prev: Optional[ObserverSnapshot] = None
        self._bound = False
        self._held: dict[int, tuple[int, int, int]] = {}   # mission -> (old, new, steps_held)
        self._parked_seen: set[tuple[int, int]] = set()

    @property
    def bindings(self) -> dict[int, int]:
        return dict(self._bindings)

    @property
    def active(self) -> bool:
        return bool(self._bindings)

    def _now(self, cur) -> dict[int, int]:
        by = cur.by_id()
        return {m: by[m].total_clear for m in self._bindings if m in by}

    def observe(self, snap: ObserverSnapshot, *, sim_window: bool = False) -> MissionStep:
        if not isinstance(snap, ObserverSnapshot):
            raise ValueError("snapshot must be an ObserverSnapshot")
        if not self.active:
            return MissionStep(skipped="inactive")
        if not is_fresh(snap):
            return MissionStep(skipped="stale_block")
        cur = block_from_snapshot(snap)
        if cur is None or not cur.known:
            self._prev = None
            self._held.clear()
            return MissionStep(skipped="untrusted_current")
        prev, self._prev = self._prev, snap
        res = diff_mission_state(prev, snap)
        if res.skipped:
            self._prev = None if res.skipped == "untrusted_current" else prev
            return MissionStep(skipped=res.skipped)
        now = self._now(cur)
        if not self._bound:
            # Bind at the first strictly qualified step (not the tolerant sim/transition step).
            if not res.mode_qualified or res.tolerant or cur.incomplete or cur.truncated:
                return MissionStep(action=res.action, reason=res.reason, transitions=res.transitions)
            self._bound = True
            parked = self._parked_increases(now) if self._base is not None else ()
            return MissionStep(action=res.action, reason=res.reason, transitions=res.transitions,
                               parked=self._quarantine(parked), baseline=self._merge_baseline(now), bound_now=True)
        accepted: list[tuple[int, int]] = []
        held_new: list[int] = []
        repeats = 0
        parked: tuple = ()
        base = self._base or {}
        if res.action == LOG and res.reason == "ok":
            cands: dict[int, tuple[int, int]] = {m: (0, now[m]) for m in first_clears(res)
                                                 if m in self._bindings and m in now}
            for m, (old, new, _) in list(self._held.items()):
                if now.get(m, 0) >= 1:
                    cands.setdefault(m, (old, now[m]))
            self._held.clear()
            for m, (old, new) in sorted(cands.items()):
                if base.get(m, 0) >= 1:            # high-water already >= 1: reload restore / repeat
                    continue
                loc = self._bindings[m]
                detail = json.dumps({"boot_id": snap.boot_id, "sequence": snap.sequence, "old": old,
                                     "new": new}, sort_keys=True, separators=(",", ":"))
                if self._journal.accept_event_and_mark_pending(mission_event_key(self._scope, m), loc,
                                                              detail=detail):
                    accepted.append((m, loc))
                else:
                    repeats += 1
        else:
            incr = self._parked_increases(now)
            hold_ok = ((sim_window or bool(self._held)) and res.reason == "not_mode_qualified" and not res.discontinuity
                       and not res.bulk and not cur.incomplete and not cur.truncated)
            if hold_ok:
                for m, old, new in incr:
                    if m not in self._held:
                        self._held[m] = (old, new, 0)
                        held_new.append(m)
                for m, (old, new, n) in list(self._held.items()):
                    if n + 1 >= HOLD_STEPS:
                        del self._held[m]
                        parked += self._quarantine([(m, old, new)])
                    else:
                        self._held[m] = (old, new, n + 1)
            else:
                rows = incr + [(m, o, n) for m, (o, n, _) in self._held.items()
                               if m not in {i[0] for i in incr}]
                self._held.clear()
                parked += self._quarantine(rows)
        return MissionStep(action=res.action, reason=res.reason, transitions=res.transitions,
                           accepted=tuple(accepted), repeats=repeats, parked=parked,
                           held=tuple(held_new),
                           baseline=self._merge_baseline({m: n for m, n in now.items() if m not in self._held}))

    def _merge_baseline(self, now: Mapping[int, int]) -> Optional[dict]:
        """High-water merge; the new baseline to persist, or None when unchanged."""
        new = dict(self._base or {})
        for m, n in now.items():
            new[m] = max(new.get(m, 0), n)
        changed = new != self._base
        self._base = new
        return dict(new) if changed else None

    def _parked_increases(self, now: Mapping[int, int]) -> list[tuple[int, int, int]]:
        base = self._base or {}
        return [(m, base[m], n) for m, n in sorted(now.items()) if m in base and n > base[m]]

    def _quarantine(self, rows: Any) -> tuple:
        out = []
        for m, old, new in rows:
            if (m, new) in self._parked_seen:
                continue
            self._parked_seen.add((m, new))
            self._journal.quarantine(PARK_KIND, json.dumps(
                {"schema": PARK_KIND, "scope": self._scope, "mission_id": m, "old": old, "new": new,
                 "ap_location_id": self._bindings.get(m)}, sort_keys=True, separators=(",", ":")))
            out.append((m, old, new))
        return tuple(out)
