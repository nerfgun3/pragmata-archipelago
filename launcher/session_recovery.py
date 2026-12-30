"""Construction-time recovery of a crashed session: stale redirect flag, stale mod install, resume."""
from __future__ import annotations

from pathlib import Path
import json
import os

from launcher.install import is_baseline
from launcher.session_constants import ACTIVE_PHASES


class SessionRecoveryMixin:
    """Recovery and resume methods of the Supervisor."""

    def _recover_stale_flag(self):
        """Construction-time recovery: a redirect flag without an active session is stale (crashed launcher)."""
        if self.state and self.state.get("phase") in ACTIVE_PHASES:
            return
        try:
            rd = self._redir()
            game_dir = self._get_layout().game_dir
            if rd.read_flag(game_dir) is None:
                return
            res = rd.remove_flag(game_dir)
            self.recovery_note = "A stale save-redirect flag from an earlier launcher run was removed."
            try:
                self.home.mkdir(parents=True, exist_ok=True)
                with open(self.home / "recovery.jsonl", "a", encoding="utf-8", newline="\n") as f:
                    f.write(json.dumps({"t": self._utc(), "note": "stale_redirect_flag", "result": res}) + "\n")
            except OSError:
                pass
        except Exception as e:  # noqa: BLE001
            self._startup_error = self._startup_error or f"Could not check the save-redirect flag: {e}"

    def _records_dir(self):
        return self.home / "install" / "records"

    def _active_launcher_records(self):
        """Active install records written by the launcher (<home>/install/records/install-*.json)."""
        out = []
        d = self._records_dir()
        if not d.is_dir():
            return out
        for p in sorted(d.glob("install-*.json")):
            try:
                evs = json.loads(p.read_text(encoding="utf-8")).get("events") or []
            except (OSError, ValueError, AttributeError):
                continue
            if evs and evs[-1].get("state") not in ("rolled_back", "uninstalled", "removed"):
                out.append(str(p))
        return out

    def _log_recovery(self, rec):
        try:
            self.home.mkdir(parents=True, exist_ok=True)
            with open(self.home / "recovery.jsonl", "a", encoding="utf-8", newline="\n") as f:
                f.write(json.dumps({"t": self._utc(), **rec}) + "\n")
        except OSError:
            pass

    def _is_release_build(self) -> bool:
        from launcher import paths
        return paths.is_release(self.repo)

    def _verify(self, game_dir, records):
        """verify(); release mode adds release=True (dev call is byte-identical to the old one)."""
        if self._is_release_build():
            return self.I.verify(game_dir, records, repo=self.repo, release=True)
        return self.I.verify(game_dir, records, repo=self.repo)

    def _release_loader_cleanup(self, game_dir):
        """Release only: remove the dinput8.dll this launcher installed (case A). Returns the result or None."""
        if not self._is_release_build():
            return None
        return self.I.uninstall_loader(game_dir, self._records_dir(), self._closed_probe)

    def _recover_stale_install(self):
        """Construction-time recovery: no active session, the bundle is installed with a launcher record and the game
        is not running -> a crashed session left it behind; return to baseline."""
        if self.keep_installed or not self.uninstall_after:
            return
        if self.state and self.state.get("phase") in ACTIVE_PHASES:
            return
        try:
            game_dir = self._get_layout().game_dir
            kind0 = self._verify(game_dir, self._records_dir()).kind
            if kind0 != "installed_ok":
                if self._is_release_build() and is_baseline(kind0) and self._game_running() is False:
                    lr = self._release_loader_cleanup(game_dir)   # crash between Lua and loader removal
                    if lr is not None and lr.ok and "removed" in str(lr.message):
                        self._log_recovery({"note": "stale_loader", "ok": True, "message": lr.message})
                return
            if not self._active_launcher_records() or self._game_running() is not False:
                return
            res = self.I.uninstall(self._records_dir(), game_dir, self._closed_probe)
            kind = self._verify(game_dir, self._records_dir()).kind
            ok = bool(res.ok) and is_baseline(kind)
            if ok:
                lr = self._release_loader_cleanup(game_dir)
                ok = lr is None or bool(lr.ok)
                res = res if lr is None or lr.ok else lr
            self._log_recovery({"note": "stale_install", "ok": ok, "message": res.message, "kind": kind})
            self.install_recovery_note = (
                ("The mod from an earlier launcher run was removed so a normal Steam start stays vanilla.") if ok
                else ("The mod from an earlier launcher run could not be removed: " + str(res.message)))
            self.install_recovery_level = "info" if ok else "warn"
        except Exception as e:  # noqa: BLE001
            self._startup_error = self._startup_error or f"Could not check for a stale mod install: {e}"

    def _resume(self):
        base = self.home / "sessions"
        if not base.is_dir():
            return
        for e in sorted(os.scandir(base), key=lambda e: e.name, reverse=True):
            p = Path(e.path) / "state.json"
            if not p.is_file():
                continue
            try:
                st = json.loads(p.read_text(encoding="utf-8"))
                phase = st["phase"]
            except (OSError, ValueError, KeyError):
                continue
            if phase in ("done", "idle"):
                return  # the newest session is finished: nothing to resume
            if phase == "saves_out":   # a phase older states may carry; it is never entered now
                phase = st["phase"] = "runner_stop"
            self.state = st
            self._event(resumed=True, phase=phase)
            self._after_resume()
            return

    def _after_resume(self):
        st = self.state
        try:
            if st.get("run_dir"):
                self._make_agg()
        except Exception as e:  # noqa: BLE001
            self._error(f"Could not restore the session after a restart: {e}")
            self._save()
            return
        if st["phase"] == "saves_in" and not st.get("swapped"):
            self._begin_tail("The session was interrupted before the AP save was prepared.", failed=True)
            return
        if st["phase"] in ("runner_start", "game_launch", "playing", "game_exited") and st.get("runner_pid") \
                and self._runner_exited():
            self._begin_tail("The runner is no longer running after the restart.", failed=True)

