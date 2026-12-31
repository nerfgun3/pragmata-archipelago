"""Local HTTP service for the launcher: the JSON API plus the static UI.

Stdlib only. Loopback bind, per-run token, Host/Origin checks, JSON-only POST, 1 MiB body cap, no CORS.
Request bodies are never logged (session/start carries the room password); the access log is method, path, status.

Known limitation: service.json (the token) is restricted to the current user with ``icacls`` on a best-effort basis.
On a non-Windows host, or if icacls fails, the file keeps the default permissions of the launcher home.
"""
from __future__ import annotations

import hmac
import json
import logging
import mimetypes
import os
import secrets
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from bridge.slot_key import slot_key
from launcher import paths as _paths
from launcher import tracker, yaml_options

LOG = logging.getLogger("pragmata.launcher.service")
MAX_BODY = 1024 * 1024
DRAIN_LIMIT = 16 * 1024 * 1024
IDLE_PHASES = ("idle", "done")
TRACKER_TTL_S = 5.0  # a polling UI must not rerun the logic child every second
# Routes only the dev UI uses; player mode refuses them (play, session/stop, session/force_stop, report, yaml/*, ping
# stay open). The dev actions live in launcher/dev, which a release does not contain.
DEV_ONLY_ROUTES = frozenset({"install", "uninstall", "profiles", "session/preflight", "session/start",
                             "pool/release", "verify", "roominfo"})
DEV_ONLY_GET_ROUTES = frozenset({"overview", "profiles", "console"})
BACKGROUND_MAX = 15 * 1024 * 1024
_IMAGE_MIME = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png"}
LOCK_NAME = "service.lock"
INFO_NAME = "service.json"

_MIME = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
         ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml", ".png": "image/png",
         ".ico": "image/x-icon", ".json": "application/json", ".txt": "text/plain; charset=utf-8"}


def process_identity(pid):
    """(creation_filetime, image_basename_lower) of a live process, or None when unknown (non-Windows, no access)."""
    if os.name != "nt" or not isinstance(pid, int) or pid <= 0:
        return None
    try:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.windll.kernel32
        k32.OpenProcess.restype = ctypes.c_void_p
        h = k32.OpenProcess(0x1000, False, pid)
        if not h:
            return None
        try:
            hv = ctypes.c_void_p(h)
            c, e, k, u = (wintypes.FILETIME() for _ in range(4))
            ctime = None
            if k32.GetProcessTimes(hv, ctypes.byref(c), ctypes.byref(e), ctypes.byref(k), ctypes.byref(u)):
                ctime = (c.dwHighDateTime << 32) | c.dwLowDateTime
            buf = ctypes.create_unicode_buffer(1024)
            n = wintypes.DWORD(1024)
            image = None
            if k32.QueryFullProcessImageNameW(hv, 0, buf, ctypes.byref(n)):
                image = buf.value.replace("\\", "/").rsplit("/", 1)[-1].lower()
            return (ctime, image)
        finally:
            k32.CloseHandle(ctypes.c_void_p(h))
    except Exception:  # noqa: BLE001
        return None


class ServiceAlreadyRunning(RuntimeError):
    def __init__(self, pid):
        super().__init__(f"launcher service already running (pid {pid})")
        self.pid = pid


def pid_alive(pid: int) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        k32 = ctypes.windll.kernel32
        k32.OpenProcess.restype = ctypes.c_void_p
        h = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        try:
            code = ctypes.c_ulong()
            if not k32.GetExitCodeProcess(ctypes.c_void_p(h), ctypes.byref(code)):
                return True
            return code.value == 259  # STILL_ACTIVE
        finally:
            k32.CloseHandle(ctypes.c_void_p(h))
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def restrict_to_current_user(path) -> bool:
    """Best effort: remove inherited ACEs and grant only the current user. Returns True on success."""
    if os.name != "nt":
        try:
            os.chmod(path, 0o600)
            return True
        except OSError:
            return False
    user = os.environ.get("USERNAME")
    if not user:
        return False
    domain = os.environ.get("USERDOMAIN")
    who = f"{domain}\\{user}" if domain else user
    try:
        r = subprocess.run(["icacls", str(path), "/inheritance:r", "/grant:r", f"{who}:F"],
                           capture_output=True, timeout=15, creationflags=0x08000000)
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _atomic_write(path: Path, text: str, *, acl: bool = False) -> None:
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    tmp.write_text(text, encoding="utf-8", newline="\n")
    if acl:
        restrict_to_current_user(tmp)
    os.replace(tmp, path)


