"""Weapon racks and hacking nodes of the runner session: pickup observation, markers and placeholders."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Optional

from bridge.grant_mapping import rack_placeholder_item_id, rack_placeholder_receipt_index
from bridge.ipc import ObserverSnapshot
from bridge.weapon_pickup_check_source import ACCEPT as WR_ACCEPT
from bridge.weapon_pickups import weapon_pickups_from_observer, WeaponPickupBlockError
from live_runner.constants import WR_BASE_NAME, WR_BASE_SCHEMA, WR_SETTLED_NAME, WR_SETTLED_SCHEMA


class RacksMixin:
    def _observe_weapon_racks(self, raw: dict, snap: ObserverSnapshot, *, in_sim: bool) -> None:
        """Observe weapon world pickups (rack ``rack_get`` events).

        An absent block is counted; a malformed block is counted and logged once per distinct reason."""
        src = self._wr
        if src is None:
            return
        try:
            block = weapon_pickups_from_observer(raw)
        except WeaponPickupBlockError as exc:
            self.counters["wr_block_invalid"] += 1
            reason = str(exc)[:200]
            if reason != self._wr_bad:
                self._wr_bad = reason
                self.log("weapon_rack_block_invalid", reason=reason, sequence=snap.sequence)
            return
        if block is None:
            self.counters["wr_no_block"] += 1
            return
        src.check_on_inspect = self.rack_check_on_inspect
        step = src.observe(block, in_sim=in_sim)
        if step.baseline_changed:
            self._wr_base = src.baseline
            self._commit_json(WR_BASE_NAME, WR_BASE_SCHEMA, self._wr_base)
            self.log("weapon_rack_baseline", next_wseq=step.next_wseq, boot_id=step.boot_id)
        if step.ignored:
            self.counters["wr_ignored_" + step.ignored] += 1
            return
        if step.stale:
            return
        self.counters["wr_steps"] += 1
        self.counters["wr_gap_steps"] += step.gap
        for k in ("baseline", "accept_new", "already_checked", "ignored", "log_only", "quarantine_new"):
            self.counters["wr_" + k] += step.counts.get(k, 0)
        skipped_dec = [x for x in block.rack_suppress if x.skipped]
        replaced_dec = [x for x in block.rack_suppress if not x.skipped and x.replaced_with is not None]
        for d in step.decisions:
            self.log("weapon_rack", wseq=d.wseq, kind=d.kind, weapon_id=d.weapon_id, outcome=d.outcome,
                     reason=d.reason, ap_location_id=d.location_id, match=d.match, distance=d.distance,
                     sequence=snap.sequence)
            # Inspect mode: the take after an inspect-sent check is already checked, but a suppressed take still
            # gets its placeholder.
            if d.location_id is not None and d.kind in ("rack_get", "rack_inspect"):
                if d.outcome == WR_ACCEPT:
                    self.__dict__.setdefault("_rs_new_t", {})[d.location_id] = time.monotonic()   # grace period
                    self.__dict__.setdefault("_rs_new_load", {})[d.location_id] = self.__dict__.get("_load_n", 0)
                elif d.outcome == "already_checked":
                    _acn = getattr(self, "_already_checked_notice", None)
                    if _acn is not None:
                        _acn(d.location_id, getattr(snap, "boot_id", None), d.kind)
            take_after_inspect = (self.rack_check_on_inspect and d.kind == "rack_get" and d.location_id is not None
                                  and d.outcome == "already_checked")
            if take_after_inspect:
                self._rack_placeholder(d.location_id, d.wseq,
                                       suppressed=self._rack_take_suppressed(skipped_dec, d.weapon_id))
            elif d.outcome == WR_ACCEPT and d.location_id is not None and d.kind == "rack_inspect":
                released = self._echo_world_release([d.location_id], "weapon_rack_inspect", wseq=d.wseq)
                if released:
                    self.counters["wr_echo_released"] += len(released)
                    self.log("weapon_rack_echo_release", location_ids=released, wseq=d.wseq)
            elif d.outcome == WR_ACCEPT and d.location_id is not None:
                # An AP copy's 0x80 flip may have left this location echo-quarantined or held; the rack take is
                # independent evidence that releases it. Only a skipped take gets a placeholder, not a replaced one.
                self._rack_placeholder(d.location_id, d.wseq,
                                       suppressed=self._rack_take_suppressed(skipped_dec, d.weapon_id))
                replaced_with = self._rack_take_replaced(replaced_dec, d.weapon_id)
                if replaced_with is not None:
                    self.counters["wr_replaced"] += 1
                    self.log("weapon_rack_replaced", location_id=d.location_id, wseq=d.wseq,
                             weapon_id=d.weapon_id, replaced_with=replaced_with)
                released = self._echo_world_release([d.location_id], "weapon_rack_take", wseq=d.wseq)
                if released:
                    self.counters["wr_echo_released"] += len(released)
                    self.log("weapon_rack_echo_release", location_ids=released, wseq=d.wseq)
        if step.settled_changed:
            self._wr_settled = src.settled
            self._commit_json(WR_SETTLED_NAME, WR_SETTLED_SCHEMA, self._wr_settled)
        self.write_rack_markers()

    def pending_rack_weapon_ids(self) -> list:
        """Return the sorted uint32 ids of rack weapons whose enabled 'Weapon Acquired' location has no check yet."""
        src = self._wr
        if src is None:
            return []
        return sorted(w for w, b in src.bindings.items() if self.journal.check_state(b.ap_code) is None)

    def write_rack_markers(self) -> None:
        """With --rack-markers, atomically write <data-root>/pragmata_ap/rack_markers.json when the pending set
        changed. Best effort: never affects checks or grants."""
        root = self.rack_markers_root
        if not root or self._wr is None:
            return
        ids = self.pending_rack_weapon_ids()
        if ids == self._rack_markers_last:
            return
        try:
            d = Path(root) / "pragmata_ap"
            d.mkdir(parents=True, exist_ok=True)
            final = d / "rack_markers.json"
            tmp = d / "rack_markers.json.tmp"
            tmp.write_text(json.dumps({"schema": "pragmata.rack_markers/1", "pending_weapon_ids": ids},
                                      sort_keys=True), encoding="utf-8")
            os.replace(tmp, final)
            self._rack_markers_last = ids
            self.counters["rack_markers_written"] += 1
        except Exception as exc:  # noqa: BLE001
            self.counters["rack_markers_failed"] += 1
            self.log("rack_markers_failed", error=type(exc).__name__)

    def pending_node_perk_ids(self) -> list:
        """Return the sorted perk ids of node pickups whose 'Hacking Node Acquired' location has no check yet.

        Empty unless vanilla_rewards is 'suppress'."""
        if self.slot is None or self.slot.vanilla_rewards != "suppress":
            return []
        return sorted({c["perk_id"] for c in self._suppress_static()["containers"]
                       if type(c.get("perk_id")) is int and self.journal.check_state(c["ap"]) is None})

    def write_node_markers(self) -> None:
        """Atomically write <data-root>/pragmata_ap/node_markers.json for reward_gate.lua when the pending set changed.

        The gate draws markers only while that file is fresh. Best effort: never affects checks or grants."""
        root = self.suppress_keys_root
        if not root or self.slot is None:
            return
        try:
            ids = self.pending_node_perk_ids()
            if ids == self._node_markers_last:
                return
            d = Path(root) / "pragmata_ap"
            d.mkdir(parents=True, exist_ok=True)
            tmp = d / "node_markers.json.tmp"
            tmp.write_text(json.dumps({"schema": "pragmata.node_markers/1", "pending_node_perk_ids": ids},
                                      sort_keys=True), encoding="utf-8")
            os.replace(tmp, d / "node_markers.json")
            self._node_markers_last = ids
            self.counters["node_markers_written"] += 1
        except Exception as exc:  # noqa: BLE001
            self.counters["node_markers_failed"] += 1
            self.log("node_markers_failed", error=type(exc).__name__)

    def _rack_take_suppressed(self, skipped_dec: list, weapon_id: Optional[int]) -> bool:
        """True if an unconsumed rack_suppress decision with skipped=true exists for this weapon (one take each)."""
        used = self.__dict__.setdefault("_rs_used", set())
        for x in skipped_dec:
            key = (x.weapon_id, x.game_timestamp)
            if x.weapon_id == weapon_id and key not in used:
                used.add(key)
                return True
        return False

    def _rack_take_replaced(self, replaced_dec: list, weapon_id: Optional[int]) -> Optional[int]:
        """Return the replacement weapon id of an unconsumed reason=replaced decision for this weapon, else None.

        Consumed once, like _rack_take_suppressed. Used for logging only."""
        used = self.__dict__.setdefault("_rr_used", set())
        for x in replaced_dec:
            key = (x.weapon_id, x.game_timestamp)
            if x.weapon_id == weapon_id and key not in used:
                used.add(key)
                return x.replaced_with
        return None

    def _rack_placeholder(self, location_id: int, wseq: int, suppressed: bool = False) -> None:
        """Record one synthetic Lunafilament receipt per suppressed-rack check location.

        The journal index is derived from the location id, so it is idempotent across reloads.
        Off unless ``rack_placeholder_qty`` is above 0."""
        qty = self.rack_placeholder_qty
        if qty <= 0:
            return
        if not suppressed:                                # only a take logged as skipped=true gets a placeholder
            self.counters["wr_placeholder_unsuppressed"] += 1
            return
        try:
            idx = rack_placeholder_receipt_index(location_id)
            item_id = rack_placeholder_item_id(qty)
            new = self.journal.record_receipt(idx, item_id, location_id, 0, 0)
        except Exception as exc:                          # fail closed: the check itself is unaffected
            self.counters["wr_placeholder_error"] += 1
            self.log("weapon_rack_placeholder_error", location_id=location_id, wseq=wseq, error=str(exc)[:200])
            return
        self.counters["wr_placeholder_new" if new else "wr_placeholder_dup"] += 1
        self.log("weapon_rack_placeholder", location_id=location_id, wseq=wseq, receipt_idx=idx,
                 quantity=qty, new=new)
