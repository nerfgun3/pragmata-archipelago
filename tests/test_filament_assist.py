"""
test_filament_assist.py -- static + mocked-SDK (Lupa) checks for lua/autorun/pragmata_ap/filament_assist.lua.
Mock-only: covers module logic and fail-safe behaviour, not the live game path.

Run:  .venv/Scripts/python.exe -I -m unittest discover -s tests -p test_filament_assist.py
"""
import pathlib
import re
import unittest

try:
    from lupa import LuaRuntime
except Exception:  # pragma: no cover
    LuaRuntime = None

HERE = pathlib.Path(__file__).resolve().parent
LUA_SRC = HERE.parent / "lua" / "autorun"
MOD = LUA_SRC / "pragmata_ap" / "filament_assist.lua"

A = "c991cfe1-0a7d-4e33-9079-b8be195d5b75"
B = "6bebcf69-1ed3-457c-8edf-af805095389f"
C = "f6f97190-a1ac-09b4-11d5-1714d7612c1b"
D = "78f3df97-6b63-4ade-a572-3655e26effb1"
OTHER = "12639ed2-8854-477b-a0ac-a3b661de4035"       # a red barrier elsewhere (st60; probe v2)
BLUE = "01c95f37-0000-4000-8000-000000000001"

HARNESS = r'''
package.path = "%(src)s/?.lua;" .. package.path
package.loaded["pragmata_ap.reflect"] = { guid_string = function(g) return g end }
local H = {}
local function typedef(name, extra)
    local td = { name = name, fields = {} }
    function td:get_full_name() return self.name end
    function td:is_value_type() return false end
    function td:is_a(n) return n == "app.DriverBase" end
    function td:get_field(n) return self.fields[n] end
    function td:get_method(sig) return self.methods and self.methods[sig] end
    if extra then for k, v in pairs(extra) do td[k] = v end end
    return td
end
local function fld(name, decl, ty, off)
    local f = { n = name, d = decl, t = ty, o = off }
    function f:get_name() return self.n end
    function f:get_declaring_type() return self.d end
    function f:get_type() return self.t end
    function f:is_static() return false end
    function f:is_literal() return false end
    function f:get_offset_from_base() return self.o end
    return f
end
local function method(decl, name, nparams, ret, fn)
    local m = { decl = decl, name = name, np = nparams, ret = ret, fn = fn }
    function m:get_name() return self.name end
    function m:is_static() return false end
    function m:get_num_params() return self.np end
    function m:get_param_types() return self.pt or {} end
    function m:get_return_type() return self.ret end
    function m:get_declaring_type() return self.decl end
    function m:get_function() return 0x144EF0D60 end
    function m:call(obj, ...) return self.fn(obj, ...) end
    return m
end

-- o = { owned = true|false|nil, pin, flags, keys = {ids}|nil, keys_age, overdrive_blocked }
function H.new(o)
    local E = { o = o, calls = { to_int64 = 0, singleton = 0 }, hooks = {} }
    local drv  = typedef("app.sm75_037_10PropDriver")
    local bsd  = typedef("app.structure.BooleanSwitchData")
    local st   = typedef("app.StructureData")
    local rm   = typedef("app.ReinforceManager")
    local db   = typedef("app.DriverBase")
    local go   = typedef("via.GameObject")
    drv.fields._SwitchDataHandle = fld("_SwitchDataHandle", drv, bsd, o.sw_off or 224)
    bsd.fields._IsOn = fld("_IsOn", bsd, typedef("System.Boolean"), 32)
    st.fields._IsDirty = fld("_IsDirty", st, typedef("System.Boolean"), 24)
    local bool, u32 = typedef("System.Boolean"), typedef("System.UInt32")
    local own = method(rm, "isUnlock", 1, bool, function() return o.owned end)
    own.pt = { u32 }
    rm.methods = { ["isUnlock(System.UInt32)"] = own }
    local gom = method(db, "get_GameObject", 0, nil, function(this) return this.go end)
    db.methods = { ["get_GameObject()"] = gom }
    local gc = method(go, "getComponent", 1, nil, function(g, ty) return g.core end)
    gc.pt = { typedef("System.Type") }
    go.methods = { ["getComponent(System.Type)"] = gc }
    local onu = method(drv, "onUpdate", 0, nil, function() end)
    if o.pin then function onu:get_function() return o.pin end end
    drv.methods = { ["onUpdate()"] = onu }
    local defs = { ["app.sm75_037_10PropDriver"] = drv, ["app.structure.BooleanSwitchData"] = bsd, ["app.StructureData"] = st,
                   ["app.ReinforceManager"] = rm, ["app.DriverBase"] = db, ["via.GameObject"] = go }
    local mgr = { }
    function mgr:get_type_definition() return rm end
    function mgr:call(m, ...) return m:call(self, ...) end
    E.sdk = {
        find_type_definition = function(n) return defs[n] end,
        get_managed_singleton = function(n) E.calls.singleton = E.calls.singleton + 1
            if n == "app.ReinforceManager" then return setmetatable({ call = function(_, id) return o.owned end,
                get_type_definition = function() return rm end }, {}) end end,
        to_int64 = function(x) E.calls.to_int64 = E.calls.to_int64 + 1; if type(x) == "table" then return x.addr end return x end,
        to_managed_object = function(x) return x end,
        typeof = function() return {} end,
        PreHookResult = { CALL_ORIGINAL = 0 },
        hook = function(md, pre, post) E.hooks[#E.hooks + 1] = { md = md, pre = pre, post = post }; return true end,
    }
    -- patch isUnlock call: mock singleton's own_md:call(mgr, id) -> md:call(mgr, id)
    E.drv_td, E.core_td = drv, typedef("app.PropCore")
    local n = 0
    function E.driver(spawn, on, opts)
        opts = opts or {}
        n = n + 1
        local sw = { fields = { _IsOn = on, _IsDirty = false }, sets = {} }
        function sw:get_field(k) return self.fields[k] end
        function sw:set_field(k, v)
            self.sets[#self.sets + 1] = k
            if opts.raise_set then error("mock set_field raised") end
            if opts.ignore_write and k == "_IsOn" then return end
            self.fields[k] = v
        end
        local core = { }
        function core:get_type_definition() return E.core_td end
        function core:get_field(k) if k == "_ContextID" then return { get_field = function(_, kk) return spawn end } end end
        local d = { addr = 1000 + n, go = { core = core }, sw = sw }
        function d:get_type_definition() return opts.type or drv end
        function d:get_field(k) if k == "_SwitchDataHandle" then return self.sw end end
        return d
    end
    local M = dofile("%(mod)s")
    E.M = M
    M.configure({ enabled = true })
    local doc = nil
    if o.keys ~= nil then
        doc = { schema = "pragmata.suppress_keys/1", vanilla_rewards = "suppress", story_ability_block_ids = o.keys,
                written_at = 1000000 - (o.keys_age or 0) }
    end
    M._internals.env({ open = function() if doc == nil then return nil end
                            return { read = function() return "x" end, close = function() end } end,
                       json_load = function() return doc end, time = function() return 1000000 end })
    if o.overdrive_blocked ~= nil then
        package.loaded["pragmata_ap.overdrive_block"] = { block = function()
            return { perks = { cleanse = { blocked = o.overdrive_blocked } } } end }
    else package.loaded["pragmata_ap.overdrive_block"] = nil end
    function E.install() return M.try_install({ sdk = E.sdk }) end
    function E.snap(flags)
        if flags == nil then return { chapter_state = { known = false, contexts = {} } } end
        return { chapter_state = { known = true, contexts = { { chapter_hash = 236456735, flags = flags } } } }
    end
    function E.poll(flags) M._internals.eval_reset(); return M.poll(E.snap(flags)) end
    function E.hook(d) local h = E.hooks[1]; return h.pre({ 0, d }) end
    return E
end
-- chp_s050 flag strings (23 flags): index 6 = grant (Cleanse), index 4 = escape
function H.flags(grant, escape)
    local t = {}
    for i = 0, 22 do t[#t + 1] = "0" end
    if grant then t[7] = "1" end
    if escape then t[5] = "1" end
    return table.concat(t)
end
return H
'''