class Service:
    def __init__(self, supervisor, home, *, host="127.0.0.1", port=0, ui_dir, idle_exit_s=600, tick_s=1.0,
                 clock=time.monotonic, acl=True, pid_alive_fn=pid_alive, dev=False, identity_fn=process_identity):
        self.supervisor = supervisor
        self.dev = bool(dev)
        self.home = Path(home)
        self.host = host
        self.req_port = port
        self.ui_dir = Path(ui_dir).resolve()
        self.idle_exit_s = idle_exit_s
        self.tick_s = tick_s
        self.clock = clock
        self.acl = acl
        self.pid_alive = pid_alive_fn
        self.identity = identity_fn
        self.token = secrets.token_urlsafe(32)
        self.port = None
        self.httpd = None
        self.stop_event = threading.Event()
        self.last_api = clock()
        self.tracker_lock = threading.Lock()
        self.tracker_cache: dict = {}
        self._lock_held = False
        self._threads = []
        self._log_handler = None
        self._stopped = False
        self._stop_lock = threading.Lock()
        self._done = threading.Event()

    # ----- lock / service.json -----
    def _acquire_lock(self) -> None:
        path = self.home / LOCK_NAME
        for _ in range(2):
            try:
                fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                pid = self._read_lock_pid(path)
                if pid is not None and pid != os.getpid() and self.pid_alive(pid) \
                        and not self._lock_is_reused_pid(path, pid):
                    raise ServiceAlreadyRunning(pid)
                try:
                    path.unlink()
                except FileNotFoundError:
                    pass
                continue
            with os.fdopen(fd, "w") as f:
                ident = None
                try:
                    ident = self.identity(os.getpid())
                except Exception:  # noqa: BLE001
                    pass
                f.write(str(os.getpid()) + (f"\n{ident[0]}" if ident and ident[0] else ""))
            self._lock_held = True
            return
        raise ServiceAlreadyRunning(None)

    def _lock_is_reused_pid(self, path: Path, pid: int) -> bool:
        """True when the lock's pid now belongs to another process (Windows pid reuse after a hard kill)."""
        try:
            ident = self.identity(pid)
        except Exception:  # noqa: BLE001
            return False
        if not ident:
            return False  # unknown: keep the plain pid_alive behaviour
        ctime, image = ident
        try:
            lines = path.read_text().split()
        except OSError:
            return False
        if len(lines) >= 2:
            try:
                return ctime is not None and int(lines[1]) != ctime
            except ValueError:
                return False
        return bool(image) and not image.startswith(("python", "pythonw"))  # old-format lock

    @staticmethod
    def _read_lock_pid(path: Path):
        try:
            text = path.read_text().split()[0]
            return int(text)
        except (OSError, ValueError):
            try:
                if time.time() - path.stat().st_mtime < 5:
                    return -1  # being written right now: treat as alive
            except OSError:
                pass
            return None

    def _release(self) -> None:
        info = self.home / INFO_NAME
        try:
            doc = json.loads(info.read_text(encoding="utf-8"))
            if doc.get("token") == self.token:
                info.unlink()
        except (OSError, ValueError):
            pass
        if self._lock_held:
            try:
                (self.home / LOCK_NAME).unlink()
            except OSError:
                pass
            self._lock_held = False

    # ----- lifecycle -----
    def start(self) -> None:
        self.home.mkdir(parents=True, exist_ok=True)
        self._acquire_lock()
        try:
            self._attach_file_log()
            service = self

            class Handler(_Handler):
                svc = service

            self.httpd = ThreadingHTTPServer((self.host, self.req_port), Handler)
            self.httpd.daemon_threads = True
            self.port = self.httpd.server_address[1]
            started = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            _atomic_write(self.home / INFO_NAME, json.dumps(
                {"pid": os.getpid(), "port": self.port, "token": self.token, "started_utc": started}, indent=1),
                acl=self.acl)
        except BaseException:
            self._release()
            raise
        for fn, name in ((self.httpd.serve_forever, "http"), (self._tick_loop, "tick")):
            t = threading.Thread(target=fn, name=f"launcher-{name}", daemon=True)
            t.start()
            self._threads.append(t)
        LOG.info("service started on port %s", self.port)

    def _attach_file_log(self) -> None:
        try:
            logs = self.home / "logs"
            logs.mkdir(exist_ok=True)
            h = logging.FileHandler(logs / "service.log", encoding="utf-8")
            h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
            LOG.addHandler(h)
            if LOG.level == logging.NOTSET:
                LOG.setLevel(logging.INFO)
            self._log_handler = h
        except OSError:
            self._log_handler = None

    def _tick_loop(self) -> None:
        while not self.stop_event.wait(self.tick_s):
            try:
                self.supervisor.tick()
            except Exception:  # noqa: BLE001 - never fatal
                LOG.exception("supervisor.tick failed")
            try:
                if self._idle_expired():
                    LOG.info("idle exit")
                    threading.Thread(target=self.stop, name="launcher-idle-stop", daemon=True).start()
                    return
            except Exception:  # noqa: BLE001
                LOG.exception("idle check failed")

    def _idle_expired(self) -> bool:
        if self.clock() - self.last_api < self.idle_exit_s:
            return False
        phase = self.supervisor.session().get("phase")
        return phase in IDLE_PHASES

    def touch(self) -> None:
        self.last_api = self.clock()

    def stop(self) -> None:
        with self._stop_lock:
            first = not self._stopped
            self._stopped = True
        if not first:
            self._done.wait(10)
            return
        self.stop_event.set()
        if self.httpd is not None:
            try:
                self.httpd.shutdown()
            except Exception:  # noqa: BLE001
                pass
            self.httpd.server_close()
        self._release()
        if self._log_handler is not None:
            LOG.removeHandler(self._log_handler)
            self._log_handler.close()
            self._log_handler = None
        self._done.set()

    def wait(self, timeout=None) -> bool:
        return self.stop_event.wait(timeout)


