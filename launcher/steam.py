"""Steam / PRAGMATA discovery and process probes.

Stdlib only. Every probe (registry, tasklist, opener, file reader) is injectable so tests never touch the real
machine. Nothing here writes to Steam, the registry, the game folder or saves.

Steam Cloud toggle (cloud_status): `userdata/<id>/7/remote/sharedconfig.vdf` holds
UserRoamingConfigStore/Software/Valve/Steam/apps/3357650/cloudenabled; "0" is off, "1" is on. A missing key is
reported "unknown": the account-wide Cloud setting is not stored in this file, so absence proves nothing.
"""
from __future__ import annotations

import csv
import io
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

APP_ID = 3357650
STEAM_URL = f"steam://rungameid/{APP_ID}"
GAME_EXES = ("pragmata.exe", "crashreport.exe")
STEAM_KEY = r"Software\Valve\Steam"


class SteamError(Exception):
    """Steam or game not found / not usable."""


class ProbeError(Exception):
    """A process probe could not give a trustworthy answer."""


# ---------------------------------------------------------------- VDF

def parse_vdf(text: str) -> dict:
    """Parse Valve KeyValues text into nested dicts (values are str)."""
    toks = _tokenize(text)
    pos = 0

    def block() -> dict:
        nonlocal pos
        out: dict = {}
        while pos < len(toks):
            kind, val = toks[pos]
            if kind == "close":
                pos += 1
                return out
            if kind != "str":
                raise ValueError("unexpected '{' in VDF")
            pos += 1
            if pos >= len(toks):
                raise ValueError("VDF ends after key")
            k2, v2 = toks[pos]
            if k2 == "open":
                pos += 1
                out[val] = block()
            elif k2 == "str":
                pos += 1
                out[val] = v2
            else:
                raise ValueError("unexpected '}' after key")
        return out

    res = block()
    return res


def _tokenize(text: str) -> list[tuple[str, str]]:
    toks: list[tuple[str, str]] = []
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if c in " \t\r\n":
            i += 1
        elif c == "/" and text[i:i + 2] == "//":
            while i < n and text[i] != "\n":
                i += 1
        elif c == "{":
            toks.append(("open", c)); i += 1
        elif c == "}":
            toks.append(("close", c)); i += 1
        elif c == '"':
            i += 1
            buf = []
            while i < n and text[i] != '"':
                if text[i] == "\\" and i + 1 < n:
                    nx = text[i + 1]
                    buf.append({"n": "\n", "t": "\t", "\\": "\\", '"': '"'}.get(nx, "\\" + nx))
                    i += 2
                else:
                    buf.append(text[i]); i += 1
            if i >= n:
                raise ValueError("unterminated string in VDF")
            i += 1
            toks.append(("str", "".join(buf)))
        else:
            j = i
            while j < n and text[j] not in " \t\r\n{}\"":
                j += 1
            toks.append(("str", text[i:j])); i = j
    return toks


def _ci_get(d: dict, key: str):
    for k, v in d.items():
        if k.lower() == key.lower():
            return v
    return None


# ---------------------------------------------------------------- registry

def _default_reg(hive: str, path: str, name: str):
    import winreg
    h = {"HKCU": winreg.HKEY_CURRENT_USER}[hive]
    try:
        with winreg.OpenKey(h, path) as k:
            return winreg.QueryValueEx(k, name)[0]
    except OSError:
        return None


# ---------------------------------------------------------------- layout

@dataclass(frozen=True)
class SteamLayout:
    steam_path: Path
    user_id: int
    app_dir: Path
    save_dir: Path
    game_dir: Path
    app_id: int = APP_ID

    def to_json(self) -> dict:
        d = {k: (v.as_posix() if isinstance(v, Path) else v) for k, v in self.__dict__.items()}
        return d


def _find_game_dir(steam_path: Path) -> Path:
    lf = steam_path / "steamapps" / "libraryfolders.vdf"
    if not lf.is_file():
        raise SteamError(f"libraryfolders.vdf not found: {lf}")
    folders = _ci_get(parse_vdf(lf.read_text(encoding="utf-8", errors="replace")), "libraryfolders") or {}
    lib = None
    for entry in folders.values():
        if isinstance(entry, dict) and str(APP_ID) in (_ci_get(entry, "apps") or {}):
            lib = Path(_ci_get(entry, "path") or "")
            break
    if lib is None:
        raise SteamError(f"PRAGMATA ({APP_ID}) is not listed in any Steam library; is it installed?")
    acf = lib / "steamapps" / f"appmanifest_{APP_ID}.acf"
    if not acf.is_file():
        raise SteamError(f"appmanifest not found: {acf}")
    state = _ci_get(parse_vdf(acf.read_text(encoding="utf-8", errors="replace")), "AppState") or {}
    inst = _ci_get(state, "installdir")
    if not inst:
        raise SteamError(f"no installdir in {acf}")
    game = lib / "steamapps" / "common" / inst
    if not game.is_dir():
        raise SteamError(f"game folder missing: {game}")
    return game