def _rt():
    rt = LuaRuntime(unpack_returned_tuples=True)
    src = str(LUA_SRC).replace("\\", "/")
    h = HARNESS % {"src": src, "mod": (src + "/pragmata_ap/filament_assist.lua")}
    return rt, rt.eval("(function(code) return load(code)() end)")(h)


class Static(unittest.TestCase):
    def test_crlf_and_flags(self):
        b = MOD.read_bytes()
        self.assertGreater(b.count(b"\r\n"), 400)
        self.assertEqual(b.count(b"\n"), b.count(b"\r\n"))

    def test_only_two_sets_and_no_other_writes(self):
        src = re.sub(r"--[^\n]*", "", MOD.read_text("utf-8"))
        self.assertEqual(sorted(re.findall(r'set_field\("(\w+)"', src)), ["_IsDirty", "_IsOn"])
        self.assertEqual(src.count("set_field("), 2)
        for bad in ("unlockPerk", "SKIP_ORIGINAL", "os.remove", "setFlag", "StateBits", "useInventoryItem", "io.open(", ":write("):
            self.assertNotIn(bad, src, bad)
        self.assertEqual(src.count("pcall(sdk_.hook,"), 1)

    def test_allowlist_is_the_four_st50_700_spawns(self):
        src = MOD.read_text("utf-8")
        for s in (A, B, C, D):
            self.assertIn(s, src)
        self.assertEqual(len(re.findall(r'\["[0-9a-f-]{36}"\] = "[A-D]"', src)), 4)

    def test_constants(self):
        src = MOD.read_text("utf-8")
        self.assertIn("4251594225", src)
        self.assertIn("0x144EF0D60", src)
        self.assertIn("SW_OFFSET, ON_OFFSET, DIRTY_OFFSET = 224, 32, 24", src)
        self.assertIn("CHAPTER_HASH  = 236456735", src)


