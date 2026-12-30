"""Session supervisor: the state machine behind the launcher.

Stdlib only. Every public method returns a JSON-safe dict and never raises. The service calls
tick() about once per second; no step blocks for more than about a second. State is persisted to
<home>/sessions/<sid>/state.json (+ events.jsonl) so a restarted service resumes the session.

The room password is only ever held in memory (self._password) from start_session until the runner
has been started, then dropped. It is never written to state, events, return values or logs.
The launcher never stops the game process.
"""
from __future__ import annotations

import json
import secrets
import threading
import time
from pathlib import Path

from launcher.api_support import ApiError, write_json_atomic
from launcher.preflight import PreflightMixin
from launcher.save_folders import SaveFoldersMixin
from launcher.session_constants import (  # noqa: F401 - the constants are re-exported for the tests and callers
    ACTIVE_PHASES, CLEAN_STOP_MARGIN, CONNECT_TIMEOUT, CONSOLE_CHUNK, EXE_NAME, HEADLINES, INSTALL_RETRY,
    KEEP_INSTALLED, LAUNCH_TIMEOUT, PHASES, REDIRECT_SETTLE, REDIRECT_STATUS_TIMEOUT, RUNNER_STOP_BUDGET,
    SAVE_MODE, STEAM_CLOSE_TIMEOUT, STEAM_POLL, STEAM_START_TIMEOUT, STOP_NOTE_AFTER, TAIL_PHASES,
    TUTORIAL_RELEASE_MARKER, UNINSTALL_AFTER_SESSION,
)
from launcher.session_install import SessionInstallMixin
from launcher.session_phases import SessionPhasesMixin
from launcher.session_recovery import SessionRecoveryMixin
from launcher.session_start import SessionStartMixin
from launcher.session_tail import SessionTailMixin
from launcher.session_texts import (  # noqa: F401 - re-exported for the tests and callers
    CLEAR_TEXT, CLOUD_TEXT, EVICTED_TEXT, GAME_QUIT_TEXT, GAME_UPDATE_PENDING_TEXT, GAME_UPDATED_TEXT,
    REDIRECT_REFUSED_TEXT, RELAUNCHED_TEXT, RELEASE_EXE_TEXT, RELEASE_UNINSTALL_HINT,
)
from launcher.session_views import SessionViewsMixin
from launcher.steam_restart import SteamRestartMixin

LAUNCHER_VERSION = "0.1.0"


def _default_deps() -> dict:
    from launcher import install as install_mod
    from launcher import profiles as profiles_mod
    from launcher import roominfo, runner, saves, status, steam
    return {
        "save_manager": lambda layout, home, probes: saves.SaveManager(layout.app_dir, home, probes),
        "runner": runner, "install": install_mod, "profiles": profiles_mod,
        "fetch_room_info": roominfo.fetch_room_info,
        "update_state": steam.app_update_state, "exe_hash": install_mod.sha256_file,
        "launch_game": steam.launch_game, "steam_shutdown": steam.shutdown_steam, "steam_start": steam.start_steam,
        "status_aggregator": status.StatusAggregator,
    }


