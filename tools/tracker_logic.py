"""Tracker logic: which of a slot's locations are reachable with the items received so far, decided by the
AP world's own rules, evaluated in a child process that runs the Archipelago 0.6.8 core. The launcher's tracker tab
calls compute(); nothing here talks to a server or the game.

Parent:  compute(slot_info, received_item_ids) -> {"ok", "reachable": [loc ids], "needs": {loc id: [hint]}, ...}
Child:   .venv-ap/Scripts/python.exe -I tools/tracker_logic.py --child   (JSON payload on stdin, one result line)

Release: the player release bundles Archipelago 0.6.8's core (<root>/ap_core, MIT, unmodified, with its LICENSE) and its
runtime dependencies inside <root>/python. compute(..., release_home=<launcher home>) runs
<root>/python/python.exe -I tools/tracker_logic.py --child-release <root> <home>. That child redirects every AP path
into <home>/ap-cache or <root>/ap_core before importing the worlds, loads only the generic world plus our own world
from <root>/worlds/pragmata.apworld, and runs under an audit hook that refuses any write outside <home>/ap-cache and
the OS temp dir (the result then says write_blocked).

The world is rebuilt per call with the slot's options (slot_info.json): location_set, item_pool_mode,
vanilla_rewards, scan_upgrades. lunafilament_pickups is not in slot_data, so it is inferred from the build whose
locations cover the slot's location ids. For every progression item the player still lacks, the smallest number of
extra copies (1, 2, 3, 5, 10 or all) that makes a locked location reachable is reported as "Name" or "Name x k".
"""
from __future__ import annotations

import collections
import importlib
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CORE = ROOT / "runtime" / "ap-source"
AP_PYTHON = ROOT / ".venv-ap" / "Scripts" / "python.exe"
REPO_WORLDS = ROOT / "worlds"
GAME = "PRAGMATA"
RESULT = "TRACKER_LOGIC "
STEPS = ("generate_early", "create_regions", "create_items", "set_rules")
HINT_COUNTS = (1, 2, 3, 5, 10)
CORE_REL_RELEASE = "ap_core"
APWORLD_REL = "worlds/pragmata.apworld"
CACHE_DIR = "ap-cache"


def options_from_slot_info(slot_info: dict) -> dict:
    opts = {}
    for k in ("location_set", "item_pool_mode", "vanilla_rewards", "scan_upgrades"):
        v = slot_info.get(k)
        if isinstance(v, str) and v:
            opts[k] = v
    return opts


def release_ready(root=None) -> bool:
    """True when the bundled logic parts of a release are present (ap_core, the bundled python, our apworld)."""
    r = Path(root) if root is not None else ROOT
    return all((r / rel).is_file() for rel in (CORE_REL_RELEASE + "/BaseClasses.py", "python/python.exe", APWORLD_REL))


def compute(slot_info: dict, received_item_ids, *, timeout: float = 180.0, python: Path = AP_PYTHON,
            release_home=None, release_root=None) -> dict:
    """Run the child in .venv-ap (dev), or with ``release_home`` in the bundled python + ap_core (release).
    Raises RuntimeError with the child's stderr tail when it fails."""
    payload = {"options": options_from_slot_info(slot_info),
               "location_ids": [int(x) for x in slot_info["location_ids"]],
               "received": [int(x) for x in received_item_ids]}
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "PYTHONHOME")}
    env["SKIP_REQUIREMENTS_UPDATE"] = "1"
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    if release_home is not None:
        root = Path(release_root) if release_root is not None else ROOT
        cache = Path(release_home) / CACHE_DIR
        cache.mkdir(parents=True, exist_ok=True)
        cmd = [str(root / "python" / "python.exe"), "-I", str(root / "tools" / "tracker_logic.py"),
               "--child-release", str(root.resolve()), str(cache.resolve())]
        cwd = str(cache)
    else:
        cmd = [str(python), "-I", str(Path(__file__).resolve()), "--child"]
        cwd = str(CORE)
    p = subprocess.run(cmd, input=json.dumps(payload), capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=timeout, env=env, cwd=cwd, creationflags=flags)
    for line in p.stdout.splitlines():
        if line.startswith(RESULT):
            return json.loads(line[len(RESULT):])
    raise RuntimeError(f"tracker logic child failed (rc {p.returncode}): {(p.stderr or '')[-600:]}")


