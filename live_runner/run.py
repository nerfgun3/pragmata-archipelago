"""Prepares and runs one live session: open the journal under its lock, build the session, run, write the summary."""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import json
import os
import time
from pathlib import Path
from typing import Any, Callable, Optional

from bridge.acquisition_matcher import load_location_table
from bridge.catalog import load_catalog
from bridge.journal import Journal
from bridge.stage_item_check_source import slot_scope
from bridge.state_units import load_watch_mapping
from live_runner.connection import run_live
from live_runner.constants import SessionError
from live_runner.grant_config import GrantConfig
from live_runner.observer_io import ObserverFileReader, StopFileWatch, StopRequested
from live_runner.session import RunnerSession
from live_runner.session_store import (
    ceiling_of, utc_stamp, load_draft_positions, load_watch_names, load_weapon_items, open_session,
    session_dir_for, SessionLock,
)


ROOT = Path(__file__).resolve().parents[1]


def ws_url(a: argparse.Namespace) -> str:
    if a.remote_host is not None:
        return f"wss://{a.remote_host}:{a.port}"
    return f"ws://{a.host}:{a.port}"


@dataclasses.dataclass
class Run:
    """Everything ``open_run`` prepared for one run: validated arguments, loaded data, the open journal and lock."""
    args: argparse.Namespace
    grant_cfg: Optional[GrantConfig]
    catalog: Any
    table: Any
    masks: dict
    state_unit_bindings: dict
    seed: str
    slot: str
    journal: Journal
    resumed: bool
    lock: SessionLock
    state_dir: Path
    journal_path: str
    session_meta: Path
    run_dir: Path


def refuse(exc: Exception, echo: Callable[[str], None]) -> int:
    """Print the refusal line for a startup error and return the process exit code."""
    echo("refused " + json.dumps({"error": type(exc).__name__, "detail": str(exc)[:200]}))
    return 2


def open_run(a: argparse.Namespace, grant_cfg: Optional[GrantConfig], echo: Callable[[str], None]) -> Optional[Run]:
    """Load the catalog and tables, open the session journal under its lock and create the run dir.

    A refusal prints one line and returns None, with the journal and lock released."""
    journal: Optional[Journal] = None
    lock: Optional[SessionLock] = None
    try:
        catalog = load_catalog(a.catalog)
        table = load_location_table(a.catalog, a.draft)
        masks, state_unit_bindings = load_watch_mapping(a.watch)
        seed, slot = a.seed, a.slot
        slot_scope(seed, slot)
        run_dir = a.run_dir or str(ROOT / "runtime" / f"v3-live-session-{utc_stamp()}")
        if Path(run_dir).exists():
            raise SessionError("refusing an existing run dir")
        state_dir = session_dir_for(a.session_root, seed, slot)
        journal, resumed, lock = open_session(
            state_dir, seed=seed, slot=slot, team=a.team, attestation=None,
            catalog_sha256=catalog.sha256, break_stale_lock=a.break_stale_lock,
            grant_families=grant_cfg.families if grant_cfg is not None else None,
            break_unreadable_lock=a.break_unreadable_lock)
        if lock.broken:
            echo(f"session lock broken ({lock.broken}) by explicit flag")
        jpath, meta = str(state_dir / "journal.sqlite"), state_dir / "session.json"
        rd = Path(run_dir)
        rd.mkdir(parents=True, exist_ok=False)
    except (SessionError, ValueError, OSError) as exc:
        if journal is not None:
            journal.close()
        if lock is not None:
            lock.release()
        refuse(exc, echo)
        return None
    return Run(args=a, grant_cfg=grant_cfg, catalog=catalog, table=table, masks=masks,
               state_unit_bindings=state_unit_bindings, seed=seed, slot=slot, journal=journal, resumed=resumed,
               lock=lock, state_dir=state_dir, journal_path=jpath, session_meta=meta, run_dir=rd)


def build_session(a: argparse.Namespace, *, journal: Journal, catalog, table, masks, state_unit_bindings: dict,
                  run_dir: Path, state_dir: Optional[Path], journal_path: str, session_meta: Optional[Path],
                  grant_cfg: Optional[GrantConfig], grant_pump_factory: Optional[Callable] = None) -> "RunnerSession":
    """The session for the parsed arguments ``a``: constructor arguments plus the options set after construction."""
    sess = RunnerSession(journal=journal, catalog=catalog, table=table, masks=masks,
                     state_unit_bindings=state_unit_bindings, seed=a.seed, slot_name=a.slot, run_dir=run_dir,
                     grants=a.grants, grant_cfg=grant_cfg, grant_pump_factory=grant_pump_factory,
                     state_dir=state_dir, journal_path=journal_path,
                     team=a.team, session_meta=session_meta, goal=a.goal,
                     watch_names=load_watch_names(a.watch),
                     grant_ceiling=ceiling_of(session_meta, grant_cfg),
                     notify=a.notify,
                     weapon_items=load_weapon_items(a.catalog),
                     weapon_settle_seconds=a.weapon_settle_seconds, weapon_ui_quiet_seconds=a.weapon_ui_quiet_seconds,
                     save_aware=a.save_aware, save_guard=a.save_guard,
                     redeliver_weapons=a.redeliver_weapons, tutorial_hold=bool(a.save_guard))
    sess.stop_watch = StopFileWatch(a.stop_file, sess.log) if a.stop_file else None
    sess.rack_placeholder_qty = max(0, int(a.rack_placeholder_luna))
    sess.rack_check_on_inspect = bool(a.rack_check_on_inspect)
    sess.rem_echo_enabled = bool(a.rem_echo)
    sess.rack_markers_root = a.data_root if a.rack_markers else None
    sess.suppress_keys_root = a.data_root
    sess.stamp_shop_root = a.data_root
    sess.draft_positions = load_draft_positions(a.draft)
    return sess


