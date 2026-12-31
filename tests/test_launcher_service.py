import http.client
import json
import logging
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bridge.slot_key import slot_key  # noqa: E402
from launcher import service as svc_mod  # noqa: E402
from launcher import yaml_options  # noqa: E402

UI_DIR = ROOT / "launcher" / "ui"
SECRET = "hunter2-ROOM-pw"


class FakeSupervisor:
    def __init__(self):
        self.calls = []
        self.phase = "idle"
        self.ticks = 0
        self.tick_raises = False

    def _rec(self, name, *a, **k):
        self.calls.append((name, a, k))
        return {"ok": True, "called": name}

    def tick(self):
        self.ticks += 1
        if self.tick_raises:
            raise RuntimeError("boom")

    def session(self):
        return {"ok": True, "phase": self.phase}

    def overview(self):
        return self._rec("overview")

    def profiles(self):
        return self._rec("profiles")

    def save_profile(self, data):
        return self._rec("save_profile", data)

    def room_info(self, host, port):
        return self._rec("room_info", host, port)

    def preflight(self, pid):
        return self._rec("preflight", pid)

    def start_session(self, pid, *, password, confirm_scope):
        return self._rec("start_session", pid, password=password, confirm_scope=confirm_scope)

    def restart_steam(self, confirmed=False):
        return self._rec("restart_steam", confirmed)

    def steam_restart_status(self):
        return self._rec("steam_restart_status")

    def request_stop(self):
        return self._rec("request_stop")

    def console(self, since):
        return self._rec("console", since)

    def install(self):
        return self._rec("install")

    def uninstall(self):
        return self._rec("uninstall")

    def verify(self):
        return self._rec("verify")

    def force_stop_runner(self, confirmed=False):
        return self._rec("force_stop_runner", confirmed)

    def release_pool_folder(self, folder):
        return self._rec("release_pool_folder", folder)

    def play(self, address, slot=None, *, password=None):
        return self._rec("play", address, slot, password=password)

    def last_play(self):
        return {"ok": True, "address": "h:1", "slot": "S"}

    bg = None

    def background_source(self):
        return self.bg

    def background(self):
        return {"ok": True, "available": self.bg is not None}


class Base(unittest.TestCase):
    idle_exit_s = 600
    tick_s = 0.05
    dev = True

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / "home"
        self.ui = Path(self.tmp.name) / "ui"
        self.ui.mkdir()
        (self.ui / "index.html").write_text("<h1>hi</h1>")
        (self.ui / "app.js").write_text("//js")
        (Path(self.tmp.name) / "secret.txt").write_text("TOPSECRET")
        self.sup = FakeSupervisor()
        self.svc = svc_mod.Service(self.sup, self.home, ui_dir=self.ui, idle_exit_s=self.idle_exit_s,
                                   tick_s=self.tick_s, acl=False, dev=self.dev)
        self.svc.start()
        self.addCleanup(self.svc.stop)
        self.port = self.svc.port
        self.tok = self.svc.token

    def req(self, method, path, body=None, headers=None, host=None, raw=None, token=True):
        h = {"Host": host or f"127.0.0.1:{self.port}"}
        if token is True:
            h["X-Pragmata-Token"] = self.tok
        elif token:
            h["X-Pragmata-Token"] = token
        if body is not None and raw is None:
            raw = json.dumps(body).encode()
            h["Content-Type"] = "application/json"
        h.update(headers or {})
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            c.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
            for k, v in h.items():
                c.putheader(k, v)
            c.putheader("Content-Length", str(len(raw or b"")))
            c.endheaders(raw or b"")
            r = c.getresponse()
            data = r.read()
            return r.status, data, dict(r.getheaders())
        finally:
            c.close()

    def jreq(self, *a, **k):
        st, data, _ = self.req(*a, **k)
        return st, json.loads(data)


