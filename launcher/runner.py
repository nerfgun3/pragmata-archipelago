"""Live runner process control.

Composes the runner command line (the code form of the runner command template), starts the
runner detached, attaches to a running one, requests a clean stop via the stop file, and waits for
the clean-stop evidence. Stdlib only. It never hard-kills on its own (see force_kill).
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent

from bridge.slot_key import slot_key, slot_name_error  # noqa: E402
from launcher import paths as _paths  # noqa: E402

# Pinned build identity passed to the runner.
PINS = {
    "exe_sha256": "7f5e69e9d75780dc105d3500a9f3577939724d56c3bc3ac64a7d57ae70b9b979",
    "loader_sha256": "cb1acc11be71184be1eb5c29ccea2db156a55eee861686b71bbc522865d2c98a",
    "code_pointer_hex": "0x140831110",
    "build_id": "pragmata-current-7f5e69e9d757",
}
DEFAULT_DRAFT = "data/location_positions.json"  # the runner's --draft file: guid -> scene, spawn id, position
GRANT_FAMILIES = "proven,proven_resource,key_item,perk_unlock,weapon,inventory_resource,mod,capacity"
PASSWORD_ENV = "PRAGMATA_AP_ROOM_PASSWORD"
REMOTE_HOST = "archipelago.gg"
_SAFE_NAME = re.compile(r"[A-Za-z0-9._-]{1,64}\Z")  # the runner's own seed/slot pattern

CREATE_NO_WINDOW = 0x08000000
CREATE_NEW_PROCESS_GROUP = 0x00000200


class RunnerError(Exception):
    pass


CURRENT_CATALOG = "worlds/pragmata/catalog.json"
CATALOG_ARCHIVE = "data/catalog_archive"   # every released catalog: catalog_v3-<version>-<sha12>.json (byte-exact)


def _sha256_file(path) -> str:
    import hashlib
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def known_catalog_sha(repo, profile, home=None) -> str | None:
    """The catalog sha256 this profile's seed was generated with (runner-written slot_info.json), or None."""
    p = _paths.sessions_root(repo, home) / f"{profile.seed_name}-{slot_key(profile.slot)}" / "slot_info.json"
    try:
        sha = json.loads(p.read_text(encoding="utf-8")).get("catalog_sha256")
    except (OSError, ValueError, AttributeError):
        return None
    return sha.lower() if isinstance(sha, str) and re.fullmatch(r"[0-9a-fA-F]{64}", sha) else None


def resolve_catalog(repo, profile, home=None) -> str:
    """Repo-relative catalog path that matches the profile's seed.

    Unknown sha (new seed): the current catalog. Known sha: the current catalog if it matches, else the
    archived file with that exact sha256 (verified by hashing). No match: RunnerError, never a fallback.
    """
    repo = Path(repo)
    sha = known_catalog_sha(repo, profile, home)
    if sha is None:
        return CURRENT_CATALOG
    cur = repo / CURRENT_CATALOG
    if cur.is_file() and _sha256_file(cur) == sha:
        return CURRENT_CATALOG
    arch = repo / CATALOG_ARCHIVE
    for f in sorted(arch.glob(f"catalog_v3-*-{sha[:12]}.json")) if arch.is_dir() else ():
        if _sha256_file(f) == sha:
            return f"{CATALOG_ARCHIVE}/{f.name}"
    raise RunnerError(f"This seed was generated with a catalog version (sha {sha[:12]}) that is not in the "
                      f"catalog archive ({CATALOG_ARCHIVE}). Restore that catalog file there before playing.")


@dataclass
class Scope:
    sid: str
    confirmed_utc: str
    seed: str
    slot: str
    save_gen: int
    grants: str = "proven"
    families: tuple = tuple(GRANT_FAMILIES.split(","))

    def attestation_text(self) -> str:
        return (f"launcher start dialog confirmed by player {self.confirmed_utc}: "
                f"seed={self.seed} slot={self.slot} save_gen={self.save_gen} grants={self.grants}")