def detect(reg=None, overrides: dict | None = None) -> SteamLayout:
    reg = reg or _default_reg
    ov = dict(overrides or {})
    steam = ov.get("steam_path") or reg("HKCU", STEAM_KEY, "SteamPath")
    if not steam:
        raise SteamError("Steam path not found in the registry (is Steam installed?)")
    steam_path = Path(steam)
    uid = ov.get("user_id")
    if uid is None:
        uid = reg("HKCU", STEAM_KEY + r"\ActiveProcess", "ActiveUser") or 0
    uid = int(uid)
    if uid == 0:
        ud = steam_path / "userdata"
        ids = (sorted(p.name for p in ud.iterdir() if p.is_dir() and p.name.isdigit() and p.name != "0")
               if ud.is_dir() else [])
        raise SteamError("Steam has no logged-in user (ActiveUser = 0). Start Steam and log in, or set user_id. "
                         f"userdata ids found: {', '.join(ids) if ids else 'none'}")
    app_dir = Path(ov["app_dir"]) if ov.get("app_dir") else steam_path / "userdata" / str(uid) / str(APP_ID)
    save_dir = Path(ov["save_dir"]) if ov.get("save_dir") else app_dir / "remote" / "win64_save"
    game_dir = Path(ov["game_dir"]) if ov.get("game_dir") else _find_game_dir(steam_path)
    return SteamLayout(steam_path, uid, app_dir, save_dir, game_dir)


def running_app_id(reg=None) -> int:
    reg = reg or _default_reg
    try:
        return int(reg("HKCU", STEAM_KEY, "RunningAppID") or 0)
    except (TypeError, ValueError):
        return 0


# ---------------------------------------------------------------- processes

def _tasklist() -> bytes:
    try:
        r = subprocess.run(["tasklist", "/FO", "CSV", "/NH"], capture_output=True, timeout=30,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError) as e:
        raise ProbeError(f"tasklist failed: {e}") from e
    if r.returncode != 0:
        raise ProbeError(f"tasklist exit code {r.returncode}")
    return r.stdout


def _processes(run) -> list[tuple[str, int]]:
    try:
        raw = (run or _tasklist)()
    except ProbeError:
        raise
    except Exception as e:
        raise ProbeError(f"tasklist failed: {e}") from e
    if not raw or not raw.strip():
        raise ProbeError("tasklist printed nothing")
    procs: list[tuple[str, int]] = []
    for line in raw.splitlines():
        s = line.decode("utf-8", errors="replace").strip()
        if not s.startswith('"'):
            continue  # localized info/header noise
        try:
            row = next(csv.reader(io.StringIO(s)))
            procs.append((row[0], int(row[1])))
        except (StopIteration, IndexError, ValueError, csv.Error):
            continue
    if not procs:
        raise ProbeError("tasklist output had no process rows")
    return procs


def game_processes(run=None) -> list[tuple[str, int]]:
    return [(n, p) for n, p in _processes(run) if n.lower() in GAME_EXES]


def steam_running(run=None) -> bool:
    return any(n.lower() == "steam.exe" for n, _ in _processes(run))


def steam_ready(reg=None) -> bool:
    """Steam is up and logged in: HKCU ActiveProcess pid != 0 and ActiveUser != 0."""
    reg = reg or _default_reg
    try:
        pid = int(reg("HKCU", STEAM_KEY + r"\ActiveProcess", "pid") or 0)
        user = int(reg("HKCU", STEAM_KEY + r"\ActiveProcess", "ActiveUser") or 0)
    except (TypeError, ValueError):
        return False
    return pid != 0 and user != 0