def serve(supervisor, home, *, host="127.0.0.1", port=0, ui_dir, idle_exit_s=600, tick_s=1.0, on_ready=None,
          dev=False):
    """Run the service until it idles out (or KeyboardInterrupt). Returns the Service after it stopped."""
    svc = Service(supervisor, home, host=host, port=port, ui_dir=ui_dir, idle_exit_s=idle_exit_s, tick_s=tick_s,
                  dev=dev)
    svc.start()
    if on_ready:
        on_ready(svc)
    try:
        while not svc.wait(0.5):
            pass
    except KeyboardInterrupt:
        pass
    finally:
        svc.stop()
    return svc


class _Handler(BaseHTTPRequestHandler):
    svc: Service = None  # set per server by subclassing
    server_version = "PragmataLauncher"
    sys_version = ""
    protocol_version = "HTTP/1.0"

    # ----- logging: method, path, status only; never bodies -----
    def log_request(self, code="-", size="-"):
        LOG.info("%s %s %s", self.command, urlsplit(self.path).path, code)

    def log_message(self, fmt, *args):
        LOG.info("http: %s", fmt % args if args else fmt)

    # ----- helpers -----
    def _send(self, status, body: bytes, ctype="application/json", extra=None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; img-src 'self' blob:; frame-ancestors 'none'; base-uri 'none'; "
                         "form-action 'none'")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status, doc):
        self._send(status, json.dumps(doc).encode("utf-8"))

    def _err(self, status, code, text):
        self._json(status, {"ok": False, "error": code, "text": text})

    def _allowed_hosts(self):
        p = self.svc.port
        return {f"127.0.0.1:{p}", f"localhost:{p}"}

    def _host_ok(self) -> bool:
        return (self.headers.get("Host") or "").lower() in self._allowed_hosts()

    def _origin_ok(self) -> bool:
        origin = self.headers.get("Origin")
        if origin is None:
            return True
        return origin.lower() in {f"http://{h}" for h in self._allowed_hosts()}

    def _drain(self, length):
        left = min(length, DRAIN_LIMIT)
        while left > 0:
            chunk = self.rfile.read(min(65536, left))
            if not chunk:
                break
            left -= len(chunk)

    # ----- dispatch -----
    def do_HEAD(self):
        self._dispatch("GET")

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def do_PUT(self):
        self._err(405, "method_not_allowed", "Only GET and POST are supported.")

    do_DELETE = do_PATCH = do_PUT

    def do_OPTIONS(self):
        self._err(405, "method_not_allowed", "Only GET and POST are supported.")

    def _dispatch(self, method):
        try:
            if not self._host_ok():
                return self._err(403, "bad_host", "Host header not allowed.")
            path = urlsplit(self.path).path
            if path == "/api" or path.startswith("/api/"):
                return self._api(method, path[5:].strip("/"))
            if method != "GET":
                return self._err(405, "method_not_allowed", "Static files are GET only.")
            return self._static(path)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:  # noqa: BLE001
            LOG.exception("handler error on %s %s", method, urlsplit(self.path).path)
            try:
                self._err(500, "internal", "Internal launcher error; see logs/service.log.")
            except Exception:  # noqa: BLE001
                pass

    def _static(self, path):
        rel = "index.html" if path in ("", "/") else path.lstrip("/")
        if "\x00" in rel or "\\" in rel or ".." in rel.split("/"):
            return self._err(404, "not_found", "Not found.")
        target = (self.svc.ui_dir / rel).resolve()
        try:
            target.relative_to(self.svc.ui_dir)
        except ValueError:
            return self._err(404, "not_found", "Not found.")
        if not target.is_file():
            return self._err(404, "not_found", "Not found.")
        ctype = _MIME.get(target.suffix.lower()) or mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        self._send(200, target.read_bytes(), ctype)

    def _background(self):
        """Stream the newest Steam screenshot. Confined to the one screenshots directory, size-capped."""
        src = getattr(self.svc.supervisor, "background_source", lambda: None)()
        if not src:
            return self._err(404, "no_background", "No background image.")
        try:
            root, path = Path(src[0]).resolve(), Path(src[1]).resolve()
            ctype = _IMAGE_MIME.get(path.suffix.lower())
            if ctype is None or path.parent != root or not path.is_file():
                return self._err(404, "no_background", "No background image.")
            if path.stat().st_size > BACKGROUND_MAX:
                return self._err(413, "too_large", "The screenshot is too large to use as a background.")
            data = path.read_bytes()
        except OSError:
            return self._err(404, "no_background", "No background image.")
        if len(data) > BACKGROUND_MAX:
            return self._err(413, "too_large", "The screenshot is too large to use as a background.")
        self._send(200, data, ctype)

    def _api(self, method, route):
        tok = self.headers.get("X-Pragmata-Token") or ""
        if not hmac.compare_digest(tok.encode("utf-8"), self.svc.token.encode("utf-8")):
            return self._err(401, "unauthorized", "Missing or wrong token. Reopen Pragmata AP.")
        self.svc.touch()
        body = None
        if method == "POST":
            if not self._origin_ok():
                return self._err(403, "bad_origin", "Origin not allowed.")
            ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                return self._err(400, "bad_length", "Bad Content-Length.")
            if length < 0:
                return self._err(400, "bad_length", "Bad Content-Length.")
            if length > MAX_BODY:
                self._drain(length)
                return self._err(413, "too_large", "Request body too large (1 MiB max).")
            if ctype != "application/json":
                self._drain(length)
                return self._err(415, "unsupported_media", "POST needs Content-Type: application/json.")
            raw = self.rfile.read(length) if length else b""
            try:
                body = json.loads(raw.decode("utf-8")) if raw.strip() else {}
            except (ValueError, UnicodeDecodeError):
                return self._err(400, "bad_json", "Body is not valid JSON.")
            if not isinstance(body, dict):
                return self._err(400, "bad_json", "Body must be a JSON object.")
        if method == "GET" and route == "background":
            return self._background()
        table = _GET_ROUTES if method == "GET" else _POST_ROUTES
        fn = table.get(route)
        if fn is None:
            known = route in _GET_ROUTES or route in _POST_ROUTES
            if known:
                return self._err(405, "method_not_allowed", f"{route} does not accept {method}.")
            return self._err(404, "not_found", "Unknown API route.")
        dev_only = DEV_ONLY_ROUTES if method == "POST" else DEV_ONLY_GET_ROUTES
        if route in dev_only and not self.svc.dev:
            return self._err(403, "dev_only", "This action is only available in developer mode.")
        query = {k: v[-1] for k, v in parse_qs(urlsplit(self.path).query).items()}
        status, doc = fn(self.svc, body, query)
        self._json(status, doc)


