"""Check source for ``weapon_level`` locations (weapon upgrade levels).

State-based like :mod:`bridge.mission_check_source`, with the observer ``weapon_levels`` block read through
:func:`bridge.weapon_levels.diff_weapon_levels`:

* A persistent per-(seed, slot) baseline holds the highest level seen per bound weapon (never lowered). It is taken
  at the first strictly mode-qualified fresh step, so levels already reached are never sent.
* A bound ``(weapon_id, level)`` is accepted (kind :data:`KIND`, idempotent) on a LOG step whose increase crosses
  ``level`` (old < level <= new) while the high-water mark is below it. A same-boot step with a readable inventory
  and no discontinuity or bulk change counts as LOG (a level transition).
* A PARK step never sends; a bound crossing seen there is quarantined once (:data:`PARK_KIND`) and the baseline
  moves on. A title reload parks on the decrease, and the restore never exceeds the high-water mark.
"""

from __future__ import annotations

import dataclasses
import json
from typing import Any, Mapping, Optional

from .catalog import Catalog, SlotAgreement
from .ipc import ObserverSnapshot
from .journal import Journal
from .snapshot_checks import inventory_is_readable, is_same_boot_step
from .stage_item_check_source import slot_scope
from .weapon_levels import LOG, diff_weapon_levels, parse_snapshot_block

__all__ = ["KIND", "PARK_KIND", "weapon_event_key", "WeaponStep", "WeaponLevelCheckSource"]

KIND = "pragmata.weapon_level/1"
PARK_KIND = "pragmata.weapon_level_park/1"


def weapon_event_key(scope: str, weapon_id: int, level: int) -> str:
    return json.dumps({"domain": KIND, "scope": scope, "weapon_id": weapon_id, "level": level},
                      sort_keys=True, separators=(",", ":"))


@dataclasses.dataclass(frozen=True)
class WeaponStep:
    skipped: Optional[str] = None
    action: str = ""
    reason: str = ""
    increases: tuple = ()
    accepted: tuple = ()             # (weapon_id, level, ap_location_id)
    repeats: int = 0
    parked: tuple = ()               # (weapon_id, level, ap_location_id) crossings parked, never sent
    baseline: Optional[dict] = None
    bound_now: bool = False
    detail: str = ""                 # parse error text for skipped="malformed_block"


class WeaponLevelCheckSource:
    def __init__(self, journal: Journal, catalog: Catalog, slot: SlotAgreement, *,
                 seed: str, slot_name: str, baseline: Optional[Mapping[int, int]] = None) -> None:
        identity = journal.get_identity()
        if identity is None or identity.seed != seed or identity.slot != slot_name:
            raise ValueError("journal identity does not match this seed/slot")
        if slot.catalog_sha256 != catalog.sha256:
            raise ValueError("slot agreement was validated against a different catalog")
        self._journal = journal
        self._scope = slot_scope(seed, slot_name)
        self._bindings = {k: loc for k, loc in catalog.weapon_level_bindings().items()
                          if loc in slot.location_ids}
        self._weapons = {w for w, _ in self._bindings}
        self._base: Optional[dict[int, int]] = dict(baseline) if baseline is not None else None
        self._prev: Optional[ObserverSnapshot] = None
        self._bound = False
        self._parked_seen: set[tuple[int, int]] = set()

    @property
    def bindings(self) -> dict[tuple[int, int], int]:
        return dict(self._bindings)

    @property
    def active(self) -> bool:
        return bool(self._bindings)

    def observe(self, snap: ObserverSnapshot) -> WeaponStep:
        if not isinstance(snap, ObserverSnapshot):
            raise ValueError("snapshot must be an ObserverSnapshot")
        if not self.active:
            return WeaponStep(skipped="inactive")
        cur, parse_error = parse_snapshot_block(snap)
        if parse_error is not None:
            return WeaponStep(skipped="malformed_block", detail=parse_error)
        if cur is None or cur.read_sequence != snap.sequence:
            return WeaponStep(skipped="stale_block")
        if not cur.known:
            self._prev = None
            return WeaponStep(skipped="untrusted_current")
        prev, self._prev = self._prev, snap
        res = diff_weapon_levels(prev, snap)
        if res.skipped:
            self._prev = None if res.skipped == "untrusted_current" else prev
            return WeaponStep(skipped=res.skipped)
        now = {w.weapon_id: w.level for w in cur.weapons if w.weapon_id in self._weapons}
        tolerant = (not res.mode_qualified and not res.discontinuity and not res.bulk and prev is not None
                    and is_same_boot_step(prev, snap) and inventory_is_readable(prev.raw)
                    and inventory_is_readable(snap.raw))
        if not self._bound:
            if not res.mode_qualified:                 # Bind only on a strictly mode-qualified step.
                return WeaponStep(action=res.action, reason=res.reason, increases=res.increases)
            self._bound = True
            parked = self._levels_reached(now) if self._base is not None else ()
            return WeaponStep(action=res.action, reason=res.reason, increases=res.increases,
                              parked=self._quarantine(parked), baseline=self._merge_baseline(now), bound_now=True)
        base = dict(self._base or {})
        accepted: list[tuple[int, int, int]] = []
        repeats = 0
        parked: tuple = ()
        if res.action == LOG or tolerant:
            for inc in res.increases:
                for (w, lv), loc in sorted(self._bindings.items()):
                    if w != inc.weapon_id or not inc.old < lv <= inc.new or base.get(w, 0) >= lv:
                        continue
                    detail = json.dumps({"boot_id": snap.boot_id, "sequence": snap.sequence,
                                         "old": inc.old, "new": inc.new}, sort_keys=True, separators=(",", ":"))
                    if self._journal.accept_event_and_mark_pending(
                            weapon_event_key(self._scope, w, lv), loc, detail=detail):
                        accepted.append((w, lv, loc))
                    else:
                        repeats += 1
        else:
            parked = self._quarantine(self._levels_reached(now))
        return WeaponStep(action="LOG" if tolerant else res.action, reason="ok" if tolerant else res.reason,
                          increases=res.increases, accepted=tuple(accepted), repeats=repeats, parked=parked,
                          baseline=self._merge_baseline(now))

    def _levels_reached(self, now: Mapping[int, int]) -> list[tuple[int, int, int]]:
        baseline = self._base or {}
        return [(weapon, lv, loc) for (weapon, lv), loc in sorted(self._bindings.items())
                if weapon in now and weapon in baseline and baseline[weapon] < lv <= now[weapon]]

    def _merge_baseline(self, now: Mapping[int, int]) -> Optional[dict]:
        new = dict(self._base or {})
        for w, lv in now.items():
            new[w] = max(new.get(w, 0), lv)
        changed = new != self._base
        self._base = new
        return dict(new) if changed else None

    def _quarantine(self, rows: Any) -> tuple:
        out = []
        for w, lv, loc in rows:
            if (w, lv) in self._parked_seen:
                continue
            self._parked_seen.add((w, lv))
            self._journal.quarantine(PARK_KIND, json.dumps(
                {"schema": PARK_KIND, "scope": self._scope, "weapon_id": w, "level": lv,
                 "ap_location_id": loc}, sort_keys=True, separators=(",", ":")))
            out.append((w, lv, loc))
        return tuple(out)
