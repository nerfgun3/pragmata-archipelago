"""Snapshot dispatch of the runner session: feeds each observer snapshot to the check sources and the goal."""

from __future__ import annotations

import dataclasses
import json
from typing import Optional

from bridge.acquisition_events import acquisitions_from_observer
from bridge.acquisition_matcher import MATCH as ACQ_MATCH
from bridge.ipc import ObserverSnapshot
from bridge.native_session_grant import SHELTER_SCENES
from bridge.state_units import ANY_MASK, block_from_snapshot as state_unit_block_from_snapshot
from bridge.training_sim import in_training_sim
from live_runner.constants import (
    ACQ_BASE_NAME, ACQ_BASE_SCHEMA, ACQ_SETTLED_NAME, ACQ_SETTLED_SCHEMA, CH_BASE_NAME, CH_BASE_SCHEMA,
    CP_BASE_NAME, CP_BASE_SCHEMA, EL_BASE_NAME, EL_BASE_SCHEMA, GOAL_NAME, GOAL_SCHEMA, MAX_ABILITY_LOG,
    MAX_BASELINE_BOOTS, MAX_LOGGED_TRANSITIONS, MAX_SETTLED_BOOTS, MAX_SETTLED_PER_BOOT,
    MS_BASE_NAME, MS_BASE_SCHEMA, SessionError, WL_BASE_NAME, WL_BASE_SCHEMA,
)
from live_runner.session_store import commit_state_file