# ---------------------------------------------------------------- child (inside .venv-ap)

def _emit(obj) -> None:
    print(RESULT + json.dumps(obj), flush=True)


def _child() -> int:
    payload = json.loads(sys.stdin.read())
    sys.path.insert(0, str(CORE))
    os.chdir(CORE)
    os.environ["SKIP_REQUIREMENTS_UPDATE"] = "1"
    import logging
    logging.disable(logging.CRITICAL)
    import worlds
    worlds.__path__.append(str(REPO_WORLDS))
    importlib.import_module("worlds.pragmata")
    from worlds.AutoWorld import AutoWorldRegister
    from test.general import setup_multiworld
    from BaseClasses import CollectionState
    wt = AutoWorldRegister.world_types[GAME]
    _emit(_solve(payload, wt, lambda opts: setup_multiworld(wt, steps=STEPS, seed=1, options=opts), CollectionState))
    return 0


def _solve(payload, wt, build, CollectionState, extra=None) -> dict:
    want = set(int(x) for x in payload["location_ids"])
    mw, luna = None, None
    for luna in (False, True):
        opts = dict(payload["options"], lunafilament_pickups=luna)
        mw = build(opts)
        have = {loc.address for loc in mw.get_locations(1) if loc.address is not None}
        if want <= have:
            break
    else:
        return {"ok": False, "error": "options_mismatch",
                "text": "The seed's locations do not match the world built from its options.",
                "missing_in_world": sorted(want - have)[:20]}
    world = mw.worlds[1]
    names = wt.item_id_to_name
    received, unknown = [], []
    for i in payload["received"]:
        (received if i in names else unknown).append(i)

    def state_with(extra_names=()):
        st = CollectionState(mw)
        for i in received:
            st.collect(world.create_item(names[i]), prevent_sweep=True)
        for n in extra_names:
            st.collect(world.create_item(n), prevent_sweep=True)
        st.sweep_for_advancements()
        return st

    locs = [loc for loc in mw.get_locations(1) if loc.address in want]
    base = state_with()
    reach = {loc.address for loc in locs if loc.can_reach(base)}
    locked = [loc for loc in locs if loc.address not in reach]
    have_n = collections.Counter(names[i] for i in received)
    pool = collections.Counter(it.name for it in mw.itempool if it.player == 1 and it.advancement)
    needs: dict[int, list[str]] = {}
    for name in sorted(pool):
        short = pool[name] - have_n[name]
        if short <= 0 or not locked:
            continue
        seen: set[int] = set()
        for k in sorted({c for c in HINT_COUNTS if c <= short} | {short}):
            st = state_with([name] * k)
            for loc in locked:
                if loc.address not in seen and loc.can_reach(st):
                    seen.add(loc.address)
                    needs.setdefault(loc.address, []).append(name if k == 1 else f"{name} x{k}")
    return {"ok": True, "lunafilament_pickups": luna, "reachable": sorted(reach),
           "needs": {str(a): h for a, h in sorted(needs.items())},
           "names": {str(loc.address): loc.name for loc in locs},
           "received_unknown": unknown, "locations": len(locs), **(extra() if extra else {})}


# ---------------------------------------------------------------- release child (bundled python + <root>/ap_core)