def compose_argv(profile, layout, *, repo=REPO, session_dir=None, run_dir, stop_file, scope,
                 pins=PINS, python_exe=None, draft=None, break_stale_lock=False,
                 password=False, home=None) -> list[str]:
    repo = Path(repo)
    if not isinstance(profile.seed_name, str) or not _SAFE_NAME.match(profile.seed_name):
        raise RunnerError(f"seed {profile.seed_name!r} must match [A-Za-z0-9._-]{{1,64}}")
    err = slot_name_error(profile.slot)
    if err:
        raise RunnerError(err)
    catalog_rel = resolve_catalog(repo, profile, home)
    draft_rel = draft if draft is not None else DEFAULT_DRAFT
    dpath = Path(draft_rel)
    if not (dpath if dpath.is_absolute() else repo / dpath).is_file():
        raise RunnerError(f"location draft not found: {draft_rel}")
    py = python_exe or _paths.python_exe(repo).as_posix()
    data_root = Path(layout.game_dir).as_posix() + "/reframework/data"
    host = profile.host.lower()
    if host == REMOTE_HOST:
        conn = ["--remote-host", REMOTE_HOST, "--port", str(profile.port)]
    elif host in ("127.0.0.1", "localhost"):
        conn = ["--host", "127.0.0.1", "--port", str(profile.port)]
    else:
        raise RunnerError(f"host {profile.host!r} not allowed")
    argv = [str(py), "-I", "tools/live_session.py",
            "--catalog", catalog_rel,
            "--draft", str(draft_rel),
            "--slot", profile.slot,
            "--observer", data_root + "/pragmata_ap/observer.json",
            "--grants", scope.grants,
            "--seed", profile.seed_name, *conn,
            "--grant-families", ",".join(scope.families),
            "--goal", "on", "--notify", "on", "--save-aware", "--save-guard", "--redeliver-weapons",
            "--rack-placeholder-luna", "100", "--rack-check-on-inspect", "--rack-markers",
            "--valid-seconds", "300", "--lease-renew-seconds", "100",
            "--session-root", _paths.sessions_arg(repo, home),
            "--data-root", data_root,
            "--runner-id", "live-session-runner",
            "--build-id", pins["build_id"],
            "--run-label", f"launcher-{scope.sid}",
            "--operator-attestation", scope.attestation_text(),
            "--operator-authorization-ref", f"launcher-{scope.sid}",
            "--exe-sha256", pins["exe_sha256"],
            "--loader-sha256", pins["loader_sha256"],
            "--code-pointer-hex", pins["code_pointer_hex"]]
    if password:
        argv += ["--password-env", PASSWORD_ENV]
    if break_stale_lock:
        argv.append("--break-stale-lock")
    argv += ["--run-dir", str(run_dir), "--stop-file", str(stop_file)]
    return argv


# ---------------------------------------------------------------- process probes

_STILL_ACTIVE = 259
_QUERY_LIMITED = 0x1000
_SYNCHRONIZE = 0x00100000


def _kernel32():
    import ctypes
    from ctypes import wintypes
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.OpenProcess.restype = wintypes.HANDLE
    k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    k.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                             ctypes.POINTER(wintypes.DWORD)]
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    return k, ctypes, wintypes


def is_alive(pid, *, expect_image=("python.exe", "pythonw.exe")) -> bool:
    """True when pid is a running process whose image basename is in expect_image (pid-reuse guard)."""
    if not isinstance(pid, int) or pid <= 0:
        return False
    k, ctypes, wintypes = _kernel32()
    h = k.OpenProcess(_QUERY_LIMITED | _SYNCHRONIZE, False, pid)
    if not h:
        return False
    try:
        code = wintypes.DWORD()
        if not k.GetExitCodeProcess(h, ctypes.byref(code)) or code.value != _STILL_ACTIVE:
            return False
        buf = ctypes.create_unicode_buffer(1024)
        n = wintypes.DWORD(1024)
        if not k.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n)):
            return False
        base = buf.value.replace("\\", "/").rsplit("/", 1)[-1].lower()
        return base in tuple(x.lower() for x in expect_image)
    finally:
        k.CloseHandle(h)


def exit_code_of(pid):
    """Exit code of a finished process if the OS still lets us read it, else None."""
    k, ctypes, wintypes = _kernel32()
    h = k.OpenProcess(_QUERY_LIMITED, False, pid)
    if not h:
        return None
    try:
        code = wintypes.DWORD()
        if k.GetExitCodeProcess(h, ctypes.byref(code)) and code.value != _STILL_ACTIVE:
            return int(code.value)
        return None
    finally:
        k.CloseHandle(h)


# ---------------------------------------------------------------- lifecycle

