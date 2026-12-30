"""Command line of the live session runner: the argument parser, its checks and the entry point."""

from __future__ import annotations

import argparse
import uuid
from pathlib import Path
from typing import Any, Callable, Optional

from bridge.config import REMOTE_HOSTS, validate_loopback_url, validate_remote_url
from bridge.native_session_grant import SESSION_GRANT_FAMILIES
from live_runner.constants import (
    ALLOWED_HOSTS, DEFAULT_INTERVAL, GRANT_WINDOW_SECONDS, MAX_INTERVAL, RECONNECT_BUDGET_SECONDS, SessionError,
    WEAPON_SETTLE_SECONDS, WEAPON_UI_QUIET_SECONDS,
)
from live_runner.grant_config import GrantConfig
from live_runner.run import ws_url, execute, open_run, refuse


ROOT = Path(__file__).resolve().parents[1]


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Live session runner: observer.json -> three detectors -> Journal "
                                            "-> LocationChecks -> receipts -> grants.")
    p.add_argument("--catalog", required=True)
    p.add_argument("--draft", required=True,
                   help="location positions file (data/location_positions.json; a full location draft also works)")
    p.add_argument("--watch", default=str(ROOT / "data" / "state_units_watch.json"))
    p.add_argument("--run-dir", default=None, help="NEW run dir (default runtime/v3-live-session-<ts>)")
    p.add_argument("--session-root", default=str(ROOT / "runtime" / "v3-sessions"))
    p.add_argument("--seed", default=None)
    p.add_argument("--slot", default=None)
    p.add_argument("--team", type=int, default=0)
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=38281)
    p.add_argument("--remote-host", default=None,
                   help="opt in to a TLS connection wss://HOST:PORT; HOST must be exactly one of "
                        + ",".join(REMOTE_HOSTS)
                        + " (--host must stay default; use --password-env for a room password)")
    p.add_argument("--password-env", default=None, help="env var holding the room password (never printed)")
    # The exact name wins over prefix matching onto --password-env; it is always refused and never echoed.
    p.add_argument("--password", default=None, help=argparse.SUPPRESS)
    p.add_argument("--observer", default=None, help="live observer.json path")
    p.add_argument("--interval", type=float, default=DEFAULT_INTERVAL)
    p.add_argument("--stop-file", default=None, help="launcher stop request: when this path appears the run stops "
                   "cleanly (stopped=stop_request); refused if it already exists at startup; never deleted here")
    p.add_argument("--goal", choices=("off", "on"), default="on",
                   help="send CLIENT_GOAL when the catalog goal chapter is cleared (default on; no-op if "
                        "the catalog has no goal)")
    p.add_argument("--grants", choices=("off", "proven"), default="off")
    p.add_argument("--save-aware", action="store_true",
                   help="track which delivered grants the game save holds (needs ENABLE_SAVE_OBSERVER in Lua); "
                   "an unsaved grant lost by a crash/quit is re-delivered ONCE at the next load "
                   "(weapons only with --redeliver-weapons)")
    p.add_argument("--redeliver-weapons", action="store_true",
                   help="with --save-aware: also re-deliver weapon grants lost unsaved (once, through the normal "
                   "weapon path: gates, Shelter hold, in-frame executor; already-owned = no native call). "
                   "Default off")
    p.add_argument("--save-guard", action="store_true",
                   help="record a save fingerprint at the first load; a later mismatch blocks grants "
                   "(wrong_save_suspected)")
    p.add_argument("--rack-placeholder-luna", type=int, default=0, metavar="QTY",
                   help="weapon-rack suppression placeholder: deliver QTY Lunafilament once per accepted rack check "
                   "location (needs --grants proven with proven_resource; default 0 = off)")
    p.add_argument("--rack-check-on-inspect", action="store_true",
                   help="send the weapon rack check on the first rack_inspect event of any rack of the weapon "
                   "(rack_get stays a fallback); default off")
    p.add_argument("--rem-echo", action="store_true",
                   help="auto-send the world-pickup check of an AP-delivered REM at delivery time. Default off: "
                   "the REM world pickup survives both AP ownership and the hand-in and sends its own check; "
                   "without this flag the echo is only logged as skipped")
    p.add_argument("--rack-markers", action="store_true",
                   help="experimental: write <data-root>/pragmata_ap/rack_markers.json (unchecked rack weapon ids); "
                   "default off")
    p.add_argument("--notify", choices=("on", "off"), default="off",
                   help="write in-game receive toasts (bridge.ap_notify) after each CLEAN grant; best effort")
    for a in ("data-root", "nonce", "runner-id", "build-id", "run-label", "operator-attestation",
              "operator-authorization-ref", "exe-sha256", "loader-sha256", "code-pointer-hex"):
        p.add_argument("--" + a, default=None)
    p.add_argument("--grant-families", default="proven",
                   help="comma list from proven,proven_resource,inventory_resource,key_item,perk_unlock,weapon "
                   "(only with --grants proven)")
    p.add_argument("--weapon-settle-seconds", type=float, default=WEAPON_SETTLE_SECONDS,
                   help="send a weapon receipt only after game mode was ready this long "
                   "(0 with --weapon-ui-quiet-seconds 0 = off; "
                   "that also disables the scene-stable / pause / spacing pre-gates)")
    p.add_argument("--weapon-ui-quiet-seconds", type=float, default=WEAPON_UI_QUIET_SECONDS,
                   help="send a weapon receipt only after no new popup_capture event for this long")
    p.add_argument("--valid-seconds", type=float, default=GRANT_WINDOW_SECONDS,
                   help="LEASE length: each authorization lapses this long after it is written (<= 3540); "
                   "renewed while the runner is healthy")
    p.add_argument("--lease-renew-seconds", type=float, default=None,
                   help="rewrite the authorization this often (default --valid-seconds / 3; must be < --valid-seconds)")
    p.add_argument("--hello-timeout", type=float, default=30.0)
    p.add_argument("--break-stale-lock", action="store_true",
                   help="remove a session.lock whose holder pid is not alive (never automatic)")
    p.add_argument("--break-unreadable-lock", action="store_true",
                   help="remove an empty / unparseable session.lock (no pid to check; only when no "
                        "other run is active; logged)")
    p.add_argument("--reconnect-budget", type=float, default=RECONNECT_BUDGET_SECONDS,
                   help="seconds of failed transient reconnects per outage before stopping")
    return p


