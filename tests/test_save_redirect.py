"""test_save_redirect.py -- static guard + mocked-SDK (Lupa) run of the dev-only save-path redirect
(lua/autorun/pragmata_ap_save_redirect.lua).

Mock-only: covers flag validation, the single-setter rule, the read-back / bounded re-apply logic and the status
shape, not whether the live setter moves the Steam save folder.

Run:  python -I -m unittest discover -s tests -p test_save_redirect.py
"""
import calendar
import datetime
import json
import pathlib
import random
import re
import unittest

try:
    from lupa import LuaRuntime
except Exception:  # pragma: no cover
    LuaRuntime = None

HERE = pathlib.Path(__file__).resolve().parent
REPO = HERE.parent
MOD = REPO / "lua" / "autorun" / "pragmata_ap_save_redirect.lua"
LUA_SRC = REPO / "lua" / "autorun"
LUA_TEST = HERE / "lua"
SRC = MOD.read_text(encoding="utf-8")
FLAG_OFF = "local REDIRECT_ENABLED = false"
FLAG_ON = "local REDIRECT_ENABLED = true"
GOOD = {"schema": "pragmata.save_redirect/1", "dir": "./win64_ap_t1", "nonce": "n0nce_abc-123",
        "created_utc": "20261216T120000Z"}
GOOD_EPOCH = calendar.timegm((2026, 12, 16, 12, 0, 0, 0, 0, 0))      # 1797422400
HOUR = 3600


