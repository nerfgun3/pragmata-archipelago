"""Starting and stopping a session: Play, start_session, stop, tutorial release and the runner force-stop."""
from __future__ import annotations

from pathlib import Path
import dataclasses
import json
import re

from bridge.slot_key import slot_key, slot_name_error
from launcher.api_support import ApiError, api_method, json_safe, write_json_atomic
from launcher.install import is_baseline
from launcher.session_constants import ACTIVE_PHASES, SAVE_MODE, TUTORIAL_RELEASE_MARKER
from launcher.session_texts import GAME_QUIT_TEXT


class SessionStartMixin:
    """Session start and stop methods of the Supervisor."""

    @api_method
    def start_session(self, pid, *, password=None, confirm_scope=None):
        if self.state and self.state["phase"] in ACTIVE_PHASES:
            raise ApiError("session_active", "A session is already active.")
        pend = self._pending
        if not pend or pend["pid"] != pid or not isinstance(confirm_scope, dict) \
                or json_safe(confirm_scope) != pend["scope"]:
            raise ApiError("scope_mismatch", "The confirmed scope does not match the last preflight; "
                                         "run the checks again and confirm what is shown.")
        scope = pend["scope"]
        profile = self.P.load_profile(self.home, pid)
        sm = self._sm()
        ap_dir = self._redir().ap_dir_name(pid)
        try:
            from launcher import pool
            layout = self._get_layout()
            ap_dir = self._ap_folder(pid, assign=True)
            if ap_dir in pool.POOL_FOLDERS:
                try:
                    pool.touch(self._registry(), pid)     # least-recently-played order for making room later
                except Exception:  # noqa: BLE001 - bookkeeping only
                    pass
            tpl = self._template_for(profile)
            if sm.latest_gen(pid) is None and tpl is not None and ap_dir in pool.POOL_FOLDERS:
                pool.prepare_for_new_seed(layout.app_dir / "remote", ap_dir, tpl,
                                          steam_running=bool(self.probes.steam_running()), home=self.home)
        except ApiError:
            raise
        except Exception as e:  # noqa: BLE001
            raise ApiError("pool", str(e))
        try:
            if sm.latest_gen(pid) is None:
                tpl = self._template_for(profile)
                src = str(tpl) if tpl is not None else (profile.save_source or "empty")
                if src == "ap-start":
                    src = "empty"
                gen = sm.init_library(pid, src)
                if gen != scope["save_gen"]:
                    raise ApiError("scope_mismatch", "The save generation changed; run the checks again.")
        except ApiError:
            raise
        except Exception as e:  # noqa: BLE001
            raise ApiError("library", f"Could not prepare the save library: {e}")
        self._pending = None
        self._password = password or None
        self._h = self._agg = None
        now = self._now()
        self.state = {"sid": scope["sid"], "profile": pid, "scope": scope, "phase": "idle", "t_phase": now,
                      "started_utc": self._utc(now), "confirmed_utc": self._utc(now), "updated_utc": self._utc(now),
                      "last_error": None, "runner_pid": None, "run_dir": None, "has_password": bool(password),
                      "save_mode": SAVE_MODE, "ap_dir": ap_dir,
                      "nonce": None, "game_seen": False, "flag_removed": False,
                      "stop_requested": False, "swapped": False, "saves_restored": False,
                      "runner_stopped": False, "failed": False, "needs": None, "launched": False,
                      "installed_by_session": False, "install_record": None, "install_restored": False,
                      "game_pf": dict(self._pf_game) if self._pf_game else None, "game_updated": None}
        self._exe_job = None
        self._set_phase("saves_in", "session started")
        return {"ok": True, "sid": scope["sid"], "phase": "saves_in"}

    @api_method
    def play(self, address, slot=None, password=None):
        """The one-button flow (profile, install, preflight, start). Never persists the password."""
        if self.state and self.state["phase"] in ACTIVE_PHASES:
            raise ApiError("session_active", "A session is already active.")
        if not isinstance(address, str) or (slot is not None and not isinstance(slot, str)) \
                or (password is not None and not isinstance(password, str)):
            raise ApiError("bad_request", "Address, slot and password must be text.")
        try:
            host, port, link_slot, link_pw = self.P.parse_address(address)
        except ValueError as e:
            raise ApiError("bad_address", str(e))
        slot = (slot or "").strip() or link_slot
        password = password or link_pw or None
        if not slot:
            raise ApiError("bad_slot", "Enter your slot name.")
        try:
            room = self.d["fetch_room_info"](host, port)
        except Exception as e:  # noqa: BLE001
            self._room_state = ("error", str(e))
            raise ApiError("room_unavailable", str(e))
        err = slot_name_error(slot)
        if err:
            raise ApiError("bad_slot", err)
        pid = re.sub(r"[^A-Za-z0-9._-]", "_", f"{room['seed_name']}-{slot_key(slot)}")[:64]
        try:
            if (self.P.profile_dir(self.home, pid) / "profile.json").exists():
                try:
                    prof = dataclasses.replace(self.P.load_profile(self.home, pid), host=host, port=port)
                except Exception as e:  # noqa: BLE001 - never overwrite an existing profile
                    raise ApiError("bad_profile", f"The profile {pid} exists but could not be read: {e}. "
                                              "Restart the launcher or fix the profile; it was not changed.")
            else:
                prof = self.P.Profile(id=pid, label=f"{slot} @ {host}:{port}", slot=slot, seed_name=room["seed_name"],
                                      host=host, port=port,
                                      save_source=("empty" if self._is_release_build() else "ap-start"),
                                      created_utc=self._utc())
            self.P.save_profile(self.home, prof)
        except ValueError as e:
            raise ApiError("bad_profile", str(e))
        layout = self._get_layout()
        records = self.home / "install" / "records"
        by_session, record = False, None
        # A release ignores profile dev flags.
        want_dev = [] if self._is_release_build() else sorted(prof.dev_opt_flags)
        rep0 = self._verify(layout.game_dir, records)
        if rep0.kind == "installed_ok" and sorted(getattr(rep0, "dev_opt_flags", None) or []) != want_dev:
            return {"ok": False, "error": "dev_flags_mismatch",
                    "text": "The installed mod was built with other dev flags; uninstall it first "
                            f"(installed: {sorted(getattr(rep0, 'dev_opt_flags', None) or [])}, profile: {want_dev})."}
        if is_baseline(rep0.kind):
            res = self.install(dev_opt_flags=[] if self._is_release_build() else list(prof.dev_opt_flags))
            if not res.get("ok"):
                return {"ok": False, "error": "install", "text": res.get("text") or "The mod install failed."}
            by_session, record = True, res.get("record")
            rep1 = self._verify(layout.game_dir, records)
            kind = rep1.kind
            if kind != "installed_ok":
                self._revert_play_install(by_session)
                return {"ok": False, "error": "install",
                        "text": f"The mod could not be verified after installing ({kind})."}
        try:
            self._ensure_pool()
        except Exception as e:  # noqa: BLE001
            self._revert_play_install(by_session)
            return {"ok": False, "error": "pool", "text": f"Could not prepare the AP save folders: {e}"}
        try:
            seeded = self._pool_room_step(pid) or self._seed_step(pid)
        except Exception as e:  # noqa: BLE001
            seeded = {"ok": False, "error": "pool", "text": f"Could not prepare the AP save folder: {e}"}
        if seeded:
            self._revert_play_install(by_session)
            return seeded
        pf = self.preflight(pid)
        if not pf.get("ok"):
            self._revert_play_install(by_session)
            if "checks" not in pf:
                return pf
            bad = next((c for c in pf["checks"] if not c["ok"]), None)
            if bad and bad.get("machine"):
                return {"ok": False, "error": bad["machine"], "checks": pf["checks"], "text": bad["text"]}
            return {"ok": False, "error": "preflight", "checks": pf["checks"],
                    "text": bad["text"] if bad else "The checks failed."}
        r = self.start_session(pid, password=password, confirm_scope=pf["scope"])
        if not r.get("ok"):
            self._revert_play_install(by_session)
            return r
        self.state["installed_by_session"] = by_session
        self.state["install_record"] = record
        # session evidence: dev flags of the bundle actually installed (install record), not the profile's wish
        self.state["dev_opt_flags"] = sorted(getattr(rep1 if by_session else rep0, "dev_opt_flags", None) or [])
        self._save()
        try:
            write_json_atomic(self.home / "last_play.json", {"address": f"{host}:{port}", "slot": slot})
        except OSError:
            pass
        out = {"ok": True, "phase": r["phase"], "sid": r["sid"]}
        if getattr(self, "_pool_note", None):
            out["note"] = self._pool_note
            self._pool_note = None
        return out

    def _revert_play_install(self, by_session):
        """play() failed after installing: return to baseline right away (best effort, never forced)."""
        if not by_session or self.keep_installed or not self.uninstall_after or self._game_running() is not False:
            return
        try:
            res = self.I.uninstall(self._records_dir(), self._get_layout().game_dir, self._closed_probe)
            lr = self._release_loader_cleanup(self._get_layout().game_dir) if res.ok else None
            if lr is not None and not lr.ok:
                res = lr
            self._log_recovery({"note": "play_failed_uninstall", "ok": bool(res.ok), "message": res.message})
        except Exception as e:  # noqa: BLE001
            self._log_recovery({"note": "play_failed_uninstall", "ok": False, "message": str(e)})

    @api_method
    def last_play(self):
        try:
            d = json.loads((self.home / "last_play.json").read_text(encoding="utf-8"))
            if isinstance(d.get("address"), str) and isinstance(d.get("slot"), str):
                return {"ok": True, "address": d["address"], "slot": d["slot"]}
        except (OSError, ValueError, AttributeError):
            pass
        return {"ok": True, "address": "", "slot": ""}

    @api_method
    def request_stop(self):
        st = self.state
        if st is None or st["phase"] in ("idle", "done"):
            return {"ok": True, "text": "No session is running."}
        ph = st["phase"]
        if ph in ("runner_stop", "needs_user"):
            return {"ok": True, "text": "The session is already stopping."}
        st["stop_requested"] = True
        if ph in ("playing", "game_exited", "game_launch") and self._game_running() is not False:
            self._save()
            return {"ok": False, "error": "game_running", "text": GAME_QUIT_TEXT}
        if ph in ("saves_in", "runner_start", "game_launch"):
            self._begin_tail("Stopped by the player.", failed=True)
        else:
            self._begin_tail()
        return {"ok": True, "text": "Stopping the session."}

    @api_method
    def release_tutorial_hold(self):
        """Player action: write <session run dir>/release_tutorial_hold once (the runner consumes it).

        Only while the runner reports tutorial_hold == waiting_for_intro_end."""
        st = self.state
        if st is None or st["phase"] not in ACTIVE_PHASES or not st.get("run_dir"):
            raise ApiError("not_applicable", "No session is running.")
        agg = self._agg
        hold = ((agg.snapshot().get("tutorial") or {}).get("hold")) if agg is not None else None
        if hold != "waiting_for_intro_end":
            raise ApiError("not_applicable", "No items are being held for the intro.")
        base = self._sdir().resolve()
        run_dir = Path(st["run_dir"]).resolve()
        if run_dir == base or base not in run_dir.parents or not run_dir.is_dir():
            raise ApiError("bad_path", "The run folder is not inside this session; nothing was written.")
        marker = run_dir / TUTORIAL_RELEASE_MARKER
        try:
            marker.write_bytes(b"")
        except OSError as e:
            raise ApiError("write_failed", f"Could not write the release file: {e}")
        return {"ok": True, "text": "Held items are being released."}

    @api_method
    def force_stop_runner(self, confirmed=False):
        st = self.state
        h = self._handle() if st else None
        if st is None or st["phase"] != "needs_user" or st.get("needs") != "runner" or h is None:
            raise ApiError("not_applicable", "There is no stuck runner to force-stop.")
        if confirmed is not True:
            raise ApiError("confirm_required", "Force-stopping needs your explicit confirmation.")
        self.R.force_kill(h, confirmed=True)
        self._event(note="runner force-stopped by the player")
        st["needs"] = None
        st["stop_t"] = self._now()
        self._set_phase("runner_stop", "runner force-stopped; an in-flight item may need review")
        return {"ok": True, "text": "The runner was force-stopped. An in-flight item may need review."}

