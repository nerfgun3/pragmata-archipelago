"""Stage-item and state-unit observation of the runner session."""

from __future__ import annotations

import json
from typing import Optional

from bridge import stage_item_detector as sid, state_unit_detector as sud
from bridge.ipc import ObserverSnapshot
from bridge.snapshot_checks import is_mode_qualified_pair as state_unit_mode_qualified
from bridge.stage_item_check_source import StageItemCheckSource
from bridge.state_units import block_from_snapshot as state_unit_block_from_snapshot, unit_of as state_unit_of
from live_runner.constants import SI_BASE_NAME, SU_BASE_NAME
from live_runner.session_store import commit_state_file


class ObserveUnitsMixin:
    def _commit_json(self, name: str, schema: str, boots: dict) -> None:
        body = json.dumps({"schema": schema, "scope": self.scope, "boots": boots}, sort_keys=True)
        commit_state_file(self.state_dir, name, lambda p: p.write_text(body, encoding="utf-8"), self._meta)

    def _baseline_blocked(self, kind: str, exc: Exception, snap: ObserverSnapshot) -> None:
        """Count a blocked baseline capture and log each distinct reason once (the capture is retried every step)."""
        self.counters[kind + "_baseline_blocked_steps"] += 1
        reason = str(exc)[:200]
        seen = self._baseline_block_reasons
        if seen.get(kind) != reason:
            seen[kind] = reason
            self.log(kind + "_baseline_blocked", reason=reason, sequence=snap.sequence)

    def _observe_stage_item(self, prev: Optional[ObserverSnapshot], snap: ObserverSnapshot) -> None:
        if self._stage is None:
            path = self.state_dir / SI_BASE_NAME
            if not path.is_file():
                if prev is None:
                    return
                try:
                    rec = sid.capture_baseline(prev, snap, self._si_bind, self.scope)
                except sid.BaselineError as exc:
                    self._baseline_blocked("stage_item", exc, snap)
                    return
                commit_state_file(self.state_dir, SI_BASE_NAME,
                                  lambda p: sid.write_baseline(str(p), rec), self._meta)
            else:
                self.counters["si_baseline_resumed"] = 1
            base = sid.load_baseline(str(path), scope=self.scope)
            self._stage = StageItemCheckSource(self.journal, self.catalog, self.slot, seed=self.seed,
                                               slot_name=self.slot_name, baseline=base)
            self.counters["si_baseline_keys"] = len(base)
            self.log("stage_item_baseline", keys=len(base), sequence=snap.sequence)
        step = self._stage.observe(snap)                 # the bind-pair current primes it
        if step.stale:
            return
        for k, v in step.counts.items():
            self.counters["si_" + k] += v
        if step.result is not None and step.result.skipped:
            self.counters["si_skipped_" + step.result.skipped] += 1
        if step.result is not None and step.result.auto_sends:
            # A qualified, current-stage got-state flip is the real world pickup (REM, box or container).
            self._echo_world_release([x.ap_location_id for x in step.result.auto_sends], "stage_item_pickup")

    def _state_unit_sim_residue(self, snap: ObserverSnapshot) -> frozenset:
        """Return the set of binding keys held as sim residue.

        A pickup inside a training sim sets a bound unit bit that survives the sim (hacking nodes going 0 -> 0x80).
        Without a hold the first post-sim step would park those checks, and parking is sticky.

        At the first fresh known block after a sim exit, every bound key whose mask was clear in the pre-sim block
        and is set now is held: no decision, never baselined, never sent. It is released once a fresh block shows
        its mask clear again. Outside a qualified pair, residue that reappears (autosave reload) or that the guard's
        node_residue block lists is held again. A qualified gameplay flip is never held."""
        blk = state_unit_block_from_snapshot(snap)
        if blk is None or not blk.known or blk.read_sequence != snap.sequence:
            return frozenset(self._state_unit_hold)
        cur = blk.bits_map()
        new: list = []
        pre = self._state_unit_presim or {}
        for h in sorted(self._state_unit_hold_pending):
            u = state_unit_of(h)
            cb = cur.get(u)
            if cb is None:
                continue                                 # not covered by this block: stays pending
            self._state_unit_hold_pending.discard(h)
            m, pb = self.masks.get(h), pre.get(u)
            if m and h not in self._state_unit_hold and pb is not None and not pb & m and cb & m:
                self._state_unit_hold[h] = cb
                new.append(h)
        pv = self._state_unit_prev
        pb_blk = state_unit_block_from_snapshot(pv)
        qualified = (pv is not None and pb_blk is not None and pb_blk.known and pb_blk.read_sequence == pv.sequence
                     and state_unit_mode_qualified(pv, snap))
        if not qualified:
            for h, bits in sorted(self._state_unit_released.items()):
                if h not in self._state_unit_hold and h in self._state_unit_bind and cur.get(state_unit_of(h)) == bits:
                    self._state_unit_hold[h] = bits              # the same residue reappeared (older save reloaded)
                    new.append(h)
            for h, bits in self._guard_residue(snap, cur):
                if h not in self._state_unit_hold:
                    self._state_unit_hold[h] = bits              # the guard still lists it as sim residue
                    new.append(h)
        if new:
            self.counters["su_sim_residue_held"] += len(new)
            self.log("su_sim_residue_held", hashes=sorted(set(new)), sequence=snap.sequence)
        for h in sorted(self._state_unit_hold):
            m, cb = self.masks.get(h), cur.get(state_unit_of(h))
            if m and cb is not None and not cb & m:
                self._state_unit_released[h] = self._state_unit_hold.pop(h)
                self.counters["su_sim_residue_released"] += 1
                self.log("su_sim_residue_released", hash=h, bits=cb, sequence=snap.sequence)
        self._state_unit_last_bits = cur
        return frozenset(self._state_unit_hold)

    def _guard_residue(self, snap: ObserverSnapshot, cur: dict) -> list:
        """Return (binding key, bits) for bound units listed in the snapshot's weapon_state_guard node_residue.

        A row is {id, pre, post}: mask clear in pre, set in post, and the unit must hold exactly post now."""
        g = snap.raw.get("weapon_state_guard") if isinstance(snap.raw, dict) else None
        rows = (g.get("node_residue")
                if isinstance(g, dict) and g.get("schema") == "pragmata.weapon_state_guard/1" else None)
        if not isinstance(rows, list):
            return []
        out = []
        for r in rows[:64]:
            if not isinstance(r, dict) or not all(type(r.get(k)) is int for k in ("id", "pre", "post")):
                continue
            for h in sorted(self._state_unit_bind):
                m = self.masks.get(h)
                if (m and state_unit_of(h) == r["id"] and not r["pre"] & m and r["post"] & m
                        and cur.get(r["id"]) == r["post"]):
                    out.append((h, r["post"]))
        return out

    def _observe_state_units(self, prev: Optional[ObserverSnapshot], snap: ObserverSnapshot) -> None:
        if not self._state_unit_bind:
            return
        hold = self._state_unit_sim_residue(snap)
        if self._state_unit_base is None:
            path = self.state_dir / SU_BASE_NAME
            if not path.is_file():
                if prev is None or self._sim_gap(prev):  # never bind a baseline across the sim boundary
                    return
                try:
                    rec = sud.capture_baseline(prev, snap, self.masks, self._state_unit_bind, self.scope)
                except sud.BaselineError as exc:
                    self._baseline_blocked("state_unit", exc, snap)
                    return
                if hold:                                 # a held sim residue is never baselined
                    rec = dict(rec, set_hashes=[h for h in rec["set_hashes"] if h not in hold])
                commit_state_file(self.state_dir, SU_BASE_NAME,
                                  lambda p: sud.write_baseline(str(p), rec), self._meta)
            else:
                self.counters["su_baseline_resumed"] = 1
            self._state_unit_base = sud.load_baseline(str(path), scope=self.scope)
            self.counters["su_baseline_hashes"] = len(self._state_unit_base)
            self.log("state_unit_baseline", hashes=len(self._state_unit_base), sequence=snap.sequence)
            prev = None                                  # prime the detector with the bind-pair snapshot
        else:
            prev = self._state_unit_prev
        self._state_unit_prev = snap
        accepted, parked = sud.known_sets(self.journal, self.scope, self._state_unit_bind, self.masks)
        step = sud.decide_step(prev, snap, masks=self.masks, bindings=self._state_unit_bind,
                               baseline=self._state_unit_base, accepted=accepted,
                               parked=parked | hold,     # held keys get no decision
                               # Stamp Club units: bound cells and bingo tiers are stamp_purchase in the watch list.
                               stamp_units=frozenset(h for h, (_n, k) in self._names.items()
                                                     if k in ("stamp_cell", "stamp_purchase")))
        if step.skipped:
            self.counters["su_skipped_" + step.skipped] += 1
        self.counters["su_unbound_flips"] += step.unbound_flip_count
        for k, v in sud.apply_step(self.journal, self.scope, step, self._state_unit_bind, self.masks,
                                   boot_id=snap.boot_id, sequence=snap.sequence).items():
            self.counters["su_" + k] += v
