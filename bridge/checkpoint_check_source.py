"""Check source for ``checkpoint_released`` locations.

Reads the observer ``checkpoints`` block through the strict parser in :mod:`bridge.checkpoints`, with the same
rules as :mod:`bridge.mission_check_source`:

* The baseline is the union of every released id ever seen (persisted ``checkpoint_baseline.json``), taken at the
  first strictly mode-qualified step, so ids released at bind are never sent.
* A bound id newly in ``released`` on a mode-qualified or transition-tolerant step (same boot, readable inventory
  on both sides), with no discontinuity (an id vanished) and no bulk (> 3 new ids), is accepted (kind
  :data:`KIND`, idempotent per scope and id).
* Otherwise the step PARKs: bound new ids are quarantined once (:data:`PARK_KIND`) and the baseline moves on.
"""

from __future__ import annotations

import dataclasses
import json
from typing import Any, Mapping, Optional

from .checkpoints import BLOCK_KEY, SCHEMA, block_from_snapshot
from .catalog import Catalog, SlotAgreement
from .ipc import ObserverSnapshot
from .journal import Journal
from .mission_state import is_qualified_step
from .snapshot_checks import inventory_is_readable, is_same_boot_step
from .stage_item_check_source import slot_scope

__all__ = ["KIND", "PARK_KIND", "SCHEMA", "BLOCK_KEY", "checkpoint_event_key", "CheckpointStep",
           "CheckpointCheckSource", "released_from_snapshot"]

KIND = "pragmata.checkpoint_released/1"
PARK_KIND = "pragmata.checkpoint_released_park/1"
MAX_NEW = 3


def checkpoint_event_key(scope: str, checkpoint_id: int) -> str:
    return json.dumps({"domain": KIND, "scope": scope, "checkpoint_id": checkpoint_id},
                      sort_keys=True, separators=(",", ":"))


def released_from_snapshot(snap: Optional[ObserverSnapshot]) -> Optional[frozenset]:
    """Released ids of a fresh, known block (parsed by :mod:`bridge.checkpoints`); None otherwise."""
    block = block_from_snapshot(snap)
    if block is None or not block.known or block.read_sequence != snap.sequence:
        return None
    return frozenset(block.released)


@dataclasses.dataclass(frozen=True)
class CheckpointStep:
    skipped: Optional[str] = None
    action: str = ""
    reason: str = ""
    new_ids: tuple = ()
    accepted: tuple = ()             # (checkpoint_id, ap_location_id)
    repeats: int = 0
    parked: tuple = ()               # (checkpoint_id, ap_location_id)
    baseline: Optional[dict] = None
    bound_now: bool = False


class CheckpointCheckSource:
    def __init__(self, journal: Journal, catalog: Catalog, slot: SlotAgreement, *,
                 seed: str, slot_name: str, baseline: Optional[Mapping[int, int]] = None) -> None:
        identity = journal.get_identity()
        if identity is None or identity.seed != seed or identity.slot != slot_name:
            raise ValueError("journal identity does not match this seed/slot")
        if slot.catalog_sha256 != catalog.sha256:
            raise ValueError("slot agreement was validated against a different catalog")
        self._journal = journal
        self._scope = slot_scope(seed, slot_name)
        self._bindings = {c: loc for c, loc in catalog.checkpoint_bindings().items()
                          if loc in slot.location_ids}
        self._base: Optional[set] = set(baseline) if baseline is not None else None
        self._prev: Optional[ObserverSnapshot] = None
        self._prev_set: Optional[frozenset] = None
        self._bound = False
        self._parked_seen: set[int] = set()

    @property
    def bindings(self) -> dict[int, int]:
        return dict(self._bindings)

    @property
    def active(self) -> bool:
        return bool(self._bindings)

    def observe(self, snap: ObserverSnapshot) -> CheckpointStep:
        if not isinstance(snap, ObserverSnapshot):
            raise ValueError("snapshot must be an ObserverSnapshot")
        if not self.active:
            return CheckpointStep(skipped="inactive")
        if not isinstance(snap.raw, dict) or snap.raw.get(BLOCK_KEY) is None:
            return CheckpointStep(skipped="no_block")
        cur = released_from_snapshot(snap)
        if cur is None:
            block = block_from_snapshot(snap)
            if block is not None and block.known and block.read_sequence != snap.sequence:
                return CheckpointStep(skipped="stale_block")
            self._prev = self._prev_set = None
            return CheckpointStep(skipped="untrusted_current")
        prev, prev_set = self._prev, self._prev_set
        self._prev, self._prev_set = snap, cur
        if prev is None or prev_set is None:
            return CheckpointStep(action="PARK", reason="not_mode_qualified")
        qualified = is_qualified_step(prev, snap)
        tolerant = (not qualified and is_same_boot_step(prev, snap) and inventory_is_readable(prev.raw)
                    and inventory_is_readable(snap.raw))
        new = tuple(sorted(cur - prev_set))
        discontinuity = bool(prev_set - cur)
        bulk = len(new) > MAX_NEW
        ok = (qualified or tolerant) and not discontinuity and not bulk
        reason = "ok" if ok else ("not_mode_qualified" if not (qualified or tolerant) else
                                  "state_discontinuity" if discontinuity else "bulk_change")
        now_bound = cur & set(self._bindings)
        if not self._bound:
            if not qualified:
                return CheckpointStep(action="LOG" if ok else "PARK", reason=reason, new_ids=new)
            self._bound = True
            parked = ()
            if self._base is not None:
                parked = self._quarantine(sorted(now_bound - self._base))
            return CheckpointStep(action="LOG" if ok else "PARK", reason=reason, new_ids=new, parked=parked,
                                  baseline=self._merge_baseline(cur), bound_now=True)
        accepted: list[tuple[int, int]] = []
        repeats = 0
        parked: tuple = ()
        base = self._base or set()
        if ok:
            for c in new:
                loc = self._bindings.get(c)
                if loc is None or c in base:
                    continue
                detail = json.dumps({"boot_id": snap.boot_id, "sequence": snap.sequence},
                                    sort_keys=True, separators=(",", ":"))
                if self._journal.accept_event_and_mark_pending(checkpoint_event_key(self._scope, c), loc,
                                                              detail=detail):
                    accepted.append((c, loc))
                else:
                    repeats += 1
        else:
            parked = self._quarantine(sorted(now_bound - base))
        return CheckpointStep(action="LOG" if ok else "PARK", reason=reason, new_ids=new,
                              accepted=tuple(accepted), repeats=repeats, parked=parked,
                              baseline=self._merge_baseline(cur))

    def _merge_baseline(self, cur: frozenset) -> Optional[dict]:
        old = set(self._base) if self._base is not None else None
        merged = (self._base or set()) | (set(cur) & set(self._bindings))
        self._base = merged
        return {c: 1 for c in sorted(merged)} if merged != old else None

    def _quarantine(self, ids: Any) -> tuple:
        out = []
        for c in ids:
            if c in self._parked_seen:
                continue
            self._parked_seen.add(c)
            loc = self._bindings.get(c)
            self._journal.quarantine(PARK_KIND, json.dumps(
                {"schema": PARK_KIND, "scope": self._scope, "checkpoint_id": c, "ap_location_id": loc},
                sort_keys=True, separators=(",", ":")))
            out.append((c, loc))
        return tuple(out)
