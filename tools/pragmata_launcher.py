"""Pragmata AP launcher entry point.

Default: make sure the background service runs (start it detached if needed), then open the UI window.
``--serve`` runs the service in this process (what the detached child does).
``--dev`` serves the developer mode (extra tabs and routes) next to the player view; a release folder refuses it.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from launcher import service as svc_mod  # noqa: E402

UI_DIR = ROOT / "launcher" / "ui"
DEV_REFUSED_TEXT = "ERROR: --dev is not available in a release folder."
DETACHED = 0x08000000 | 0x00000008 | 0x00000200  # CREATE_NO_WINDOW | DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP


from launcher.paths import broken_release, default_home, is_release  # noqa: E402,F401


def read_service_info(home: Path):
    try:
        doc = json.loads((home / "service.json").read_text(encoding="utf-8"))
        if isinstance(doc.get("port"), int) and isinstance(doc.get("token"), str):
            return doc
    except (OSError, ValueError):
        pass
    return None


def ping(info, timeout=3.0) -> bool:
    req = urllib.request.Request(f"http://127.0.0.1:{info['port']}/api/ping", data=b"{}", method="POST",
                                 headers={"X-Pragmata-Token": info["token"], "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status == 200
    except (OSError, urllib.error.URLError, ValueError):
        return False


def window_url(info) -> str:
    return f"http://127.0.0.1:{info['port']}/#token={info['token']}"


def find_edge():
    if os.name != "nt":
        return None
    try:
        import winreg
        for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            try:
                with winreg.OpenKey(hive, r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\msedge.exe") as k:
                    p = winreg.QueryValueEx(k, "")[0]
                    if p and Path(p).is_file():
                        return p
            except OSError:
                continue
    except ImportError:
        pass
    for env in ("ProgramFiles(x86)", "ProgramFiles"):
        base = os.environ.get(env)
        if base:
            p = Path(base) / "Microsoft" / "Edge" / "Application" / "msedge.exe"
            if p.is_file():
                return str(p)
    return None


def open_window(url: str, *, edge_finder=find_edge, popen=subprocess.Popen, browser_open=webbrowser.open,
                home: Path | None = None) -> str:
    edge = edge_finder()
    if edge:
        try:
            # Own profile dir: if any Edge process is already running, Edge ignores switches like --window-size and
            # just joins it. A separate user-data-dir makes this a separate process, so the flags apply (and no user
            # extensions or tabs appear). Never collected by bugreport or served by the service.
            prof = Path(home or default_home()) / "edge-app-profile"
            prof.mkdir(parents=True, exist_ok=True)
            popen([edge, f"--app={url}", "--window-size=860,600", f"--user-data-dir={prof}",
                   "--no-first-run", "--no-default-browser-check"])
            return "edge"
        except OSError:
            pass
    browser_open(url)
    return "browser"


def service_dev_mode(info, timeout=3.0):
    """True/False for the running service's mode, None if it cannot be read."""
    req = urllib.request.Request(f"http://127.0.0.1:{info['port']}/api/mode", method="GET",
                                 headers={"X-Pragmata-Token": info["token"]})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return bool(json.loads(r.read().decode("utf-8")).get("dev"))
    except (OSError, urllib.error.URLError, ValueError):
        return None


def start_detached(home: Path, *, dev=False, popen=subprocess.Popen) -> None:
    exe = Path(sys.executable)
    pyw = exe.with_name("pythonw.exe")
    argv = [str(pyw if pyw.is_file() else exe), "-I", str(Path(__file__).resolve()), "--serve", "--home", str(home)]
    if dev:
        argv.append("--dev")
    popen(argv, creationflags=DETACHED if os.name == "nt" else 0, close_fds=True,
          stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, cwd=str(ROOT))


def ensure_service(home: Path, *, wait_s=20.0, starter=start_detached, dev=False):
    info = read_service_info(home)
    if info and ping(info):
        running = service_dev_mode(info)
        if running is not None and running != dev:
            print(f"NOTICE: the running launcher service is in {'dev' if running else 'player'} mode, "
                  f"you asked for {'dev' if dev else 'player'} mode. "
                  "Quit it (or let it idle out) and start again to switch.",
                  file=sys.stderr)
        return info
    starter(home, dev=True) if dev else starter(home)
    end = time.monotonic() + wait_s
    while time.monotonic() < end:
        info = read_service_info(home)
        if info and ping(info):
            return info
        time.sleep(0.2)
    return None


def _show_error_box(text: str) -> None:
    """Best effort Windows message box (the launcher has no console when started from the shortcut)."""
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, text, "PRAGMATA AP", 0x10)
    except Exception:  # noqa: BLE001 - not Windows / no GUI: stderr already has the text
        pass


def _supervisor_class():
    """The developer supervisor in a source checkout; None (the plain Supervisor) in a release or without dev."""
    if is_release(ROOT):
        return None
    try:
        from launcher.dev.dev_supervisor import DevSupervisor
    except ImportError:
        return None
    return DevSupervisor


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Pragmata AP launcher")
    ap.add_argument("--home", default=None, help="launcher home (default %%LOCALAPPDATA%%\\PragmataAP)")
    ap.add_argument("--serve", action="store_true", help="run the service in this process")
    ap.add_argument("--no-window", action="store_true", help="print the URL instead of opening a window")
    ap.add_argument("--dev", action="store_true", help="developer mode (extra tabs and routes)")
    ap.add_argument("--idle-exit", type=float, default=600.0)
    args = ap.parse_args(argv)
    broken = broken_release(ROOT)
    if broken:   # release.json without its bundled python/dll: neither dev nor release mode may guess
        print("ERROR: " + broken, file=sys.stderr)
        _show_error_box(broken)
        return 4
    if args.dev and is_release(ROOT):
        print(DEV_REFUSED_TEXT, file=sys.stderr)
        _show_error_box(DEV_REFUSED_TEXT)
        return 5
    home = Path(args.home) if args.home else default_home()
    home.mkdir(parents=True, exist_ok=True)

    if args.serve:
        try:
            from launcher import supervisor as sup_mod
            sup = sup_mod.build_default(home, ROOT, supervisor_class=_supervisor_class())
        except ImportError as e:
            print(f"ERROR: launcher.supervisor is not available ({e}).", file=sys.stderr)
            return 2

        def ready(s):
            if args.no_window:
                print(f"http://127.0.0.1:{s.port}/#token={s.token}", flush=True)

        try:
            extra = {"dev": True} if args.dev else {}
            svc_mod.serve(sup, home, ui_dir=UI_DIR, idle_exit_s=args.idle_exit, on_ready=ready, **extra)
        except svc_mod.ServiceAlreadyRunning as e:
            print(f"{e}", file=sys.stderr)
            return 3
        return 0

    info = ensure_service(home, dev=args.dev)
    if not info:
        print("ERROR: the launcher service did not start (see logs/service.log in the launcher home).", file=sys.stderr)
        return 1
    url = window_url(info)
    if args.no_window:
        print(url)
        return 0
    open_window(url, home=home)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
