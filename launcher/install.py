"""Mod bundle builder, installer, verifier and uninstaller.

build_bundle assembles the files to install, plan_install / install / uninstall apply and revert them. Stdlib only.

Everything works on bytes; line endings are never normalised (the Lua sources are mixed CRLF/LF). Only install(),
uninstall(), install_loader() and uninstall_loader() write the game folder. The "game is running" probe is injected
and fails closed: an exception counts as running.

A bundle keeps its payload under <bundle>/deployed/<rel> plus bundle.json, with <rel> relative to <game>/reframework.
Installed state is a dict {rel: sha256}, passed to build_bundle as installed_hashes so tests need no real game.

The delivery runner needs its helper canonical_envelope.lua next to it and fails closed without it, so both bundles
install both files into reframework/pragmata_ap_delivery/. Files of the older delivery layout are listed in
LEGACY_DELIVERY_REL; an install refuses while they exist, so two delivery runners are never active.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional

DEV_BASELINE_ENTRY_SHA = "3cb3d937ddee1eda282e233f976cac3b47cd1d91b5bb00686e59c0124cb9edcf"
LOADER_SHA = "cb1acc11be71184be1eb5c29ccea2db156a55eee861686b71bbc522865d2c98a"
EXE_SHA = "7f5e69e9d75780dc105d3500a9f3577939724d56c3bc3ac64a7d57ae70b9b979"
LOADER_SOURCE_REL = "intake/reframework-01433/extracted/dinput8.dll"
LOADER_SOURCE_REL_RELEASE = "third_party/reframework/dinput8.dll"   # bundled in a release (release.json present)
BASELINE_KINDS = ("baseline_dev", "baseline_clean")   # verify() kinds meaning "our mod is not installed"
RELEASE_MARKER = "release.json"

DEFAULT_TAG = "-- deployed by the PRAGMATA AP launcher"
ENTRY_REL = "autorun/pragmata_ap.lua"
MODULE_DIR = "autorun/pragmata_ap/"
DELIVERY_DIR = "pragmata_ap_delivery"
RUNNER_REL = DELIVERY_DIR + "/item_delivery.lua"
STUB_REL = "autorun/pragmata_ap_item_delivery_loader.lua"
# Files of older builds: the delivery runner under manual/grant and the stub that loaded it. A game folder that still
# has either one would run a second delivery runner next to the current one, so install refuses until the old
# install is uninstalled (the dev baseline's own manual/dry copy is not listed: nothing loads it).
LEGACY_DELIVERY_REL = (
    "autorun/pragmata_ap_session_grant_once.lua", "manual/grant/pragmata_ap_session_grant_runner.lua")

# Path-free autorun loader stubs. REFramework runs an autorun script with its full path as the chunk source, so a
# stub finds <game>/reframework/ from debug.getinfo(1, "S").source and loads its target from there (the delivery
# runner finds its helper the same way). No machine path is ever written into a file, so a copied install keeps
# working on another PC.
_STUB_BODY = r'''local info = type(debug) == "table" and type(debug.getinfo) == "function" and debug.getinfo(1, "S") or nil
local src = info and type(info.source) == "string" and info.source:gsub("^@", "") or ""
local rf = src:match("^(.*[/\\])autorun[/\\][^/\\]+$")
local chunk, err = nil, "cannot find reframework/ from " .. string.format("%q", src)
if rf then chunk, err = loadfile(rf .. "@TARGET@") end
'''
_STUB_BLOCKING_TAIL = r'''if not chunk then error("[pragmata_ap] @WHAT@ not loaded: " .. tostring(err), 0) end
chunk()
'''
# Never raises: a script error dialog holds up every later autorun script (the save redirect would then refuse).
_STUB_QUIET_TAIL = r'''local ok = chunk ~= nil
if ok then ok, err = pcall(chunk) end
if not ok and type(log) == "table" and type(log.info) == "function" then
    pcall(log.info, "[pragmata_ap] @WHAT@ skipped: " .. tostring(err))
end
'''


def loader_stub(target_rel: str, what: str, comment: str, *, blocking: bool) -> bytes:
    """An autorun stub (LF) that loads reframework/<target_rel> without any absolute path.

    blocking=True makes a load failure a loud script error; blocking=False only logs it."""
    if not re.fullmatch(r"(?:manual|" + DELIVERY_DIR + r")/[A-Za-z0-9_/]+\.lua", target_rel):
        raise ValueError(f"bad stub target {target_rel!r}")
    if not comment.endswith("\n") or any(not ln.startswith("--") for ln in comment.splitlines()):
        raise ValueError("comment must be whole '--' lines")
    tail = _STUB_BLOCKING_TAIL if blocking else _STUB_QUIET_TAIL
    body = (_STUB_BODY + tail).replace("@TARGET@", target_rel).replace("@WHAT@", what)
    return (comment + body).encode("utf-8")


CANONICAL_REL = DELIVERY_DIR + "/canonical_envelope.lua"
CANONICAL_SOURCE_REL = "lua/delivery/canonical_envelope.lua"
SRC_ENTRY = "lua/autorun/pragmata_ap.lua"
SRC_MODULES = "lua/autorun/pragmata_ap"
SRC_RUNNER = "lua/delivery/item_delivery.lua"
REDIRECT_REL = "autorun/pragmata_ap_save_redirect.lua"
SRC_REDIRECT = "lua/autorun/pragmata_ap_save_redirect.lua"
REDIRECT_OFF = b"local REDIRECT_ENABLED = false"
REDIRECT_ON = b"local REDIRECT_ENABLED = true"

# The entry flags the player build switches on (observers, suppression, gates, native weapon drops, the Stamp Club shop
# and its "?" icon). Each must appear as exactly one "local X = false" line in the entry.
FLAGS = tuple((
    "ACQUISITION_OBSERVER_ENABLED STATE_UNITS_ENABLED CHAPTER_STATE_ENABLED MISSION_STATE_ENABLED "
    "CAMPAIGN_STATE_ENABLED WEAPON_LEVELS_ENABLED "
    "CHECKPOINTS_ENABLED ENHANCE_LEVELS_ENABLED WARP_STATE_ENABLED "
    "POPUP_CAPTURE_ENABLED WEAPON_PICKUP_ENABLED RACK_SUPPRESS_ENABLED RACK_REPLACE_ENABLED "
    "RACK_STORY_WEAPONS_RANDOMIZED RACK_DISPLAY_AS_OWNED_ENABLED BOSS_BATTLE_ENABLED "
    "ENABLE_SAVE_OBSERVER AP_NOTIFY_ENABLED SUPPRESS_CONTAINERS_ENABLED "
    "SUPPRESS_PROPS_ENABLED SUPPRESS_PROPS_LOG_ONLY SUPPRESS_SIM_REWARDS_ENABLED "
    "SUPPRESS_REM_GIFT_ENABLED PRINTER_GATE_ENABLED "
    "STAMP_GATE_ENABLED OVERDRIVE_GATE_ENABLED OUTFIT_UNLOCK_ENABLED "
    "WEAPON_DROP_RULE_ENABLED WEAPON_SIM_VANILLA_ENABLED WEAPON_STATE_GUARD_ENABLED "
    "RED_GATE_SYNC_ENABLED FILAMENT_ASSIST_ENABLED NODE_SIM_VANILLA_ENABLED WEAPON_DROP_NATIVE_ENABLED "
    "STAMP_SHOP_RESERVE_ENABLED STAMP_SHOP_DISPLAY_ENABLED STAMP_SHOP_ICON_ENABLED"
).split())
NEWMODS = tuple((
    "save_observer.lua rack_display.lua reward_gate.lua "
    "printer_gate.lua stamp_gate.lua overdrive_block.lua "
    "outfit_unlock.lua weapon_state_guard.lua red_gate_sync.lua filament_assist.lua stamp_shop.lua game_reads.lua "
    "stamp_shop_core.lua stamp_shop_specs.lua stamp_shop_file.lua stamp_shop_reserve.lua stamp_shop_icon_base.lua "
    "stamp_shop_icon_swap.lua stamp_shop_icon_pass.lua stamp_shop_tiers.lua stamp_shop_icon_frame.lua "
    "stamp_shop_thumb.lua stamp_shop_icon.lua util.lua"
).split())
# Dev-only entry flags a profile may switch on for one test session (Profile.dev_opt_flags -> build_bundle opt_flags).
# Anything else is refused. Graduated flags are already in FLAGS and retired flags have no line in the entry; both
# stay accepted so an existing profile that lists one keeps validating, and flipping either is a no-op.
GRADUATED_DEV_OPT_FLAGS = ("NODE_SIM_VANILLA_ENABLED", "STAMP_SHOP_ICON_ENABLED")
RETIRED_DEV_OPT_FLAGS = (
    "FILAMENT_ASSIST_DEV_FORCE", "FILAMENT_ASSIST_DEV_T1", "FILAMENT_ASSIST_LOG_ONLY", "RED_GATE_SYNC_LOG_ONLY",
    "WEAPON_DROP_NATIVE_LOG_ONLY", "STAMP_SHOP_ICON_SURVEY", "STAMP_SHOP_LOG_ONLY",
    "STAMP_SHOP_ICON_LOG_ONLY",
)
DEV_OPT_FLAGS = GRADUATED_DEV_OPT_FLAGS + RETIRED_DEV_OPT_FLAGS


def check_dev_opt_flags(names) -> tuple:
    """Validate dev flag names against DEV_OPT_FLAGS; returns a de-duplicated tuple or raises BundleError."""
    if isinstance(names, (str, bytes)) or not isinstance(names, (list, tuple)):
        raise BundleError("dev flags must be a list of flag names")
    bad = [n for n in names if n not in DEV_OPT_FLAGS]
    if bad:
        raise BundleError(f"dev flag(s) {bad!r} not allowed; allowed: {', '.join(DEV_OPT_FLAGS)}")
    return tuple(dict.fromkeys(names))

def release_flags() -> tuple:
    """The player flag list: every FLAGS member (all functional, e.g. POPUP_CAPTURE_ENABLED is the grant runner's
    UI-quiet gate); the export writes it to release.json."""
    return FLAGS


def is_baseline(kind) -> bool:
    """True for a verify() kind that means "our mod is not installed" (dev baseline or a clean release folder)."""
    return kind in BASELINE_KINDS


def release_profile(root) -> dict:
    """Read and validate <root>/release.json -> {"flags": tuple, "modules": tuple|None, "loader_sha", "exe_sha",
    "version"}. The flags must equal release_flags() (every functional flag present, no
    dev-only or unknown name); loader_sha
    and exe_sha, when present, must equal the pins in this module. Raises BundleError."""
    path = Path(root) / RELEASE_MARKER
    try:
        d = json.loads(path.read_text("utf-8"))
    except (OSError, ValueError) as e:
        raise BundleError(f"cannot read {RELEASE_MARKER}: {e}")
    if not isinstance(d, dict):
        raise BundleError(f"{RELEASE_MARKER} must be a JSON object")
    flags = d.get("flags")
    if isinstance(flags, (str, bytes)) or not isinstance(flags, list) or not all(isinstance(f, str) for f in flags):
        raise BundleError(f"{RELEASE_MARKER}: 'flags' must be a list of flag names")
    bad = [f for f in flags if f not in FLAGS]
    if bad:
        raise BundleError(f"{RELEASE_MARKER}: unknown flag(s) {bad!r}")
    bad = [f for f in flags if f in DEV_OPT_FLAGS and f not in FLAGS]
    if bad:
        raise BundleError(f"{RELEASE_MARKER}: dev flag(s) {bad!r} are not allowed in a release")
    missing = [f for f in release_flags() if f not in flags]
    if missing:
        raise BundleError(f"{RELEASE_MARKER}: functional flag(s) {missing!r} missing from 'flags'")
    mods = d.get("modules")
    if mods is not None:
        if (isinstance(mods, (str, bytes)) or not isinstance(mods, list)
                or not all(isinstance(m, str) and re.fullmatch(r"[A-Za-z0-9_]+\.lua", m) for m in mods)):
            raise BundleError(f"{RELEASE_MARKER}: 'modules' must be a list of <name>.lua file names")
        mods = tuple(dict.fromkeys(mods))
    for key, pin in (("loader_sha", LOADER_SHA), ("exe_sha", EXE_SHA)):
        if d.get(key) is not None and d[key] != pin:
            raise BundleError(f"{RELEASE_MARKER}: {key} does not match the supported pin")
    return {"flags": tuple(dict.fromkeys(flags)), "modules": mods, "loader_sha": d.get("loader_sha"),
            "exe_sha": d.get("exe_sha"), "version": d.get("version")}


# Install refuses when these dev-tool files exist (a half-rolled-back dev install)
DEV_GUARD = (
    "manual/dev/pragmata_ap_dev_tool.lua", "manual/dev/pragmata_ap_dev_targets.lua",
    "manual/dev/pragmata_ap_dev_plan.lua", "autorun/pragmata_ap_dev_tool_once.lua",
)
_MODE_RE = re.compile(r"^[a-z_]+$")


class InstallError(Exception):
    """Base class."""


class BundleError(InstallError):
    pass


# ---------------------------------------------------------------- helpers

def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path, chunk: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(chunk)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def _file_sha_or_none(path: Path) -> Optional[str]:
    try:
        return sha256_file(path) if path.is_file() else None
    except OSError:
        return None


def _utc_ts() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _atomic_write(dest: Path, data: bytes) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".ap-tmp")
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, dest)


def _write_json(path: Path, obj) -> None:
    _atomic_write(path, (json.dumps(obj, indent=2, sort_keys=True) + "\n").encode("utf-8"))


def _reframework(game_dir: Path) -> Path:
    return Path(game_dir) / "reframework"


def scan_installed(game_dir: Path, include_delivery: bool = False) -> Dict[str, str]:
    """Read-only: {rel: sha256} for the entry and every autorun/pragmata_ap/*.lua in the game.

    include_delivery (release) adds the delivery helper and any files of the older delivery layout."""
    rf = _reframework(game_dir)
    out: Dict[str, str] = {}
    entry = rf / ENTRY_REL
    if entry.is_file():
        out[ENTRY_REL] = sha256_file(entry)
    mdir = rf / "autorun" / "pragmata_ap"
    if mdir.is_dir():
        for p in sorted(mdir.glob("*.lua")):
            out[MODULE_DIR + p.name] = sha256_file(p)
    if include_delivery:
        for rel in (CANONICAL_REL,) + LEGACY_DELIVERY_REL:
            if (rf / rel).is_file():
                out[rel] = sha256_file(rf / rel)
    return out


_LOADER_RE = re.compile(r"""(?:loadfile|dofile)\(\s*(?:\[\[(.+?)\]\]|"([^"]+)"|'([^']+)')""")
_ABS_RE = re.compile(r"^[A-Za-z]:/")


def foreign_loader_paths(game_dir) -> List[dict]:
    """Read-only. Autorun scripts that load a file by an absolute path outside this game folder, or one that does not
    exist ([{file, path, why}]; comment lines and relative paths are skipped).

    A stub that loads a missing file raises a script error dialog, which holds up every later autorun script; the
    save redirect would then load late, refuse, and the game would play on the normal saves."""
    auto = _reframework(Path(game_dir)) / "autorun"
    if not auto.is_dir():
        return []
    root = str(Path(game_dir)).replace("\\", "/").rstrip("/").lower() + "/"
    out: List[dict] = []
    for p in sorted(auto.rglob("*.lua")):
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for line in text.splitlines():
            if line.lstrip().startswith("--"):
                continue
            for m in _LOADER_RE.finditer(line):
                raw = next(g for g in m.groups() if g is not None)
                norm = raw.replace("\\", "/")
                if not _ABS_RE.match(norm):
                    continue
                if not norm.lower().startswith(root):
                    why = "outside this game folder"
                elif not Path(raw).is_file():
                    why = "missing"
                else:
                    continue
                out.append({"file": p.relative_to(auto.parent).as_posix(), "path": raw, "why": why})
    return out


def flip_flags(data: bytes, flags: Iterable[str], tag: str, *, optional: bool = False) -> bytes:
    """Flip `local FLAG = false` -> `local FLAG = true  <tag>` keeping each line's CR. Each flag must
    match exactly one line; a missing or duplicated line raises (optional flags: missing is skipped)."""
    lines = data.split(b"\n")
    tagb = tag.encode("utf-8")
    for fl in flags:
        target = b"local " + fl.encode("ascii") + b" = false"
        idx = [i for i, ln in enumerate(lines) if ln == target or ln == target + b"\r"]
        if len(idx) == 0 and optional:
            continue
        if len(idx) != 1:
            raise BundleError(f"flag {fl}: expected 1 'local {fl} = false' line, found {len(idx)}")
        i = idx[0]
        cr = b"\r" if lines[i].endswith(b"\r") else b""
        lines[i] = b"local " + fl.encode("ascii") + b" = true" + (b"  " + tagb if tagb else b"") + cr
    return b"\n".join(lines)


def _replace_once(data: bytes, old: bytes, new: bytes, what: str) -> bytes:
    if data.count(old) != 1:
        raise BundleError(f"{what}: expected exactly 1 match, found {data.count(old)}")
    return data.replace(old, new)


def _changed_line_count(a: bytes, b: bytes) -> int:
    la, lb = a.replace(b"\r\n", b"\n").split(b"\n"), b.replace(b"\r\n", b"\n").split(b"\n")
    if len(la) != len(lb):
        return -1
    return sum(1 for x, y in zip(la, lb) if x != y)


# ---------------------------------------------------------------- bundle

@dataclass
class Bundle:
    root: Path
    meta: dict

    @property
    def sha(self) -> str:
        return sha256_file(self.root / "bundle.json")

    @property
    def tag(self) -> str:
        return self.meta["tag"]

    @property
    def files(self) -> Dict[str, dict]:
        return self.meta["files"]

    def path(self, rel: str) -> Path:
        return self.root / "deployed" / rel

    def read(self, rel: str) -> bytes:
        return self.path(rel).read_bytes()

    def integrity_problems(self) -> List[str]:
        bad = []
        for rel, info in self.files.items():
            p = self.path(rel)
            if _file_sha_or_none(p) != info["sha256"]:
                bad.append(rel)
        return bad

    @classmethod
    def load(cls, root: Path) -> "Bundle":
        root = Path(root)
        try:
            meta = json.loads((root / "bundle.json").read_text("utf-8"))
        except (OSError, ValueError) as e:
            raise BundleError(f"cannot read bundle.json in {root}: {e}")
        if meta.get("schema") != "pragmata.launcher_bundle/1":
            raise BundleError("unknown bundle schema")
        return cls(root, meta)


def build_bundle(repo, game_dir, out_dir, *, node_display="armed", expander="armed",
                 field_printer="armed", tag=DEFAULT_TAG, opt_flags=(), installed_hashes=None,
                 baseline_sha=DEV_BASELINE_ENTRY_SHA, ts=None, stub_comment=None, flags=FLAGS,
                 newmods=NEWMODS, entry_eol="preserve", redirect=True, baseline="clean", modules=None) -> Bundle:
    """Build the install bundle. Read-only on repo and game_dir; writes only out_dir (must be new/empty).

    entry_eol="preserve" (default) keeps the entry's line endings byte-exact. entry_eol="lf" converts the CRLF entry
    to LF (all other files are copied byte-exact).

    baseline="clean" (default, release, vanilla player folder) needs no installed state: the entry and every module
    are role "new", the module set is `modules` (or every *.lua in the source module dir), dev flags are refused.
    Anything already installed aborts the build.
    baseline="dev" needs the developer baseline entry installed."""
    if entry_eol not in ("preserve", "lf"):
        raise BundleError("entry_eol must be 'preserve' or 'lf'")
    if baseline not in ("dev", "clean"):
        raise BundleError("baseline must be 'dev' or 'clean'")
    clean = baseline == "clean"
    if clean and opt_flags:
        raise BundleError("dev flags are not allowed in a clean (release) bundle")
    opt_flags = check_dev_opt_flags(opt_flags)
    repo, game_dir, out_dir = Path(repo), Path(game_dir), Path(out_dir)
    for name, val in (("node_display", node_display), ("expander", expander),
                      ("field_printer", field_printer)):
        if not _MODE_RE.match(val):
            raise BundleError(f"{name}: bad mode {val!r}")
    ts = ts or _utc_ts()
    installed = dict(scan_installed(game_dir, include_delivery=clean) if installed_hashes is None else installed_hashes)
    if not clean and installed.get(ENTRY_REL) != baseline_sha:
        raise BundleError("installed entry is not the dev baseline - aborting")
    if clean and installed:
        raise BundleError("mod files already exist without an install record (leftover of a crash or a manual copy): "
                          + ", ".join("reframework/" + k for k in sorted(installed)) + " - aborting")

    files: Dict[str, dict] = {}   # rel -> {data, role, source_sha256, installed_sha256}
    src_mod_dir = repo / SRC_MODULES

    # changed modules: installed modules whose source differs (source-less ones are left alone)
    changed: List[str] = []
    unchanged: Dict[str, str] = {}
    for rel in sorted(k for k in installed if k.startswith(MODULE_DIR)):
        src = src_mod_dir / rel[len(MODULE_DIR):]
        if src.is_file():
            data = src.read_bytes()
            if sha256_bytes(data) != installed[rel]:
                changed.append(rel)
                files[rel] = {"data": data, "role": "changed", "source_sha256": sha256_bytes(data),
                              "installed_sha256": installed[rel]}
                continue
        unchanged[rel] = installed[rel]
    if clean:
        newmods = tuple(modules) if modules is not None else tuple(sorted(p.name for p in src_mod_dir.glob("*.lua")))
    for name in newmods:
        rel = MODULE_DIR + name
        if rel in installed:
            raise BundleError(f"{name} already installed - aborting")
        src = src_mod_dir / name
        if not src.is_file():
            raise BundleError(f"new module source missing: {name}")
        data = src.read_bytes()
        files[rel] = {"data": data, "role": "new", "source_sha256": sha256_bytes(data),
                      "installed_sha256": None}

    # optional byte-exact mode flips in the DEPLOYED copies (source default armed)
    def mode_flip(rel, mode, old_prefix, new_prefix, what):
        if mode == "armed":
            return
        d = files[rel]["data"]
        files[rel]["data"] = _replace_once(d, old_prefix + b'"armed"',
                                           new_prefix + mode.encode() + b'"', what)
    mode_flip(MODULE_DIR + "reward_gate.lua", node_display,
              b"local NODE_DISPLAY_MODE = ", b'local NODE_DISPLAY_MODE = "', "mode line")
    mode_flip(MODULE_DIR + "reward_gate.lua", expander,
              b"local XP = { mode = ", b'local XP = { mode = "', "xp mode line")
    mode_flip(MODULE_DIR + "printer_gate.lua", field_printer,
              b"local FIELD_PRINTER_MODE = ", b'local FIELD_PRINTER_MODE = "', "field mode line")

    # entry: flag-line flips only (line endings kept)
    entry_src = (repo / SRC_ENTRY).read_bytes()
    entry = flip_flags(entry_src, flags, tag)
    nf = len(tuple(flags))
    for fl in opt_flags:
        before = entry
        entry = flip_flags(entry, (fl,), tag, optional=True)
        if entry != before:
            nf += 1
    if entry_eol == "lf":
        entry = entry.replace(b"\r\n", b"\n")
    if _changed_line_count(entry_src, entry) != nf:
        raise BundleError("entry diff does not match the number of flipped flags - aborting")
    files[ENTRY_REL] = {"data": entry, "role": "new" if clean else "changed", "source_sha256": sha256_bytes(entry_src),
                        "installed_sha256": None if clean else installed[ENTRY_REL]}

    # runner: GATE_ENABLED only
    runner_src = (repo / SRC_RUNNER).read_bytes()
    runner = flip_flags(runner_src, ("GATE_ENABLED",), "")
    if _changed_line_count(runner_src, runner) != 1:
        raise BundleError("runner diff has != 1 changed line - aborting")
    files[RUNNER_REL] = {"data": runner, "role": "new", "source_sha256": sha256_bytes(runner_src),
                         "installed_sha256": None}

    # save-path redirect (inert without a flag file): the dev module with its one master flag flipped
    if redirect:
        red = _replace_once((repo / SRC_REDIRECT).read_bytes(), REDIRECT_OFF, REDIRECT_ON, "REDIRECT_ENABLED line")
        red_src = (repo / SRC_REDIRECT).read_bytes()
        if _changed_line_count(red_src, red) != 1:
            raise BundleError("redirect diff has != 1 changed line - aborting")
        files[REDIRECT_REL] = {"data": red, "role": "new", "source_sha256": sha256_bytes(red_src),
                               "installed_sha256": None}

    # the delivery runner's helper (loaded from the runner's own folder)
    canonical = (repo / CANONICAL_SOURCE_REL).read_bytes()
    files[CANONICAL_REL] = {"data": canonical, "role": "new", "source_sha256": sha256_bytes(canonical),
                            "installed_sha256": None}

    # stub: loads the runner path-free from its own location (LF line endings)
    if stub_comment is None:
        stub_comment = (f"-- Pragmata AP launcher (staged {ts}): loads the item delivery runner "
                        f"(gate ON in this deployed copy).\n-- Removed by the launcher uninstall.\n")
    stub = loader_stub(RUNNER_REL, "item delivery runner", stub_comment, blocking=True)
    files[STUB_REL] = {"data": stub, "role": "new", "source_sha256": None, "installed_sha256": None}

    # write the bundle
    if out_dir.exists() and any(out_dir.iterdir()):
        raise BundleError(f"{out_dir} exists and is not empty")
    meta_files = {}
    for rel in sorted(files):
        info = files[rel]
        _atomic_write(out_dir / "deployed" / rel, info["data"])
        meta_files[rel] = {"sha256": sha256_bytes(info["data"]), "size": len(info["data"]),
                           "role": info["role"], "source_sha256": info["source_sha256"],
                           "installed_sha256": info["installed_sha256"]}
    meta = {
        "schema": "pragmata.launcher_bundle/1", "tag": tag, "staged_utc": ts,
        "game_dir": game_dir.as_posix(), "baseline_entry_sha256": None if clean else baseline_sha,
        "options": {"node_display": node_display, "expander": expander,
                    "field_printer": field_printer, "opt_flags": list(opt_flags),
                    "flags": list(flags), "newmods": list(newmods), "entry_eol": entry_eol,
                    "redirect": bool(redirect), **({"baseline": "clean"} if clean else {})},
        "files": meta_files, "unchanged": dict(sorted(unchanged.items())),
        "changed_modules": [m[len(MODULE_DIR):] for m in changed],
    }
    _write_json(out_dir / "bundle.json", meta)
    return Bundle(out_dir, meta)


# ---------------------------------------------------------------- plan

@dataclass
class PlanItem:
    rel: str
    role: str            # changed | new
    dest: Path
    sha: str
    action: str          # write | skip (already identical)
    existing_sha: Optional[str]


@dataclass
class Plan:
    bundle: Bundle
    game_dir: Path
    items: List[PlanItem] = field(default_factory=list)
    refusals: List[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.refusals

    @property
    def writes(self) -> List[PlanItem]:
        return [i for i in self.items if i.action == "write"]


def plan_install(bundle: Bundle, game_dir) -> Plan:
    """Read-only precondition checks. A file already identical to the bundle copy is
    'skip' (resume after a partial install). An upgrade over a different install is refused."""
    game_dir = Path(game_dir)
    rf = _reframework(game_dir)
    plan = Plan(bundle, game_dir)
    bad = bundle.integrity_problems()
    if bad:
        plan.refusals.append("staged bundle files changed: " + ", ".join(bad))
        return plan
    for rel in DEV_GUARD:
        if (rf / rel).exists():
            plan.refusals.append(f"EXISTS: {rel} (dev tool not rolled back)")
    for rel in LEGACY_DELIVERY_REL:
        if (rf / rel).exists():
            plan.refusals.append(f"EXISTS: {rel} (delivery runner of an older install; uninstall it first, "
                                 "two delivery runners must never be active)")
    for rel, info in sorted(bundle.files.items()):
        dest = rf / rel
        cur = _file_sha_or_none(dest) if dest.exists() else None
        if dest.exists() and cur is None:
            plan.refusals.append(f"{rel}: exists but is not a readable file")
            continue
        sha = info["sha256"]
        if info["role"] == "changed":
            if cur is None:
                plan.refusals.append(f"{rel}: expected installed file is missing")
            elif cur == sha:
                plan.items.append(PlanItem(rel, "changed", dest, sha, "skip", cur))
            elif cur == info["installed_sha256"]:
                plan.items.append(PlanItem(rel, "changed", dest, sha, "write", cur))
            elif rel == ENTRY_REL:
                plan.refusals.append("installed entry is not the dev baseline nor this bundle's entry")
            else:
                plan.refusals.append(f"installed {rel} differs from the expected backup")
        else:
            if cur is None:
                plan.items.append(PlanItem(rel, "new", dest, sha, "write", None))
            elif cur == sha:
                plan.items.append(PlanItem(rel, "new", dest, sha, "skip", cur))
            else:
                plan.refusals.append(f"EXISTS: {rel} (not rolled back?)")
    for rel, sha in sorted(bundle.meta.get("unchanged", {}).items()):
        if _file_sha_or_none(rf / rel) != sha:
            plan.refusals.append(f"an unchanged installed module differs: {rel}")
    return plan


# ---------------------------------------------------------------- records

def _records(records_dir: Path, prefix: str) -> List[Path]:
    d = Path(records_dir)
    return sorted(d.glob(prefix + "-*.json")) if d.is_dir() else []


def _load_record(p: Path) -> dict:
    return json.loads(p.read_text("utf-8"))


def _append_event(path: Path, rec: dict, state: str, **extra) -> None:
    rec["events"].append({"state": state, "t": datetime.now(timezone.utc).isoformat(), **extra})
    _write_json(path, rec)


def _is_active(rec: dict) -> bool:
    states = [e["state"] for e in rec["events"]]
    if not states or states[-1] in ("rolled_back", "uninstalled", "removed"):
        return False
    return True


def _active_install_records(records_dir: Path) -> List[tuple]:
    out = []
    for p in _records(records_dir, "install"):
        rec = _load_record(p)
        if _is_active(rec):
            out.append((p, rec))
    return out


def _new_record_path(records_dir: Path, prefix: str, ts: str) -> Path:
    Path(records_dir).mkdir(parents=True, exist_ok=True)
    p = Path(records_dir) / f"{prefix}-{ts}.json"
    n = 1
    while p.exists():
        p = Path(records_dir) / f"{prefix}-{ts}-{n}.json"
        n += 1
    return p


def _game_running(probe: Callable[[], bool]) -> Optional[str]:
    """None when the game is verified closed; otherwise a refusal text (fails closed)."""
    try:
        running = probe()
    except Exception as e:  # noqa: BLE001 - fail closed on any probe error
        return f"cannot tell whether the game is running ({type(e).__name__}) - refusing"
    return "GAME RUNNING - refusing, nothing changed" if running else None


# ---------------------------------------------------------------- install

@dataclass
class InstallResult:
    ok: bool
    message: str
    record_path: Optional[Path] = None
    rolled_back: bool = False
    problems: List[str] = field(default_factory=list)


def _default_copy(data: bytes, dest: Path) -> None:
    _atomic_write(dest, data)


def install(plan: Plan, records_dir, is_game_running, *, copy_fn=None, now=None) -> InstallResult:
    """Backup, record, copy, verify; auto-rollback on any verify failure. Never raises for a
    refusal: returns ok=False with the reason."""
    copy_fn = copy_fn or _default_copy
    refuse = _game_running(is_game_running)
    if refuse:
        return InstallResult(False, refuse)
    plan = plan_install(plan.bundle, plan.game_dir)   # re-check just before writing
    if not plan.ok:
        return InstallResult(False, "refused: " + "; ".join(plan.refusals), problems=plan.refusals)
    records_dir = Path(records_dir)
    ts = now or _utc_ts()
    rec_path = _new_record_path(records_dir, "install", ts)
    backup_dir = records_dir / f"backup-{rec_path.stem[len('install-'):]}"
    writes = plan.writes
    bundle = plan.bundle

    # 1. backups of everything that will be overwritten (verified)
    backups: Dict[str, str] = {}
    try:
        for it in writes:
            if it.role == "changed":
                data = it.dest.read_bytes()
                bp = backup_dir / it.rel
                _atomic_write(bp, data)
                if sha256_file(bp) != it.existing_sha or sha256_bytes(data) != it.existing_sha:
                    raise InstallError(f"backup of {it.rel} did not verify")
                backups[it.rel] = it.existing_sha
    except (OSError, InstallError) as e:
        return InstallResult(False, f"backup failed, nothing changed: {e}")

    rec = {
        "schema": "pragmata.launcher_install_record/1", "id": rec_path.stem,
        "bundle": {"path": str(bundle.root), "sha256": bundle.sha, "tag": bundle.tag},
        "dev_opt_flags": list((bundle.meta.get("options") or {}).get("opt_flags") or []),
        "game_dir": str(plan.game_dir), "backup_dir": str(backup_dir),
        "files": [{"rel": i.rel, "role": i.role, "deployed_sha256": i.sha,
                   "backup_sha256": backups.get(i.rel), "action": i.action} for i in plan.items],
        "unchanged": bundle.meta.get("unchanged", {}), "events": [],
    }
    _append_event(rec_path, rec, "planned")

    # 2. copy and verify each file
    created = {i.rel for i in writes if i.role == "new"}
    problems: List[str] = []
    try:
        for it in writes:
            copy_fn(bundle.read(it.rel), it.dest)
            if _file_sha_or_none(it.dest) != it.sha:
                problems.append(f"VERIFY FAILED: {it.rel}")
                break
    except Exception as e:  # noqa: BLE001 - any copy failure triggers the rollback
        problems.append(f"copy failed: {type(e).__name__}: {e}")
    if not problems:
        for it in plan.items:
            if _file_sha_or_none(it.dest) != it.sha:
                problems.append(f"VERIFY FAILED: {it.rel}")
    if problems:
        errs = _rollback_to_backup(plan, backup_dir, backups, created)
        _append_event(rec_path, rec, "rolled_back", problems=problems, rollback_errors=errs)
        msg = "install failed and was rolled back: " + "; ".join(problems)
        if errs:
            msg += " | ROLLBACK PROBLEMS: " + "; ".join(errs)
        return InstallResult(False, msg, rec_path, rolled_back=not errs, problems=problems + errs)
    _append_event(rec_path, rec, "installed")
    rep = verify(plan.game_dir, records_dir, hash_exe_file=False)
    if rep.kind != "installed_ok":
        errs = _rollback_to_backup(plan, backup_dir, backups, created)
        _append_event(rec_path, rec, "rolled_back", problems=rep.modified, rollback_errors=errs)
        return InstallResult(False, "post-install verify failed, rolled back: " + ", ".join(rep.modified),
                             rec_path, rolled_back=not errs, problems=rep.modified + errs)
    _append_event(rec_path, rec, "verified")
    return InstallResult(True, f"installed {len(writes)} files ({len(plan.items) - len(writes)} already identical)",
                         rec_path)


def _rollback_to_backup(plan: Plan, backup_dir: Path, backups: Dict[str, str], created: set) -> List[str]:
    errs: List[str] = []
    for it in plan.items:
        try:
            if it.action != "write":
                continue
            if it.role == "changed":
                data = (backup_dir / it.rel).read_bytes()
                _atomic_write(it.dest, data)
                if sha256_file(it.dest) != backups[it.rel]:
                    errs.append(f"restore of {it.rel} did not verify")
            elif it.rel in created and it.dest.exists():
                it.dest.unlink()
                if it.dest.exists():
                    errs.append(f"could not remove {it.rel}")
                elif it.dest.parent.name == DELIVERY_DIR and not any(it.dest.parent.iterdir()):
                    it.dest.parent.rmdir()   # our own folder, now empty
        except Exception as e:  # noqa: BLE001
            errs.append(f"{it.rel}: {type(e).__name__}: {e}")
    return errs


# ---------------------------------------------------------------- uninstall

def uninstall(records_dir, game_dir, is_game_running) -> InstallResult:
    """Revert all active install records (idempotent, works after a partial
    install). New files are deleted only when byte-identical to a recorded deployed copy; any other
    content aborts before anything is changed. Changed files are restored from the backups."""
    refuse = _game_running(is_game_running)
    if refuse:
        return InstallResult(False, refuse)
    records_dir, game_dir = Path(records_dir), Path(game_dir)
    rf = _reframework(game_dir)
    active = _active_install_records(records_dir)
    if not active:
        return InstallResult(True, "nothing to uninstall (no active install record)")
    deployed: Dict[str, set] = {}
    news: Dict[str, str] = {}
    restore: Dict[str, tuple] = {}     # rel -> (backup path, sha) from the earliest record
    for _p, rec in active:
        if Path(rec["game_dir"]) != game_dir:
            return InstallResult(False, f"record {rec['id']} belongs to another game dir - aborting")
        for f in rec["files"]:
            deployed.setdefault(f["rel"], set()).add(f["deployed_sha256"])
            if f["role"] == "new":
                news[f["rel"]] = f["rel"]
            elif f["backup_sha256"] and f["rel"] not in restore:
                restore[f["rel"]] = (Path(rec["backup_dir"]) / f["rel"], f["backup_sha256"])
    # a "changed" file that this record merely skipped has no backup: it is not ours to restore
    problems: List[str] = []
    for rel in sorted(news):
        dest = rf / rel
        if dest.exists() and _file_sha_or_none(dest) not in deployed[rel]:
            problems.append(f"{rel} is not this install's copy (edited?)")
    for rel, (bp, bsha) in sorted(restore.items()):
        if _file_sha_or_none(bp) != bsha:
            problems.append(f"backup of {rel} is missing or changed")
        cur = _file_sha_or_none(rf / rel)
        if rel == ENTRY_REL and cur not in ({bsha} | deployed[rel]):
            problems.append("installed entry is neither the backup nor this install's entry")
        elif rel != ENTRY_REL and cur is not None and cur not in ({bsha} | deployed[rel]):
            problems.append(f"{rel} was modified after install")
    if problems:
        return InstallResult(False, "aborting, nothing changed: " + "; ".join(problems), problems=problems)
    errs: List[str] = []
    for rel, (bp, bsha) in sorted(restore.items()):
        try:
            _atomic_write(rf / rel, bp.read_bytes())
            if sha256_file(rf / rel) != bsha:
                errs.append(f"VERIFY FAILED: {rel}")
        except OSError as e:
            errs.append(f"{rel}: {e}")
    for rel in sorted(news):
        dest = rf / rel
        try:
            if dest.exists():
                dest.unlink()
            if dest.exists():
                errs.append(f"REMOVE FAILED: {rel}")
            elif dest.parent.name == DELIVERY_DIR and dest.parent.is_dir() and not any(dest.parent.iterdir()):
                dest.parent.rmdir()   # our own folder, now empty
        except OSError as e:
            errs.append(f"{rel}: {e}")
    if errs:   # records stay active so a rerun retries (never claim success)
        return InstallResult(False, "uninstall problems: " + "; ".join(errs), problems=errs)
    for p, rec in active:
        _append_event(p, rec, "uninstalled", restored=sorted(restore), removed=sorted(news))
    return InstallResult(True, f"restored {len(restore)} files, removed {len(news)} new files")


# ---------------------------------------------------------------- loader (dinput8.dll)

def _loader_path(game_dir) -> Path:
    return Path(game_dir) / "dinput8.dll"


def _loader_record(records_dir) -> Optional[tuple]:
    for p in reversed(_records(records_dir, "loader")):
        rec = _load_record(p)
        if _is_active(rec):
            return p, rec
    return None


LOADER_REFUSAL = ("Another REFramework or dinput8.dll is installed (sha {sha}). PRAGMATA AP needs REFramework nightly "
                  "01433. Move that file away and press Play again; your other mods are not changed.")


def classify_baseline(game_dir, records_dir=None, *, pin=LOADER_SHA) -> dict:
    """Read-only. Release-mode view of a player game folder -> {"case", "action", "refuse", "created_dirs", "sha"}.
    Case A vanilla (dll absent), B same pinned build present (leave it), E as B/A but other autorun scripts exist,
    C a different dll with a reframework/ dir, D a dll without reframework/ (foreign wrapper). C and D refuse
    (action "refuse"); phase 1 never replaces a player's dinput8.dll."""
    game_dir = Path(game_dir)
    dll = _loader_path(game_dir)
    rf = _reframework(game_dir)
    auto = rf / "autorun"
    others = False
    if auto.is_dir():
        others = any(p.name != "pragmata_ap.lua" and not p.name.startswith("pragmata_ap_") and p.name != "pragmata_ap"
                     for p in auto.iterdir())
    if not dll.exists():
        created = [d for d in ("reframework", "reframework/autorun") if not (game_dir / d).is_dir()]
        return {"case": "E" if others else "A", "action": "install", "refuse": None, "created_dirs": created,
                "sha": None}
    cur = _file_sha_or_none(dll)
    if cur is None:
        return {"case": "D", "action": "refuse", "created_dirs": [], "sha": None,
                "refuse": "dinput8.dll exists but is not readable - not touching it"}
    if cur == pin:
        return {"case": "E" if others else "B", "action": "leave", "refuse": None, "created_dirs": [], "sha": cur}
    return {"case": "C" if rf.is_dir() else "D", "action": "refuse", "created_dirs": [], "sha": cur,
            "refuse": LOADER_REFUSAL.format(sha=cur[:12])}


def plan_loader(repo, game_dir, records_dir=None, *, pin=LOADER_SHA) -> dict:
    """Read-only plan for the release loader step: classify_baseline plus the bundled source check."""
    plan = classify_baseline(game_dir, records_dir, pin=pin)
    if plan["action"] == "install" and _file_sha_or_none(Path(repo) / LOADER_SOURCE_REL_RELEASE) != pin:
        return {**plan, "action": "refuse",
                "refuse": "The bundled REFramework loader is missing or not the pinned build; reinstall PRAGMATA AP."}
    return plan


def install_loader(repo, game_dir, records_dir, is_game_running, *, pin=LOADER_SHA, release=False) -> InstallResult:
    """release=True (release.json present): the dll comes from <repo>/third_party/reframework, a different dll is
    refused with the release text, and the record gets mode/baseline/created_dirs/installed_by_play."""
    refuse = _game_running(is_game_running)
    if refuse:
        return InstallResult(False, refuse)
    dest = _loader_path(game_dir)
    cur = _file_sha_or_none(dest) if dest.exists() else None
    if dest.exists():
        if cur is None:
            return InstallResult(False, "dinput8.dll exists but is not readable - not touching it")
        mine = _loader_record(records_dir)
        if cur == pin:
            if release and mine is not None:
                # the pinned dll is already there at Play start: a still-active record is stale (a player re-supplied
                # the same build), so this Play did not install it -> close the record, never delete it later
                mine[1]["installed_by_play"] = False
                _append_event(mine[0], mine[1], "removed", note="superseded: pinned dll already present at Play start",
                              installed_by_play=False)
                mine = None
            return InstallResult(True, "present, pinned" + ("" if mine else ", not ours"))
        if release:
            return InstallResult(False, LOADER_REFUSAL.format(sha=cur[:12]))
        return InstallResult(False, f"dinput8.dll present with unexpected sha256 {cur[:12]} - not touching it")
    cls = classify_baseline(game_dir, records_dir, pin=pin) if release else {}
    src = Path(repo) / (LOADER_SOURCE_REL_RELEASE if release else LOADER_SOURCE_REL)
    if _file_sha_or_none(src) != pin:
        return InstallResult(False, "loader source is missing or not the pinned build")
    data = src.read_bytes()
    _atomic_write(dest, data)
    if _file_sha_or_none(dest) != pin:
        try:
            dest.unlink()
        except OSError:
            pass
        return InstallResult(False, "loader copy did not verify; removed")
    p = _new_record_path(records_dir, "loader", _utc_ts())
    rec = {"schema": "pragmata.launcher_loader_record/1", "id": p.stem, "game_dir": str(game_dir),
           "sha256": pin, "events": []}
    if release:
        rec.update({"mode": "release", "baseline": cls["case"], "created_dirs": cls["created_dirs"],
                    "installed_by_play": True})
    _append_event(p, rec, "installed")
    return InstallResult(True, "loader installed and verified", p)


def _remove_empty_created_dirs(game_dir, created) -> None:
    """Release: remove the folders this launcher created (reframework/autorun, reframework), deepest first, only when
    they are empty (os.rmdir refuses a non-empty dir); anything else (data/, other mods) keeps them."""
    game_dir = Path(game_dir)
    for rel in sorted([c for c in (created or []) if isinstance(c, str)], key=lambda c: -c.count("/")):
        parts = rel.replace("\\", "/").split("/")
        if not parts or any(x in ("", ".", "..") for x in parts) or Path(rel).is_absolute():
            continue
        d = game_dir.joinpath(*parts)
        try:
            if d.is_dir() and not d.is_symlink():
                d.rmdir()
        except OSError:
            pass


def uninstall_loader(game_dir, records_dir, is_game_running, *, pin=LOADER_SHA) -> InstallResult:
    refuse = _game_running(is_game_running)
    if refuse:
        return InstallResult(False, refuse)
    mine = _loader_record(records_dir)
    dest = _loader_path(game_dir)
    if mine is None:
        return InstallResult(True, "loader not installed by us - left in place" if dest.exists()
                             else "loader absent")
    p, rec = mine
    if rec.get("mode") == "release" and rec.get("installed_by_play") is not True:
        return InstallResult(True, "loader not installed by this launcher run - left in place")
    if not dest.exists():
        _append_event(p, rec, "removed", note="already absent")
        return InstallResult(True, "loader already absent")
    if _file_sha_or_none(dest) != rec["sha256"]:
        return InstallResult(False, "dinput8.dll changed since we installed it - not removing")
    dest.unlink()
    if dest.exists():
        return InstallResult(False, "REMOVE FAILED: dinput8.dll")
    _append_event(p, rec, "removed")
    _remove_empty_created_dirs(game_dir, rec.get("created_dirs"))
    return InstallResult(True, "loader removed")


# ---------------------------------------------------------------- verify

@dataclass
class Report:
    kind: str                 # baseline_dev | baseline_clean (release) | installed_ok | modified | unknown
    version: Optional[str] = None
    bundle_sha: Optional[str] = None
    modified: List[str] = field(default_factory=list)
    loader: dict = field(default_factory=dict)
    exe: dict = field(default_factory=dict)
    canonical_envelope: dict = field(default_factory=dict)
    notes: List[str] = field(default_factory=list)
    dev_opt_flags: Optional[List[str]] = None   # dev flags of the newest active install record (None = none installed)

    def to_dict(self) -> dict:
        return dict(self.__dict__)


def hash_exe(path: Path, cache_dir: Optional[Path]) -> dict:
    """Chunked sha256 of the (~380 MB) exe, cached in cache_dir by (size, mtime_ns)."""
    path = Path(path)
    st = path.stat()
    cache = Path(cache_dir) / "exe-hash-cache.json" if cache_dir else None
    key = {"path": str(path), "size": st.st_size, "mtime_ns": st.st_mtime_ns}
    if cache and cache.is_file():
        try:
            c = json.loads(cache.read_text("utf-8"))
            if all(c.get(k) == v for k, v in key.items()) and c.get("sha256"):
                return {"sha256": c["sha256"], "cached": True}
        except (OSError, ValueError):
            pass
    sha = sha256_file(path)
    if cache:
        try:
            _write_json(cache, {**key, "sha256": sha})
        except OSError:
            pass
    return {"sha256": sha, "cached": False}


def verify(game_dir, records_dir, *, repo=None, loader_pin=LOADER_SHA, exe_pin=EXE_SHA,
           hash_exe_file=True, baseline_sha=DEV_BASELINE_ENTRY_SHA, release=False) -> Report:
    """Read-only. Compares the game files to the active install records (or the dev baseline). release=True:
    without an active record the folder is "baseline_clean" when our entry and module files are absent, "unknown"
    when leftovers exist."""
    game_dir, records_dir = Path(game_dir), Path(records_dir)
    rf = _reframework(game_dir)
    rep = Report("unknown")
    active = _active_install_records(records_dir)
    if active:
        expected: Dict[str, str] = {}
        for _p, rec in active:
            for f in rec["files"]:
                expected[f["rel"]] = f["deployed_sha256"]
            for rel, sha in rec.get("unchanged", {}).items():
                expected.setdefault(rel, sha)
        for rel, sha in sorted(expected.items()):
            if _file_sha_or_none(rf / rel) != sha:
                rep.modified.append(rel)
        newest = active[-1][1]
        rep.version, rep.bundle_sha = newest["bundle"]["tag"], newest["bundle"]["sha256"]
        rep.dev_opt_flags = list(newest.get("dev_opt_flags") or [])
        rep.kind = "modified" if rep.modified else "installed_ok"
    else:
        entry = _file_sha_or_none(rf / ENTRY_REL)
        if release:
            left = sorted(scan_installed(game_dir, include_delivery=True))
            rep.kind = "unknown" if left else "baseline_clean"
            if left:
                rep.notes.append("mod files exist but no active install record: "
                                 + ", ".join("reframework/" + k for k in left))
        else:
            rep.kind = "baseline_dev" if entry == baseline_sha else "unknown"
            if rep.kind == "unknown":
                rep.notes.append("entry is not the dev baseline and no active install record exists")
    # loader
    dll = _loader_path(game_dir)
    if not dll.exists():
        rep.loader = {"status": "absent", "sha256": None}
    else:
        cur = _file_sha_or_none(dll)
        ours = _loader_record(records_dir) is not None
        status = ("present_pinned_ours" if ours else "present_pinned_not_ours") if cur == loader_pin \
            else "present_unpinned"
        rep.loader = {"status": status, "sha256": cur}
    # exe pin
    exe = game_dir / "PRAGMATA.exe"
    if not exe.is_file():
        rep.exe = {"status": "missing", "sha256": None}
    elif not hash_exe_file:
        rep.exe = {"status": "not_checked", "sha256": None}
    else:
        h = hash_exe(exe, records_dir)
        rep.exe = {"status": "ok" if h["sha256"] == exe_pin else "mismatch_game_updated",
                   "sha256": h["sha256"], "cached": h["cached"]}
    # the delivery helper
    helper = rf / CANONICAL_REL
    info = {"present": helper.is_file(), "matches_repo": None}
    if repo is not None and helper.is_file():
        src = _file_sha_or_none(Path(repo) / CANONICAL_SOURCE_REL)
        info["matches_repo"] = (src is not None and src == _file_sha_or_none(helper))
    rep.canonical_envelope = info
    return rep