class SecurityTests(Base):
    def test_token_required(self):
        self.assertEqual(self.req("GET", "/api/session", token=False)[0], 401)
        self.assertEqual(self.req("GET", "/api/session", token="wrong")[0], 401)
        self.assertEqual(self.req("POST", "/api/ping", {}, token="x" * 43)[0], 401)
        self.assertEqual(self.jreq("GET", "/api/session")[0], 200)
        self.assertGreaterEqual(len(self.tok), 43)

    def test_bad_host(self):
        self.assertEqual(self.req("GET", "/api/session", host="evil.example:80")[0], 403)
        self.assertEqual(self.req("GET", "/", host="evil.example")[0], 403)
        self.assertEqual(self.req("GET", "/api/session", host=f"localhost:{self.port}")[0], 200)

    def test_origin_on_post(self):
        self.assertEqual(self.req("POST", "/api/ping", {}, headers={"Origin": "http://evil.example"})[0], 403)
        self.assertEqual(self.req("POST", "/api/ping", {}, headers={"Origin": f"http://127.0.0.1:{self.port}"})[0], 200)

    def test_content_type_and_json(self):
        self.assertEqual(self.req("POST", "/api/ping", raw=b"{}", headers={"Content-Type": "text/plain"})[0], 415)
        self.assertEqual(self.req("POST", "/api/ping", raw=b"{}")[0], 415)
        self.assertEqual(self.req("POST", "/api/ping", raw=b"{nope", headers={"Content-Type": "application/json"})[0], 400)
        self.assertEqual(self.req("POST", "/api/ping", raw=b"[1]", headers={"Content-Type": "application/json"})[0], 400)

    def test_body_cap(self):
        big = b'{"x":"' + b"a" * (1024 * 1024) + b'"}'
        try:
            status = self.req("POST", "/api/ping", raw=big, headers={"Content-Type": "application/json"})[0]
        except (ConnectionAbortedError, ConnectionResetError):
            # The server answers 413 without reading the body; Windows may reset the socket before the
            # client reads that answer. Either way the body was refused.
            status = 413
        self.assertEqual(status, 413)
        self.assertEqual(self.req("POST", "/api/ping", {})[0], 200)

    def test_state_changes_post_only_and_no_cors(self):
        self.assertEqual(self.req("GET", "/api/install")[0], 405)
        self.assertEqual(self.req("POST", "/api/session", {})[0], 405)
        st, _, hdr = self.req("GET", "/api/session")
        self.assertFalse([k for k in hdr if k.lower().startswith("access-control")])
        self.assertEqual(self.req("GET", "/api/nope")[0], 404)
        self.assertEqual(self.req("PUT", "/api/ping", {})[0], 405)

    def test_static_and_traversal(self):
        st, data, hdr = self.req("GET", "/", token=False)
        self.assertEqual((st, data), (200, b"<h1>hi</h1>"))
        self.assertIn("text/html", hdr["Content-Type"])
        self.assertEqual(self.req("GET", "/app.js", token=False)[0], 200)
        for p in ("/../secret.txt", "/%2e%2e/secret.txt", "/..%2fsecret.txt", "/a/../../secret.txt",
                  "/..\\secret.txt", "/%5c..%5csecret.txt"):
            st, data, _ = self.req("GET", p, token=False)
            self.assertNotIn(b"TOPSECRET", data, p)
            self.assertIn(st, (400, 404), p)
        self.assertEqual(self.req("GET", "/missing.js", token=False)[0], 404)
        self.assertEqual(self.req("POST", "/", {}, token=False)[0], 405)

    def test_real_ui_files_served(self):
        for name in ("index.html", "app.js", "style.css"):
            self.assertTrue((UI_DIR / name).is_file(), name)


