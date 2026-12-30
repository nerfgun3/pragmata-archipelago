"""Check source for ``enhance_level`` locations (ability, hacking-node, Suit and Hacking levels).

Same rules as :mod:`bridge.weapon_level_check_source`, with the observer ``enhance_levels`` block (raw ``_Level``;
displayed level = raw + 1) read through :func:`bridge.enhance_levels.diff_enhance_levels`:

* A persistent per-(seed, slot) baseline holds the highest raw level seen per bound perk (never lowered). It is
  taken at the first strictly mode-qualified fresh step, so levels already reached are never sent; with a resumed
  baseline, crossings made offline are parked once.
* A bound ``(perk_id, level)`` is accepted (kind :data:`KIND`, idempotent) on a LOG step whose increase crosses
  ``level`` (old < level <= new) while the high-water is below it. A same-boot step with a readable inventory on
  both sides and no discontinuity or bulk counts as LOG (a level transition).
* A PARK step never sends; a bound crossing seen there is quarantined once (:data:`PARK_KIND`) and the baseline
  moves on. A title reload parks, and the restore never exceeds the high-water.
* :meth:`EnhanceLevelCheckSource.reset_pair` (training-sim enter and exit) drops the previous snapshot, so a change
  across the sim window parks.

Bindings come from the catalog file itself (:func:`enhance_level_bindings`): it is re-read, its sha256 must equal
``catalog.sha256`` and every ``enhance_level`` row is strictly validated. Never grants anything.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
from pathlib import Path
from typing import Any, Mapping, Optional

from .catalog import Catalog, SlotAgreement
from .enhance_levels import LOG, block_from_snapshot, diff_enhance_levels, is_fresh
from .ipc import ObserverSnapshot
from .journal import Journal
from .stage_item_check_source import slot_scope
from .snapshot_checks import inventory_is_readable, is_same_boot_step, is_strict_int

__all__ = ["KIND", "PARK_KIND", "METHOD", "MAX_LEVEL", "EnhanceBindingError", "enhance_level_bindings",
           "enhance_event_key", "EnhanceStep", "EnhanceLevelCheckSource"]

KIND = "pragmata.enhance_level/1"
PARK_KIND = "pragmata.enhance_level_park/1"
METHOD = "enhance_level"
MAX_LEVEL = 1000
MAX_CATALOG_BYTES = 16 * 1024 * 1024
_DET_KEYS = frozenset({"implemented", "method", "perk_id", "level"})


class EnhanceBindingError(ValueError):
    """The catalog's ``enhance_level`` rows are invalid or the file changed since it was loaded."""


def enhance_level_bindings(catalog: Catalog) -> dict[tuple[int, int], int]:
    """``(perk_id, raw level) -> AP location id`` for implemented ``enhance_level`` rows (fail closed)."""
    if not isinstance(catalog, Catalog):
        raise EnhanceBindingError("a loaded Catalog is required")
    path = Path(catalog.source_path)
    try:
        with open(path, "rb") as fh:
            data = fh.read(MAX_CATALOG_BYTES + 1)
    except OSError as exc:
        raise EnhanceBindingError(f"catalog file unreadable: {exc}") from None
    if len(data) > MAX_CATALOG_BYTES or hashlib.sha256(data).hexdigest() != catalog.sha256:
        raise EnhanceBindingError("catalog file changed since it was loaded (sha256 mismatch)")
    try:
        rows = json.loads(data.decode("utf-8"))["locations"]
    except (ValueError, KeyError, TypeError):
        raise EnhanceBindingError("catalog file is not a catalog") from None
    out: dict[tuple[int, int], int] = {}
    for idx, row in enumerate(rows):
        det = row.get("detection") if isinstance(row, dict) else None
        if not isinstance(det, dict) or det.get("method") != METHOD:
            continue
        where = f"locations[{idx}].detection"
        if set(det) != _DET_KEYS or not isinstance(det["implemented"], bool):
            raise EnhanceBindingError(f"{where}: enhance_level must have exactly {sorted(_DET_KEYS)}")
        perk, level = det["perk_id"], det["level"]
        if not is_strict_int(perk) or not 0 <= perk <= 0xFFFFFFFF:
            raise EnhanceBindingError(f"{where}: perk_id must be an int in [0, 2**32-1]")
        if not is_strict_int(level) or not 1 <= level <= MAX_LEVEL:
            raise EnhanceBindingError(f"{where}: level must be an int in [1, {MAX_LEVEL}]")
        ap = row.get("ap_code")
        if not catalog.is_known_location(ap):
            raise EnhanceBindingError(f"{where}: ap_code is not a catalog location")
        if not det["implemented"]:
            continue
        if (perk, level) in out:
            raise EnhanceBindingError(f"{where}: duplicate enhance_level (perk_id, level)")
        out[(perk, level)] = ap
    return out


def enhance_event_key(scope: str, perk_id: int, level: int) -> str:
    return json.dumps({"domain": KIND, "scope": scope, "perk_id": perk_id, "level": level},
                      sort_keys=True, separators=(",", ":"))


@dataclasses.dataclass(frozen=True)
class EnhanceStep:
    skipped: Optional[str] = None
    action: str = ""
    reason: str = ""
    increases: tuple = ()            # bridge.enhance_levels.LevelChange (every perk, bound or not)
    accepted: tuple = ()             # (perk_id, level, ap_location_id)
    repeats: int = 0
    parked: tuple = ()               # (perk_id, level, ap_location_id) crossings parked, never sent
    baseline: Optional[dict] = None
    bound_now: bool = False


