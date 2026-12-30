"""What the UI reads: session state, attention cards, the status snapshot and the bug report."""
from __future__ import annotations

from launcher.api_support import api_method
from launcher.session_constants import HEADLINES, RUNNER_STOP_BUDGET, SAVE_MODE, STOP_NOTE_AFTER, TAIL_PHASES
from launcher.session_texts import GAME_UPDATED_TEXT, REDIRECT_REFUSED_TEXT, RELAUNCHED_TEXT


class SessionViewsMixin:
    """View methods of the Supervisor."""

    @api_method
    def report(self, include_observer=False):
        """Collect a redacted bug-report zip under <home>/reports/ (launcher.bugreport)."""
        from launcher import bugreport
        layout = self._get_layout()
        sdir = None
        if self.state and self.state.get("sid"):
            sdir = self._sdir()
        else:
            base = self.home / "sessions"
            dirs = sorted(p for p in base.iterdir() if p.is_dir()) if base.is_dir() else []
            sdir = dirs[-1] if dirs else None
        uid = getattr(layout, "user_id", None)
        path = bugreport.collect(home=self.home, repo=self.repo, game_dir=layout.game_dir, session_dir=sdir,
                                 redact=[str(uid)] if uid else [], include_observer=bool(include_observer))
        return {"ok": True, "path": str(path), "text": bugreport.summary_text(path)}

    def background_source(self):
        """(screenshots dir, newest image) or None. Internal: the service streams it; the UI never sees the path."""
        try:
            from launcher import steam
            layout = self._get_layout()
            p = steam.latest_screenshot(layout)
            return (steam.screenshot_dir(layout), p) if p is not None else None
        except Exception:  # noqa: BLE001
            return None

    @api_method
    def background(self):
        return {"ok": True, "available": self.background_source() is not None}

    def _session_view(self):
        st = self.state
        keys = ("phase", "sid", "profile", "scope", "started_utc", "updated_utc", "last_error", "needs",
                "stop_requested", "runner_pid", "run_dir", "saves_wait", "failed", "save_mode", "ap_dir")
        if st is None:
            return {**dict.fromkeys(keys), "phase": "idle", "stop_requested": False,
                    "last_error": self._startup_error, "save_mode": SAVE_MODE}
        return {k: st.get(k) for k in keys}

    def _attention(self):
        st = self.state
        out = []
        refused_live = bool(st and st.get("redirect_refused") and not st.get("saves_restored"))
        if refused_live:
            out.append({"level": "error", "code": "redirect_refused", "text": REDIRECT_REFUSED_TEXT,
                        "action": "Quit the game without saving."})
        updated_live = bool(st and st.get("game_updated") and not st.get("saves_restored"))
        if updated_live:
            out.append({"level": "error", "code": "game_updated", "text": GAME_UPDATED_TEXT,
                        "action": "Quit the game without saving."})
        if st and st.get("last_error") and not (refused_live and st["last_error"] == REDIRECT_REFUSED_TEXT) \
                and not (updated_live and st["last_error"] == GAME_UPDATED_TEXT):
            level = "error" if st["phase"] == "needs_user" else "warn"
            action = {"saves": "The launcher retries automatically.", "install": "The launcher retries automatically.",
                      "runner": "You can force-stop the runner."}.get(st.get("needs") or "", "")
            out.append({"level": level, "code": "needs_user" if st["phase"] == "needs_user" else "last_error",
                        "text": st["last_error"], "action": action})
        if st and st["phase"] in TAIL_PHASES and st.get("swapped") and not st.get("saves_restored") \
                and not refused_live and self._game_running():
            out.append({"level": "warn", "code": "game_relaunched", "text": RELAUNCHED_TEXT, "action": ""})
        return out

    @api_method
    def session(self):
        v = {"ok": True, **self._session_view()}
        v["profile_id"] = v["profile"]
        v["game_running"] = self._game_running()
        v["steam_restart"] = dict(self._steam_restart)
        v["attention"] = self._attention()
        v["counts"] = {"checks_sent": 0, "items_received": 0}
        if self._agg is not None:
            v["status"] = self._status_snapshot(v["game_running"])
            v["counts"] = {"checks_sent": int(v["status"].get("checks", {}).get("confirmed") or 0),
                           "items_received": int(v["status"].get("items", {}).get("receipts_journalled") or 0)}
        v["headline"] = (v["last_error"] or "Something needs your attention.") if v["phase"] == "needs_user" \
            else HEADLINES.get(v["phase"], "")
        v["stop_note"] = self._stop_note()
        if v["stop_note"]:
            v["headline"] = v["stop_note"]
        st = self.state
        v["redirect"] = {"verdict": st.get("redirect_verdict"), "refused": st.get("redirect_refused")} if st else None
        if st and st.get("redirect_refused") and not st.get("saves_restored"):
            v["headline"] = REDIRECT_REFUSED_TEXT  # the one thing the player must do while the game still runs
        if st and st.get("game_updated") and not st.get("saves_restored"):
            v["headline"] = GAME_UPDATED_TEXT
        return v

    def _status_snapshot(self, game_running=None):
        """The aggregator snapshot; observer_stale only counts while playing with the game up (it would fire
        during game_launch, before the game could write observer.json)."""
        snap = self._agg.snapshot()
        phase = (self.state or {}).get("phase")
        drop = set()
        if not (phase == "playing" and game_running):
            drop.add("observer_stale")
            drop.add("runner_hung")
        if phase in ("game_exited", "runner_stop"):
            drop.add("runner_stale")
            drop.add("runner_hung")  # the runner's loop is blocked in shutdown_grants; status.json is not rewritten
        if drop:
            snap = dict(snap)
            snap["attention"] = [a for a in snap.get("attention", []) if a.get("code") not in drop]
        return snap

    def _stop_note(self):
        st = self.state
        if not st or st["phase"] != "runner_stop" or st.get("runner_stopped"):
            return None
        if self._now() - st.get("stop_t", self._now()) < STOP_NOTE_AFTER:
            return None
        mins = int(-(-RUNNER_STOP_BUDGET // 60))
        return f"Finishing the last item delivery - this can take up to {mins} minutes."