# ----- routes: (svc, body, query) -> (status, json-safe doc) -----
def _bad(text, code="bad_request"):
    return 400, {"ok": False, "error": code, "text": text}


def _r_overview(svc, body, q):
    return 200, svc.supervisor.overview()


def _r_profiles_get(svc, body, q):
    return 200, svc.supervisor.profiles()


def _r_session(svc, body, q):
    return 200, svc.supervisor.session()


def _r_console(svc, body, q):
    try:
        since = int(q.get("since", 0))
    except ValueError:
        return _bad("since must be an integer")
    return 200, svc.supervisor.console(since)


def _r_schema(svc, body, q):
    return 200, {"ok": True, "game": yaml_options.GAME, "name_max": yaml_options.NAME_MAX,
                 "options": yaml_options.SCHEMA, "defaults": yaml_options.defaults()}


def _r_profiles_post(svc, body, q):
    return 200, svc.supervisor.save_profile(body)


def _r_roominfo(svc, body, q):
    host, port = body.get("host"), body.get("port")
    if not isinstance(host, str) or isinstance(port, bool) or not isinstance(port, int):
        return _bad("roominfo needs host (string) and port (integer)")
    return 200, svc.supervisor.room_info(host, port)


def _yaml_args(body):
    name = body.get("name")
    values = body.get("values", {})
    if not isinstance(values, dict):
        raise ValueError("values must be an object")
    return name, values