def finish(sess: Optional[RunnerSession], *, journal: Journal, lock: Optional[SessionLock], run_dir: Path,
           stopped: str, detail: str, resumed: bool, echo: Callable[[str], None]) -> None:
    """Write the summary, close the session, the Journal and the lock, and print the summary line."""
    try:
        if sess is not None:
            sess.write_suppress_keys(neutral=True)
            sess.write_stamp_shop(neutral=True)
            sess.shutdown_grants()
            summary = sess.write_status("summary.json", stopped=stopped, stop_detail=detail)
            sess.log("stop", stopped=stopped)
            sess.close()
        else:                                        # refused while building the session
            summary = {"stopped": stopped, "stop_detail": detail, "session_resumed": int(resumed)}
            if lock is not None and lock.broken:
                summary["session_lock_broken_" + lock.broken] = 1
            (run_dir / "summary.json").write_text(json.dumps(summary, sort_keys=True), encoding="utf-8")
    finally:
        journal.close()
        if lock is not None:
            lock.release()
    echo("summary " + json.dumps(summary, sort_keys=True))


def execute(run: Run, *, connect: Optional[Callable] = None, reader: Any = None,
            grant_pump_factory: Optional[Callable] = None, stop: Optional[Callable[[], bool]] = None,
            echo: Callable[[str], None] = print) -> int:
    """Build the session, run the live loop until it ends, then write the summary. Returns the exit code."""
    a, journal, lock, resumed, rd = run.args, run.journal, run.lock, run.resumed, run.run_dir
    grant_cfg, seed, slot = run.grant_cfg, run.seed, run.slot
    sess: Optional[RunnerSession] = None
    stopped, detail = "end", ""
    rc = 0
    try:
        sess = build_session(a, journal=journal, catalog=run.catalog, table=run.table, masks=run.masks,
                             state_unit_bindings=run.state_unit_bindings, run_dir=rd, state_dir=run.state_dir,
                             journal_path=run.journal_path, session_meta=run.session_meta,
                             grant_cfg=grant_cfg, grant_pump_factory=grant_pump_factory)
        sess.counters["session_resumed"] = int(resumed)
        sess.log("start", grants=a.grants, resumed=resumed,
                 grant_families=sorted(sess.families) if a.grants == "proven" else [])
        if lock is not None and lock.broken:
            sess.counters["session_lock_broken_" + lock.broken] = 1
            sess.log("session_lock_broken", kind=lock.broken)
        if a.notify == "on" and grant_cfg is not None:   # live grants only
            try:                                          # best effort: never affects grants
                from bridge import ap_notify
                sess.log("notify_session_init", seq=ap_notify.init_session(grant_cfg.data_root))
                sess.counters["notify_session_init"] = 1
            except Exception as exc:  # noqa: BLE001
                sess.counters["notify_session_init_failed"] = 1
                sess.log("notify_session_init_failed", error=type(exc).__name__)
        sess.log("connect_target", host=a.remote_host or a.host, port=a.port,
                 remote=a.remote_host is not None)
        if connect is None:
            from bridge.protocol import connect_websocket
            url = ws_url(a)

            async def connect():  # noqa: E306
                return await connect_websocket(url)
        password = os.environ.get(a.password_env) if a.password_env else None
        asyncio.run(run_live(sess, reader or ObserverFileReader(a.observer, not_before=time.time() - 1.0),
                             connect=connect,
                             seed=seed, slot=slot, team=a.team, password=password,
                             interval=a.interval, stop=stop, echo=echo,
                             reconnect_budget=a.reconnect_budget))
    except KeyboardInterrupt as exc:
        stopped = "stop_request" if isinstance(exc, StopRequested) else "interrupt"
    except Exception as exc:  # noqa: BLE001 - stop cleanly; the error type goes into the summary
        refused = sess is None
        stopped = ("refused:" if refused else "error:") + type(exc).__name__
        detail = str(exc)[:200]
        rc = 2 if refused else 1
    finally:
        finish(sess, journal=journal, lock=lock, run_dir=rd, stopped=stopped, detail=detail,
               resumed=resumed, echo=echo)
    return rc