class Supervisor(
    SessionRecoveryMixin,
    SteamRestartMixin,
    SessionTailMixin,
    SessionPhasesMixin,
    PreflightMixin,
    SaveFoldersMixin,
    SessionStartMixin,
    SessionInstallMixin,
    SessionViewsMixin,
):
    """Session state machine behind the launcher; every public method returns a JSON-safe dict."""

    def __init__(self, home, repo, *, layout_provider, probes, clock=time.time, deps=None):
        self.home, self.repo = Path(home), Path(repo)
        self.layout_provider, self.probes, self.clock = layout_provider, probes, clock
        d = _default_deps()
        d.update(deps or {})
        self.d = d
        self.R, self.I, self.P = d["runner"], d["install"], d["profiles"]
        self._lock = threading.RLock()
        self._layout = None
        self._sm_obj = None
        self._agg = None
        self._h = None
        self._password = None
        self._pending = None
        self._startup_error = None
        self._room_state = None  # (state, text) of the last room check
        self.state = None
        self.redirect_settle = float(d.get("redirect_settle", REDIRECT_SETTLE))
        self.redirect_status_timeout = float(d.get("redirect_status_timeout", REDIRECT_STATUS_TIMEOUT))
        self.recovery_note = None
        self._pf_game = None      # {"buildid", "exe_size", "exe_mtime_ns"} from the last preflight
        self._exe_job = None      # post-start exe re-hash: {"stamp", "thread", "result"}
        self.install_recovery_note = None
        self.keep_installed = bool(d.get("keep_installed", KEEP_INSTALLED))
        self.uninstall_after = bool(d.get("uninstall_after_session", UNINSTALL_AFTER_SESSION))
        self._install_retry_t = 0.0
        self._steam_restart = {"state": "idle", "step": "", "text": "", "started": None, "finished": None}
        self._steam_thread = None
        # {pid, folder, template}: old slot files to move aside during the next Steam restart
        self._pending_clear = None
        self.steam_close_timeout = float(d.get("steam_close_timeout", STEAM_CLOSE_TIMEOUT))
        self.steam_start_timeout = float(d.get("steam_start_timeout", STEAM_START_TIMEOUT))
        self._steam_sleep = d.get("steam_sleep", time.sleep)
        self._steam_clock = d.get("steam_clock", time.monotonic)
        try:
            self._resume()
        except Exception as e:  # noqa: BLE001
            self.state = None
            self._startup_error = f"{type(e).__name__}: {e}"
        self._recover_stale_flag()
        self._recover_stale_install()

    def _now(self):
        return self.clock()

    def _utc(self, t=None):
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self._now() if t is None else t))

    def _new_sid(self):
        return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(self._now())) + "-" + secrets.token_hex(3)

    def _sdir(self, sid=None):
        return self.home / "sessions" / (sid or self.state["sid"])

    def _get_layout(self):
        if self._layout is None:
            try:
                self._layout = self.layout_provider()
            except Exception as e:  # noqa: BLE001
                raise ApiError("steam_not_found", f"Steam or PRAGMATA was not found: {e}")
        return self._layout

    def _redir(self):
        from launcher import redirect
        return redirect

    def _sm(self):
        if self._sm_obj is None:
            self._sm_obj = self.d["save_manager"](self._get_layout(), self.home, self.probes)
        return self._sm_obj

    def _event(self, **rec):
        if not self.state:
            return
        rec = {"t": self._utc(), **rec}
        p = self._sdir() / "events.jsonl"
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "a", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps(rec, sort_keys=True) + "\n")

    def _save(self):
        self.state["updated_utc"] = self._utc()
        write_json_atomic(self._sdir() / "state.json", self.state)

    def _set_phase(self, phase, text=""):
        st = self.state
        if st["phase"] != phase:
            st["phase"] = phase
            st["t_phase"] = self._now()
            self._event(phase=phase, text=text)
        self._save()

    def _error(self, text):
        self.state["last_error"] = text
        self._event(error=text)

    def _game_running(self):
        """True / False, or None when the probe cannot tell."""
        try:
            return bool(self.probes.game_processes())
        except Exception:  # noqa: BLE001
            return None

    def _handle(self):
        if self._h is None and self.state and self.state.get("runner_pid"):
            self._h = self.R.attach(self._sdir())
        return self._h

    def _make_agg(self):
        st = self.state
        if self._agg is None and st.get("run_dir"):
            layout = self._get_layout()
            self._agg = self.d["status_aggregator"](
                st["run_dir"], Path(layout.game_dir) / "reframework" / "data",
                self.repo / "worlds" / "pragmata" / "catalog.json", clock=self.clock,
                **({"player": True} if self._is_release_build() else {}))
        return self._agg

    def _runner_exited(self):
        """True when the runner is gone (or was never started)."""
        h = self._handle()
        if h is None:
            return True
        return bool(self.R.wait_stopped(h, 0).get("exited"))


def build_default(home, repo, supervisor_class=None):
    """Wire the real modules: Steam layout detection, process probes, the Cloud toggle."""
    from launcher import steam

    cache = {}

    def layout_provider():
        if "l" not in cache:
            cache["l"] = steam.detect()
        return cache["l"]

    class Probes:
        game_processes = staticmethod(steam.game_processes)
        running_app_id = staticmethod(steam.running_app_id)
        steam_running = staticmethod(steam.steam_running)
        steam_ready = staticmethod(steam.steam_ready)

        @staticmethod
        def cloud_state():
            return steam.cloud_status(layout_provider())

        @staticmethod
        def cloud_confirmed(profile_id):
            return steam.cloud_status(layout_provider())["state"] == "off"

    return (supervisor_class or Supervisor)(home, repo, layout_provider=layout_provider, probes=Probes())