@unittest.skipIf(LuaRuntime is None, "lupa not installed")
class Logic(unittest.TestCase):
    def setUp(self):
        self.rt, self.H = _rt()
        self.fl = self.H.flags

    def env(self, **kw):
        t = self.rt.eval("{}")
        for k, v in kw.items():
            t[k] = self._conv(v)
        e = self.H.new(t)
        self.assertEqual(e.install(), "armed")
        return e

    def _conv(self, v):
        if isinstance(v, (list, tuple)):
            return self.rt.table_from([self._conv(x) for x in v])
        return v

    def armed_env(self, **kw):
        kw.setdefault("owned", False)
        kw.setdefault("keys", [4251594225])
        e = self.env(**kw)
        e.poll(self.fl(True, False))
        self.assertTrue(e.M._internals.armed())
        return e

    def blk(self, e):
        return e.M.block("b")

    def sets(self, d):
        return [d.sw.sets[i] for i in range(1, len(d.sw.sets) + 1)]

    def test_install_registers_one_hook_and_verifies_pin(self):
        e = self.env(owned=False)
        self.assertEqual(len(list(e.hooks.values())), 1)
        bad = self.H.new(self.rt.eval("{pin = 5, owned = false}"))
        self.assertEqual(bad.install(), "failed")
        self.assertEqual(bad.M.block("b").blocker, "fn_pin_mismatch")
        off = self.H.new(self.rt.eval("{sw_off = 200, owned = false}"))
        self.assertEqual(off.install(), "failed")
        self.assertEqual(off.M.block("b").blocker, "field__SwitchDataHandle")

    def test_unarmed_hook_does_no_sdk_work(self):
        e = self.env(owned=False, keys=[4251594225])
        d = e.driver(A, False)
        e.hook(d)
        n0 = e.calls.to_int64
        for _ in range(50):
            e.hook(d)
        self.assertEqual(e.calls.to_int64, n0)               # hook calls to_int64 only once at install (code pointer)
        self.assertEqual(self.sets(d), [])

    def test_armed_writes_exactly_the_four_once_with_readback(self):
        e = self.armed_env()
        ds = {s: e.driver(s, False) for s in (A, B, C, D)}
        other = e.driver(OTHER, False)
        blue = e.driver(BLUE, False)
        erased = e.driver(A, True)
        for _ in range(3):
            for d in list(ds.values()) + [other, blue, erased]:
                e.hook(d)
        for s, d in ds.items():
            self.assertEqual(self.sets(d), ["_IsOn", "_IsDirty"], s)
            self.assertIs(d.sw.fields._IsOn, True)
            self.assertIs(d.sw.fields._IsDirty, True)
        self.assertEqual(self.sets(other), [])
        self.assertEqual(self.sets(blue), [])
        self.assertEqual(self.sets(erased), [])
        b = self.blk(e)
        self.assertEqual(b.totals.writes, 4)
        evs = [b.events[i] for i in range(1, len(b.events) + 1) if b.events[i].kind == "barrier"]
        self.assertEqual(sorted(x.spawn_id for x in evs), sorted([A, B, C, D]))
        for x in evs:
            self.assertEqual(x.action, "written")
            self.assertIs(x.read_back, True)

    def check_no_write(self, e, spawns=(A, B, C, D)):
        for s in spawns:
            d = e.driver(s, False)
            e.hook(d)
            self.assertEqual(self.sets(d), [], s)
        self.assertEqual(self.blk(e).totals.writes, 0)

    def test_grant_not_reached(self):
        e = self.env(owned=False, keys=[4251594225]); e.poll(self.fl(False, False)); self.check_no_write(e)
        self.assertEqual(self.blk(e).arm_reason, "grant_not_reached")

    def test_escape_done(self):
        e = self.env(owned=False, keys=[4251594225]); e.poll(self.fl(True, True)); self.check_no_write(e)
        self.assertEqual(self.blk(e).arm_reason, "escape_done")

    def test_cleanse_owned(self):
        e = self.env(owned=True, keys=[4251594225]); e.poll(self.fl(True, False)); self.check_no_write(e)
        self.assertEqual(self.blk(e).arm_reason, "cleanse_owned")

    def test_not_withheld(self):
        e = self.env(owned=False, keys=[1908363473]); e.poll(self.fl(True, False)); self.check_no_write(e)
        self.assertEqual(self.blk(e).arm_reason, "cleanse_not_withheld")

    def test_unknown_values_do_not_arm(self):
        for kw, flags, why in ((dict(owned=None, keys=[4251594225]), self.fl(True, False), "cleanse_ownership_unknown"),
                               (dict(owned=False, keys=[4251594225]), None, "chapter_unknown"),
                               (dict(owned=False, keys=[4251594225]), "010", "flags_unreadable"),
                               (dict(owned=False), self.fl(True, False), "withheld_unknown:missing"),
                               (dict(owned=False, keys=[4251594225], keys_age=999), self.fl(True, False),
                                "withheld_unknown:written_at_stale")):
            e = self.env(**kw)
            e.poll(flags)
            self.check_no_write(e, (A,))
            self.assertEqual(self.blk(e).arm_reason, why)

    def test_overdrive_block_counts_as_withheld(self):
        e = self.env(owned=False, overdrive_blocked=2); e.poll(self.fl(True, False))
        self.assertTrue(e.M._internals.armed())
        e2 = self.env(owned=False, overdrive_blocked=0); e2.poll(self.fl(True, False))
        self.assertFalse(e2.M._internals.armed())

    def test_cleanse_arrives_mid_walk_disarms(self):
        t = self.rt.eval("{owned = false, keys = {4251594225}}")
        e = self.H.new(t); e.install()
        e.poll(self.fl(True, False))
        d1 = e.driver(A, False); e.hook(d1)
        self.assertEqual(self.sets(d1), ["_IsOn", "_IsDirty"])
        t.owned = True                                            # the AP Cleanse arrives (native unlock true)
        e.poll(self.fl(True, False))
        self.assertFalse(e.M._internals.armed())
        d2 = e.driver(B, False); e.hook(d2)
        self.assertEqual(self.sets(d2), [])

    def test_failed_write_disarms_for_the_boot(self):
        e = self.armed_env()
        bad = e.driver(A, False, self.rt.eval("{ignore_write = true}"))
        e.hook(bad)
        b = self.blk(e)
        self.assertEqual(b.totals.write_failed, 1)
        self.assertTrue(b.faulted)
        self.assertFalse(e.M._internals.armed())
        e.poll(self.fl(True, False))                              # conditions hold again: still disarmed this boot
        self.assertFalse(e.M._internals.armed())
        self.assertEqual(self.blk(e).arm_reason, "write_failed_this_boot")
        good = e.driver(B, False); e.hook(good)
        self.assertEqual(self.sets(good), [])

    def test_hook_errors_tolerated_until_the_third(self):
        """One transient hook error does not disarm the barrier assist for the boot; the 3rd does."""
        e = self.armed_env()
        raise_opts = "{raise_set = true}"
        e.hook(e.driver(A, False, self.rt.eval(raise_opts)))            # error 1: counted, still armed
        b = self.blk(e)
        self.assertEqual((b.totals.hook_errors, b.faulted), (1, False))
        self.assertTrue(e.M._internals.armed())
        self.assertIn("mock set_field raised", b.last_error)
        good = e.driver(B, False); e.hook(good)                          # the next barrier is still erased
        self.assertEqual(self.sets(good), ["_IsOn", "_IsDirty"])
        self.assertEqual(self.blk(e).totals.writes, 1)
        e.hook(e.driver(A, False, self.rt.eval(raise_opts)))            # error 2: still armed
        self.assertTrue(e.M._internals.armed())
        self.assertFalse(self.blk(e).faulted)
        e.hook(e.driver(A, False, self.rt.eval(raise_opts)))            # error 3: off for the boot (as before)
        b = self.blk(e)
        self.assertEqual((b.totals.hook_errors, b.faulted, b.arm_reason), (3, True, "hook_error"))
        self.assertFalse(e.M._internals.armed())
        e.poll(self.fl(True, False))                                     # conditions hold again: stays off
        self.assertFalse(e.M._internals.armed())
        self.assertEqual(self.blk(e).arm_reason, "hook_error")           # review NIT: the reason is kept
        late = e.driver(B, False); e.hook(late)
        self.assertEqual(self.sets(late), [])
        kinds = [self.blk(e).events[i].kind for i in range(1, len(self.blk(e).events) + 1)]
        self.assertEqual(kinds.count("hook"), 3)

    def test_wrong_driver_type_is_untouched(self):
        e = self.armed_env()
        d = e.driver(A, False, self.rt.eval("{type = {get_full_name = function() return 'app.Other' end}}"))
        e.hook(d)
        self.assertEqual(self.sets(d), [])


if __name__ == "__main__":
    unittest.main()