def check_args(a: argparse.Namespace) -> Optional[GrantConfig]:
    """Validate the arguments (loopback or allowed remote host only); return the grant config when grants are on."""
    if getattr(a, "password", None) is not None:
        raise SessionError("--password is not accepted on the command line; "
                           "put it in an env var and pass --password-env NAME")
    if not 0 < a.interval <= MAX_INTERVAL:
        raise SessionError(f"--interval must be in (0, {MAX_INTERVAL}]")
    if getattr(a, "stop_file", None) and Path(a.stop_file).exists():
        raise SessionError("refusing an existing stop file (stale stop request; the launcher must remove it)")
    if a.run_dir and Path(a.run_dir).exists():
        raise SessionError("refusing an existing run dir")
    if not 0 < a.reconnect_budget <= 86400:
        raise SessionError("--reconnect-budget must be in (0, 86400]")
    fams = frozenset(x.strip() for x in a.grant_families.split(",") if x.strip())
    if not fams or not fams <= SESSION_GRANT_FAMILIES:
        raise SessionError("--grant-families must be a non-empty comma list from "
                           + ",".join(sorted(SESSION_GRANT_FAMILIES)))
    if a.remote_host is not None:
        if a.host != "127.0.0.1":
            raise SessionError("--remote-host cannot be combined with --host")
        if a.remote_host not in REMOTE_HOSTS:
            raise SessionError("--remote-host must be one of " + ", ".join(REMOTE_HOSTS))
        if not 0 < a.port < 65536:
            raise SessionError("--port out of range")
        try:
            validate_remote_url(ws_url(a))
        except ValueError as exc:
            raise SessionError(str(exc)) from None
    else:
        if a.host not in ALLOWED_HOSTS:
            raise SessionError("only 127.0.0.1 / localhost is allowed")
        if not 0 < a.port < 65536:
            raise SessionError("--port out of range")
        validate_loopback_url(f"ws://{a.host}:{a.port}")
    if not (a.seed and a.slot and a.observer):
        raise SessionError("live mode needs --seed, --slot and --observer")
    if a.grants == "off":
        if fams != {"proven"}:
            raise SessionError("--grant-families is only meaningful with --grants proven")
        return None
    need = ("data_root", "runner_id", "build_id", "run_label", "operator_attestation",
            "operator_authorization_ref", "exe_sha256", "loader_sha256", "code_pointer_hex")
    missing = [n for n in need if not getattr(a, n)]
    if missing:
        raise SessionError("--grants proven needs " + ", ".join("--" + n.replace("_", "-") for n in missing))
    return GrantConfig(data_root=a.data_root, nonce=a.nonce or "v3live-" + uuid.uuid4().hex[:16],
                       runner_id=a.runner_id, build_id=a.build_id, run_label=a.run_label,
                       operator_attestation=a.operator_attestation,
                       operator_authorization_ref=a.operator_authorization_ref, exe_sha256=a.exe_sha256,
                       loader_sha256=a.loader_sha256, code_pointer_hex=a.code_pointer_hex,
                       valid_seconds=a.valid_seconds, lease_renew_seconds=a.lease_renew_seconds,
                       hello_timeout=a.hello_timeout, families=fams)


def main(argv: Optional[list[str]] = None, *, connect: Optional[Callable] = None,
         reader: Any = None, grant_pump_factory: Optional[Callable] = None,
         stop: Optional[Callable[[], bool]] = None, echo: Callable[[str], None] = print) -> int:
    """Parse and check the arguments, open the run and execute it. The keyword arguments are test hooks."""
    a = build_parser().parse_args(argv)
    try:
        grant_cfg = check_args(a)
    except (SessionError, ValueError, OSError) as exc:
        return refuse(exc, echo)
    run = open_run(a, grant_cfg, echo)
    if run is None:
        return 2
    return execute(run, connect=connect, reader=reader, grant_pump_factory=grant_pump_factory, stop=stop, echo=echo)