class EnhanceLevelCheckSource:
    def __init__(self, journal: Journal, catalog: Catalog, slot: SlotAgreement, *,
                 seed: str, slot_name: str, baseline: Optional[Mapping[int, int]] = None) -> None:
        identity = journal.get_identity()
        if identity is None or identity.seed != seed or identity.slot != slot_name:
            raise ValueError("journal identity does not match this seed/slot")
        if slot.catalog_sha256 != catalog.sha256:
            raise ValueError("slot agreement was validated against a different catalog")
        self._journal = journal
        self._scope = slot_scope(seed, slot_name)
        self._bindings = {k: loc for k, loc in enhance_level_bindings(catalog).items()
                          if loc in slot.location_ids}
        self._perks = {p for p, _ in self._bindings}
        self._base: Optional[dict[int, int]] = dict(baseline) if baseline is not None else None
        self._prev: Optional[ObserverSnapshot] = None
        self._bound = False
        self._parked_seen: set[tuple[int, int]] = set()

    @property
    def bindings(self) -> dict[tuple[int, int], int]:
        return dict(self._bindings)

    @property
    def perks(self) -> frozenset[int]:
        return frozenset(self._perks)

    @property
    def active(self) -> bool:
        return bool(self._bindings)

    def reset_pair(self) -> None:
        """Training-sim boundary: the pre/post-sim pair is not a continuous observation."""
        self._prev = None

    def observe(self, snap: ObserverSnapshot) -> EnhanceStep:
        if not isinstance(snap, ObserverSnapshot):
            raise ValueError("snapshot must be an ObserverSnapshot")
        if not self.active:
            return EnhanceStep(skipped="inactive")
        if not is_fresh(snap):
            return EnhanceStep(skipped="stale_block")
        cur = block_from_snapshot(snap)
        if cur is None or not cur.known:
            self._prev = None
            return EnhanceStep(skipped="untrusted_current")
        prev, self._prev = self._prev, snap
        res = diff_enhance_levels(prev, snap)
        if res.skipped:
            self._prev = None if res.skipped == "untrusted_current" else prev
            return EnhanceStep(skipped=res.skipped)
        now = {p.perk_id: p.level for p in cur.perks if p.perk_id in self._perks}
        tolerant = (not res.mode_qualified and not res.discontinuity and not res.bulk and prev is not None
                    and is_same_boot_step(prev, snap) and inventory_is_readable(prev.raw)
                    and inventory_is_readable(snap.raw))
        if not self._bound:
            if not res.mode_qualified:                 # bind only on a strictly qualified step
                return EnhanceStep(action=res.action, reason=res.reason, increases=res.increases)
            self._bound = True
            parked = self._levels_reached(now) if self._base is not None else ()
            return EnhanceStep(action=res.action, reason=res.reason, increases=res.increases,
                               parked=self._quarantine(parked), baseline=self._merge_baseline(now), bound_now=True)
        base = dict(self._base or {})
        accepted: list[tuple[int, int, int]] = []
        repeats = 0
        parked: tuple = ()
        if res.action == LOG or tolerant:
            for inc in res.increases:
                for (p, lv), loc in sorted(self._bindings.items()):
                    if p != inc.perk_id or not inc.old < lv <= inc.new or base.get(p, 0) >= lv:
                        continue
                    detail = json.dumps({"boot_id": snap.boot_id, "sequence": snap.sequence,
                                         "old": inc.old, "new": inc.new}, sort_keys=True, separators=(",", ":"))
                    if self._journal.accept_event_and_mark_pending(
                            enhance_event_key(self._scope, p, lv), loc, detail=detail):
                        accepted.append((p, lv, loc))
                    else:
                        repeats += 1
        else:
            parked = self._quarantine(self._levels_reached(now))
        return EnhanceStep(action="LOG" if tolerant else res.action, reason="ok" if tolerant else res.reason,
                           increases=res.increases, accepted=tuple(accepted), repeats=repeats, parked=parked,
                           baseline=self._merge_baseline(now))

    def _levels_reached(self, now: Mapping[int, int]) -> list[tuple[int, int, int]]:
        baseline = self._base or {}
        return [(perk, lv, loc) for (perk, lv), loc in sorted(self._bindings.items())
                if perk in now and baseline.get(perk, 0) < lv <= now[perk]]

    def _merge_baseline(self, now: Mapping[int, int]) -> Optional[dict]:
        new = dict(self._base or {})
        for p, lv in now.items():
            new[p] = max(new.get(p, 0), lv)
        changed = new != self._base
        self._base = new
        return dict(new) if changed else None

    def _quarantine(self, rows: Any) -> tuple:
        out = []
        for p, lv, loc in rows:
            if (p, lv) in self._parked_seen:
                continue
            self._parked_seen.add((p, lv))
            self._journal.quarantine(PARK_KIND, json.dumps(
                {"schema": PARK_KIND, "scope": self._scope, "perk_id": p, "level": lv,
                 "ap_location_id": loc}, sort_keys=True, separators=(",", ":")))
            out.append((p, lv, loc))
        return tuple(out)