def _r_yaml_render(svc, body, q):
    try:
        name, values = _yaml_args(body)
        errors = yaml_options.validate({**yaml_options.defaults(), **values}, name)
        if errors:
            return 200, {"ok": False, "error": "invalid", "text": "; ".join(errors), "errors": errors}
        return 200, {"ok": True, "yaml": yaml_options.to_yaml(name, values)}
    except (ValueError, yaml_options.YamlError) as e:
        return 200, {"ok": False, "error": "invalid", "text": str(e), "errors": [str(e)]}


def _r_yaml_save(svc, body, q):
    try:
        name, values = _yaml_args(body)
        errors = yaml_options.validate_name(name)
        if errors:
            return 200, {"ok": False, "error": "invalid", "text": "; ".join(errors), "errors": errors}
        text = yaml_options.to_yaml(name, values)
    except (ValueError, yaml_options.YamlError) as e:
        return 200, {"ok": False, "error": "invalid", "text": str(e), "errors": [str(e)]}
    d = svc.home / "yaml"
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"{slot_key(name)}.yaml"
    _atomic_write(path, text)
    return 200, {"ok": True, "path": str(path), "yaml": text}


def _simple(method_name):
    def route(svc, body, q):
        return 200, getattr(svc.supervisor, method_name)()
    return route


def _r_preflight(svc, body, q):
    pid = body.get("pid")
    if not isinstance(pid, str):
        return _bad("preflight needs pid (string)")
    return 200, svc.supervisor.preflight(pid)


def _r_start(svc, body, q):
    pid = body.get("pid")
    password = body.get("password")
    if not isinstance(pid, str) or (password is not None and not isinstance(password, str)):
        return _bad("session/start needs pid (string) and optional password (string)")
    return 200, svc.supervisor.start_session(pid, password=password or None,
                                             confirm_scope=body.get("confirm_scope"))


def _r_report(svc, body, q):
    fn = getattr(svc.supervisor, "report", None)
    if fn is None:
        return 501, {"ok": False, "error": "not_implemented", "text": "Bug reports are not available."}
    return 200, fn(include_observer=bool(body.get("include_observer")))