class RouteTests(Base):
    def last(self):
        return self.sup.calls[-1]

    def test_get_routes(self):
        self.jreq("GET", "/api/overview")
        self.assertEqual(self.last()[0], "overview")
        self.jreq("GET", "/api/profiles")
        self.assertEqual(self.last()[0], "profiles")
        st, doc = self.jreq("GET", "/api/console?since=7")
        self.assertEqual((self.last()[0], self.last()[1]), ("console", (7,)))
        self.assertEqual(self.jreq("GET", "/api/console?since=x")[0], 400)

    def test_post_routes(self):
        self.jreq("POST", "/api/profiles", {"id": "a"})
        self.assertEqual(self.last(), ("save_profile", ({"id": "a"},), {}))
        self.jreq("POST", "/api/roominfo", {"host": "h", "port": 5})
        self.assertEqual(self.last(), ("room_info", ("h", 5), {}))
        self.assertEqual(self.jreq("POST", "/api/roominfo", {"host": "h", "port": "5"})[0], 400)
        self.jreq("POST", "/api/session/preflight", {"pid": "p1"})
        self.assertEqual(self.last(), ("preflight", ("p1",), {}))
        scope = {"seed": "s"}
        self.jreq("POST", "/api/session/start", {"pid": "p1", "password": "pw", "confirm_scope": scope})
        self.assertEqual(self.last(), ("start_session", ("p1",), {"password": "pw", "confirm_scope": scope}))
        self.jreq("POST", "/api/session/start", {"pid": "p1", "password": "", "confirm_scope": scope})
        self.assertIsNone(self.last()[2]["password"])
        for route, name in (("install", "install"), ("uninstall", "uninstall"), ("verify", "verify"),
                            ("session/stop", "request_stop")):
            self.jreq("POST", "/api/" + route, {})
            self.assertEqual(self.last()[0], name)
        self.assertEqual(self.jreq("POST", "/api/report", {})[0], 501)
        self.assertEqual(self.jreq("POST", "/api/ping", {})[1], {"ok": True})

    def test_yaml_schema_render_save(self):
        st, sch = self.jreq("GET", "/api/yaml/schema")
        self.assertEqual([o["key"] for o in sch["options"]], [o["key"] for o in yaml_options.SCHEMA])
        st, doc = self.jreq("POST", "/api/yaml/render", {"name": "Lucy", "values": {"accessibility": "minimal"}})
        self.assertTrue(doc["ok"])
        name, values = yaml_options.from_yaml(doc["yaml"])
        self.assertEqual((name, values["accessibility"]), ("Lucy", "minimal"))
        self.assertEqual(doc["yaml"], yaml_options.to_yaml("Lucy", {"accessibility": "minimal"}))
        st, bad = self.jreq("POST", "/api/yaml/render", {"name": "x" * 17, "values": {}})
        self.assertFalse(bad["ok"])
        st, dotted = self.jreq("POST", "/api/yaml/render", {"name": "nJoy.TJ", "values": {}})
        self.assertTrue(dotted["ok"])
        self.assertEqual(yaml_options.from_yaml(dotted["yaml"])[0], "nJoy.TJ")
        st, bad = self.jreq("POST", "/api/yaml/render", {"name": "Lucy", "values": {"accessibility": "zzz"}})
        self.assertFalse(bad["ok"])
        st, saved = self.jreq("POST", "/api/yaml/save", {"name": "Lucy", "values": {}})
        self.assertTrue(saved["ok"])
        self.assertEqual(Path(saved["path"]), self.home / "yaml" / "Lucy.yaml")
        self.assertEqual(yaml_options.from_yaml(Path(saved["path"]).read_text())[0], "Lucy")
        st, bad = self.jreq("POST", "/api/yaml/save", {"name": "Archipelago", "values": {}})
        self.assertFalse(bad["ok"])
        # a name with path characters is a valid slot name; the file name comes from the key, never the name
        st, evil = self.jreq("POST", "/api/yaml/save", {"name": "../evil", "values": {}})
        self.assertTrue(evil["ok"])
        self.assertEqual(Path(evil["path"]).parent, self.home / "yaml")
        self.assertEqual(Path(evil["path"]).name, slot_key("../evil") + ".yaml")
        self.assertEqual(yaml_options.from_yaml(Path(evil["path"]).read_text(encoding="utf-8"))[0], "../evil")
        self.assertFalse((self.home / "evil.yaml").exists())