@dataclass
class RunnerHandle:
    pid: int
    session_dir: Path
    run_dir: Path
    stop_file: Path
    started_utc: str = ""
    argv: list = field(default_factory=list)
    proc: object = None  # Popen, only for a runner started by this process


def _utc() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _arg_after(argv, flag):
    try:
        return argv[argv.index(flag) + 1]
    except (ValueError, IndexError):
        raise RunnerError(f"argv has no {flag}")


def _atomic_write_json(path: Path, data: dict) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def start(argv, *, session_dir, password=None, popen=subprocess.Popen, cwd=None) -> RunnerHandle:
    session_dir = Path(session_dir)
    session_dir.mkdir(parents=True, exist_ok=True)
    run_dir = Path(_arg_after(argv, "--run-dir"))
    stop_file = Path(_arg_after(argv, "--stop-file"))
    env = dict(os.environ)
    if password:
        env[PASSWORD_ENV] = password
    else:
        env.pop(PASSWORD_ENV, None)
    with open(session_dir / "runner.stdout.log", "ab") as out:
        proc = popen(list(argv), cwd=str(cwd or REPO), env=env, stdin=subprocess.DEVNULL,
                     stdout=out, stderr=subprocess.STDOUT, close_fds=True,
                     creationflags=CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP)
    h = RunnerHandle(pid=proc.pid, session_dir=session_dir, run_dir=run_dir, stop_file=stop_file,
                     started_utc=_utc(), argv=list(argv), proc=proc)
    _atomic_write_json(session_dir / "runner.json", {
        "pid": h.pid, "argv": h.argv, "started_utc": h.started_utc,
        "run_dir": str(run_dir), "stop_file": str(stop_file)})
    return h


def attach(session_dir, *, alive=None) -> RunnerHandle | None:
    alive = alive or is_alive
    session_dir = Path(session_dir)
    try:
        d = json.loads((session_dir / "runner.json").read_text(encoding="utf-8"))
        pid = d["pid"]
        h = RunnerHandle(pid=pid, session_dir=session_dir, run_dir=Path(d["run_dir"]),
                         stop_file=Path(d["stop_file"]), started_utc=d.get("started_utc", ""),
                         argv=list(d.get("argv", [])))
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return h if alive(pid) else None


def request_stop(handle) -> bool:
    """Create the stop file (exclusive). True if created now, False if it already existed."""
    handle.stop_file.parent.mkdir(parents=True, exist_ok=True)
    try:
        with open(handle.stop_file, "x", encoding="utf-8") as f:
            f.write(_utc() + "\n")
        return True
    except FileExistsError:
        return False


def _has_stop_event(run_dir: Path) -> bool:
    try:
        with open(run_dir / "run_log.jsonl", encoding="utf-8", errors="replace") as f:
            for line in f:
                if '"stop"' in line:
                    try:
                        if json.loads(line).get("event") == "stop":
                            return True
                    except ValueError:
                        pass
    except OSError:
        pass
    return False


def wait_stopped(handle, timeout, *, poll=0.5, sleep=time.sleep, clock=time.monotonic,
                 alive=None, exit_code=None) -> dict:
    alive = alive or is_alive
    exit_code = exit_code or exit_code_of
    deadline = clock() + timeout
    while True:
        if not alive(handle.pid):
            summary = None
            sp = Path(handle.run_dir) / "summary.json"
            if sp.is_file():
                try:
                    summary = json.loads(sp.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    summary = {}
            clean = summary is not None or _has_stop_event(Path(handle.run_dir))
            code = handle.proc.poll() if handle.proc is not None else exit_code(handle.pid)
            res = {"clean": clean, "stopped": (summary or {}).get("stopped"), "exited": True}
            if code is not None:
                res["exit_code"] = code
            return res
        if clock() >= deadline:
            return {"clean": False, "stopped": None, "exited": False, "timed_out": True}
        sleep(poll)


def force_kill(handle, *, confirmed: bool, killer=None) -> None:
    """Hard-kill the runner. WARNING: an in-flight item delivery can become ambiguous (the game may
    have applied it while the receipt was never recorded). Only the player may decide this; the
    launcher never calls it without an explicit confirmation."""
    if confirmed is not True:
        raise RunnerError("force_kill needs the user's explicit confirmation (confirmed=True)")
    if killer is not None:
        killer(handle.pid)
        return
    subprocess.run(["taskkill", "/PID", str(handle.pid), "/F"], check=False,
                   creationflags=CREATE_NO_WINDOW)