def _r_play(svc, body, q):
    address, slot, password = body.get("address"), body.get("slot"), body.get("password")
    if not isinstance(address, str) or (slot is not None and not isinstance(slot, str)) \
            or (password is not None and not isinstance(password, str)):
        return _bad("play needs address (string), slot (string) and optional password (string)")
    return 200, svc.supervisor.play(address, slot or None, password=password or None)


def _r_pool_release(svc, body, q):
    folder = body.get("folder")
    if not isinstance(folder, str):
        return _bad("pool/release needs folder (string)")
    return 200, svc.supervisor.release_pool_folder(folder)


def _r_force_stop(svc, body, q):
    return 200, svc.supervisor.force_stop_runner(body.get("confirmed") is True)


def _r_steam_restart_post(svc, body, q):
    return 200, svc.supervisor.restart_steam(body.get("confirmed") is True)


def _r_steam_restart_get(svc, body, q):
    return 200, svc.supervisor.steam_restart_status()


def _r_last_play(svc, body, q):
    return 200, svc.supervisor.last_play()


def _tracker_repo(svc) -> Path:
    r = getattr(svc.supervisor, "repo", None)
    return Path(r) if r else Path(__file__).resolve().parents[1]


def _tracker_profile(svc, repo: Path):
    """Profile id (= "<seed>-<slot>") of the current session, else the newest session dir of the last played slot."""
    sess = svc.supervisor.session() or {}
    pid = sess.get("profile_id") or sess.get("profile")
    if isinstance(pid, str) and pid:
        return pid
    root = _paths.sessions_root(repo, getattr(svc, "home", None))
    if not root.is_dir():
        return None
    dirs = [d for d in root.iterdir() if d.is_dir()]
    slot = (svc.supervisor.last_play() or {}).get("slot")
    mine = [d for d in dirs if slot and d.name.endswith("-" + slot_key(slot))]
    pool = mine or [d for d in dirs if (d / tracker.SLOT_INFO).is_file()]
    if not pool:
        return None
    return max(pool, key=lambda d: d.stat().st_mtime).name


def _r_tracker(svc, body, q):
    repo = _tracker_repo(svc)
    try:
        pid = _tracker_profile(svc, repo)
        if not pid:
            return 200, {"ok": False, "error": "no_session",
                         "text": "No seed has been played on this PC yet. Press Play first."}
        now = svc.clock()
        with svc.tracker_lock:
            hit = svc.tracker_cache.get(pid)
            if hit and now - hit[0] < TRACKER_TTL_S:
                return 200, hit[1]
            doc = tracker.build(repo, pid, home=getattr(svc, "home", None))
            svc.tracker_cache.clear()
            if doc.get("ok"):
                svc.tracker_cache[pid] = (now, doc)
        return 200, doc
    except Exception as e:  # noqa: BLE001 - the tracker is optional; never a 500 for the UI
        LOG.exception("tracker failed")
        return 200, {"ok": False, "error": "tracker_failed", "text": f"The tracker could not be built: {str(e)[:200]}"}


def _r_background_info(svc, body, q):
    fn = getattr(svc.supervisor, "background", None)
    return 200, fn() if fn else {"ok": True, "available": False}


def _r_mode(svc, body, q):
    return 200, {"ok": True, "dev": svc.dev}


def _r_ping(svc, body, q):
    return 200, {"ok": True}


_GET_ROUTES = {"overview": _r_overview, "profiles": _r_profiles_get, "session": _r_session,
               "console": _r_console, "yaml/schema": _r_schema, "last_play": _r_last_play,
               "mode": _r_mode, "tracker": _r_tracker, "steam/restart": _r_steam_restart_get,
               "background/info": _r_background_info}
_POST_ROUTES = {"profiles": _r_profiles_post, "roominfo": _r_roominfo, "yaml/render": _r_yaml_render,
                "yaml/save": _r_yaml_save, "install": _simple("install"), "uninstall": _simple("uninstall"),
                "verify": _simple("verify"), "session/preflight": _r_preflight, "session/start": _r_start,
                "session/stop": _simple("request_stop"),
                "session/release_hold": _simple("release_tutorial_hold"),
                "report": _r_report, "ping": _r_ping, "play": _r_play,
                "session/force_stop": _r_force_stop,
                "steam/restart": _r_steam_restart_post, "pool/release": _r_pool_release}
