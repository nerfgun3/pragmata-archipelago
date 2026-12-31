"""End of a session: stop the runner, back up the AP save, check the normal saves, uninstall the mod."""
from __future__ import annotations

from pathlib import Path
import shutil

from launcher.install import is_baseline
from launcher.session_constants import RUNNER_STOP_BUDGET
from launcher.session_texts import RELEASE_UNINSTALL_HINT


class SessionTailMixin:
    """Tail-phase methods of the Supervisor."""

    def _needs_user(self, needs, text):
        self.state["needs"] = needs
        self._error(text)
        self._set_phase("needs_user", text)

    def _begin_tail(self, error=None, failed=False):
        """Stop the runner and restore the saves (never touches the game)."""
        st = self.state
        if error:
            self._error(error)
        st["failed"] = bool(st.get("failed") or failed)
        st["needs"] = None
        st["stop_t"] = self._now()
        h = self._handle()
        if h is not None and not self._runner_exited():
            try:
                self.R.request_stop(h)
            except Exception as e:  # noqa: BLE001
                self._error(f"Could not ask the runner to stop: {e}")
        else:
            st["runner_stopped"] = True
        if not st.get("swapped"):
            st["saves_restored"] = True
        self._set_phase("runner_stop", error or "stopping")

    def _finish(self):
        self._password = None
        self._pending_clear = None
        st = self.state
        if st.get("needs") or not st.get("failed"):  # history stays in events.jsonl; a failed run keeps its reason
            st["needs"] = None
            st["last_error"] = None
        self._set_phase("idle" if self.state.get("failed") else "done", "saves restored, runner stopped")

    def _tail_step(self, in_needs_user=False):
        st = self.state
        now = self._now()
        if not st.get("runner_stopped"):
            h = self._handle()
            if h is None:
                st["runner_stopped"] = True
            else:
                r = self.R.wait_stopped(h, 0)
                if r.get("exited"):
                    st["runner_stopped"] = True
                    st["runner_result"] = {"clean": r.get("clean"), "stopped": r.get("stopped")}
                    if not r.get("clean"):
                        self._event(note="runner exited without clean-stop evidence")
        if not st.get("saves_restored"):
            if not self._redirect_tail(st, in_needs_user):
                return
        if in_needs_user and st.get("needs") == "runner" and st.get("runner_stopped"):
            # the runner stopped on its own after the force-stop offer: that condition is resolved
            st["needs"] = None
            st["last_error"] = None
            self._event(note="runner stopped by itself after the stop budget")
            self._set_phase("runner_stop", "runner stopped")
            in_needs_user = False
        if st.get("runner_stopped") and st.get("saves_restored"):
            if self._uninstall_step(st, in_needs_user):
                self._finish()
            elif st["phase"] != "needs_user":
                self._save()
        elif not st.get("runner_stopped") and not in_needs_user \
                and now - st.get("stop_t", now) > RUNNER_STOP_BUDGET:
            self._needs_user("runner", "The runner did not stop; you can force-stop it "
                                       "(an in-flight item may then need review).")
        else:
            self._save()

    def _wants_uninstall(self, st):
        if self.keep_installed or not self.uninstall_after:
            return False
        return bool(st.get("installed_by_session")) or bool(self._active_launcher_records())

    def _uninstall_step(self, st, in_needs_user):
        """Last tail step: return the game to its baseline (the observer-only install).

        True = finished (or nothing to do); False = waiting or needs_user was set. Never runs while the game runs."""
        if st.get("install_restored") or not self._wants_uninstall(st):
            return True
        if self._game_running() is not False:
            st["saves_wait"] = "Waiting for the game to close."
            return False
        layout = self._get_layout()
        rec = self._records_dir()
        res = self.I.uninstall(rec, layout.game_dir, self._closed_probe)
        kind = None
        if res.ok:
            kind = self._verify(layout.game_dir, rec).kind
            if is_baseline(kind):
                lr = self._release_loader_cleanup(layout.game_dir)
                if lr is not None and not lr.ok:
                    res = lr
        elif self._is_release_build():
            res.message = f"{res.message}{RELEASE_UNINSTALL_HINT}"
        if not res.ok or not is_baseline(kind):
            text = ("The mod files could not be removed after the session: " + str(res.message) if not res.ok else
                    f"The mod files are {kind} after removal; they were left as they are.")
            text += " Nothing was forced; fix this and the launcher retries."
            self._install_retry_t = self._now()
            if not in_needs_user:
                self._needs_user("install", text)
            elif st.get("last_error") != text:
                self._error(text)
                self._save()
            return False
        st["install_restored"] = True
        st["install_kind_after"] = kind
        st["saves_wait"] = None
        self._event(note="mod uninstalled after the session", message=res.message, kind=kind)
        return True

    def _redirect_tail(self, st, in_needs_user):
        """Redirect-mode restore: remove the flag, wait for the AP folder (and the normal saves) to go quiet, snapshot
        the AP folder, then compare the normal saves with the pre-session copy (_check_real_saves). Returns False
        when the caller must stop (needs_user was set)."""
        rd, now = self._redir(), self._now()
        if self._game_running() is not False:
            st["saves_wait"] = "Waiting for the game to close."
            self._save()
            return True
        try:
            layout = self._get_layout()
            if not st.get("flag_removed"):
                res = rd.remove_flag(layout.game_dir, st.get("nonce"))
                st["flag_removed"] = True
                self._event(note="redirect flag " + res)
            if st.get("game_seen"):
                for root, name, what in ((layout.app_dir / "remote", st["ap_dir"], "AP save files"),
                                         (layout.save_dir.parent, layout.save_dir.name, "normal save files")):
                    age = rd.quiet_age(root, name, now)
                    if age is not None and age < self.redirect_settle:
                        st["saves_wait"] = f"The {what} changed {age:.0f}s ago; waiting for them to settle."
                        self._save()
                        return True
                if st.get("new_gen") is None:
                    gen = rd.snapshot_ap_folder(self._sm(), st["profile"], layout.app_dir / "remote", st["ap_dir"])
                    st["new_gen"] = gen
                    self._event(note="AP folder snapshotted", new_gen=gen)
                    try:
                        from launcher import pool
                        pool.touch(self._registry(), st["profile"])
                    except Exception:  # noqa: BLE001 - bookkeeping only
                        pass
            else:
                self._event(note="game never started: no snapshot")
            if st.get("real_manifest") is not None and not st.get("real_checked"):
                self._check_real_saves(st, layout)
            st["saves_restored"] = True
            st["saves_wait"] = None
        except Exception as e:  # noqa: BLE001
            if not in_needs_user:
                self._needs_user("saves", f"Backing up your AP save needs attention: {e}")
            return False
        return True

    def _check_real_saves(self, st, layout):
        """After a redirect session: the normal saves must equal the copy taken before the game started.
        - unchanged: the copy is redundant and removed (a failed redirect still gets a plain note);
        - changed although the module reported 'applied': never guess, keep everything and say where the copy is;
        - changed and the redirect did not engage (refused / no report): put the copy back, the changed files aside."""
        rd = self._redir()
        backup = Path(st["real_backup"])
        if st.get("redirect_verdict") is None and st.get("game_seen"):
            # the session ended before the guard saw a report (a quick quit or stop): read it once more
            try:
                if rd.redirect_verdict(rd.read_status(layout.game_dir), st.get("nonce")) == "applied":
                    st["redirect_verdict"] = "applied"
                    self._event(note="redirect applied (read at the end of the session)")
            except Exception:  # noqa: BLE001
                pass
        diff = rd.compare_live(layout.save_dir, st["real_manifest"])
        names = diff["changed"] + diff["missing"] + diff["extra"]
        why = st.get("redirect_refused") or {}
        lead = (f"The AP save folder did not switch on ({why.get('state')}), so this session used your normal saves. "
                if why else "")
        if not names:
            st["real_checked"] = True
            self._event(note="normal saves unchanged")
            shutil.rmtree(backup, ignore_errors=True)
            if why:
                self._error(lead + "Nothing was written to them.")
            return
        if st.get("redirect_verdict") == "applied":
            st["real_checked"] = True
            st["failed"] = True
            self._event(note="normal saves changed while the redirect was applied", **diff)
            self._error(f"Your normal saves changed during this AP session ({', '.join(names)}) although the AP save "
                        f"folder was active. The launcher changed nothing; its copy from before the session is in "
                        f"{backup}.")
            return
        displaced = backup.with_name(backup.name + "-displaced")
        res = rd.restore_live(layout.save_dir, backup, st["real_manifest"], displaced)
        st["real_checked"] = True
        st["failed"] = True
        st["real_restored"] = res
        self._event(note="normal saves restored", **res)
        n = len(names)
        text = (lead + f"They were put back ({n} file{'' if n == 1 else 's'}: {', '.join(names)}); the changed "
                       f"copies are kept in {displaced}.")
        if res.get("size_changed"):
            text += " Restart Steam once before you play your normal saves."
        self._error(text)

