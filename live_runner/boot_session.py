"""Grant-session lifecycle of the runner session: bootstrap, hello gate, job opening and lease renewal."""

from __future__ import annotations

import collections
import concurrent.futures
import time
import uuid
from pathlib import Path
from typing import Any, Optional

from bridge.allocation_attempts import AttemptBinding
from bridge.run_envelope import build_run_envelope
from bridge.journal import Journal
from bridge.native_grant_transport import GrantTransportError
from bridge.native_session_grant import SESSION_HELLO_FILENAME, SessionGrantCoordinator, SessionHelloTimeout
from live_runner.constants import (
    BOOT_MATCH_TOLERANCE_SECONDS, BOOTSTRAP_REARM_RETRY_SECONDS, GRANT_BIND_SLACK_SECONDS, GRANT_BOOT_ALIVE_SECONDS,
    LEASE_RETRY_SECONDS, MAX_GRANT_QUEUE, SessionError,
)
from live_runner.grant_config import observer_process_start, runner_process_start, write_bootstrap


class BootSessionMixin:
    # Grant sessions are bound to one game boot; a game restart needs a new handshake.
    def _arm_bootstrap(self, *, first: bool = False) -> dict:
        """Write a fresh bootstrap (new nonce, same run label); the old one is copied aside.

        The Lua runner reads it once at its first frame, so it must be armed before the next boot loads."""
        cfg = self.grant_cfg
        nonce = cfg.nonce if first else "%s-r%d-%s" % (cfg.nonce[:64], self._rearm_n, uuid.uuid4().hex[:8])
        child, record = write_bootstrap(cfg, nonce)
        self._hs_armed = {"nonce": nonce, "child": child, "record": record, "hello_at": None, "boot": None,
                          "open_queued": False, "retired": None, "proc_start": None, "fallback": None}
        return self._hs_armed

    def _grant_boot_observe(self, boot: Any, seq: Any) -> None:
        """Track which boot is live and bind announced sessions to their boot (main thread).

        A boot is live only after its sequence advanced in this run. The hello runner_token and the observer boot_id
        both encode the game process start, so they must match. If either does not parse, fall back to the first
        boot that advances after the hello and was first seen within GRANT_BIND_SLACK_SECONDS of it."""
        if not self._boot_gate:
            return
        t = self._wg_clock()
        if boot not in self._gb_first_seen:
            if len(self._gb_first_seen) >= 64:
                self._gb_first_seen.pop(next(iter(self._gb_first_seen)))
            self._gb_first_seen[boot] = t
        prev, self._gb_last = self._gb_last, (boot, seq)
        advanced = not (prev is None or (prev[0] == boot and seq <= prev[1]))
        if advanced:
            self._gb_boot, self._gb_fresh_at = boot, t
        bstart = observer_process_start(boot)
        for hs in (self._hs_armed, self._hs_session):
            if hs is None or hs["boot"] is not None or (hs["proc_start"] is None and hs["fallback"] is None):
                continue                                 # bound, or not opened yet (its runner_token is unknown)
            if hs["proc_start"] is not None and bstart is not None:
                if abs(bstart - hs["proc_start"]) <= BOOT_MATCH_TOLERANCE_SECONDS:
                    hs["boot"] = boot
                    self.log("grant_session_bound", nonce=hs["nonce"], boot_id=boot, rule="process_start")
                continue
            if hs["fallback"] is None:
                hs["fallback"] = "boot_id" if hs["proc_start"] is not None else "runner_token"
            if not hs.get("fallback_logged"):
                hs["fallback_logged"] = True
                self.log("grant_session_bind_fallback", nonce=hs["nonce"], unparsed=hs["fallback"], boot_id=boot)
            if (advanced and hs["hello_at"] is not None and t > hs["hello_at"]
                    and self._gb_first_seen[boot] <= hs["hello_at"] + GRANT_BIND_SLACK_SECONDS):
                hs["boot"] = boot
                self.log("grant_session_bound", nonce=hs["nonce"], boot_id=boot, rule="fallback_slack")

    def _live_boot(self) -> Optional[str]:
        if self._gb_fresh_at is None or self._wg_clock() - self._gb_fresh_at > GRANT_BOOT_ALIVE_SECONDS:
            return None
        return self._gb_boot

    def _session_gate_reason(self) -> Optional[str]:
        """Return None if a Lua session of the live boot is open and authorized, else the reason it is not.

        The worker thread reads this too."""
        if not self._boot_gate:
            return None
        live = self._live_boot()
        if live is None:
            return "no_live_game_boot"
        armed, hs = self._hs_armed, self._hs_session
        if armed is not None and armed["hello_at"] is not None:
            return "session_opening"                     # a newer Lua runner announced itself: the old one is gone
        if hs is None:
            return "no_session_for_boot"                 # this boot's runner loaded without a fresh bootstrap
        if hs["retired"] is not None:
            return "session_" + hs["retired"]
        if hs["boot"] is None:
            return "session_boot_unbound"
        if hs["boot"] != live:
            return "session_boot_ended"
        return None

    def _log_no_session(self, why: str, receipt: int) -> None:
        boot = self._live_boot() or self._gb_boot
        if (boot, why) in self._nosess_logged or len(self._nosess_logged) >= 512:
            return
        self._nosess_logged.add((boot, why))
        hs, armed = self._hs_session, self._hs_armed
        self.log("grant_deferred_no_session", reason=why, receipt=receipt, boot_id=boot,
                 session_nonce=hs["nonce"] if hs else None, session_boot=hs["boot"] if hs else None,
                 armed_nonce=armed["nonce"] if armed else None)

    def _grant_session_tick(self) -> None:
        """Re-arm a fresh bootstrap once the armed one became a session; queue the session open on a hello."""
        if (self.grants != "proven" or not self._boot_gate or self.grant_cfg is None or self._grants_stopped
                or self._stop_evt.is_set()):
            return
        hs = self._hs_armed
        if hs is None:
            if self._hs_session is None or (self._rearm_next is not None and self._wg_clock() < self._rearm_next):
                return
            self._rearm_n += 1
            try:
                nxt = self._arm_bootstrap()
            except (OSError, SessionError) as exc:
                self._rearm_next = self._wg_clock() + BOOTSTRAP_REARM_RETRY_SECONDS
                self.counters["grant_bootstrap_rearm_failed"] += 1
                self.log("grant_bootstrap_rearm_failed", error=type(exc).__name__)
                return
            self._rearm_next = None
            self.counters["grant_bootstrap_rearmed"] += 1
            self.log("grant_bootstrap_rearmed", nonce=nxt["nonce"], previous_nonce=self._hs_session["nonce"])
            return
        if hs["hello_at"] is None:
            if not (Path(hs["child"]) / SESSION_HELLO_FILENAME).is_file():
                return
            hs["hello_at"] = self._wg_clock()
            prev = self._hs_session
            self.log("grant_session_hello_seen", nonce=hs["nonce"], previous_nonce=prev["nonce"] if prev else None,
                     previous_boot=prev["boot"] if prev else None)
        if not hs["open_queued"] and len(self._futs) < MAX_GRANT_QUEUE:
            hs["open_queued"] = True
            if self._executor is None:
                self._executor = concurrent.futures.ThreadPoolExecutor(1, thread_name_prefix="v3-grant")
            self._futs.append(self._executor.submit(self._open_job, hs))

    def _open_job(self, hs: dict) -> tuple[dict, list, Optional[str]]:
        """Open the session announced on ``hs`` and make it current (worker thread).

        Writes the session authorization only, never a delivery intent."""
        if self._stop_evt.is_set():
            return {"grant_deferred": 1}, [], None
        d: collections.Counter = collections.Counter()
        logs: list = []
        try:
            if self._wj is None:
                self._wj = Journal(self._journal_path)
            coord = self._build_session(hs)
            try:
                coord.open()
            except SessionHelloTimeout:                  # torn or not yet valid hello: the main thread re-queues
                hs["open_queued"] = False
                d["grant_session_open_retry"] += 1
                return d, logs, None
        except GrantTransportError as exc:
            self._stop_evt.set()
            return ({"grant_deferred": 1},
                    [("grant_session_open_failed", {"nonce": hs["nonce"], "error": str(exc)[:200]})],
                    "session_unavailable_or_exhausted")
        except Exception as exc:  # noqa: BLE001 - stop grants; never retried automatically
            self._stop_evt.set()
            return {"grant_worker_error": 1}, [], "worker_error:" + type(exc).__name__
        token = getattr(getattr(coord, "_hello", None), "runner_token", None)
        start = runner_process_start(token)
        if start is None:
            hs["fallback"] = "runner_token"              # bound by the slack rule (logged by the observer hook)
        hs["proc_start"] = start
        old = self._hs_session
        if old is not None:
            logs.append(("grant_session_retired", {"nonce": old["nonce"], "boot_id": old["boot"],
                                                   "reason": "superseded_by_new_runner"}))
        self._session, self._hs_session = coord, hs
        self._session_pending = None
        self._lease_next = None                          # the lease schedule restarts for the new session
        if self._hs_armed is hs:
            self._hs_armed = None                        # consumed: the main thread arms a fresh bootstrap next poll
        d["grant_sessions_opened"] += 1
        logs.append(("grant_session_opened", {"nonce": hs["nonce"], "boot_id": hs["boot"]}))
        return d, logs, None

    def _defer_retry(self, index: int) -> None:
        """Hand ``index`` back to the main thread for a retry on a later poll (worker thread)."""
        with self._defer_lock:
            self._sim_deferred.add(index)

    def _build_session(self, hs: Optional[dict] = None) -> "SessionGrantCoordinator":
        """Build the coordinator for handshake ``hs`` (default: the armed bootstrap).

        open() re-reads the bootstrap on disk and requires it to name this child."""
        cfg = self.grant_cfg
        hs = hs if hs is not None else self._hs_armed
        token = build_run_envelope(cfg.run_label, cfg.runner_id, "template", cfg.build_id)
        template = AttemptBinding(
            operator_attestation=cfg.operator_attestation, run_token=token, seed=self.seed,
            team=str(self.team), slot=self.slot_name, exe_sha256=cfg.exe_sha256,
            loader_sha256=cfg.loader_sha256, code_pointer_hex=cfg.code_pointer_hex)
        kw = {} if cfg.response_timeout is None else {"response_timeout": cfg.response_timeout}
        return SessionGrantCoordinator(
            str(hs["child"]), self._wj, template, session_label=cfg.session_label,
            session_nonce=hs["record"]["session_nonce"], max_sequence=cfg.max_sequence,
            not_valid_after=time.time() + cfg.valid_seconds, poll_interval=cfg.poll_interval,
            pump=self._pump, hello_timeout=cfg.hello_timeout,
            authorized_families=frozenset(cfg.families),
            lease_seconds=cfg.valid_seconds, max_session_seconds=cfg.max_session_seconds,
            descriptor_for_receipt=self.descriptor_for_receipt, **kw)

    def maybe_renew_lease(self, *, now: Optional[float] = None) -> None:
        """Renew the session authorization lease on schedule (main thread).

        Renewal stops for good on shutdown, a grant stop or halt, a terminal Lua status or the session ceiling."""
        s, cfg = self._session, self.grant_cfg
        if s is None or cfg is None or s.lease_stopped is not None:
            return
        if self._stop_evt.is_set() or self._grants_stopped or s.halted:
            return
        t = time.monotonic() if now is None else now
        if self._lease_next is None:
            self._lease_next = t + cfg.lease_renew_seconds
            return
        if t < self._lease_next:
            return
        try:
            renewed = s.renew_lease()
        except OSError as exc:                           # e.g. sharing violation: retry soon, lease keeps running down
            self.counters["lease_renew_failed"] += 1
            self._lease_next = t + LEASE_RETRY_SECONDS
            self.log("lease_renew_failed", error=type(exc).__name__)
            return
        except Exception as exc:  # noqa: BLE001 - the lease just lapses
            self.counters["lease_renew_failed"] += 1
            self._lease_next = t + cfg.lease_renew_seconds
            self.log("lease_renew_failed", error=type(exc).__name__)
            return
        self._lease_next = t + cfg.lease_renew_seconds
        if renewed:
            self.counters["lease_renewed"] += 1
            self.log("lease_renewed", not_valid_after=s.lease_deadline)
        elif s.lease_stopped is not None:
            self.log("lease_stopped", reason=s.lease_stopped)