class ObserveMixin:
    def observe(self, raw: dict, snap: ObserverSnapshot) -> None:
        """Handle one observer snapshot: update gates and state, then feed every check source in order."""
        if self.grants == "proven":
            self._grant_boot_observe(snap.boot_id, snap.sequence)
        if self._last is not None and snap.boot_id == self._last[0] and snap.sequence <= self._last[1]:
            self.counters["obs_stale"] += 1
            if self._save_aware:
                self._save_boot_stale(snap.boot_id)
            return
        self._last = (snap.boot_id, snap.sequence)
        self.counters["obs_steps"] += 1
        prev, self._prev = self._prev, snap
        sim = in_training_sim(raw)
        scene = raw.get("scene") if isinstance(raw, dict) else None
        hs = scene.get("current_hashes") if isinstance(scene, dict) else None
        self._in_shelter = isinstance(hs, list) and any(isinstance(h, int) and h in SHELTER_SCENES for h in hs)
        self._observe_weapon_gate(raw)
        self._observe_tutorial(raw, snap)
        if self._save_aware or self._save_guard:
            self._observe_save(raw, snap)
        if sim != self._in_sim:
            self._in_sim = sim
            self.log("training_sim_enter" if sim else "training_sim_exit", sequence=snap.sequence)
            self.counters["training_sim_" + ("enters" if sim else "exits")] += 1
            # The pre/post-sim pair is not continuous: restart every source that compares two snapshots.
            self._state_unit_prev = self._ab_prev = None
            if self._stage is not None:
                self._stage._prev = None
            if self._enhance is not None:
                self._enhance.reset_pair()               # a level change across the sim window is parked
            if sim:                                      # keep the pre-sim reference to compare against at the exit
                self._state_unit_presim = self._state_unit_last_bits
            else:
                self._state_unit_hold_pending = (
                    set(self._state_unit_bind) if self._state_unit_presim is not None else set())
        # mission_clear is exempt from the sim guard: sim results are written while or after leaving the sim.
        self._observe_mission(snap, sim_window=sim or self._sim_gap(prev))
        self._observe_campaign(snap)
        # Racks run before the sim return so events inside a sim are settled and never replayed after the exit.
        self._observe_weapon_racks(raw, snap, in_sim=sim or self._sim_gap(prev))
        self._observe_reward_suppress(raw, snap, in_sim=sim or self._sim_gap(prev))
        self._track_owned_perks(snap)
        self._scan_upgrades_grant()
        self._track_unlocked_weapons(snap)
        self.write_suppress_keys()
        self.write_stamp_shop()
        self.write_node_markers()
        if sim:
            self.counters["sim_steps_ignored"] += 1             # events during a sim are never sent
            self._observe_chapter(snap)                  # parks itself with reason "training_sim"
            return
        self._observe_stage_item(prev if not self._sim_gap(prev) else None, snap)
        self._observe_state_units(prev, snap)
        self._observe_chapter(snap)
        self._observe_weapon(snap)
        self._observe_enhance(snap)
        self._observe_checkpoint(snap)
        self._observe_ability_flips(snap)
        step = self._observe_acquisitions(raw)
        if step is None:
            self.counters["acq_no_block"] += 1
        else:
            if getattr(step, "gap_unknown", False):
                self.counters["acq_gap_unknown"] += 1
                self.log("acq_gap_unknown", next_aseq=step.next_aseq)
            if step.ignored:
                self.counters["acq_ignored_" + step.ignored] += 1
            self.counters["acq_gap_steps"] += step.gap
            self.counters["acq_truncated_steps"] += step.truncated
            for k, v in step.counts.items():
                if k not in ("events", "repeat"):
                    self.counters["acq_" + k] += v

    def _sim_gap(self, prev: Optional[ObserverSnapshot]) -> bool:
        return prev is not None and in_training_sim(prev.raw)

    def _observe_chapter(self, snap: ObserverSnapshot) -> None:
        src = self._chapter
        if src is None:
            return
        step = src.observe(snap)
        if step.skipped:
            self.counters["chapter_skipped_" + step.skipped] += 1
            return
        self.counters["chapter_steps"] += 1
        if step.bound_now:
            self.counters["chapter_baseline_resumed" if self._ch_base is not None
                          else "chapter_baseline_captured"] = 1
            self.log("chapter_baseline", sequence=snap.sequence, offline_parked=len(step.parked))
        for i, t in enumerate(step.transitions):
            if i >= MAX_LOGGED_TRANSITIONS:
                self.log("chapter_transition", more=len(step.transitions) - i, reason=step.reason,
                         sequence=snap.sequence)
                break
            self.log("chapter_transition", kind=t.kind, chapter_hash=t.chapter_hash, flag_index=t.index,
                     old=t.old, new=t.new, action=step.action, reason=step.reason, sequence=snap.sequence)
        self.counters["chapter_transitions"] += len(step.transitions)
        if step.action != "LOG":
            self.counters["chapter_parked_steps"] += 1
        for h, old, new in step.parked:
            self.counters["chapter_parked_increases"] += 1
            self.log("chapter_parked", chapter_hash=h, old=old, new=new, reason=step.reason,
                     sequence=snap.sequence)
        self.counters["chapter_accepted"] += len(step.accepted)
        self.counters["chapter_repeat"] += step.repeats
        self.counters["chapter_flag_accepted"] += len(step.accepted_flags)
        for h, idx, loc in step.accepted_flags:
            self.log("chapter_flag_accepted", chapter_hash=h, flag_index=idx, ap_location_id=loc,
                     sequence=snap.sequence)
        self.counters["chapter_started_accepted"] += len(step.accepted_started)
        for h, loc in step.accepted_started:
            self.log("chapter_started_accepted", chapter_hash=h, ap_location_id=loc, sequence=snap.sequence)
        for h, loc in step.accepted:
            self.log("chapter_clear_accepted", chapter_hash=h, ap_location_id=loc, sequence=snap.sequence)
        if step.baseline is not None:
            self._ch_base = step.baseline
            body = json.dumps({"schema": CH_BASE_SCHEMA, "scope": self.scope,
                               "cleared": {str(k): v for k, v in sorted(step.baseline.items())}}, sort_keys=True)
            commit_state_file(self.state_dir, CH_BASE_NAME, lambda p: p.write_text(body, encoding="utf-8"),
                              self._meta)
        for ev in step.goal_flag_evidence:
            # chapter_flag goal leaf: a boss end edge (same boot), then the armed 0 -> 1 flag transition
            if not self._goal_sent and self._goal_enabled:
                self.log("goal_flag_evidence", sequence=snap.sequence, **ev)
            self._fire_goal("chapter_flag", snap)
        if step.goal_triggered:
            # A chapter_started leaf is only a logged hint; only a cleared increase fires the goal.
            cleared_goal = any(t.kind == "cleared" and t.chapter_hash in self._goal_cleared_hashes
                               and t.old < 1 <= t.new for t in step.transitions)
            if cleared_goal:
                self._fire_goal("chapter", snap)
            else:
                self.counters["goal_started_hint"] += 1
                self.log("goal_started_hint", chapter_hash=self._goal_hash, sequence=snap.sequence,
                         note="chapter_started edge observed; not a goal trigger")

    def _fire_goal(self, source: str, snap: ObserverSnapshot) -> None:
        """Persist goal_sent once, for any leaf of the catalog goal; send_new sends the StatusUpdate."""
        if self._goal_sent or not self._goal_enabled:
            return
        self._goal_sent = True
        body = json.dumps({"schema": GOAL_SCHEMA, "scope": self.scope, "goal_sent": True}, sort_keys=True)
        commit_state_file(self.state_dir, GOAL_NAME, lambda p: p.write_text(body, encoding="utf-8"), self._meta)
        self.counters["goal_sent"] = 1
        self._goal_source = source
        self.counters["goal_triggered"] += 1
        self.log("goal_triggered", source=source, chapter_hash=self._goal_hash, sequence=snap.sequence)

    def _observe_mission(self, snap: ObserverSnapshot, *, sim_window: bool) -> None:
        src = self._mission
        if src is None:
            return
        step = src.observe(snap, sim_window=sim_window)
        if step.skipped:
            self.counters["mission_skipped_" + step.skipped] += 1
            return
        self.counters["mission_steps"] += 1
        if step.bound_now:
            self.counters["mission_baseline_resumed" if self._ms_base is not None
                          else "mission_baseline_captured"] = 1
            self.log("mission_baseline", sequence=snap.sequence, offline_parked=len(step.parked))
        bound = src.bindings
        for t in [t for t in step.transitions if t.mission_id in bound and t.kind == "clear"][:MAX_LOGGED_TRANSITIONS]:
            self.log("mission_transition", mission_id=t.mission_id, old=t.old, new=t.new, action=step.action,
                     reason=step.reason, sim_window=sim_window, sequence=snap.sequence)
        if step.action != "LOG":
            self.counters["mission_parked_steps"] += 1
        for m, old, new in step.parked:
            self.counters["mission_parked_increases"] += 1
            self.log("mission_parked", mission_id=m, old=old, new=new, reason=step.reason, sequence=snap.sequence)
        for m in step.held:
            self.counters["mission_held"] += 1
            self.log("mission_held", mission_id=m, reason=step.reason, sequence=snap.sequence)
        self.counters["mission_accepted"] += len(step.accepted)
        self.counters["mission_repeat"] += step.repeats
        for m, loc in step.accepted:
            self.log("mission_clear_accepted", mission_id=m, ap_location_id=loc, sim_window=sim_window,
                     sequence=snap.sequence)
        if step.baseline is not None:
            self._ms_base = step.baseline
            body = json.dumps({"schema": MS_BASE_SCHEMA, "scope": self.scope,
                               "cleared": {str(k): v for k, v in sorted(step.baseline.items())}}, sort_keys=True)
            commit_state_file(self.state_dir, MS_BASE_NAME, lambda p: p.write_text(body, encoding="utf-8"),
                              self._meta)

    def _observe_weapon(self, snap: ObserverSnapshot) -> None:
        src = self._weapon
        if src is None:
            return
        step = src.observe(snap)
        if step.skipped:
            self.counters["weapon_skipped_" + step.skipped] += 1
            if step.skipped == "malformed_block" and self.counters["weapon_skipped_malformed_block"] == 1:
                self.log("weapon_block_malformed", sequence=snap.sequence, error=step.detail)
            return
        self.counters["weapon_steps"] += 1
        if step.bound_now:
            self.counters["weapon_baseline_resumed" if self._wl_base is not None
                          else "weapon_baseline_captured"] = 1
            self.log("weapon_baseline", sequence=snap.sequence, offline_parked=len(step.parked))
        for inc in step.increases[:MAX_LOGGED_TRANSITIONS]:
            if any(w == inc.weapon_id for w, _ in src.bindings):
                self.log("weapon_transition", weapon_id=inc.weapon_id, old=inc.old, new=inc.new,
                         action=step.action, reason=step.reason, sequence=snap.sequence)
        if step.action != "LOG":
            self.counters["weapon_parked_steps"] += 1
        for w, lv, loc in step.parked:
            self.counters["weapon_parked_increases"] += 1
            self.log("weapon_parked", weapon_id=w, level=lv, reason=step.reason, sequence=snap.sequence)
        self.counters["weapon_accepted"] += len(step.accepted)
        self.counters["weapon_repeat"] += step.repeats
        for w, lv, loc in step.accepted:
            self.log("weapon_level_accepted", weapon_id=w, level=lv, ap_location_id=loc, sequence=snap.sequence)
        if step.baseline is not None:
            self._wl_base = step.baseline
            body = json.dumps({"schema": WL_BASE_SCHEMA, "scope": self.scope,
                               "cleared": {str(k): v for k, v in sorted(step.baseline.items())}}, sort_keys=True)
            commit_state_file(self.state_dir, WL_BASE_NAME, lambda p: p.write_text(body, encoding="utf-8"),
                              self._meta)

    def _observe_enhance(self, snap: ObserverSnapshot) -> None:
        src = self._enhance
        if src is None:
            return
        step = src.observe(snap)
        if step.skipped:
            self.counters["enhance_skipped_" + step.skipped] += 1
            return
        self.counters["enhance_steps"] += 1
        if step.bound_now:
            self.counters["enhance_baseline_resumed" if self._el_base is not None
                          else "enhance_baseline_captured"] = 1
            self.log("enhance_baseline", sequence=snap.sequence, offline_parked=len(step.parked))
        for i, inc in enumerate(step.increases):         # every perk is logged, bounded per step
            if i >= MAX_LOGGED_TRANSITIONS:
                self.log("enhance_transition", more=len(step.increases) - i, action=step.action,
                         reason=step.reason, sequence=snap.sequence)
                break
            self.log("enhance_transition", perk_id=inc.perk_id, old=inc.old, new=inc.new,
                     bound=inc.perk_id in src.perks, action=step.action, reason=step.reason, sequence=snap.sequence)
        self.counters["enhance_transitions"] += len(step.increases)
        if step.action != "LOG":
            self.counters["enhance_parked_steps"] += 1
        for p, lv, loc in step.parked:
            self.counters["enhance_parked_increases"] += 1
            self.log("enhance_parked", perk_id=p, level=lv, reason=step.reason, sequence=snap.sequence)
        self.counters["enhance_accepted"] += len(step.accepted)
        self.counters["enhance_repeat"] += step.repeats
        for p, lv, loc in step.accepted:
            self.log("enhance_level_accepted", perk_id=p, level=lv, ap_location_id=loc, sequence=snap.sequence)
        if step.baseline is not None:
            self._el_base = step.baseline
            body = json.dumps({"schema": EL_BASE_SCHEMA, "scope": self.scope,
                               "cleared": {str(k): v for k, v in sorted(step.baseline.items())}}, sort_keys=True)
            commit_state_file(self.state_dir, EL_BASE_NAME, lambda p: p.write_text(body, encoding="utf-8"),
                              self._meta)

    def _observe_checkpoint(self, snap: ObserverSnapshot) -> None:
        src = self._checkpoint
        if src is None:
            return
        step = src.observe(snap)
        if step.skipped:
            self.counters["checkpoint_skipped_" + step.skipped] += 1
            return
        self.counters["checkpoint_steps"] += 1
        if step.bound_now:
            self.counters["checkpoint_baseline_resumed" if self._cp_base is not None
                          else "checkpoint_baseline_captured"] = 1
            self.log("checkpoint_baseline", sequence=snap.sequence, offline_parked=len(step.parked))
        if step.action != "LOG":
            self.counters["checkpoint_parked_steps"] += 1
        for c, loc in step.parked:
            self.counters["checkpoint_parked_ids"] += 1
            self.log("checkpoint_parked", checkpoint_id=c, reason=step.reason, sequence=snap.sequence)
        self.counters["checkpoint_accepted"] += len(step.accepted)
        self.counters["checkpoint_repeat"] += step.repeats
        for c, loc in step.accepted:
            self.log("checkpoint_released_accepted", checkpoint_id=c, ap_location_id=loc, sequence=snap.sequence)
        if step.baseline is not None:
            self._cp_base = step.baseline
            body = json.dumps({"schema": CP_BASE_SCHEMA, "scope": self.scope,
                               "cleared": {str(k): v for k, v in sorted(step.baseline.items())}}, sort_keys=True)
            commit_state_file(self.state_dir, CP_BASE_NAME, lambda p: p.write_text(body, encoding="utf-8"),
                              self._meta)

    def _observe_campaign(self, snap: ObserverSnapshot) -> None:
        src = self._campaign
        if src is None:
            return
        step = src.observe(snap)
        if step.skipped:
            self.counters["campaign_skipped_" + step.skipped] += 1
            return
        self.counters["campaign_steps"] += 1
        if step.action != "LOG":
            self.counters["campaign_parked_steps"] += 1
        for k, old, new in step.changes[:MAX_LOGGED_TRANSITIONS]:
            self.counters["campaign_changes"] += 1
            self.log("campaign_change", key=k, old=old, new=new, action=step.action, reason=step.reason,
                     sequence=snap.sequence)
        if step.goal_triggered:
            if step.boss_evidence:
                self.log("goal_final_boss_evidence", sequence=snap.sequence, **step.boss_evidence)
            self._fire_goal("campaign_clear_final_boss" if step.boss_evidence else "campaign_clear", snap)

    def _observe_ability_flips(self, snap: ObserverSnapshot) -> None:
        """Log, but never send, flips of watched state units that have no AP binding (such as story abilities)."""
        cur = state_unit_block_from_snapshot(snap)
        fresh = cur is not None and cur.read_sequence == snap.sequence
        prev, self._ab_prev = self._ab_prev, (snap if fresh else None)
        pb = state_unit_block_from_snapshot(prev) if prev is not None else None
        if not fresh or pb is None or prev is None or prev.boot_id != snap.boot_id:
            return
        p, c = pb.bits_map(), cur.bits_map()
        logged = 0
        for h in sorted(set(p) & set(c)):
            mask = self.masks.get(h)
            old, new = p[h], c[h]
            if mask is None or h in self._state_unit_all or old is None or new is None or old == new:
                continue
            if mask == ANY_MASK:
                hit = new != 0
            else:
                hit = not old & mask and bool(new & mask)
            if not hit:
                continue
            self.counters["ability_flips"] += 1
            if logged < MAX_ABILITY_LOG:
                logged += 1
                name, kind = self._names.get(h, (None, None))
                self.log("ability_flip", hash=h, name=name, kind=kind, old_bits=old, new_bits=new,
                         mask=mask, sequence=snap.sequence)

    def _observe_acquisitions(self, raw: dict):
        """Feed the acquisition source. Events already in the ring at the first read are settled, never sent."""
        block = acquisitions_from_observer(raw)
        if block is None:
            return None
        if self._acq_first_read:
            self._acq_first_read = False
            if block.boot_id not in self._acq_base:
                if len(self._acq_base) >= MAX_BASELINE_BOOTS:
                    raise SessionError("acquisition baseline boot limit reached")
                self._acq_base[block.boot_id] = block.next_aseq
                self._commit_json(ACQ_BASE_NAME, ACQ_BASE_SCHEMA, self._acq_base)
                self.counters["acq_baseline_settled"] += len(block.events)
                self.log("acquisition_baseline", settled=len(block.events), next_aseq=block.next_aseq)
        floor = self._acq_base.get(block.boot_id)
        if floor is not None:
            kept = tuple(ev for ev in block.events if ev.aseq >= floor)
            if len(kept) != len(block.events):
                block = dataclasses.replace(block, events=kept)
        src = self._acq
        tracked = isinstance(getattr(src, "_settled", None), set)
        if tracked and src._ctx_boot != block.boot_id and block.boot_id in self._acq_settled:
            # Resume or boot switch: reset the source's per-boot state and prime it with the persisted set.
            src._ctx_boot, src._box_opens = block.boot_id, {}
            src._settled = set(self._acq_settled[block.boot_id])
            self.counters["acq_settled_primed"] += len(src._settled)
        scene = raw.get("scene") if isinstance(raw, dict) else None
        hashes = scene.get("current_hashes") if isinstance(scene, dict) else None
        try:
            step = src.observe(block, scene_hashes=hashes)
        except ValueError as exc:                        # only a malformed scene section is tolerated
            if type(exc).__name__ != "_BadSceneHashes":
                raise
            self.counters["acq_bad_scene_hashes"] += 1
            step = src.observe(block)
        if tracked and src._ctx_boot is not None:
            cur = sorted(src._settled)[-MAX_SETTLED_PER_BOOT:]
            if cur != self._acq_settled.get(src._ctx_boot):
                self._acq_settled.pop(src._ctx_boot, None)
                self._acq_settled[src._ctx_boot] = cur
                while len(self._acq_settled) > MAX_SETTLED_BOOTS:
                    del self._acq_settled[next(iter(self._acq_settled))]
                self._commit_json(ACQ_SETTLED_NAME, ACQ_SETTLED_SCHEMA, self._acq_settled)
        for d in (getattr(step, "decisions", None) or ()):
            # A hook pickup matched to a slot location is world evidence.
            if getattr(d, "outcome", None) == ACQ_MATCH and getattr(d, "location_id", None) is not None:
                self._echo_world_release([d.location_id], "acquisition_hook_match")
        return step