def utc_stamp(epoch):
    return datetime.datetime.fromtimestamp(epoch, datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _code(src):
    src = re.sub(r"--\[\[.*?\]\]", "", src, flags=re.S)
    return re.sub(r"--[^\n]*", "", src)


class StaticChecks(unittest.TestCase):
    def test_lf_only(self):
        self.assertEqual(MOD.read_bytes().count(b"\r"), 0)

    def test_default_off_gate_first(self):
        code = _code(SRC)
        self.assertEqual(code.count(FLAG_OFF), 1)
        self.assertNotIn(FLAG_ON, code)
        stmts = [ln.strip() for ln in code.splitlines() if ln.strip()]
        self.assertEqual(stmts[0], FLAG_OFF)
        self.assertEqual(stmts[1], "if not REDIRECT_ENABLED then return { enabled = false } end")

    def test_single_setter_and_no_mutators(self):
        code = _code(SRC)
        # identifiers containing set_: only the one game setter name plus our own counters/helpers
        self.assertEqual(set(re.findall(r"\bset_\w+", code)), {"set_SaveMountPath", "set_calls", "set_mount"})
        self.assertEqual(re.findall(r'"(set_\w+)"', code), ["set_SaveMountPath"])
        self.assertNotIn("set_SaveDirectoryPath", code)               # P1b: never the directory-path setter
        self.assertIn('meta_of(td, "get_SaveDirectoryPath")', code)  # read-only evidence
        self.assertEqual(set(re.findall(r"\bcreate_\w+", code)),
                         {"create_managed_string", "create_managed_string_unavailable", "create_managed_string_failed"})
        for pat in (r"set_field", r"write_byte|write_dword|write_float|write_qword", r"os\.remove", r"os\.rename",
                    r"io\.popen", r"io\.output", r"io\.lines", r"\brequire\b", r"\bdofile\b", r"\bloadstring\b",
                    r"\bload\(", r"\bloadfile\b", r"SKIP_ORIGINAL", r"call_native_func", r"get_native_singleton",
                    r"add_ref"):
            self.assertNotRegex(code, pat)
        self.assertEqual(sorted(re.findall(r":call\(([^)]*)\)", code)),
                         sorted(['nil', 'nil, ms', '"ToString"', 'name']))
        self.assertIn('local function busy() return mgr_bool("get_IsBusy") end', code)
        self.assertIn('mgr_bool("get_IsAppliableSystemData")', code)
        self.assertIn("H.keep_ms[#H.keep_ms + 1] = ms", code)
        self.assertNotRegex(code, r"H\.keep_ms\s*=|H\.keep_ms\[[^#]")    # never reassigned or overwritten
        self.assertEqual(code.count("H.md_set:call(nil, ms)"), 1)
        self.assertEqual(re.findall(r"\bio\.\w+", code), ["io.open", "io.open"])
        self.assertIn('pcall(io.open, FLAG_PATH, "r")', code)
        self.assertIn('pcall(io.open, STATUS_PATH, "w")', code)
        self.assertEqual(code.count("sdk.hook"), 1)
        self.assertIn('local DEFAULT_DIR = "./win64_save"', code)

    def test_expiry_is_pure_utc(self):
        code = _code(SRC)
        self.assertIn("local FLAG_MAX_AGE_S, FLAG_MAX_FUTURE_S = 24 * 3600, 600", code)
        # never local time: no os.date, and os.time only ever called without an argument
        self.assertNotIn("os.date", code)
        self.assertEqual(re.findall(r"os\.time\s*[\(\{]", code), [])
        self.assertEqual(code.count("pcall(os.time)"), 1)
        # the freshness check runs before any sdk access in start()
        start = code[code.index("local function start()"):]
        self.assertLess(start.index("flag_age(cfg.created_epoch)"), start.index("type(sdk)"))

    def test_is_a_top_level_autorun_script_but_no_module(self):
        # an autorun script of its own (installed only when the profile redirects), not part of the module folder
        self.assertTrue(MOD.is_file())
        self.assertEqual(MOD.parent, REPO / "lua" / "autorun")


SETUP = r"""
Mock = require('mock_sdk')
H = Mock.hook_harness()
registry = { types = {}, singletons = {}, hook = H }
T_SERVICE = 'via.storage.saveService.SaveService'
T_MGR = 'app.SaveDataManager'
SETTERS, GETTER_CALLS, CREATED, OTHER = {}, {}, {}, {}
CUR_DIR = './win64_save'
SETTER_IGNORES = false
local function typ(name, methods)
  local t = Mock.simple_type(name)
  function t:get_method(n) return methods[n] end
  return t
end
local SM = {}
local function svc(name, static, params, ret, fn)
  local m = Mock.hookable_method(name, static, params, ret, nil, T_SERVICE)
  function m:call(obj, ...) if obj ~= nil then error('static call with object') end return fn(...) end
  SM[name] = m
end
local gs = true
if VARIANT == 'getter_not_static' then gs = false end
local gret = (VARIANT == 'getter_ret_int') and 'System.Int32' or 'System.String'
-- In the game SaveMountPath is the folder ('./win64_save'); SaveDirectoryPath is 'SAVESERVICE-LINE-0-'
svc('get_SaveMountPath', gs, {}, gret, function() GETTER_CALLS[#GETTER_CALLS + 1] = 'mount'; return CUR_DIR end)
svc('get_SaveDirectoryPath', true, {}, 'System.String', function() GETTER_CALLS[#GETTER_CALLS + 1] = 'dirpath'; return 'SAVESERVICE-LINE-0-' end)
local ss = true
if VARIANT == 'setter_not_static' then ss = false end
local sp = { 'System.String' }
if VARIANT == 'setter_two_params' then sp = { 'System.String', 'System.Int32' } end
if VARIANT == 'setter_int_param' then sp = { 'System.Int32' } end
SETTER_ARGS = {}
svc('set_SaveMountPath', ss, sp, 'System.Void', function(arg)
  SETTERS[#SETTERS + 1] = 'set_SaveMountPath'
  SETTER_ARGS[#SETTER_ARGS + 1] = arg
  if type(arg) ~= 'table' or arg.__managed_string == nil then error('setter got a non-managed-string') end
  if not SETTER_IGNORES then CUR_DIR = arg.__managed_string end
end)
for _, n in ipairs({ 'set_SaveDirectoryPath', 'set_ForceWindows', 'set_OverrideSaveAccountId' }) do
  svc(n, true, { 'System.String' }, 'System.Void', function() OTHER[#OTHER + 1] = n; error('forbidden setter ' .. n) end)
end
if VARIANT ~= 'no_type' then registry.types[T_SERVICE] = typ(T_SERVICE, SM) end
local MM = {}
local function mm(name, params, ret) MM[name] = Mock.hookable_method(name, false, params, ret or 'System.Void', nil, T_MGR) end
mm('loadSystemData', {}); mm('applyLoadedSystemSaveData', {}); mm('saveSystemData', {})
mm('loadGameData', { 'System.Int32' }); mm('applyLoadedGameSaveData', {}); mm('saveGameData', { 'System.Int32' })
mm('notifyProcessResult', { 'SaveLoadRequest', 'via.storage.saveService.SaveResult', 'ManagedSaveData' })
mm('get_IsBusy', {}, 'System.Boolean'); mm('get_IsAppliableSystemData', {}, 'System.Boolean')
registry.types[T_MGR] = typ(T_MGR, MM)
BUSY, SYS_APPLIABLE = false, false
registry.singletons[T_MGR] = { call = function(self, n)
  if n == 'get_IsBusy' then return BUSY end
  if n == 'get_IsAppliableSystemData' then return SYS_APPLIABLE end
  error('no ' .. n) end }
Mock.install(registry)
-- spy every sdk access after install
SDK_ACCESS = {}
local real = sdk
sdk = setmetatable({}, { __index = function(_, k) SDK_ACCESS[#SDK_ACCESS + 1] = k; return real[k] end })
real.create_managed_string = function(s)
  CREATED[#CREATED + 1] = s
  local o = { __managed_string = s }
  function o:get_type_definition() return Mock.simple_type('System.String') end
  function o:call(n) if n == 'ToString' then return self.__managed_string end end
  return o
end
if VARIANT == 'no_cms' then real.create_managed_string = nil end
FLAG_TEXT, FLAG_PARSED = nil, nil
json.load_string = function(text)
  if FLAG_PARSED == 'RAISE' then error('bad json') end
  if text ~= FLAG_TEXT then return nil end
  return FLAG_PARSED
end
LOGS, OPENS, WRITES, FRAMES = {}, {}, {}, {}
log.info = function(s) LOGS[#LOGS + 1] = s end
re.on_frame = function(f) FRAMES[#FRAMES + 1] = f end
io.open = function(path, mode)
  OPENS[#OPENS + 1] = path .. '|' .. mode
  if mode == 'r' then
    if path ~= 'pragmata_ap/save_redirect.json' or FLAG_TEXT == nil then return nil, 'missing' end
    return { read = function() return FLAG_TEXT end, close = function() return true end }
  end
  return { write = function(self, s) WRITES[#WRITES + 1] = s; return self end, close = function() return true end }
end
T = 10.0
os.clock = function() return T end
-- wall clock: NOW_UTC (set by the test before SETUP). os.time{...} / os.date would be LOCAL time: recorded and raised.
LOCALTIME_CALLS = 0
os.time = function(...)
  if select('#', ...) > 0 then LOCALTIME_CALLS = LOCALTIME_CALLS + 1; error('os.time with an argument') end
  return NOW_UTC
end
os.date = function() LOCALTIME_CALLS = LOCALTIME_CALLS + 1; error('os.date') end
function hook_index(name)
  for i, r in ipairs(H.registered) do if r.method:get_name() == name then return i end end
  return nil
end
function fire(name, args, ret)
  local i = hook_index(name); if i == nil then error('not hooked ' .. name) end
  return H:fire(args or { 'ctx', 'this' }, ret or 'RET', i)
end
function tick(n) for _ = 1, n or 1 do FRAMES[1]() end end
"""

@unittest.skipIf(LuaRuntime is None, "lupa not installed")
class MockedBehaviour(unittest.TestCase):
    def rt(self, flag=GOOD, variant="", enabled=True, before="", text=None, parsed="__same__", now=GOOD_EPOCH + 60):
        rt = LuaRuntime(unpack_returned_tuples=True)
        src = str(LUA_SRC).replace("\\", "/")
        tst = str(LUA_TEST).replace("\\", "/")
        rt.execute('package.path = "%s/?.lua;%s/?.lua;" .. package.path' % (src, tst))
        rt.execute("if unpack == nil and table.unpack ~= nil then unpack = table.unpack end")
        rt.globals().VARIANT = variant
        rt.globals().NOW_UTC = now
        rt.execute(SETUP)
        if flag is not None:
            ftext = text if text is not None else json.dumps(flag)
            rt.globals().FLAG_TEXT = ftext
            if parsed == "__same__":
                rt.globals().FLAG_PARSED = self.lua_table(rt, flag)
            else:
                rt.globals().FLAG_PARSED = parsed if not isinstance(parsed, dict) else self.lua_table(rt, parsed)
        if before:
            rt.execute(before)
        body = SRC
        if enabled:
            self.assertEqual(body.count(FLAG_OFF), 1)
            body = body.replace(FLAG_OFF, FLAG_ON)
        rt.globals().MOD_SRC = body
        rt.execute("R = load(MOD_SRC, '=save_redirect')()")
        return rt

    def lua_table(self, rt, value):
        if isinstance(value, dict):
            t = rt.table()
            for k, v in value.items():
                t[k] = self.lua_table(rt, v)
            return t
        return value

    def status(self, rt):
        self.assertGreater(rt.eval("#WRITES"), 0)
        return json.loads(rt.eval("WRITES[#WRITES]"))

    def lst(self, rt, name):
        return [rt.eval("%s[%d]" % (name, i)) for i in range(1, rt.eval("#" + name) + 1)]

    def assert_inert(self, rt):
        self.assertEqual(self.lst(rt, "SDK_ACCESS"), [])
        self.assertEqual(rt.eval("#SETTERS"), 0)
        self.assertEqual(rt.eval("#GETTER_CALLS"), 0)
        self.assertEqual(rt.eval("H.hook_calls"), 0)
        self.assertEqual(rt.eval("#FRAMES"), 0)
        self.assertEqual(rt.eval("LOCALTIME_CALLS"), 0)

    def flag_at(self, created_epoch):
        return dict(GOOD, created_utc=utc_stamp(created_epoch))

    # ---------------- gate ----------------
    def test_source_flag_off_does_nothing(self):
        rt = self.rt(enabled=False)
        self.assertEqual(rt.eval("#OPENS"), 0)
        self.assertEqual(rt.eval("#WRITES"), 0)
        self.assert_inert(rt)
        self.assertIs(rt.eval("R.enabled"), False)

    def test_flag_absent_is_vanilla(self):
        rt = self.rt(flag=None)
        st = self.status(rt)
        self.assertEqual((st["state"], st["reason"]), ("inactive", "absent"))
        self.assertIs(st["flag"]["present"], False)
        self.assert_inert(rt)
        self.assertTrue(any("inactive: flag absent" in x for x in self.lst(rt, "LOGS")))

    def test_flag_validation_matrix(self):
        cases = []
        for d, why in (("./win64_save", "dir_prefix"), ("win64_ap_x", "dir_prefix"), ("./win64_ap_", "dir_id"),
                       ("./win64_ap_a/b", "dir_id"), ("./win64_ap_..", "dir_id"), ("../win64_ap_x", "dir_prefix"),
                       ("C:/win64_ap_x", "dir_prefix"), ("./win64_ap_" + "a" * 41, "dir_id"),
                       ("./WIN64_AP_x", "dir_prefix"), ("./win64_ap_x ", "dir_id"), (".\\win64_ap_x", "dir_prefix"),
                       ("./win64_ap_x\\y", "dir_id"), ("./win64_ap_x:y", "dir_id"), (5, "dir_not_string")):
            cases.append((dict(GOOD, dir=d), why))
        cases += [
            (dict(GOOD, schema="pragmata.save_redirect/2"), "schema"),
            ({k: v for k, v in GOOD.items() if k != "schema"}, "schema"),
            (dict(GOOD, extra="x"), "unknown_key"),
            (dict(GOOD, nonce="short"), "nonce"),
            (dict(GOOD, nonce="bad nonce!"), "nonce"),
            (dict(GOOD, nonce="a" * 65), "nonce"),
            ({k: v for k, v in GOOD.items() if k != "nonce"}, "nonce"),
            (dict(GOOD, created_utc="2026-12-16T12:00:00Z"), "created_utc"),
            ({k: v for k, v in GOOD.items() if k != "created_utc"}, "created_utc"),
        ]
        for flag, why in cases:
            with self.subTest(flag=flag):
                rt = self.rt(flag=flag)
                st = self.status(rt)
                self.assertEqual((st["state"], st["reason"]), ("inactive", why))
                self.assert_inert(rt)

    def test_flag_file_level_failures(self):
        for kwargs, why in (({"text": ""}, "size"), ({"text": "x" * 5000}, "size"),
                            ({"parsed": None}, "json_invalid"), ({"parsed": "RAISE"}, "json_invalid"),
                            ({"parsed": "a string"}, "json_invalid")):
            with self.subTest(why=why, kw=list(kwargs)):
                rt = self.rt(**kwargs)
                st = self.status(rt)
                self.assertEqual((st["state"], st["reason"]), ("inactive", why))
                self.assert_inert(rt)
        rt = self.rt(before="json = nil")
        self.assertEqual(self.status(rt)["reason"], "json_unavailable")
        self.assert_inert(rt)

    # ---------------- flag expiry (created_utc vs os.time(), pure UTC) ----------------
    def test_fresh_and_23h_flags_apply(self):
        for age in (0, 60, 23 * HOUR, 24 * HOUR, -9 * 60, -600):    # 24 h and -10 min are the inclusive bounds
            with self.subTest(age=age):
                rt = self.rt(now=GOOD_EPOCH + age)
                st = self.status(rt)
                self.assertEqual(st["state"], "applied")
                self.assertEqual(st["flag"]["age_s"], age)
                self.assertEqual(self.lst(rt, "SETTERS"), ["set_SaveMountPath"])
                self.assertEqual(rt.eval("LOCALTIME_CALLS"), 0)
                self.assertTrue(any("flag ok" in x and "age_s=%d" % age in x for x in self.lst(rt, "LOGS")))

    def test_stale_flags_are_inert(self):
        for age, why in ((25 * HOUR, "expired"), (24 * HOUR + 1, "expired"), (400 * 24 * HOUR, "expired"),
                         (-601, "future"), (-11 * 60, "future"), (-30 * 24 * HOUR, "future")):
            with self.subTest(age=age):
                rt = self.rt(now=GOOD_EPOCH + age)
                st = self.status(rt)
                self.assertEqual((st["state"], st["reason"]), ("stale_flag", why))
                self.assertEqual(st["flag"]["age_s"], age)
                self.assertNotIn("applied", st)
                self.assert_inert(rt)
                self.assertEqual(rt.eval("#CREATED"), 0)
                logs = self.lst(rt, "LOGS")
                self.assertTrue(any(x.startswith("[pragmata_ap.save_redirect] stale_flag: " + why)
                                    and "no game call" in x for x in logs), logs)
                self.assertFalse(any("flag ok" in x for x in logs))

    def test_flag_created_by_launcher_clock(self):
        # the launcher writes created_utc from its own clock; the game reads it seconds later (p2redirect: 18 s)
        created = GOOD_EPOCH + 7 * HOUR + 1234
        rt = self.rt(flag=self.flag_at(created), now=created + 18)
        st = self.status(rt)
        self.assertEqual((st["state"], st["flag"]["age_s"]), ("applied", 18))

    def test_unparseable_created_utc_is_inert(self):
        for stamp in ("20261316T120000Z", "20260230T120000Z", "20250229T120000Z", "21000229T120000Z",
                      "20261200T120000Z", "20261232T120000Z", "20261216T240000Z", "20261216T126000Z",
                      "20261216T120060Z", "19991231T235959Z", "22000101T000000Z", "00000000T000000Z",
                      "20261216t120000Z", "20261216T120000", " 20261216T120000Z", "20261216T120000Z\n"):
            with self.subTest(stamp=stamp):
                rt = self.rt(flag=dict(GOOD, created_utc=stamp))
                st = self.status(rt)
                self.assertEqual((st["state"], st["reason"]), ("inactive", "created_utc"))
                self.assert_inert(rt)
        rt = self.rt(flag=dict(GOOD, created_utc=20261216120000))      # a number, not a string
        self.assertEqual(self.status(rt)["reason"], "created_utc")
        self.assert_inert(rt)

    def test_os_time_unavailable_fails_closed(self):
        for before in ("os.time = nil", "os.time = function() error('no clock') end",
                       "os.time = function() return 'x' end", "os.time = function() return nil end",
                       "os.time = function() return 0/0 end", "os.time = function() return math.huge end"):
            with self.subTest(before=before):
                rt = self.rt(before=before)
                st = self.status(rt)
                self.assertEqual((st["state"], st["reason"]), ("stale_flag", "clock_unavailable"))
                self.assertNotIn("age_s", st["flag"])
                self.assert_inert(rt)
                self.assertTrue(any("stale_flag: clock_unavailable" in x for x in self.lst(rt, "LOGS")))

    def test_utc_epoch_matches_calendar_timegm(self):
        rt = self.rt(flag=None)
        f = rt.eval("R._utc_epoch")
        stamps = [
            "20000101T000000Z", "20000229T235959Z", "20001231T235959Z", "20040229T120000Z", "20261216T120000Z",
            "20261231T235959Z", "20270101T000000Z", "20280229T000000Z", "20991231T235959Z", "21000228T235959Z",
            "21000301T000000Z", "21991231T235959Z",
            # EU DST 2026: 29 Mar 01:00Z (CET -> CEST), 25 Oct 01:00Z (CEST -> CET); US DST 8 Mar / 1 Nov 2026
            "20260329T005959Z", "20260329T010000Z", "20260329T010001Z", "20261025T005959Z", "20261025T010000Z",
            "20261025T020000Z", "20260308T070000Z", "20261101T060000Z",
        ]
        rnd = random.Random(20261216)
        lo, hi = calendar.timegm((2000, 1, 1, 0, 0, 0)), calendar.timegm((2199, 12, 31, 23, 59, 59))
        stamps += [utc_stamp(rnd.randint(lo, hi)) for _ in range(400)]
        for s in stamps:
            want = calendar.timegm(datetime.datetime.strptime(s, "%Y%m%dT%H%M%SZ").timetuple())
            self.assertEqual(f(s), want, s)

    def test_expiry_window_across_dst_changes(self):
        # 23.5 h across the EU fall-back (25 Oct 2026, 01:00Z) and spring-forward (29 Mar 2026, 01:00Z) nights:
        # the local wall-clock difference is 24.5 h / 22.5 h, the true UTC age is 23.5 h -> both fresh
        for created in (calendar.timegm((2026, 10, 24, 12, 0, 0)), calendar.timegm((2026, 3, 28, 12, 0, 0))):
            with self.subTest(created=utc_stamp(created)):
                rt = self.rt(flag=self.flag_at(created), now=created + 23 * HOUR + 1800)
                self.assertEqual(self.status(rt)["state"], "applied")
                rt = self.rt(flag=self.flag_at(created), now=created + 24 * HOUR + 1800)
                self.assertEqual((self.status(rt)["state"], self.status(rt)["reason"]), ("stale_flag", "expired"))

    # ---------------- apply ----------------
    def test_valid_flag_applies_once(self):
        rt = self.rt()
        st = self.status(rt)
        self.assertEqual(st["state"], "applied")
        self.assertEqual(st["before"], "./win64_save")
        self.assertEqual(st["after"], "./win64_ap_t1")
        self.assertEqual(st["dirpath_before"], "SAVESERVICE-LINE-0-")
        self.assertEqual(st["dirpath_after"], "SAVESERVICE-LINE-0-")
        self.assertEqual(st["set_calls"], 1)
        self.assertEqual(self.lst(rt, "SETTERS"), ["set_SaveMountPath"])
        self.assertEqual(self.lst(rt, "OTHER"), [])                 # set_SaveDirectoryPath never called
        self.assertEqual(self.lst(rt, "CREATED"), ["./win64_ap_t1"])
        self.assertEqual(rt.eval("#OTHER"), 0)
        self.assertEqual(rt.eval("H.hook_calls"), 7)
        self.assertEqual(rt.eval("#FRAMES"), 1)
        self.assertEqual(st["flag"]["nonce"], "n0nce_abc-123")
        logs = self.lst(rt, "LOGS")
        self.assertTrue(any('applied mount_before="./win64_save" mount_after="./win64_ap_t1"' in x
                            and 'directory_path="SAVESERVICE-LINE-0-"->"SAVESERVICE-LINE-0-"' in x for x in logs), logs)
        self.assertTrue(all(x.startswith("[pragmata_ap.save_redirect] ") for x in logs))

    def test_refusals_never_call_the_setter(self):
        for variant, before, why in (("getter_not_static", "", "getter_metadata"),
                                     ("getter_ret_int", "", "getter_metadata"),
                                     ("setter_not_static", "", "setter_metadata"),
                                     ("setter_two_params", "", "setter_metadata"),
                                     ("setter_int_param", "", "setter_metadata"),
                                     ("no_type", "", "type_not_found"),
                                     ("no_cms", "", "create_managed_string_unavailable"),
                                     ("", "CUR_DIR = './elsewhere'", "unexpected_before"),
                                     ("", "CUR_DIR = ''", "unexpected_before"),
                                     ("", "CUR_DIR = 'SAVESERVICE-LINE-0-'", "unexpected_before")):
            with self.subTest(variant=variant, why=why):
                rt = self.rt(variant=variant, before=before)
                st = self.status(rt)
                self.assertEqual((st["state"], st["reason"]), ("refused", why))
                self.assertEqual(rt.eval("#SETTERS"), 0)
                self.assertEqual(rt.eval("#OTHER"), 0)
                self.assertEqual(rt.eval("H.hook_calls"), 0)
                self.assertEqual(rt.eval("#FRAMES"), 0)

    def test_managed_string_is_kept(self):
        rt = self.rt()
        self.assertEqual(rt.eval("#R._keep_ms"), 1)
        self.assertTrue(rt.eval("R._keep_ms[1] == SETTER_ARGS[1]"))
        self.assertEqual(rt.eval("R._keep_ms[1].__managed_string"), "./win64_ap_t1")
        self.assertEqual(self.status(rt)["kept_strings"], 1)

    def test_late_load_refuses(self):
        for before in ("T = 20.5", "SYS_APPLIABLE = true"):
            with self.subTest(before=before):
                rt = self.rt(before=before)
                st = self.status(rt)
                self.assertEqual(st["state"], "refused_late_load")
                self.assertEqual(rt.eval("#SETTERS"), 0)
                self.assertEqual(rt.eval("#CREATED"), 0)
                self.assertEqual(rt.eval("H.hook_calls"), 0)
                self.assertEqual(rt.eval("#FRAMES"), 0)
                self.assertTrue(any("refused_late_load" in x for x in self.lst(rt, "LOGS")))
        rt = self.rt(before="T = 20.0")                              # the boundary still applies
        self.assertEqual(self.status(rt)["state"], "applied")

    def test_already_set_after_script_reset(self):
        rt = self.rt(before="CUR_DIR = './win64_ap_t1'")
        st = self.status(rt)
        self.assertEqual(st["state"], "already_set")
        self.assertEqual(rt.eval("#SETTERS"), 0)
        self.assertEqual(rt.eval("H.hook_calls"), 7)

    def test_readback_mismatch(self):
        rt = self.rt(before="SETTER_IGNORES = true")
        st = self.status(rt)
        self.assertEqual(st["state"], "readback_mismatch")
        self.assertEqual(st["after"], "./win64_save")
        self.assertEqual(rt.eval("#SETTERS"), 1)
        self.assertEqual(rt.eval("H.hook_calls"), 0)

    # ---------------- after load ----------------
    def test_periodic_readback_and_bounded_reapply(self):
        rt = self.rt()
        rt.execute("T = 21; tick(1)")                           # first readback: no drift
        st = self.status(rt)
        self.assertEqual(st["drift_count"], 0)
        self.assertNotIn("drift_during_session", st)
        self.assertEqual(st["readbacks"][-1]["value"], "./win64_ap_t1")
        rt.execute("CUR_DIR = './win64_save'; BUSY = true; T = 32; tick(1)")
        self.assertEqual(rt.eval("#SETTERS"), 1)                # busy: deferred
        rt.execute("BUSY = false; T = 43; tick(1)")
        self.assertEqual(rt.eval("#SETTERS"), 2)                # re-applied
        self.assertEqual(rt.eval("CUR_DIR"), "./win64_ap_t1")
        rt.execute("CUR_DIR = './other'; T = 54; tick(1)")
        self.assertEqual(rt.eval("#SETTERS"), 2)                # unknown drift: never touched
        for i in range(6):
            rt.execute("CUR_DIR = './win64_save'; T = T + 11; tick(1)")
        self.assertEqual(rt.eval("#SETTERS"), 1 + 3)            # cap MAX_REAPPLY = 3
        st = self.status(rt)
        self.assertEqual(st["reapply_count"], 3)
        self.assertIs(st["drift_during_session"], True)
        self.assertEqual(rt.eval("#R._keep_ms"), 4)                # every string handed to the setter is kept
        for i in range(1, 5):
            self.assertTrue(rt.eval("R._keep_ms[%d] == SETTER_ARGS[%d]" % (i, i)))
        self.assertTrue(any(x.startswith("[pragmata_ap.save_redirect] DRIFT:") for x in self.lst(rt, "LOGS")))
        self.assertLessEqual(len(st["readbacks"]), 32)
        logs = self.lst(rt, "LOGS")
        self.assertTrue(any("re-apply deferred" in x for x in logs))
        self.assertTrue(any("not re-applied" in x for x in logs))
        self.assertTrue(any("re-apply cap reached" in x for x in logs))
        self.assertEqual(rt.eval("#OTHER"), 0)

    def test_early_readback_cadence(self):
        rt = self.rt()
        rt.execute("T = 11.5; tick(1)")
        self.assertEqual(rt.eval("R.state.readback_count"), 0)
        rt.execute("T = 12.0; tick(1)")
        self.assertEqual(self.status(rt)["readback_count"], 1)      # 2 s after load
        rt.execute("T = 13.0; tick(1)")
        self.assertEqual(rt.eval("R.state.readback_count"), 1)
        rt.execute("T = 14.0; tick(1)")
        self.assertEqual(rt.eval("R.state.readback_count"), 2)
        rt.execute("T = 75.0; tick(1); T = 77.0; tick(1)")          # past the 60 s window: 10 s cadence
        self.assertEqual(rt.eval("R.state.readback_count"), 3)
        rt.execute("T = 85.0; tick(1)")
        self.assertEqual(rt.eval("R.state.readback_count"), 4)

    def test_events_show_the_directory_used(self):
        rt = self.rt()
        pre, post = rt.execute("return fire('saveGameData', { 'ctx', 'this', 4 }, 'R1')")
        self.assertEqual((pre, post), ("CALL_ORIGINAL", "R1"))
        rt.execute("fire('notifyProcessResult', { 'ctx', 'this', 'req', 2, 'd' }); tick(1)")
        st = self.status(rt)
        ev = st["events"]
        self.assertEqual([(e["kind"], e.get("slot"), e.get("result"), e["dir_after"]) for e in ev],
                         [("saveGameData", 4, None, "./win64_ap_t1"), ("notifyProcessResult", None, 2, "./win64_ap_t1")])
        self.assertTrue(any('event saveGameData' in x and 'dir_after="./win64_ap_t1"' in x for x in self.lst(rt, "LOGS")))
        self.assertEqual(rt.eval("#SETTERS"), 1)

    def test_second_load_reuses_instance(self):
        rt = self.rt()
        rt.execute("AGAIN = load(MOD_SRC, '=save_redirect')()")
        self.assertTrue(rt.eval("AGAIN == R"))
        self.assertEqual(rt.eval("#SETTERS"), 1)
        self.assertEqual(rt.eval("H.hook_calls"), 7)


if __name__ == "__main__":
    unittest.main()
