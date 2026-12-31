"""Graceful Steam restart (background thread) used by the launcher before a seed's save files are cleared."""
from __future__ import annotations

from pathlib import Path
import threading

from launcher.api_support import ApiError, api_method
from launcher.session_constants import ACTIVE_PHASES, STEAM_POLL


class SteamRestartMixin:
    """Steam restart methods of the Supervisor."""

    def _steam_set(self, state, step, text, finished=False):
        with self._lock:
            self._steam_restart.update(state=state, step=step, text=text)
            if finished:
                self._steam_restart["finished"] = self._utc()
        self._log_recovery({"note": "steam_restart", "state": state, "step": step, "text": text})

    @api_method
    def restart_steam(self, confirmed=False):
        """Graceful Steam restart in a background thread. Never kills Steam or the game."""
        if confirmed is not True:
            raise ApiError("not_confirmed", "Confirm the Steam restart first.")
        if self.state and self.state["phase"] in ACTIVE_PHASES:
            raise ApiError("session_active", "A session is active; finish it before restarting Steam.")
        if self._game_running() is not False:
            raise ApiError("game_running", "PRAGMATA is running (or could not be checked). "
                                           "Quit the game first; the launcher never closes it.")
        try:
            other = int(self.probes.running_app_id() or 0)
        except Exception:  # noqa: BLE001
            other = 0
        if other and other != getattr(self._get_layout(), "app_id", other):
            raise ApiError("other_game", "Another Steam game is running; close it first.")
        if self._steam_restart["state"] in ("running", "closing", "starting"):
            raise ApiError("already_running", "A Steam restart is already in progress.")
        layout = self._get_layout()
        self._steam_restart = {"state": "closing", "step": "closing", "text": "Closing Steam...",
                               "started": self._utc(), "finished": None}
        self._log_recovery({"note": "steam_restart", "state": "closing", "step": "start"})
        t = threading.Thread(target=self._steam_restart_run, args=(layout,), name="steam-restart", daemon=True)
        self._steam_thread = t
        t.start()
        return {"ok": True, "state": "running"}

    def _steam_wait(self, cond, timeout):
        t0 = self._steam_clock()
        while True:
            try:
                if cond():
                    return True
            except Exception:  # noqa: BLE001
                pass
            if self._steam_clock() - t0 >= timeout:
                return False
            self._steam_sleep(STEAM_POLL)

    def _steam_restart_run(self, layout):
        try:
            self.d["steam_shutdown"](layout)
            if not self._steam_wait(lambda: not self.probes.steam_running(), self.steam_close_timeout):
                return self._steam_set("failed", "closing",
                                       "Steam did not close; close it yourself and press Play again", finished=True)
            clear_err = None
            pend = self._pending_clear
            if pend:  # Steam is down: move the older seed's slot files aside now (never fatal: Steam is started again)
                try:
                    from launcher import pool
                    if self._game_running() is not False:
                        raise RuntimeError("PRAGMATA is running")
                    if pend.get("restore") is not None:   # a returning seed: clear the folder, put its saved files in
                        if pend is not self._pending_clear or not self._pending_clear_valid(pend):
                            raise RuntimeError("the pending restore is no longer valid; nothing was touched")
                        self._restore_files(pend["pid"], pend["folder"], pend["restore"])
                        res = {"archived": None, "extras": None}
                    elif pend["template"] is None:   # release: no template, archive everything and leave it empty
                        if pend is not self._pending_clear or not self._pending_clear_valid(pend):
                            raise RuntimeError("the pending clear is no longer valid; nothing was touched")
                        res = pool.archive_and_clear(Path(layout.app_dir) / "remote", pend["folder"],
                                                     steam_running=False, home=self.home)
                        res["extras"] = res.get("files")
                    else:
                        res = pool.prepare_for_new_seed(Path(layout.app_dir) / "remote", pend["folder"],
                                                        pend["template"], steam_running=False, home=self.home)
                    if pend["template"] is None and pend.get("restore") is None:
                        self._drop_clear_marker(pend["pid"])
                    self._pending_clear = None
                    self._log_recovery({"note": "seed_step_cleared", "folder": pend["folder"],
                                        "archived": res.get("archived"), "extras": res.get("extras")})
                except Exception as e:  # noqa: BLE001
                    clear_err = f"The old save files could not be moved aside ({e})."
                    self._log_recovery({"note": "seed_step_clear_failed", "folder": pend["folder"], "error": str(e)})
            self._steam_set("starting", "starting", "Starting Steam...")
            self.d["steam_start"](layout)
            ready = getattr(self.probes, "steam_ready", None)
            if ready is None or not self._steam_wait(ready, self.steam_start_timeout):
                return self._steam_set("failed", "starting",
                                       "Steam did not come back; start it yourself and press Play again", finished=True)
            if clear_err:
                return self._steam_set("failed", "clearing",
                                       clear_err + " Steam is running again; press Play to retry.",
                                       finished=True)
            self._steam_set("done", "done", "Steam is back.", finished=True)
        except Exception as e:  # noqa: BLE001
            self._steam_set("failed", "error",
                            f"The Steam restart failed: {e}. Restart Steam yourself and press Play again",
                            finished=True)

    @api_method
    def steam_restart_status(self):
        return {"ok": True, **self._steam_restart}

