"""Native delivery of the runner session: readiness gates, the grant worker and one delivery attempt."""

from __future__ import annotations

import asyncio
import collections
from typing import Optional

from bridge.journal import DeliveryError, Journal
from bridge.native_grant_transport import GrantTransportError
from bridge.native_session_grant import SessionHelloTimeout
from bridge.snapshot_checks import is_mode_qualified
from live_runner.constants import GRANT_READY_SECONDS
from live_runner.session_store import delivery_states


class DeliveryMixin:
    def _observe_weapon_gate(self, raw: dict) -> None:
        """Track game-mode readiness (same conjunction as the Lua runner) and popup_capture activity."""
        now = self._wg_clock()
        if not is_mode_qualified(raw):                # not ready or game_mode missing: restart the settle window
            self._wg_ready_since = None
            self._wg_scene_key = self._wg_scene_since = None
        elif self._wg_ready_since is None:
            self._wg_ready_since = now
        scene = raw.get("scene") if isinstance(raw, dict) else None
        hs = scene.get("current_hashes") if isinstance(scene, dict) else None
        skey = tuple(sorted(hs)) if isinstance(hs, list) and hs and all(type(h) is int for h in hs) else None
        if skey is None:
            self._wg_scene_key = self._wg_scene_since = None
        elif skey != self._wg_scene_key or self._wg_scene_since is None:
            self._wg_scene_key, self._wg_scene_since = skey, now
        ws = raw.get("warp_state") if isinstance(raw, dict) else None     # optional block; absent: the Lua gate decides
        pz = ws.get("pause") if isinstance(ws, dict) else None
        n = pz.get("list_count") if isinstance(pz, dict) and pz.get("known") is True else None
        self._wg_pause_n = n if type(n) is int else None
        pc = raw.get("popup_capture") if isinstance(raw, dict) else None
        if not isinstance(pc, dict) or pc.get("known") is not True or not isinstance(pc.get("next_pseq"), int):
            self._wg_pc_ok, self._wg_pc_key = False, None
            return
        key = (pc.get("boot_id"), pc.get("next_pseq"))
        if key != self._wg_pc_key or self._wg_pc_change is None:
            self._wg_pc_key, self._wg_pc_change = key, now   # first sighting counts as activity (conservative)
        self._wg_pc_ok = True

    def _weapon_gate_reason(self) -> Optional[str]:
        """Return None if a weapon receipt may be sent now, else the reason it is deferred."""
        if self._wg_settle <= 0 and self._wg_quiet <= 0:
            return None
        now = self._wg_clock()
        if self._wg_ready_since is None:
            return "game mode not ready"
        if now - self._wg_ready_since < self._wg_settle:
            return f"game mode ready only {now - self._wg_ready_since:.0f}s of {self._wg_settle:.0f}s"
        need = self._wg_stable_shelter if self._in_shelter else self._wg_stable
        if need > 0:
            if self._wg_scene_since is None:
                return "scene identity unknown"
            if now - self._wg_scene_since < need:
                return (f"scene unchanged only {now - self._wg_scene_since:.0f}s of {need:.0f}s"
                        + (" (Shelter)" if self._in_shelter else ""))
        if self._wg_pause_n is not None and self._wg_pause_n > 0:
            return f"pause list has {self._wg_pause_n} entries"
        if not self._wg_pc_ok:
            return "popup capture missing or not armed"
        if now - self._wg_pc_change < self._wg_quiet:
            return f"popup activity {now - self._wg_pc_change:.0f}s ago (need {self._wg_quiet:.0f}s)"
        if self._wg_last_pub is not None and now - self._wg_last_pub < self._wg_spacing:
            return f"previous weapon request {now - self._wg_last_pub:.0f}s ago (need {self._wg_spacing:.0f}s)"
        return None

    def _capacity_gate_reason(self) -> Optional[str]:
        """Gate for capacity items (Cartridge Holder, Storage Expander): None means send now.

        Delivered in the Shelter shortly after a slot load they can leave the game input-locked, so they wait until
        the player leaves the Shelter, then pass the weapon pre-gate."""
        if self._wg_settle <= 0 and self._wg_quiet <= 0:     # gates disabled (mock/e2e tests)
            return None
        if self._in_shelter:
            return "capacity item waits until you leave the Shelter"
        return self._weapon_gate_reason()

    def _ready_gate_reason(self) -> Optional[str]:
        """Gate for every family: None once the game has been in ready gameplay for GRANT_READY_SECONDS."""
        if self._wg_settle <= 0 and self._wg_quiet <= 0:     # gates disabled (mock/e2e tests)
            return None
        if self._wg_ready_since is None:
            return "game mode not ready"
        if self._wg_clock() - self._wg_ready_since < GRANT_READY_SECONDS:
            return "game mode ready for less than %.0fs" % GRANT_READY_SECONDS
        return None

    def _goals_disable_delivery(self) -> bool:
        """True once the goal fired (or was loaded from goal_state.json), unless --deliver-after-goal is set."""
        if self._deliver_after_goal or not (self._goal_sent and self._goal_enabled):
            return False
        if not self._goal_disabled_logged:
            self._goal_disabled_logged = True
            self.log("grants_disabled_after_goal", source=self._goal_source or "goal_state_resumed",
                     boot_id=self._live_boot() or self._gb_boot)
        return True

    def _goal_summary_line(self, n: int) -> None:
        """Write one feed line while deliveries are disabled; rewritten when the count changed, at most every 10 s."""
        if self._notify != "on" or self.grant_cfg is None or self._grants_stopped:
            return
        now, last = self._wg_clock(), self._goal_summary
        if last is not None and (last[0] == n or now - last[1] < 10.0):
            return
        self._goal_summary = (n, now)
        try:
            from bridge import ap_notify
            root = self.grant_cfg.data_root
            ap_notify.write_notification(root, ap_notify.highest_seq(root) + 1,
                                         "Goal complete - received items are no longer delivered (%d)" % n,
                                         "Archipelago", 0, message=True)
            self.counters["notify_goal_summary_written"] += 1
        except Exception as exc:  # noqa: BLE001 - notify must never affect grants
            self.counters["notify_failed"] += 1
            self.log("notify_failed", error=type(exc).__name__)

    def drain_grants(self) -> None:
        """Apply finished worker results (counters, log events, stop request) on the main thread."""
        done = [f for f in self._futs if f.done()]
        self._futs = [f for f in self._futs if not f.done()]
        for f in done:
            deltas, logs, stop = f.result()
            self.counters.update(deltas)
            for event, kw in logs:
                self.log(event, **kw)
                if event == "grant" and kw.get("weapon_unlock_only") is True:
                    self._note_unlock_only(kw.get("receipt"))
            if stop and not self._grants_stopped:
                self._grants_stopped = stop
                self.log("grants_stopped", reason=stop)

    def _deliver_job(self, index: int) -> tuple[dict, list, Optional[str]]:
        """Deliver one receipt on the worker thread (own Journal connection); returns deltas, logs, stop."""
        if self._stop_evt.is_set():
            return {"grant_deferred": 1}, [], None
        if self._in_sim:                                 # entered a sim after queueing: publish no request, retry later
            self._defer_retry(index)
            return {"grant_deferred_sim": 1}, [], None
        try:
            if self._wj is None:
                self._wj = Journal(self._journal_path)
            res = self._deliver(index)
        except Exception as exc:  # noqa: BLE001 - stop grants; never retried automatically
            self._stop_evt.set()
            return {"grant_worker_error": 1}, [], "worker_error:" + type(exc).__name__
        if res[2]:
            self._stop_evt.set()
        return res

    def shutdown_grants(self) -> None:
        if self._executor is None:
            return
        self._stop_evt.set()                             # queued jobs return deferred
        self._executor.submit(self._close_worker_journal)
        self._executor.shutdown(wait=True)
        self._executor = None
        self.drain_grants()

    def _close_worker_journal(self) -> None:
        if self._wj is not None:
            self._wj.close()
            self._wj = None

    def _deliver(self, index: int) -> tuple[dict, list, Optional[str]]:
        cfg = self.grant_cfg
        d: collections.Counter = collections.Counter()
        logs: list = []
        ctx: dict = {}
        try:
            if self._boot_gate:
                # Re-check in the worker: the boot may have ended while this job was queued.
                why = self._session_gate_reason()
                s, hs = self._session, self._hs_session
                if why is None and s is not None and hs is not None:
                    st = s.read_status()
                    if st is not None and (st.get("terminal") is True or st.get("halted") is True):
                        if hs["retired"] is None:
                            hs["retired"] = "runner_terminal"
                            logs.append(("grant_session_retired", {"nonce": hs["nonce"], "boot_id": hs["boot"],
                                                                   "reason": "runner_terminal",
                                                                   "status_reason": str(st.get("reason") or "")[:200]}))
                        why = "session_runner_terminal"
                if why is not None or s is None:
                    self._defer_retry(index)             # nothing published and no journal row; retried on a later poll
                    d["grant_deferred_no_session"] += 1
                    return d, logs, None
            elif self._session is None:
                if self._session_pending is not None:
                    coord = self._session_pending        # retry open() on the same coordinator: same lifetime
                else:
                    coord = self._session_pending = self._build_session()
                try:
                    coord.open()
                except SessionHelloTimeout:
                    # game not up yet or hello late: keep the receipt pending and retry on a later poll
                    if not self._hello_wait_logged:
                        self._hello_wait_logged = True
                        logs.append(("grant_session_waiting_for_hello", {}))
                    self._defer_retry(index)
                    d["grant_deferred_nohello"] += 1
                    return d, logs, None
                self._session, self._session_pending = coord, None
                self._hs_session = self._hs_armed
                self._hello_wait_logged = False
                logs.append(("grant_session_opened", {}))
            hs = self._hs_session
            ctx = {"receipt": index, "sequence": self._session.next_sequence,
                   "nonce": hs["nonce"] if hs else None, "boot_id": hs["boot"] if hs else None}
            self.log("grant_intent_context", **ctx)      # logged first so it survives a runner killed mid-delivery
            rows_before = len(delivery_states(self._wj, index))
            exp = self._expect_echo(index)               # open the echo guard before the request is published
            try:
                res = self._session.deliver_receipt(
                    index, operator_authorization_ref=cfg.operator_authorization_ref)
            except BaseException:
                self._settle_echo(exp, index, None, rows_before)
                raise
            self._settle_echo(exp, index, res, rows_before)    # the echo window starts only now (or stays held)
            if exp is not None and exp.held:
                logs.append(("delivery_echo_held", {"target_id": exp.target_id, "delivery_ref": exp.delivery_ref,
                                                    "location_ids": sorted(exp.location_ids)}))
        except DeliveryError:
            d["grant_refused_duplicate"] += 1
            return d, logs, None
        except GrantTransportError as exc:
            d["grant_deferred"] += 1
            if ctx:
                logs.append(("grant_transport_error", dict(ctx, error=str(exc)[:200])))
            return d, logs, "session_unavailable_or_exhausted"
        if not res.clean:                                # record which boot and bootstrap an unclean intent had
            logs.append(("grant_not_clean_context", dict(ctx, disposition=str(res.disposition))))
        d["grant_clean" if res.clean else "grant_not_clean"] += 1
        # Toast only after a clean, confirmed, natively performed delivery (not an already_owned no-call settle).
        performed = getattr(getattr(res, "response", None), "native_performed", False) is True
        if res.clean and self._notify == "on" and not res.halted and performed:
            self._notify_clean_grant(index, d, logs)
        if res.clean and not res.halted:
            self._rem_delivery_echo(index, d, logs)
            self._perk_delivery_echo(index, d, logs)
        wu = getattr(res, "weapon_unlock", None)
        if wu is not None:
            d["weapon_unlock_" + wu] += 1
            logs.append(("weapon_unlock_" + wu, {"sequence": res.sequence}))
        if not res.clean:
            d["grant_not_clean_" + str(res.disposition)] += 1
        rec = {"sequence": res.sequence, "clean": res.clean, "disposition": str(res.disposition)}
        rcls = getattr(res, "refusal_class", None)
        if rcls is not None:
            d["grant_refused_" + rcls] += 1
            rec["refusal_class"] = rcls
            rec["refusal_reason"] = getattr(res, "refusal_reason", None)
            rec["receipt"] = index
            rec["halts_session"] = bool(res.halted)
        if getattr(res, "weapon_partial", False):
            rec["weapon_partial"] = True              # acquired_partial: delivered, but the 0x80 found bit is never set
        raw = getattr(getattr(res, "response", None), "raw", None)
        if res.clean and not res.halted and isinstance(raw, dict) and raw.get("weapon_result") == "unlocked_printable":
            rec["weapon_unlock_only"], rec["receipt"] = True, index   # recorded by drain_grants
        logs.append(("grant", rec))
        # A per-request no-call refusal fails only that receipt; anything else not clean, or halted, stops grants.
        if rcls == "per_request" and not res.halted:
            return d, logs, None
        return d, logs, ("not_clean_or_halted" if not res.clean or res.halted else None)

    async def wait_grants(self) -> None:
        while self._futs:
            await asyncio.wrap_future(self._futs[0])
            self.drain_grants()