class PlayerModeTests(Base):
    dev = False

    def test_pool_release_route_dev_mode_passes_the_folder(self):
        svc_dev = self.svc.dev
        self.svc.dev = True
        try:
            self.jreq("POST", "/api/pool/release", {"folder": "win64_ap_pool2"})
            self.assertEqual(self.sup.calls[-1], ("release_pool_folder", ("win64_ap_pool2",), {}))
            self.assertEqual(self.jreq("POST", "/api/pool/release", {"folder": 3})[0], 400)
        finally:
            self.svc.dev = svc_dev

    def test_dev_only_routes_refused(self):
        for route in ("install", "uninstall", "profiles", "session/preflight", "session/start",
                      "pool/release", "verify", "roominfo"):
            st, doc = self.jreq("POST", "/api/" + route, {"pid": "p", "id": "a"})
            self.assertEqual((st, doc["error"]), (403, "dev_only"), route)
        for route in ("overview", "profiles", "console"):
            st, doc = self.jreq("GET", "/api/" + route)
            self.assertEqual((st, doc["error"]), (403, "dev_only"), route)
        self.assertEqual(self.sup.calls, [])

    def test_force_stop_route_is_open_and_needs_the_confirmation_flag(self):
        self.jreq("POST", "/api/session/force_stop", {})
        self.assertEqual(self.sup.calls[-1], ("force_stop_runner", (False,), {}))
        self.jreq("POST", "/api/session/force_stop", {"confirmed": "yes"})
        self.assertEqual(self.sup.calls[-1], ("force_stop_runner", (False,), {}))
        self.jreq("POST", "/api/session/force_stop", {"confirmed": True})
        self.assertEqual(self.sup.calls[-1], ("force_stop_runner", (True,), {}))

    def test_open_routes_allowed(self):
        for route, body in (("play", {"address": "h:1", "slot": "S"}), ("session/stop", {}), ("report", {}),
                            ("session/force_stop", {}), ("yaml/render", {"name": "Lucy", "values": {}}),
                            ("yaml/save", {"name": "Lucy", "values": {}}), ("ping", {})):
            self.assertNotEqual(self.req("POST", "/api/" + route, body)[0], 403, route)
        for route in ("session", "last_play", "mode"):
            self.assertEqual(self.req("GET", "/api/" + route)[0], 200, route)
        self.assertEqual(self.jreq("GET", "/api/mode")[1], {"ok": True, "dev": False})

    def test_dev_mode_allows(self):
        self.svc.dev = True
        self.assertEqual(self.jreq("GET", "/api/mode")[1], {"ok": True, "dev": True})
        for route in ("install", "profiles", "session/preflight", "verify"):
            self.assertEqual(self.req("POST", "/api/" + route, {"pid": "p"})[0], 200, route)
        for route in ("overview", "profiles", "console"):
            self.assertEqual(self.req("GET", "/api/" + route)[0], 200, route)


class BackgroundTests(Base):
    def shots(self):
        d = Path(self.tmp.name) / "shots"
        d.mkdir(exist_ok=True)
        return d

    def test_token_required(self):
        d = self.shots()
        (d / "a.png").write_bytes(b"PNGDATA")
        self.sup.bg = (d, d / "a.png")
        st, _, _ = self.req("GET", "/api/background", token=False)
        self.assertEqual(st, 401)
        st, _, _ = self.req("GET", "/api/background", token="wrong")
        self.assertEqual(st, 401)

    def test_404_without_screenshots(self):
        st, body, _ = self.req("GET", "/api/background")
        self.assertEqual(st, 404)
        self.assertEqual(json.loads(body)["error"], "no_background")
        self.assertEqual(self.jreq("GET", "/api/background/info")[1]["available"], False)

    def test_streams_image_with_content_type_and_csp(self):
        d = self.shots()
        (d / "a.jpg").write_bytes(b"JPEGDATA")
        self.sup.bg = (d, d / "a.jpg")
        st, body, hdr = self.req("GET", "/api/background")
        self.assertEqual((st, body, hdr["Content-Type"]), (200, b"JPEGDATA", "image/jpeg"))
        self.assertIn("img-src 'self' blob:", hdr["Content-Security-Policy"])
        (d / "b.png").write_bytes(b"PNGDATA")
        self.sup.bg = (d, d / "b.png")
        st, body, hdr = self.req("GET", "/api/background")
        self.assertEqual((st, body, hdr["Content-Type"]), (200, b"PNGDATA", "image/png"))
        self.assertTrue(self.jreq("GET", "/api/background/info")[1]["available"])

    def test_path_outside_directory_refused(self):
        d = self.shots()
        outside = Path(self.tmp.name) / "secret.txt"
        self.sup.bg = (d, outside)
        self.assertEqual(self.req("GET", "/api/background")[0], 404)
        (Path(self.tmp.name) / "o.png").write_bytes(b"OUT")
        self.sup.bg = (d, d / ".." / "o.png")
        self.assertEqual(self.req("GET", "/api/background")[0], 404)
        sub = d / "sub"
        sub.mkdir()
        (sub / "n.png").write_bytes(b"N")
        self.sup.bg = (d, sub / "n.png")
        self.assertEqual(self.req("GET", "/api/background")[0], 404)
        (d / "x.txt").write_bytes(b"T")
        self.sup.bg = (d, d / "x.txt")
        self.assertEqual(self.req("GET", "/api/background")[0], 404)

    def test_size_cap(self):
        d = self.shots()
        (d / "big.png").write_bytes(b"0" * (svc_mod.BACKGROUND_MAX + 1))
        self.sup.bg = (d, d / "big.png")
        self.assertEqual(self.req("GET", "/api/background")[0], 413)
        (d / "ok.png").write_bytes(b"0" * svc_mod.BACKGROUND_MAX)
        self.sup.bg = (d, d / "ok.png")
        self.assertEqual(self.req("GET", "/api/background")[0], 200)

    def test_post_not_allowed(self):
        self.assertEqual(self.req("POST", "/api/background", body={})[0], 404)


