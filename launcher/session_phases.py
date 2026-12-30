"""The per-second state machine of a running session (tick) and its redirect and exe guards."""
from __future__ import annotations

from pathlib import Path
import hashlib
import shutil
import threading

from launcher.api_support import ApiError, api_method
from launcher.session_constants import CONNECT_TIMEOUT, EXE_NAME, INSTALL_RETRY, LAUNCH_TIMEOUT
from launcher.session_texts import GAME_UPDATED_TEXT, REDIRECT_REFUSED_TEXT


class SessionPhasesMixin:
    """Phase handlers of the Supervisor."""

    @api_method
    def tick(self):
        st = self.state
        if st is None or st["phase"] in ("idle", "done"):
            return {"ok": True, "phase": st["phase"] if st else "idle"}
        try:
            self._tick(st)
        except Exception as e:  # noqa: BLE001
            text = e.text if isinstance(e, ApiError) else f"{type(e).__name__}: {e}"
            if st.get("last_error") != text:
                self._error(text)
                self._save()
        return {"ok": True, "phase": self.state["phase"]}

    def _tick(self, st):
        ph, now = st["phase"], self._now()
        if self._agg is not None and ph != "needs_user":
            try:
                self._agg.update()
            except Exception:  # noqa: BLE001
                pass
        if ph == "saves_in":
            self._tick_saves_in(st)
        elif ph == "runner_start":
            self._tick_runner_start(st, now)
        elif ph == "game_launch":
            self._tick_game_launch(st, now)
        elif ph == "playing":
            self._tick_playing(st)
        elif ph == "game_exited":
            self._tick_game_exited(st, now)
        elif ph == "runner_stop":
            self._tail_step()
        elif ph == "needs_user" and st.get("needs") == "runner":
            self._tail_step(in_needs_user=True)
        elif ph == "needs_user" and st.get("needs") == "saves" and now - self._install_retry_t >= INSTALL_RETRY:
            self._install_retry_t = now   # the AP save backup failed: try the same step again
            self._tail_step(in_needs_user=True)
        elif ph == "needs_user" and st.get("needs") == "install" and now - self._install_retry_t >= INSTALL_RETRY:
            self._install_retry_t = now
            if self._uninstall_step(st, True):
                st["needs"] = None
                self._finish()

    def _tick_saves_in(self, st):
        if st.get("stop_requested"):
            self._begin_tail("Stopped before the AP save was prepared.", failed=True)
            return
        rd = self._redir()
        layout = self._get_layout()
        try:
            sm = self._sm()
            gen = sm.latest_gen(st["profile"])
            source = sm.gen_dir(st["profile"], gen) if gen is not None else "empty"
            info = rd.ensure_ap_folder(layout.app_dir / "remote", st["ap_dir"], source)
            if not st.get("real_backup"):
                # a verified copy of the normal saves, so a boot where the redirect does not engage can be undone
                dest = self.home / "real-backups" / st["sid"]
                st["real_manifest"] = rd.backup_live(layout.save_dir, dest)
                st["real_backup"] = str(dest)
            st["nonce"] = rd.write_flag(layout.game_dir, st["ap_dir"])
        except Exception as e:  # noqa: BLE001
            self._begin_tail(f"Could not prepare the AP save redirect: {e}", failed=True)
            return
        st["swapped"] = True  # state key kept as stored: the AP save folder is in place
        self._event(note="redirect flag written", ap_dir=st["ap_dir"], nonce=st["nonce"], folder=info)
        self._set_phase("runner_start", "AP save folder ready; redirect armed")

    def _tick_runner_start(self, st, now):
        if st.get("stop_requested"):
            self._begin_tail("Stopped before the runner connected.", failed=True)
            return
        if self._h is None and not st.get("runner_pid"):
            if st.get("has_password") and self._password is None:
                self._begin_tail("The launcher restarted before the runner was started; start again.", failed=True)
                return
            sdir = self._sdir()
            profile = self.P.load_profile(self.home, st["profile"])
            sc = st["scope"]
            scope = self.R.Scope(sid=st["sid"], confirmed_utc=st["confirmed_utc"], seed=sc["seed"],
                                 slot=sc["slot"], save_gen=sc["save_gen"], grants=sc["grants"],
                                 families=tuple(sc["families"]))
            try:
                self._park_old_observer(sdir / "run")
            except Exception as e:  # noqa: BLE001
                self._begin_tail(f"Could not set the previous game state file aside ({e}). Close the game and try "
                                 "Play again.", failed=True)
                return
            pw, self._password = self._password, None
            try:
                argv = self.R.compose_argv(profile, self._get_layout(), repo=self.repo, session_dir=sdir,
                                           run_dir=sdir / "run", stop_file=sdir / "runner.stop",
                                           scope=scope, password=bool(pw), home=self.home)
                self._h = self.R.start(argv, session_dir=sdir, password=pw or None)
            except Exception as e:  # noqa: BLE001
                pw = None
                self._begin_tail(f"The runner could not be started: {e}", failed=True)
                return
            pw = None
            st["runner_pid"] = self._h.pid
            st["run_dir"] = str(self._h.run_dir)
            self._make_agg()
            self._set_phase("runner_start", "runner started")
            return
        self._make_agg()
        if self._runner_exited():
            self._begin_tail("The runner stopped before it connected. See the console for details.", failed=True)
            return
        if self._agg is not None and self._agg.snapshot()["connection"]["connected"]:
            self._set_phase("game_launch", "runner connected")
        elif now - st["t_phase"] > CONNECT_TIMEOUT:
            self._begin_tail("The runner did not connect to the room within 60 seconds. "
                             "Check the address, the port and the password.", failed=True)

    def _tick_game_launch(self, st, now):
        if self._game_running():
            st["game_seen"] = True
            st["game_seen_t"] = now
            self._set_phase("playing", "game process found")
            return
        if st.get("stop_requested"):
            self._begin_tail("Stopped before the game started.", failed=True)
            return
        if not st.get("launched"):
            try:
                self.d["launch_game"]()
            except Exception as e:  # noqa: BLE001
                self._begin_tail(f"Steam could not start the game: {e}", failed=True)
                return
            st["launched"] = True
            st["t_phase"] = now  # the 180 s window starts at the launch request
            self._event(note="launch requested")
            self._save()
        elif now - st["t_phase"] > LAUNCH_TIMEOUT:
            self._begin_tail("The game did not start within 3 minutes.", failed=True)

    def _tick_playing(self, st):
        if st.get("runner_pid") and not st.get("runner_died_noted") and self._runner_exited():
            st["runner_died_noted"] = True
            self._error("The runner stopped unexpectedly while you were playing. Quit the game; "
                        "the launcher will then restore your saves.")
            self._save()
        if self._redirect_guard(st):
            return
        if self._exe_guard(st):
            return
        if self._game_running() is False:
            st["t_exit"] = self._now()
            self._event(note="game process gone")
            self._begin_tail()

    def _redirect_guard(self, st):
        """Redirect mode while playing: read the Lua module's report for this boot (the flag nonce).

        A refusal, or no report within redirect_status_timeout, stops the runner at once and tells the player to
        quit without saving; the tail then puts the normal saves back. True when it acted."""
        if st.get("redirect_verdict") in ("applied", "refused"):
            return False
        rd = self._redir()
        try:
            status = rd.read_status(self._get_layout().game_dir)
        except Exception:  # noqa: BLE001
            status = None
        verdict = rd.redirect_verdict(status, st.get("nonce"))
        if verdict == "applied":
            st["redirect_verdict"] = "applied"
            self._event(note="redirect applied", state=status.get("state"), after=status.get("after"))
            self._save()
            return False
        seen = st.setdefault("game_seen_t", self._now())
        if verdict != "refused" and self._now() - seen <= self.redirect_status_timeout:
            return False
        if verdict == "refused":
            info = {"state": status.get("state"), "reason": status.get("reason"),
                    "load_clock": status.get("load_clock")}
        else:
            info = {"state": "no_report", "reason": f"no report for this boot within "
                                                    f"{self.redirect_status_timeout:.0f} s", "load_clock": None}
        st["redirect_verdict"] = "refused"
        st["redirect_refused"] = info
        self._event(note="redirect refused", **info)
        self._begin_tail(REDIRECT_REFUSED_TEXT, failed=True)
        return True

    def _exe_guard(self, st):
        """Steam can update the game after the preflight passed. Once the game is up (and when the exe's size or
        mtime changes) re-hash PRAGMATA.exe on a worker thread and compare it with install.EXE_SHA and Steam's
        buildid with the preflight's. A mismatch stops the runner at once. True when it acted."""
        pf = st.get("game_pf")
        if not pf or pf.get("exe_size") is None or st.get("game_updated"):
            return False
        layout = self._get_layout()
        stamp = self._exe_stamp(layout)
        job = self._exe_job
        if job is not None and job["thread"].is_alive():
            return False
        if job is not None and job["stamp"] == stamp and job.get("handled"):
            return False
        if job is None or (job["stamp"] != stamp and job.get("handled")):
            job = self._exe_job = {"stamp": stamp, "result": None, "handled": False}
            exe, hasher, upd = Path(layout.game_dir) / EXE_NAME, self.d["exe_hash"], self.d["update_state"]

            def work():
                try:
                    sha = hasher(exe)
                    sha = sha.get("sha256") if isinstance(sha, dict) else sha
                    try:
                        bid = upd(layout).get("buildid")
                    except Exception:  # noqa: BLE001
                        bid = None
                    job["result"] = {"sha": sha, "buildid": bid}
                except Exception as e:  # noqa: BLE001
                    job["result"] = {"error": f"{type(e).__name__}: {e}"}
            job["thread"] = threading.Thread(target=work, name="exe-guard", daemon=True)
            job["thread"].start()
            return False
        job["handled"] = True
        res = job["result"] or {}
        if "error" in res:
            self._event(note="exe guard could not check", error=res["error"])
            return False
        from launcher import install as install_mod
        want = install_mod.EXE_SHA
        bad_sha = res.get("sha") != want
        bad_bid = bool(pf.get("buildid") and res.get("buildid") and res["buildid"] != pf["buildid"])
        if not (bad_sha or bad_bid):
            return False
        info = {"exe_sha": res.get("sha"), "pinned_sha": want, "build_at_preflight": pf.get("buildid"),
                "build_now": res.get("buildid"), "exe_size_at_preflight": pf.get("exe_size"),
                "exe_size_now": stamp["exe_size"]}
        st["game_updated"] = info
        self._event(note="game_updated_at_launch", **info)
        self._begin_tail(GAME_UPDATED_TEXT, failed=True)
        return True

    def _tick_game_exited(self, st, now):
        """Legacy phase (a state.json written before the relaunch window was dropped): go straight to the tail."""
        if self._game_running() is False:
            self._begin_tail()

    def _park_old_observer(self, run_dir):
        """Before the game starts: move the leftover reframework/data/pragmata_ap/observer.json (the mod's own output of
        an earlier boot) to <session dir>/observer-before-session.json (the parent of run_dir: the runner refuses an
        existing run dir), so nothing can mistake it for this session. Only that file; copied and
        sha-verified before the original is removed. Skipped while the game runs."""
        if self._game_running() is not False:
            return None
        src = Path(self._get_layout().game_dir) / "reframework" / "data" / "pragmata_ap" / "observer.json"
        if not src.is_file():
            return None
        park_dir = Path(run_dir).parent                  # never create run_dir itself: the runner must make it
        park_dir.mkdir(parents=True, exist_ok=True)
        dest = park_dir / "observer-before-session.json"
        n = 1
        while dest.exists():
            n += 1
            dest = park_dir / f"observer-before-session-{n}.json"
        shutil.copy2(src, dest)
        if hashlib.sha256(src.read_bytes()).hexdigest() != hashlib.sha256(dest.read_bytes()).hexdigest():
            dest.unlink()
            raise OSError("the copy did not verify")
        src.unlink()
        self._log_recovery({"note": "observer_parked", "to": str(dest)})
        return dest

