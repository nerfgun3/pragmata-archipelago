"""Timeouts, phase names and headlines shared by the session supervisor modules."""
PHASES = ("idle", "saves_in", "runner_start", "game_launch", "playing", "game_exited",
          "runner_stop", "done", "needs_user")
ACTIVE_PHASES = tuple(p for p in PHASES if p not in ("idle", "done"))
CONNECT_TIMEOUT = 60.0      # runner_start: wait for "connected"
LAUNCH_TIMEOUT = 180.0      # game_launch: wait for the game process
CLEAN_STOP_MARGIN = 45.0    # the runner's clean-stop time once its last in-flight delivery has ended


def _worst_inflight_seconds():
    """The longest the runner can block in shutdown_grants on one in-flight native grant (from the bridge constants).

    A weapon grant waits WEAPON_READY_DEADLINE + WEAPON_SWAP_DECISION + 90 s; any other grant its response_timeout
    (default READY_DEADLINE + 30 s)."""
    try:
        from bridge import native_session_grant as g
        return max(g.READY_DEADLINE_SECONDS + 30.0,
                   g.WEAPON_READY_DEADLINE_SECONDS + g.WEAPON_SWAP_DECISION_SECONDS + 90.0)
    except Exception:  # noqa: BLE001 - bridge unimportable: fall back to the worst-case figure (about 12 minutes)
        return 690.0


RUNNER_STOP_BUDGET = _worst_inflight_seconds() + CLEAN_STOP_MARGIN   # 735 s
STOP_NOTE_AFTER = 10.0      # show the "finishing the last item delivery" note once the stop has taken this long
CONSOLE_CHUNK = 64 * 1024
TAIL_PHASES = ("game_exited", "runner_stop")
# The AP saves live in their own folder (save redirect); the normal saves are never moved.
HEADLINES = {"idle": "Ready.", "saves_in": "Preparing your AP save...", "runner_start": "Connecting to the room...",
             "game_launch": "Starting PRAGMATA...", "playing": "Playing. You can close this window.",
             "game_exited": "Finishing up...", "runner_stop": "Finishing up...",
             "done": "Done. Your AP save is kept for next time."}
SAVE_MODE = "redirect"      # the only save mode; recorded in the session state
REDIRECT_SETTLE = 10.0      # redirect tail: AP folder quiet for this long after the game process is gone
# The Lua module decides at script load and refuses by itself when it loads later than 20 s, so a boot with no report
# after this long never redirected.
REDIRECT_STATUS_TIMEOUT = 30.0
EXE_NAME = "PRAGMATA.exe"
UNINSTALL_AFTER_SESSION = True   # master switch (deps["uninstall_after_session"])
KEEP_INSTALLED = False           # dev override: keep the bundle installed after a session (deps["keep_installed"])
STEAM_CLOSE_TIMEOUT = 90.0       # restart_steam: wait this long for steam.exe to be gone (nothing is forced)
STEAM_START_TIMEOUT = 120.0      # restart_steam: wait this long for Steam to be logged in again
STEAM_POLL = 1.0
INSTALL_RETRY = 10.0             # needs_user("install"): retry the uninstall this often


TUTORIAL_RELEASE_MARKER = "release_tutorial_hold"