class PlayRouteTests(Base):
    def test_play_and_last_play(self):
        st, doc = self.jreq("POST", "/api/play", {"address": "h:1", "slot": "S", "password": "pw"})
        self.assertEqual(st, 200)
        self.assertEqual(self.sup.calls[-1], ("play", ("h:1", "S"), {"password": "pw"}))
        self.jreq("POST", "/api/play", {"address": "archipelago://S@h:1", "password": ""})
        self.assertEqual(self.sup.calls[-1], ("play", ("archipelago://S@h:1", None), {"password": None}))
        for bad in ({}, {"address": 5}, {"address": "h", "slot": 3}, {"address": "h", "password": 7}):
            self.assertEqual(self.jreq("POST", "/api/play", bad)[0], 400, bad)
        self.assertEqual(self.jreq("GET", "/api/last_play")[1], {"ok": True, "address": "h:1", "slot": "S"})
        self.assertEqual(self.jreq("GET", "/api/mode")[1], {"ok": True, "dev": True})
        self.assertEqual(self.req("GET", "/api/play")[0], 405)

    def test_play_password_not_logged(self):
        with self.assertLogs("pragmata.launcher.service", level="DEBUG") as cm:
            self.jreq("POST", "/api/play", {"address": "h:1", "slot": "S", "password": SECRET})
            self.req("POST", "/api/play", raw=b'{"password":"' + SECRET.encode() + b'"',
                     headers={"Content-Type": "application/json"})
        self.assertNotIn(SECRET, "\n".join(cm.output))
        self.assertIn("/api/play", "\n".join(cm.output))