def _spawn_detached(cmd) -> None:
    flags = getattr(subprocess, "DETACHED_PROCESS", 0x8) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200)
    subprocess.Popen(cmd, creationflags=flags, close_fds=True, stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def shutdown_steam(layout: SteamLayout, run=None, opener=None) -> str:
    """Ask Steam to exit gracefully (never kills it). run(cmd list) is injectable. Returns "exe" or "url"."""
    exe = Path(layout.steam_path) / "steam.exe"
    if exe.is_file():
        (run or _spawn_detached)([str(exe), "-shutdown"])
        return "exe"
    (opener or os.startfile)("steam://exit")
    return "url"


def start_steam(layout: SteamLayout, run=None) -> None:
    exe = Path(layout.steam_path) / "steam.exe"
    if not exe.is_file():
        raise SteamError(f"steam.exe not found: {exe}")
    (run or _spawn_detached)([str(exe)])


def launch_game(opener=None) -> None:
    (opener or os.startfile)(STEAM_URL)


# ---------------------------------------------------------------- screenshots (background image slot)

SCREENSHOT_EXTS = (".jpg", ".jpeg", ".png")


def screenshot_dir(layout: SteamLayout) -> Path:
    """Steam's per-game screenshot folder: <steam>/userdata/<id>/760/remote/<app>/screenshots (read-only use)."""
    return layout.steam_path / "userdata" / str(layout.user_id) / "760" / "remote" / str(layout.app_id) / "screenshots"


def latest_screenshot(layout: SteamLayout):
    """Newest *.jpg / *.png directly inside screenshot_dir (no subfolders, so no thumbnails), or None."""
    d = screenshot_dir(layout)
    best, best_t = None, -1.0
    try:
        for p in d.iterdir():
            if p.suffix.lower() not in SCREENSHOT_EXTS:
                continue
            try:
                if not p.is_file():
                    continue
                t = p.stat().st_mtime
            except OSError:
                continue
            if t > best_t:
                best, best_t = p, t
    except OSError:
        return None
    return best


# ---------------------------------------------------------------- cloud

def _read_text(path: Path):
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def cloud_status(layout: SteamLayout, reader=None) -> dict:
    """Best effort, read-only. reader(path: Path) -> text or None."""
    reader = reader or _read_text
    p = layout.steam_path / "userdata" / str(layout.user_id) / "7" / "remote" / "sharedconfig.vdf"
    text = reader(p)
    if text is None:
        return {"state": "unknown", "evidence": f"cannot read {p}"}
    try:
        d = parse_vdf(text)
        node = _ci_get(d, "UserRoamingConfigStore")
        for k in ("Software", "Valve", "Steam", "apps", str(layout.app_id)):
            node = _ci_get(node, k) if isinstance(node, dict) else None
        val = _ci_get(node, "cloudenabled") if isinstance(node, dict) else None
    except ValueError as e:
        return {"state": "unknown", "evidence": f"sharedconfig.vdf unparsable: {e}"}
    if val == "0":
        return {"state": "off", "evidence": f"sharedconfig.vdf apps/{layout.app_id}/cloudenabled = 0"}
    if val == "1":
        return {"state": "on", "evidence": f"sharedconfig.vdf apps/{layout.app_id}/cloudenabled = 1"}
    return {"state": "unknown",
            "evidence": f"no cloudenabled value for app {layout.app_id} in sharedconfig.vdf "
                        "(Steam default is on; not confirmed)"
            if val is None else f"unexpected cloudenabled value {val!r}"}


# ---------------------------------------------------------------- game update state

# appmanifest StateFlags bits (SteamKit EAppState). 4 = fully installed and nothing else set.
STATE_FULLY_INSTALLED = 4
_STATE_BITS = ((2, "update required"), (256, "update running"), (512, "update paused"), (1024, "update started"),
               (65536, "reconfiguring"), (131072, "preallocating"), (262144, "downloading"),
               (524288, "staging"), (1048576, "downloading"), (2097152, "staging"), (4194304, "committing"),
               (8388608, "update running"))


def _acf_candidates(layout: SteamLayout) -> list[Path]:
    name = f"appmanifest_{layout.app_id}.acf"
    # the game lives in <library>/steamapps/common/<installdir>: the manifest is in the same steamapps folder
    return [layout.game_dir.parent.parent / name, layout.steam_path / "steamapps" / name]


def _to_int(v):
    try:
        return int(str(v).strip())
    except (TypeError, ValueError):
        return None


def app_update_state(layout: SteamLayout, reader=None) -> dict:
    """Read-only. Is Steam updating (or about to update) the game? reader(path: Path) -> text or None.
    Unreadable manifest -> pending False, reason "unknown" (never blocks, but the caller can surface it)."""
    reader = reader or _read_text
    text = None
    for p in _acf_candidates(layout):
        text = reader(p)
        if text is not None:
            break
    out = {"buildid": None, "target_buildid": None, "state_flags": None, "update_result": None,
           "bytes_to_download": None, "bytes_downloaded": None, "bytes_to_stage": None, "bytes_staged": None,
           "pending": False, "reason": "unknown"}
    if text is None:
        return out
    try:
        st = _ci_get(parse_vdf(text), "AppState")
    except ValueError:
        return out
    if not isinstance(st, dict):
        return out
    g = lambda k: _ci_get(st, k)  # noqa: E731
    out.update(buildid=g("buildid") or None, target_buildid=g("TargetBuildID") or None,
               state_flags=_to_int(g("StateFlags")), update_result=_to_int(g("UpdateResult")),
               bytes_to_download=_to_int(g("BytesToDownload")), bytes_downloaded=_to_int(g("BytesDownloaded")),
               bytes_to_stage=_to_int(g("BytesToStage")), bytes_staged=_to_int(g("BytesStaged")))
    reasons = []
    if out["target_buildid"] and out["buildid"] and out["target_buildid"] != out["buildid"]:
        reasons.append(f"Steam wants build {out['target_buildid']}, installed is {out['buildid']}")
    flags = out["state_flags"]
    if flags is None:
        out["reason"] = "unknown" if not reasons else "; ".join(reasons)
        out["pending"] = bool(reasons)
        return out
    if flags != STATE_FULLY_INSTALLED:
        names = [n for bit, n in _STATE_BITS if flags & bit]
        reasons.append(f"StateFlags {flags}" + (f" ({', '.join(dict.fromkeys(names))})" if names else ""))
    for done, total, what in (("bytes_downloaded", "bytes_to_download", "download"),
                              ("bytes_staged", "bytes_to_stage", "staging")):
        if out[done] is not None and out[total] is not None and out[done] < out[total]:
            reasons.append(f"{what} {out[done]}/{out[total]} bytes")
    out["pending"] = bool(reasons)
    out["reason"] = "; ".join(reasons) if reasons else "up to date"
    return out


# ---------------------------------------------------------------- Steam's file index

def _filetime_dt(ft: int):
    import datetime as _dt
    return _dt.datetime.fromtimestamp((ft - 116444736000000000) / 1e7)  # local naive


def _process_start_time(pid: int):
    """Local datetime the process with this pid started (ctypes GetProcessTimes), or None."""
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.restype = wintypes.HANDLE
    h = k32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return None
    try:
        c, e, k, u = (wintypes.FILETIME() for _ in range(4))
        if not k32.GetProcessTimes(h, ctypes.byref(c), ctypes.byref(e), ctypes.byref(k), ctypes.byref(u)):
            return None
        return _filetime_dt((c.dwHighDateTime << 32) | c.dwLowDateTime)
    finally:
        k32.CloseHandle(h)


def steam_start_time(run=None, reg=None, times=None):
    """Local datetime the running steam.exe started, or None when Steam is not running / unreadable.
    The pid comes from HKCU Steam\\ActiveProcess pid, else from tasklist. times(pid) -> datetime|None is injectable."""
    times = times or _process_start_time
    reg = reg or _default_reg
    try:
        pid = int(reg("HKCU", STEAM_KEY + r"\ActiveProcess", "pid") or 0)
    except (TypeError, ValueError):
        pid = 0
    try:
        if pid <= 0:
            pids = [p for n, p in _processes(run) if n.lower() == "steam.exe"]
            pid = pids[0] if pids else 0
        if pid <= 0:
            return None
        return times(pid)
    except Exception:  # noqa: BLE001
        return None


_CLOUD_LINE = re.compile(r"^\[(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)\]\s+\[AppID (\d+)\]\s+(.*?)\s*$")
_SYNC_START = re.compile(r"Starting sync \(([^)]*)\)")
_KNOWN_FILE = re.compile(r"^(?:File is in sync|Need to upload file)\s+(\S.*?)$")


def cloud_index(steam_path, app_id: int = APP_ID, reader=None) -> dict:
    """Parse Steam's cloud_log.previous.txt + cloud_log.txt (chronological) for one app.

    Returns {last_init: datetime|None, known: set[str], readable: bool}: `known` are the relative names
    ("folder/file") Steam listed after the last file scan as "File is in sync" or "Need to upload file".
    A file scan is a "Starting sync (...)" whose flags include "init" (first PRAGMATA launch) or "eval" (Steam start,
    Cloud toggle change); launches with Cloud off scan nothing. `last_init` is the time of that last scan, in local
    time. Garbage lines are ignored."""
    import datetime as _dt
    reader = reader or _read_text
    base = Path(steam_path) / "logs"
    texts = [reader(base / "cloud_log.previous.txt"), reader(base / "cloud_log.txt")]
    out = {"last_init": None, "known": set(), "readable": any(t is not None for t in texts)}
    for text in texts:
        if not text:
            continue
        for line in text.splitlines():
            m = _CLOUD_LINE.match(line)
            if not m or m.group(2) != str(app_id):
                continue
            msg = m.group(3)
            s = _SYNC_START.search(msg)
            if s:
                if {"init", "eval"} & {x.strip() for x in s.group(1).split(",")}:
                    try:
                        out["last_init"] = _dt.datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")
                    except ValueError:
                        continue
                    out["known"] = set()
                continue
            f = _KNOWN_FILE.match(msg)
            if f and out["last_init"] is not None:
                out["known"].add(f.group(1).replace("\\", "/"))
    return out


RESTART_TEXT = ("Steam only notices new save folders when it starts, "
                "so it has to restart once before your AP save can load.")


_UNSET = object()


def steam_knows(layout: SteamLayout, folder: str, files, now=None, *, index=None, start=_UNSET, exists=None) -> dict:
    """Will the game see <folder>/<files> through Steam's once-per-session file list?
    state: known | will_scan | restart_needed | unknown. index/start/exists are injectable for tests."""
    files = list(files)
    try:
        idx = index if index is not None else cloud_index(layout.steam_path, layout.app_id)
        started = steam_start_time() if start is _UNSET else start
    except Exception as e:  # noqa: BLE001
        return {"state": "unknown", "text": f"Could not read Steam's file index: {e}"}
    if not idx.get("readable", True):
        return {"state": "unknown",
                "text": "Steam's cloud log could not be read, so the AP save folder could not be checked."}
    if started is None:
        return {"state": "unknown",
                "text": "Could not tell when Steam was started, so the AP save folder could not be checked."}
    exists = exists or (lambda p: Path(p).is_file())
    root = Path(layout.app_dir) / "remote" / folder
    if not files or not all(exists(root / n) for n in files):
        return {"state": "unknown", "text": f"The AP save files are not in {folder} yet."}
    last = idx.get("last_init")
    if last is None or started > last:
        return {"state": "will_scan", "text": "Steam will scan the AP save folder when the game starts."}
    if all(f"{folder}/{n}" in idx.get("known", ()) for n in files):
        return {"state": "known", "text": "Steam already knows the AP save folder."}
    return {"state": "restart_needed", "text": RESTART_TEXT}


SIZE_RESTART_TEXT = ("This seed's save files differ in size from the ones Steam knows, "
                     "and Steam only reads file sizes when "
                     "it starts. Your files are ready; Steam has to restart once.")


def scan_state(layout: SteamLayout, *, index=None, start=_UNSET) -> dict:
    """Has Steam's PRAGMATA init scan already run in the current Steam session? (same detection as steam_knows)
    state: scanned | not_scanned | unknown; steam_start is the Steam start time (isoformat) or None."""
    try:
        idx = index if index is not None else cloud_index(layout.steam_path, layout.app_id)
        started = steam_start_time() if start is _UNSET else start
    except Exception as e:  # noqa: BLE001
        return {"state": "unknown", "steam_start": None, "text": f"Could not read Steam's file index: {e}"}
    if not idx.get("readable", True) or started is None:
        return {"state": "unknown", "steam_start": None if started is None else started.isoformat(),
                "text": "Could not tell whether Steam has scanned the AP save folders."}
    last = idx.get("last_init")
    st = "not_scanned" if (last is None or started > last) else "scanned"
    return {"state": st, "steam_start": started.isoformat(), "text": ""}


def main(argv=None) -> int:
    if "--detect" not in (argv if argv is not None else sys.argv[1:]):
        print("usage: steam.py --detect")
        return 2
    try:
        lay = detect()
    except SteamError as e:
        print(json.dumps({"error": str(e)}))
        return 1
    print(json.dumps({"layout": lay.to_json(), "cloud": cloud_status(lay)}, indent=2))
    return 0


if __name__ == "__main__":
    _root = str(Path(__file__).resolve().parent.parent)
    if _root not in sys.path:
        sys.path.insert(0, _root)
    raise SystemExit(main())