def _install_write_guard(allowed, violations) -> None:
    """Fail closed: refuse (PermissionError) any filesystem write outside ``allowed``; every refusal is recorded.

    A tripwire for unexpected writes by the bundled Archipelago code, not a sandbox: process spawning, ctypes and
    the registry are not audited."""
    roots = [os.path.normcase(os.path.abspath(a)) for a in allowed]
    write_flags = os.O_WRONLY | os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_TRUNC

    def check(path) -> None:
        if isinstance(path, int) or path is None:
            return
        try:
            p = os.path.normcase(os.path.abspath(os.fsdecode(path)))
        except (TypeError, ValueError):
            return
        if not any(p == r or p.startswith(r + os.sep) for r in roots):
            violations.append(p)
            raise PermissionError("write outside the tracker cache refused: " + p)

    one = {"os.mkdir", "os.remove", "os.rmdir", "os.truncate", "os.chmod", "os.chown", "os.utime", "shutil.rmtree",
           "os.mkfifo", "sqlite3.connect"}
    two = {"os.rename", "shutil.copyfile", "shutil.copytree", "shutil.move", "os.symlink", "os.link"}

    def hook(event, args) -> None:
        if event == "open":
            path, mode, flags = args
            if (isinstance(mode, str) and any(c in mode for c in "wax+")) or \
                    (isinstance(flags, int) and flags & write_flags):
                check(path)
        elif event in one:
            if event == "sqlite3.connect" and str(args[0]) in (":memory:", ""):
                return
            check(args[0])
        elif event in two:
            check(args[0] if event in ("os.rename", "shutil.move") else None)  # the source of a move/rename is deleted
            check(args[1])
    sys.addaudithook(hook)


def _setup_multiworld(wt, options):
    """What AP's test helper does (its test package is not bundled): one player, generation steps up to set_rules."""
    from argparse import Namespace
    from BaseClasses import CollectionState, MultiWorld
    from worlds.AutoWorld import call_all
    mw = MultiWorld(1)
    mw.game = {1: wt.game}
    mw.player_name = {1: "Tracker"}
    mw.set_seed(1)
    args = Namespace()
    for key, option in wt.options_dataclass.type_hints.items():
        setattr(args, key, {1: option.from_any(options.get(key, option.default))})
    mw.set_options(args)
    mw.state = CollectionState(mw)
    for step in STEPS:
        call_all(mw, step)
    return mw


def _child_release(root: str, cache: str) -> int:
    sys.dont_write_bytecode = True
    violations: list = []
    tmp = [os.environ.get(k) for k in ("TEMP", "TMP", "TMPDIR") if os.environ.get(k)]
    _install_write_guard([cache, *tmp], violations)
    try:
        payload = json.loads(sys.stdin.read())
        core = os.path.join(root, CORE_REL_RELEASE)
        sys.path[:0] = [core, root]
        os.chdir(cache)
        os.environ["SKIP_REQUIREMENTS_UPDATE"] = "1"
        import unittest  # noqa: F401 - worlds/__init__ honours AP_TEST_WORLDS only when unittest is loaded
        os.environ["AP_TEST_WORLDS"] = "generic"
        import logging
        logging.disable(logging.CRITICAL)
        import Utils
        Utils.local_path.cached_path = core
        for fn in (Utils.user_path, Utils.home_path, Utils.cache_path):
            fn.cached_path = cache
        import worlds
        import zipimport
        apworld = os.path.join(root, *APWORLD_REL.split("/"))
        worlds.apworld_module_specs["worlds.pragmata"] = zipimport.zipimporter(apworld).find_spec("worlds.pragmata")
        importlib.import_module("worlds.pragmata")
        from worlds.AutoWorld import AutoWorldRegister
        from BaseClasses import CollectionState
        wt = AutoWorldRegister.world_types[GAME]
        res = _solve(payload, wt, lambda opts: _setup_multiworld(wt, opts), CollectionState,
                     extra=lambda: {"worlds_loaded": len(AutoWorldRegister.world_types)})
    except BaseException as e:  # noqa: BLE001 - the parent only needs one result line
        _emit({"ok": False, "error": "write_blocked" if violations else "child_failed",
               "text": ("The tracker child tried to write outside its cache: " + violations[0]) if violations
               else f"{type(e).__name__}: {e}"[:300]})
        return 0
    if violations:  # an AP module swallowed the refusal: the result is not trusted
        res = {"ok": False, "error": "write_blocked",
               "text": "A write outside the tracker cache was refused: " + violations[0]}
    _emit(res)
    return 0


if __name__ == "__main__":
    if sys.argv[1:] == ["--child"]:
        sys.exit(_child())
    if len(sys.argv) == 4 and sys.argv[1] == "--child-release":
        sys.exit(_child_release(sys.argv[2], sys.argv[3]))
    print(__doc__)
    sys.exit(2)