class TrackerRouteTests(Base):
    dev = False

    def setUp(self):
        super().setUp()
        self.repo = Path(self.tmp.name) / "repo"
        self.root = self.repo / "runtime" / "v3-sessions"
        self.root.mkdir(parents=True)
        self.sup.repo = self.repo
        self.built = []

        def fake_build(repo, pid, **kw):
            self.built.append(pid)
            return {"ok": True, "profile": pid, "n": len(self.built)}
        self._orig = svc_mod.tracker.build
        svc_mod.tracker.build = fake_build
        self.addCleanup(setattr, svc_mod.tracker, "build", self._orig)

    def test_token_host_and_method_rules(self):
        self.assertEqual(self.req("GET", "/api/tracker", token=False)[0], 401)
        self.assertEqual(self.req("GET", "/api/tracker", host="evil.example")[0], 403)
        self.assertEqual(self.req("POST", "/api/tracker", {})[0], 405)

    def test_open_in_player_mode(self):
        (self.root / "5-A").mkdir()
        (self.root / "5-A" / "slot_info.json").write_text("{}")
        self.assertEqual(self.jreq("GET", "/api/tracker")[1]["profile"], "5-A")

    def test_no_session_dirs(self):
        st, doc = self.jreq("GET", "/api/tracker")
        self.assertEqual((st, doc["ok"], doc["error"]), (200, False, "no_session"))
        self.assertTrue(doc["text"])

    def test_active_session_profile_wins(self):
        self.sup.session = lambda: {"ok": True, "phase": "playing", "profile_id": "9-Live"}
        self.assertEqual(self.jreq("GET", "/api/tracker")[1]["profile"], "9-Live")

    def test_last_play_slot_picks_newest_matching_dir(self):
        for name, t in (("1-S", 100), ("2-S", 200), ("3-Other", 300)):
            d = self.root / name
            d.mkdir()
            os.utime(d, (t, t))
        self.assertEqual(self.jreq("GET", "/api/tracker")[1]["profile"], "2-S")  # last_play slot is "S"

    def test_fallback_newest_with_slot_info(self):
        self.sup.last_play = lambda: {"ok": True, "address": "", "slot": ""}
        for name, t, info in (("1-A", 100, True), ("2-B", 200, True), ("3-C", 300, False)):
            d = self.root / name
            d.mkdir()
            if info:
                (d / "slot_info.json").write_text("{}")
            os.utime(d, (t, t))
        self.assertEqual(self.jreq("GET", "/api/tracker")[1]["profile"], "2-B")

    def test_cached_between_polls(self):
        self.sup.session = lambda: {"ok": True, "phase": "playing", "profile_id": "9-Live"}
        a = self.jreq("GET", "/api/tracker")[1]
        b = self.jreq("GET", "/api/tracker")[1]
        self.assertEqual((a["n"], b["n"], len(self.built)), (1, 1, 1))
        self.svc.clock = lambda t=time.monotonic() + 60: t
        self.assertEqual(self.jreq("GET", "/api/tracker")[1]["n"], 2)

    def test_errors_are_not_cached_and_not_500(self):
        self.sup.session = lambda: {"ok": True, "phase": "playing", "profile_id": "9-Live"}
        svc_mod.tracker.build = lambda repo, pid, **kw: {"ok": False, "error": "no_slot_info", "text": "Press Play"}
        self.assertEqual(self.jreq("GET", "/api/tracker")[1]["error"], "no_slot_info")
        self.assertEqual(self.svc.tracker_cache, {})

        def boom(repo, pid, **kw):
            raise ValueError("bad json")
        svc_mod.tracker.build = boom
        st, doc = self.jreq("GET", "/api/tracker")
        self.assertEqual((st, doc["ok"], doc["error"]), (200, False, "tracker_failed"))
        self.assertIn("bad json", doc["text"])


class SteamRestartRouteTests(Base):
    dev = False

    def test_routes_in_player_mode(self):
        st, doc = self.jreq("POST", "/api/steam/restart", {"confirmed": True})
        self.assertEqual((st, doc["called"]), (200, "restart_steam"))
        self.assertEqual(self.sup.calls[-1], ("restart_steam", (True,), {}))
        self.jreq("POST", "/api/steam/restart", {"confirmed": "yes"})
        self.assertEqual(self.sup.calls[-1], ("restart_steam", (False,), {}))
        st, doc = self.jreq("GET", "/api/steam/restart")
        self.assertEqual((st, doc["called"]), (200, "steam_restart_status"))

    def test_token_required(self):
        self.assertEqual(self.req("GET", "/api/steam/restart", token=False)[0], 401)
        self.assertEqual(self.req("POST", "/api/steam/restart", {"confirmed": True}, token=False)[0], 401)
        self.assertEqual(self.req("POST", "/api/steam/restart", {"confirmed": True}, host="evil:1")[0], 403)
        self.assertEqual(self.sup.calls, [])

    def test_body_not_logged(self):
        with self.assertLogs("pragmata.launcher.service", level="DEBUG") as cm:
            self.jreq("POST", "/api/steam/restart", {"confirmed": True, "password": SECRET})
        self.assertNotIn(SECRET, "\n".join(cm.output))


class PasswordLogTests(Base):
    def test_password_never_logged_or_written(self):
        with self.assertLogs("pragmata.launcher.service", level="DEBUG") as cm:
            self.jreq("POST", "/api/session/start", {"pid": "p", "password": SECRET, "confirm_scope": {}})
            self.req("POST", "/api/session/start", raw=b'{"password":"' + SECRET.encode() + b'"',
                     headers={"Content-Type": "application/json"})  # bad JSON
            self.req("POST", "/api/session/start", {"password": SECRET}, host="evil:1")
        text = "\n".join(cm.output)
        self.assertNotIn(SECRET, text)
        self.assertIn("/api/session/start", text)
        self.svc.stop()
        for p in self.home.rglob("*"):
            if p.is_file():
                self.assertNotIn(SECRET.encode(), p.read_bytes(), str(p))


