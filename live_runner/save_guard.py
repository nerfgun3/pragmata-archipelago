"""Wrong-save guard of the runner session: save-observer polling, fingerprint and lineage checks.

Opt-in through --save-aware and --save-guard."""

from __future__ import annotations

from typing import Any, Optional

from bridge.ipc import ObserverSnapshot
from bridge.native_session_grant import grant_kind_of, KIND_KEY_ITEM, KIND_MOD, KIND_PERK_UNLOCK, KIND_WEAPON
from bridge.save_observer import (
    build_fingerprint, classify_fingerprint, lineage_status, manual_slot_after, parse_save_observer,
    SaveObserverError,
)
from bridge.state_units import ANY_MASK, parse_state_units, StateUnitsError
from live_runner.constants import (
    SAVE_BOOT_DEAD_SECONDS, SAVE_GUARD_LINEAGE_EXTRA_POLLS, SAVE_GUARD_SETTLE_POLLS, SAVE_GUARD_SYSTEM_WINDOW,
)


class SaveGuardMixin:
    def _observe_save(self, raw: dict, snap: ObserverSnapshot) -> None:
        """Poll the save observer block: record save and load events, run the guard and mark loads."""
        try:
            blk = parse_save_observer(raw)
        except SaveObserverError as exc:
            blk = None
            if not self._save_obs_bad:
                self._save_obs_bad = True
                self.log("save_observer_invalid", error=str(exc)[:200])
        healthy = blk is not None and blk.healthy_for(snap.boot_id)
        if self._save_aware:
            if self._save_boot is not None and self._save_boot != snap.boot_id:
                self._set_boot_complete(self._save_boot, True, "boot_change_seen")
            if snap.boot_id in self._save_complete:      # the boot is alive again, so its log is not final
                self._set_boot_complete(snap.boot_id, False, "fresh_again")
            self._save_boot, self._save_fresh_at = snap.boot_id, self._wg_clock()
            n = self.journal.stamp_delivered_rows(snap.boot_id, tracked=healthy)
            if n:
                self.counters["save_stamped"] += n
            if healthy:
                # One stream in game-time order, a load before a save of the same second: the post-load
                # autosave must be snapshotted after the load rolled the state back.
                merged = sorted([("save", e) for e in blk.saves] + [("load", e) for e in blk.loads],
                                key=lambda ke: (ke[1].time, 0 if ke[0] == "load" else 1, ke[1].seq))
                for kind, ev in merged:
                    if (snap.boot_id, kind, ev.seq) in self._save_seen:
                        continue
                    self._save_seen.add((snap.boot_id, kind, ev.seq))
                    if kind == "load":               # the rack 'Already checked' toast needs a load after the check
                        self.__dict__["_load_n"] = self.__dict__.get("_load_n", 0) + 1
                    m = self.journal.record_save_event(snap.boot_id, kind, ev.seq, ev.slot, ev.time,
                                                      mark=self._save_event_marks(kind, ev.slot))
                    if m is not None:
                        self.counters["save_event_" + kind] += 1
                        self.log("save_event", kind=kind, seq=ev.seq, slot=ev.slot, boot_id=snap.boot_id,
                                 marked_saved=m)
        self._observe_tutorial_save(blk, snap)
        if self._save_guard:
            self._guard_poll(raw, snap, blk)
        if not self._save_aware:
            return
        if self._wg_ready_since is None:                 # a load is evaluated only in ready gameplay
            return
        nomark = sum(1 for b, _ in self._guard_nomark if b == snap.boot_id)   # slot-0 loads that were not a reload
        key = (snap.boot_id, blk.load_count - nomark if blk is not None else None)
        if key != self._mark_seen:
            self._mark_seen, self._mark_pending = key, True
        # Marking runs once the load's guard verdict is not a block (at once when the guard is off).
        if self._mark_pending and self._wrong_save is None and not (self._save_guard and self._guard_pending):
            self._mark_pending = False
            self._on_game_load(raw, snap, blk)

    def _set_boot_complete(self, boot: str, complete: bool, reason: str) -> None:
        if isinstance(boot, str) and boot:
            self.journal.set_boot_complete(boot, complete, reason)
            (self._save_complete.add if complete else self._save_complete.discard)(boot)
            self.log("save_boot_complete" if complete else "save_boot_reopened", boot_id=boot, reason=reason)

    def _save_boot_stale(self, boot: str) -> None:
        """If observer.json was unchanged for SAVE_BOOT_DEAD_SECONDS while watching, the boot's save log is final."""
        if (boot == self._save_boot and boot not in self._save_complete and self._save_fresh_at is not None
                and self._wg_clock() - self._save_fresh_at >= SAVE_BOOT_DEAD_SECONDS):
            self._set_boot_complete(boot, True, "observer_stale")

    def _save_event_marks(self, kind: str, slot: Any) -> bool:
        """Per-delivery 'saved' mark, kept for slots whose snapshot is unknown.

        Only a save to a game slot (1 or higher), and only to the loaded one, marks. The authoritative model is the
        journal's per-slot snapshot (record_save_event snapshots every slot, including slot 0, the Auto save)."""
        if kind != "save" or type(slot) is not int or slot < 1:
            return False
        loaded = self._guard_slot
        return not (type(loaded) is int and loaded >= 1 and loaded != slot)

    def _on_game_load(self, raw: dict, snap: ObserverSnapshot, blk: Any) -> None:
        if self._save_aware and self._wrong_save is None:
            # A game-slot load in the same boot rolls the world back to that slot's last Shelter save, so
            # deliveries received since then (not marked saved) are re-delivered.
            lev = blk.last_load_event() if blk is not None else None
            if lev is not None and type(lev.slot) is int and self.journal.load_snapshot_known(snap.boot_id, lev.seq):
                # the loaded slot's snapshot was known at the load: exact rollback
                res = self.journal.apply_slot_rollback(is_weapon=self._receipt_is_weapon,
                                                       redeliver_weapons=self._redeliver_weapons)
            else:                                        # unknown history: fall back to the conservative rule
                roll = float(lev.time) if lev is not None and type(lev.slot) is int and lev.slot >= 1 else None
                res = self.journal.mark_unsaved_for_redelivery(
                    snap.boot_id, is_weapon=self._receipt_is_weapon, redeliver_weapons=self._redeliver_weapons,
                    same_boot_load_time=roll)
            for state, idxs in res.items():
                if idxs:
                    self.counters["save_" + state] += len(idxs)
                    self.log("save_" + state, receipts=idxs, boot_id=snap.boot_id)
            self._handled -= set(res.get("redeliver", ()))

    def _guard_poll(self, raw: dict, snap: ObserverSnapshot, blk: Any) -> None:
        """Evaluate the guard a few ready polls after every load (manual slots and the slot-0 autosave).

        A slot-0 load is classified autosave, system or ambiguous (_classify_slot0_load); system loads are
        ignored, and ambiguous ones are evaluated but never rebind."""
        self._observe_lineage_presence(raw)
        self._maybe_lift_lineage_block(raw, snap, blk)
        if self._wg_ready_since is None:
            self._guard_notready += 1
        ev = blk.last_load_event() if blk is not None else None
        kind = "manual"
        if ev is not None and ev.slot == 0:
            key = (snap.boot_id, ev.seq)
            if key == self._guard_seen:
                kind = self._guard_kind
            elif key in self._guard_nomark:
                kind = "system"                          # classified earlier; the older real load stays
            else:
                kind, why = self._classify_slot0_load(blk, ev)
                self.log("guard_load_classified", slot=0, kind=kind, reason=why, seq=ev.seq, boot_id=snap.boot_id)
                if kind != "autosave":
                    self._guard_nomark.add(key)
            if kind == "system":
                ev, kind = blk.last_game_load(), "manual"
        if ev is not None and (snap.boot_id, ev.seq) != self._guard_seen and (
                ev.slot != 0 or (snap.boot_id, ev.seq) not in self._guard_nomark or kind == "ambiguous"):
            self._guard_seen = (snap.boot_id, ev.seq)
            self._guard_slot, self._guard_kind = ev.slot, (
                "autosave" if ev.slot == 0 and kind != "ambiguous" else kind)
            self._guard_notready = 0
            self._guard_last_load_at = self._wg_clock()
            self._guard_polls = 0
            self._guard_pending = True
            self._guard_load_seq = int(getattr(snap, "sequence", 0) or 0)
        if not self._guard_pending:
            self._maybe_bind_new_game(raw, snap, blk)
            return
        if self._wg_ready_since is None:
            self._guard_polls = 0
            return
        self._guard_polls += 1
        if self._guard_polls < SAVE_GUARD_SETTLE_POLLS:
            return
        if self._guard_polls < SAVE_GUARD_SETTLE_POLLS + SAVE_GUARD_LINEAGE_EXTRA_POLLS:
            stored = self.journal.save_fingerprint()
            lin = self._lineage(raw, snap, set((stored or {}).get("lineage_skip", ())))
            if lin is not None and lin["total"] and len(lin["unknown"]) == lin["total"]:
                return                                   # ownership bits not readable yet: wait
        self._guard_pending = False
        self._save_load_key = self._guard_seen
        self._check_save_fingerprint(raw, snap, blk)

    def _classify_slot0_load(self, blk: Any, ev: Any) -> tuple:
        """Classify a new slot-0 load as ('autosave' | 'system' | 'ambiguous', reason).

        The first load of a boot, or a load after a state reload, is an autosave load. A slot-0 load right after
        another load with no reload seen is system data."""
        if not any(e.seq < ev.seq for e in blk.loads):
            return "autosave", "first_load_of_boot"
        if self._guard_notready > 0:
            return "autosave", f"reload_observed_notready_polls={self._guard_notready}"
        if (self._guard_last_load_at is not None
                and self._wg_clock() - self._guard_last_load_at <= SAVE_GUARD_SYSTEM_WINDOW):
            return "system", "right_after_a_load_without_a_reload"
        return "ambiguous", "no_reload_observed"

    def _check_save_fingerprint(self, raw: dict, snap: ObserverSnapshot, blk: Any) -> None:
        ambiguous = self._guard_kind == "ambiguous"
        stored = self.journal.save_fingerprint()
        fp = build_fingerprint(raw, blk, slot=self._guard_slot)
        if ambiguous and stored is not None:
            fp["slot"] = stored.get("slot")              # an ambiguous load never counts as a slot change or rebind
        if fp["slot"] is None or (ambiguous and stored is None):
            self.log("save_fingerprint_unavailable", boot_id=snap.boot_id, kind=self._guard_kind)
            self.counters["save_fingerprint_unavailable"] += 1
            return
        if stored is None:
            _ms0 = manual_slot_after(None, fp.get("slot"))
            if _ms0 is not None:
                fp["manual_slot"] = _ms0
            lin = self._lineage(raw, snap, set())
            if lin is not None and lin["total"]:
                # New baseline: only unique deliveries verified present now count.
                skip = sorted(lin["unknown"] + [i for i, _ in lin["missing"]])
                if skip:
                    fp["lineage_skip"] = skip
                    self.log("lineage_baseline", skipped_receipts=skip,
                             missing=[self._lineage_label(h) for _, h in lin["missing"]],
                             verified=lin["present"], boot_id=snap.boot_id)
            if self.journal.set_save_fingerprint(fp, boot_id=snap.boot_id):
                self.log("save_fingerprint", verdict="bound", fingerprint=fp)
            self._wrong_save = None
            return
        verdict, why = classify_fingerprint(stored, fp)
        lin = self._lineage(raw, snap, set(stored.get("lineage_skip", ())))
        lineage_only = False
        if lin is not None and lin["missing"]:           # another lineage: never rebind to it
            lineage_only = verdict != "block"            # progress agrees, so the block lifts if they reappear
            verdict = "block"
            why = ["missing_saved:" + ",".join(self._lineage_label(h) for _, h in lin["missing"])] + why
        self.log("save_fingerprint", verdict=verdict, reasons=why, stored=stored, fingerprint=fp, boot_id=snap.boot_id)
        if verdict == "block":
            self._wrong_save = ";".join(why)
            self._wrong_save_lineage_only = lineage_only
            lev = blk.last_load_event() if blk is not None else None
            self._wrong_save_load_seq = getattr(lev, "seq", None)
            self.counters["wrong_save_suspected"] += 1
            self.log("wrong_save_suspected", reasons=why, stored=stored, current=fp, boot_id=snap.boot_id)
            self.journal.quarantine("wrong_save_suspected", f"{self._wrong_save} stored={stored} current={fp}")
            self._toast("Wrong save? AP grants paused (--accept-save-change)")
            return
        self._wrong_save, self._wrong_save_lineage_only = None, False   # the bound save, or a copy of it
        if verdict == "warn_slot":
            self.counters["save_slot_changed"] += 1
            self._toast("save slot changed")
        elif verdict == "ok" and stored.get("slot") != fp.get("slot") and fp.get("slot") is not None \
                and stored.get("slot") is not None:
            self.counters["save_slot_changed"] += 1             # an Auto/manual switch: counted, no toast
        if ambiguous:
            return                                       # evaluated, but the binding never advances
        if verdict == "warn_slot" or fp != {k: stored.get(k) for k in fp}:   # lineage fine: rebind
            keep = {k: (fp[k] if fp[k] is not None else stored.get(k)) for k in fp}
            if stored.get("lineage_skip"):
                keep["lineage_skip"] = stored["lineage_skip"]
            _ms = manual_slot_after(stored, fp.get("slot"))      # Auto and the last manual slot are one lineage
            if _ms is not None:
                keep["manual_slot"] = _ms
            self.journal.set_save_fingerprint(keep, boot_id=snap.boot_id, replace=True, quarantine=False)

    def _lineage_label(self, unit_hash: int) -> str:
        name = self._names.get(unit_hash, (None, None))[0]
        return str(name) if name else str(unit_hash)

    def _saved_unique_units(self, skip: set) -> list:
        """Return [(receipt_idx, unit hash)] of unique deliveries (weapon, key item, perk, mod) marked saved.

        Resources and consumables are never used. Only deliveries persisted by a Shelter save (see
        _save_event_marks) can be missing: a rollback to the last Shelter save is not a wrong save."""
        snap = self.journal.slot_snapshot(self._guard_slot)      # known snapshot of the loaded slot, Auto included
        saved = (set(snap) if snap is not None else
                 {int(t["receipt_idx"]) for t in self.journal.save_tracking_rows()
                  if t["save_state"] == "saved" and type(t.get("save_slot")) is int and t["save_slot"] >= 1})
        out = []
        for r in self.journal.iter_receipts():
            if r.index not in saved or r.index in skip:
                continue
            d = self.descriptor_for_receipt(r)
            rid = getattr(d, "inventory_resource_id", None)
            kind = grant_kind_of(d) if d is not None else None
            if d is not None and type(rid) is int and kind in (KIND_WEAPON, KIND_KEY_ITEM, KIND_PERK_UNLOCK, KIND_MOD):
                # A perk's watched unit is the purchase bit, not the granted bit, so trust it only once it was
                # seen set in this run.
                if kind == KIND_PERK_UNLOCK and rid not in self._lineage_seen_present:
                    continue
                if kind == KIND_WEAPON and r.index in self._unlock_only:   # unlock-only: 0x80 is never set
                    continue
                out.append((r.index, rid))
        return out

    def _observe_lineage_presence(self, raw: dict) -> None:
        """Remember which watched state units were seen with their mask set during this run."""
        try:
            blk = (parse_state_units(raw.get("state_units"))
                   if isinstance(raw, dict) and raw.get("state_units") is not None else None)
        except StateUnitsError:
            return
        if blk is None or not blk.known:
            return
        for h, b in blk.bits_map().items():
            m = self.masks.get(h)
            if m is not None and b and ((b != 0) if m == ANY_MASK else (b & m) != 0):
                self._lineage_seen_present.add(h)

    def _maybe_lift_lineage_block(self, raw: dict, snap: ObserverSnapshot, blk: Any = None) -> None:
        """Lift a block that rests only on missing_saved once a fresh read shows them present again.

        Only for the same load; a later load event never unblocks."""
        if not (self._wrong_save_lineage_only and self._wrong_save is not None) or self._guard_pending:
            return
        lev = blk.last_load_event() if blk is not None else None
        if getattr(lev, "seq", None) != self._wrong_save_load_seq:
            return
        if self._wg_ready_since is None:
            return
        stored = self.journal.save_fingerprint()
        lin = self._lineage(raw, snap, set((stored or {}).get("lineage_skip", ())))
        if lin is None or lin["missing"] or (lin["total"] and len(lin["unknown"]) == lin["total"]):
            return
        self.log("save_guard_lifted", reasons=self._wrong_save, present=lin["present"], boot_id=snap.boot_id)
        self.counters["save_guard_lifted"] += 1
        self._wrong_save, self._wrong_save_lineage_only = None, False

    def _lineage(self, raw: dict, snap: ObserverSnapshot, skip: set) -> Optional[dict]:
        """Return the ownership of the saved unique deliveries in the loaded save (state_units bits).

        None means nothing to check, so the guard falls back to the progress fingerprint alone."""
        units = self._saved_unique_units(skip)
        if not units:
            return None
        bits = None
        try:
            blk = (parse_state_units(raw.get("state_units"))
                   if isinstance(raw, dict) and raw.get("state_units") is not None else None)
        except StateUnitsError:
            blk = None
        seq = getattr(snap, "sequence", None)
        if blk is not None and blk.known and blk.read_sequence == seq and seq > self._guard_load_seq:
            bits = blk.bits_map()
        return lineage_status(units, self.masks, bits, ANY_MASK)

    def _save_guard_reason(self) -> Optional[str]:
        if self._wrong_save is not None:
            return "wrong_save_suspected:" + self._wrong_save
        if self._save_load_key is None:
            return "save_fingerprint_pending"
        return None