class LifecycleTests(Base):
    def test_service_json_and_lock(self):
        info = json.loads((self.home / "service.json").read_text())
        self.assertEqual((info["pid"], info["port"], info["token"]), (os.getpid(), self.port, self.tok))
        self.assertIn("started_utc", info)
        self.assertTrue((self.home / "service.lock").exists())
        self.svc.stop()
        self.assertFalse((self.home / "service.json").exists())
        self.assertFalse((self.home / "service.lock").exists())

    def test_single_instance_lock(self):
        other = svc_mod.Service(FakeSupervisor(), self.home, ui_dir=self.ui, acl=False,
                                pid_alive_fn=lambda pid: True)
        # same pid is treated as stale by design; use a foreign pid in the lock to model a second process
        (self.home / "service.lock").write_text("424242")
        with self.assertRaises(svc_mod.ServiceAlreadyRunning):
            other.start()
        self.assertTrue((self.home / "service.json").exists())  # the running one's file is untouched
        self.assertEqual(json.loads((self.home / "service.json").read_text())["token"], self.tok)

    def test_stale_lock_is_broken(self):
        self.svc.stop()
        (self.home / "service.lock").write_text("424242")
        s2 = svc_mod.Service(FakeSupervisor(), self.home, ui_dir=self.ui, acl=False, pid_alive_fn=lambda pid: False)
        s2.start()
        self.addCleanup(s2.stop)
        self.assertEqual((self.home / "service.lock").read_text().split()[0], str(os.getpid()))

    def _svc_with(self, ident):
        return svc_mod.Service(FakeSupervisor(), self.home, ui_dir=self.ui, acl=False,
                               pid_alive_fn=lambda pid: True, identity_fn=lambda pid: ident)

    def test_reused_pid_other_image_is_stale(self):
        self.svc.stop()
        (self.home / "service.lock").write_text("424242\n111")
        s2 = self._svc_with((999, "smartscreen.exe"))
        s2.start()
        self.addCleanup(s2.stop)
        self.assertEqual((self.home / "service.lock").read_text().split()[0], str(os.getpid()))

    def test_same_live_service_still_refused(self):
        self.svc.stop()
        (self.home / "service.lock").write_text("424242\n111")
        with self.assertRaises(svc_mod.ServiceAlreadyRunning):
            self._svc_with((111, "python.exe")).start()

    def test_old_format_lock(self):
        self.svc.stop()
        (self.home / "service.lock").write_text("424242")
        with self.assertRaises(svc_mod.ServiceAlreadyRunning):
            self._svc_with((5, "pythonw.exe")).start()
        with self.assertRaises(svc_mod.ServiceAlreadyRunning):
            self._svc_with(None).start()
        s3 = self._svc_with((5, "smartscreen.exe"))
        s3.start()
        self.addCleanup(s3.stop)

    def test_tick_runs_and_exceptions_not_fatal(self):
        self.sup.tick_raises = True
        n = self.sup.ticks
        deadline = time.time() + 3
        while self.sup.ticks < n + 3 and time.time() < deadline:
            time.sleep(0.02)
        self.assertGreaterEqual(self.sup.ticks, n + 3)
        self.assertEqual(self.jreq("GET", "/api/session")[0], 200)


class IdleExitTests(Base):
    idle_exit_s = 0.3

    def test_idle_exit_when_idle(self):
        self.assertTrue(self.svc.wait(5), "service should have idled out")
        deadline = time.time() + 3
        while ((self.home / "service.json").exists() or (self.home / "service.lock").exists()) \
                and time.time() < deadline:   # the lock goes a moment after the json under load
            time.sleep(0.02)
        self.assertFalse((self.home / "service.json").exists())
        self.assertFalse((self.home / "service.lock").exists())

    def test_idle_deferred_while_playing_then_exit(self):
        self.sup.phase = "playing"
        time.sleep(1.0)
        self.assertFalse(self.svc.stop_event.is_set())
        self.sup.phase = "done"
        self.assertTrue(self.svc.wait(5))

    def test_api_activity_defers_idle(self):
        end = time.time() + 1.0
        while time.time() < end:
            self.req("POST", "/api/ping", {})
            time.sleep(0.1)
        self.assertFalse(self.svc.stop_event.is_set())


if __name__ == "__main__":
    unittest.main()
