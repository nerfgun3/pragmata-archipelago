"""The AP save-folder pool: win64_ap_pool1..4 under <app_dir>/remote/. Assignments: <app_dir>/pragmata-ap-pool.json.

Steam indexes the app's save files once per client session, so folders are created once (ensure_pool) and a new seed
reuses a free one by overwriting the AP-start files in place (known names). Pool folders are never deleted or renamed.
win64_save is never touched. Stdlib only.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import time
from pathlib import Path

POOL_SIZE = 4
POOL_PREFIX = "win64_ap_pool"
POOL_FOLDERS = tuple(f"{POOL_PREFIX}{i}" for i in range(1, POOL_SIZE + 1))
TEMPLATE_FILES = ("data00-1.bin", "data000.bin", "data001Slot.bin", "data002Slot.bin", "data003Slot.bin",
                  "data004Slot.bin")
# Slots 1-4 of the template are all the post-intro slot (source data004Slot.bin); the system save marks 1-4 as used
POST_INTRO_SLOT = "data004Slot.bin"
SLOT_NAMES = ("data001Slot.bin", "data002Slot.bin", "data003Slot.bin", "data004Slot.bin")
TEMPLATE_REL = ("templates", "ap-start")
MANIFEST = "manifest.json"
# The captured start save (Standard, slot 1 = first Shelter arrival after the tutorial). files-5slot has slots 2-5 as
# copies of slot 1: the fresh system save expects them, and the game reports "Failed to load save data" at every boot
# with slot 1 only. CAPTURE_SOURCE_1SLOT keeps the plain 3-file capture.
DEFAULT_SOURCE = "runtime/ap-start-template-20261221T143447Z/files-5slot"
CAPTURE_SOURCE_1SLOT = "runtime/ap-start-template-20261221T143447Z/files"
# A captured start save is a folder the game itself wrote (marked by capture.json). Its system save only knows the
# slots that exist, so its files are copied 1:1 (no slot remapping, no fixed name list).
CAPTURE_MARKER = "capture.json"
_IGNORED = (MANIFEST, "manifest.sha256", CAPTURE_MARKER)


def is_capture(source_dir) -> bool:
    return (Path(source_dir) / CAPTURE_MARKER).is_file()


def _save_names(folder) -> list:
    f = Path(folder)
    return sorted(p.relative_to(f).as_posix() for p in f.rglob("*") if p.is_file() and p.name not in _IGNORED)


def expected_template(source_dir) -> dict:
    """{target name: source name} the template built from `source_dir` will hold."""
    if is_capture(source_dir):
        names = _save_names(source_dir)
        if not names:
            raise PoolError(f"the captured start save {source_dir} has no save files")
        return {n: n for n in names}
    return {n: (POST_INTRO_SLOT if n in SLOT_NAMES else n) for n in TEMPLATE_FILES}


class PoolError(Exception):
    pass


class PoolFull(PoolError):
    pass


def _utc(t=None) -> str:
    return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(time.time() if t is None else t))


def _sha(path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for c in iter(lambda: f.read(1 << 20), b""):
            h.update(c)
    return h.hexdigest()


def _atomic_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "wb") as f:
        f.write((json.dumps(data, indent=1, sort_keys=True) + "\n").encode("utf-8"))
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _copy_verified(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    with open(src, "rb") as fi, open(dst, "wb") as fo:  # in place: same file object name, truncated
        shutil.copyfileobj(fi, fo, 1 << 20)
        fo.flush()
        os.fsync(fo.fileno())
    if _sha(src) != _sha(dst):
        raise PoolError(f"copy of {src.name} into {dst.parent.name} failed verification")


def template_dir(home) -> Path:
    return Path(home).joinpath(*TEMPLATE_REL)


def template_names(template) -> list:
    t = Path(template)
    if not t.is_dir():
        raise PoolError(f"AP-start template {t} does not exist")
    names = sorted(p.relative_to(t).as_posix() for p in t.rglob("*") if p.is_file()
                   and p.name not in _IGNORED)
    if not names:
        raise PoolError(f"AP-start template {t} is empty")
    return names


def build_ap_start_template(source_dir, home) -> Path:
    """Build <home>/templates/ap-start (+manifest, verified) from the clean post-intro backup.

    data00-1.bin and data000.bin are copied from the source. data001Slot..data004Slot.bin are all copies of the
    source's data004Slot.bin (the post-intro save): the source slots 1-3 hold later progress and must not be used.
    The template's system save records slots 1-4 as used, so the game's slot scan needs all four files (a 3-file
    folder gives "Failed to load save data" at launch). The manifest records, per target name, its source name
    and sha256. An existing template with a different file set (the old 3-file one) is moved aside to
    <home>/templates/ap-start.old-<ts>, never deleted."""
    src, dst = Path(source_dir), template_dir(home)
    srcmap = expected_template(src)
    for sn in sorted(set(srcmap.values())):
        if not (src / sn).is_file():
            raise PoolError(f"{sn} is missing from {src}")
    if dst.is_dir():
        have = sorted(p.relative_to(dst).as_posix() for p in dst.rglob("*") if p.is_file() and p.name not in _IGNORED)
        if have != sorted(srcmap):
            old = dst.with_name(f"{dst.name}.old-{_utc()}")
            n = 1
            while old.exists():
                n += 1
                old = dst.with_name(f"{dst.name}.old-{_utc()}-{n}")
            shutil.move(str(dst), str(old))
    dst.mkdir(parents=True, exist_ok=True)
    files = {}
    for n in sorted(srcmap):
        _copy_verified(src / srcmap[n], dst / n)
        files[n] = {"source": srcmap[n], "sha256": _sha(dst / n)}
    capture = is_capture(src)
    _atomic_json(dst / MANIFEST, {
        "schema": "pragmata.ap_start_template/3" if capture else "pragmata.ap_start_template/2",
        "mode": "capture" if capture else "post_intro_remap", "source": str(src),
        "created_utc": _utc(), "files": files})
    return dst


def template_is_current(template, source_dir=None) -> bool:
    """True when the template dir holds exactly the files built from `source_dir` (default: the legacy
    TEMPLATE_FILES). For a captured source the bytes must match too, so a new capture replaces the template."""
    t = Path(template)
    if not t.is_dir():
        return False
    have = _save_names(t)
    if source_dir is None:
        return have == sorted(TEMPLATE_FILES)
    want = expected_template(source_dir)
    if have != sorted(want):
        return False
    if is_capture(source_dir):
        return all(_sha(t / n) == _sha(Path(source_dir) / sn) for n, sn in want.items())
    return True


def verify_template(template) -> list:
    """Names of the template files; raises PoolError when a manifest exists and a hash disagrees."""
    t = Path(template)
    names = template_names(t)
    mf = t / MANIFEST
    if mf.is_file():
        try:
            want = json.loads(mf.read_text(encoding="utf-8"))["files"]
        except (OSError, ValueError, KeyError) as e:
            raise PoolError(f"template manifest unreadable: {e}")
        for n, h in want.items():
            h = h.get("sha256") if isinstance(h, dict) else h
            if not (t / n).is_file() or _sha(t / n) != h:
                raise PoolError(f"template file {n} does not match its manifest")
    return names


def ensure_pool(save_root, template) -> list:
    """Create missing pool folders filled with the template files. Existing folders only get template names they
    lack added (copied, verified); nothing is deleted, renamed or overwritten here. Returns the folders created."""
    names = verify_template(template)
    root, made = Path(save_root), []
    for f in POOL_FOLDERS:
        d = root / f
        if d.exists():
            for n in names:
                if not (d / n).exists():
                    _copy_verified(Path(template) / n, d / n)
            continue
        for n in names:
            _copy_verified(Path(template) / n, d / n)
        made.append(f)
    return made


# ---------------------------------------------------------------- assignments
# The registry lives next to the save root (<app_dir>/pragmata-ap-pool.json, outside remote/ so Steam never indexes it):
# the pool folders are shared by every launcher home, so the assignments must be too.
REGISTRY_NAME = "pragmata-ap-pool.json"
LEGACY_NAME = "pool.json"     # the old per-home registry (adopted once, then renamed to pool.json.migrated)
EVICTED_KEY = "evicted"


class RegistryConflict(PoolError):
    pass


def registry_path(app_dir) -> Path:
    return Path(app_dir) / REGISTRY_NAME


def _read_raw(reg) -> dict:
    try:
        d = json.loads(Path(reg).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return d if isinstance(d, dict) else {}


def _normalized(raw: dict) -> dict:
    out = {}
    for f in POOL_FOLDERS:
        v = raw.get(f)
        if isinstance(v, dict) and isinstance(v.get("profile_id"), str):
            out[f] = v["profile_id"]
    return out


def open_registry(app_dir, home) -> Path:
    """The global registry path, after the one-time migration of <home>/pool.json. A missing global file adopts the
    home file (which is then renamed, never deleted). Both present and different: RegistryConflict (never guess)."""
    reg, old = registry_path(app_dir), Path(home) / LEGACY_NAME
    if not old.is_file():
        return reg
    if not reg.is_file():
        raw = _read_raw(old)
        keep = {f: raw[f] for f in POOL_FOLDERS if f in raw}
        _atomic_json(reg, keep)
    elif _normalized(_read_raw(old)) != _normalized(_read_raw(reg)):
        raise RegistryConflict("The AP save folder list of this launcher (" + str(old) + ") and the shared list ("
                               + str(reg) + ") disagree about which seed owns which save folder. Nothing was changed; "
                               "fix this by hand (keep one of the two files) before pressing Play.")
    os.replace(old, old.with_name(old.name + ".migrated"))
    return reg


def read_assignments(reg) -> dict:
    out = {f: None for f in POOL_FOLDERS}
    d = _read_raw(reg)
    for f in POOL_FOLDERS:
        v = d.get(f)
        if isinstance(v, dict) and isinstance(v.get("profile_id"), str):
            out[f] = {"profile_id": v["profile_id"], "assigned_utc": str(v.get("assigned_utc", ""))}
            if isinstance(v.get("last_used_utc"), str):    # 0.1.0 registries have no such field
                out[f]["last_used_utc"] = v["last_used_utc"]
    return out


def last_used(entry) -> str:
    """When the seed in an assignment was last played; an entry without the field falls back to when it was assigned."""
    return str(entry.get("last_used_utc") or entry.get("assigned_utc") or "")


def lru_order(reg, exclude=None) -> list:
    """[(folder, assignment)] of the assigned folders, least recently played first (folder name breaks ties)."""
    a = [(f, v) for f, v in read_assignments(reg).items() if v and v["profile_id"] != exclude]
    return sorted(a, key=lambda fv: (last_used(fv[1]), fv[0]))


def touch(reg, profile_id) -> bool:
    """Record that `profile_id`'s seed was played now (its folder's last_used_utc)."""
    a = read_assignments(reg)
    for f, v in a.items():
        if v and v["profile_id"] == profile_id:
            v["last_used_utc"] = _utc()
            _write(reg, a, read_evicted(reg))
            return True
    return False


def read_evicted(reg) -> dict:
    e = _read_raw(reg).get(EVICTED_KEY)
    return dict(e) if isinstance(e, dict) else {}


def _write(reg, assignments: dict, evicted: dict) -> None:
    """Writes the registry; fields this code does not know (in an entry or at the top level) are kept."""
    raw = _read_raw(reg)
    data = {k: v for k, v in raw.items() if k not in POOL_FOLDERS and k != EVICTED_KEY}
    for f, v in assignments.items():
        if v:
            old = raw.get(f)
            same = isinstance(old, dict) and old.get("profile_id") == v["profile_id"]
            data[f] = {**(old if same else {}), **v}
        else:
            data[f] = None
    if evicted:
        data[EVICTED_KEY] = evicted
    _atomic_json(Path(reg), data)


FRIENDLY_FULL_TEXT = ("All 4 AP save folders are in use and none can be stored away yet: each holds progress that is not "
                      "backed up in the launcher's library. Play one of your older seeds once and quit the game "
                      "normally (the launcher then backs it up), then press Play again. If that does not help, press "
                      "Save a report.")


def peek(reg, profile_id, friendly=False):
    """The folder assign() would give (existing assignment, else the first free one); no write. Raises PoolFull."""
    a = read_assignments(reg)
    for f, v in a.items():
        if v and v["profile_id"] == profile_id:
            return f
    for f, v in a.items():
        if v is None:
            return f
    if friendly:
        raise PoolFull(FRIENDLY_FULL_TEXT)
    who = "; ".join(f"{f}: {v['profile_id']}" for f, v in a.items() if v)
    raise PoolFull(f"All {POOL_SIZE} AP save folders already hold other seeds ({who}). Finish or free one of those "
                   "seeds before starting a new one.")


def assign(reg, profile_id, friendly=False) -> str:
    folder = peek(reg, profile_id, friendly)
    a = read_assignments(reg)
    if a[folder] is None:
        a[folder] = {"profile_id": profile_id, "assigned_utc": _utc(), "last_used_utc": _utc()}
        ev = read_evicted(reg)
        ev.pop(profile_id, None)
        _write(reg, a, ev)
    return folder


def take_over(reg, folder, profile_id, *, victim=None, victim_gen=None, keep_evicted=False) -> None:
    """Give `folder` to `profile_id`. A current holder (`victim`) is recorded under `evicted` with the folder, the time
    and the library gen that holds its save. `keep_evicted` leaves the new holder's own evicted record in place (a
    restore drops it only when the files are back, drop_evicted)."""
    a = read_assignments(reg)
    ev = read_evicted(reg)
    cur = a.get(folder)
    if cur and cur["profile_id"] != profile_id:
        if victim is None or cur["profile_id"] != victim:
            raise PoolError(f"{folder} is held by another seed than expected; nothing was changed")
        ev[victim] = {"folder": folder, "evicted_utc": _utc(), "gen": victim_gen}
    elif cur is None and victim is not None:
        raise PoolError(f"{folder} is not held by {victim} any more; nothing was changed")
    if not keep_evicted:
        ev.pop(profile_id, None)
    now = _utc()
    a[folder] = {"profile_id": profile_id, "assigned_utc": now, "last_used_utc": now}
    _write(reg, a, ev)


def drop_evicted(reg, profile_id) -> None:
    ev = read_evicted(reg)
    if ev.pop(profile_id, None) is not None:
        _write(reg, read_assignments(reg), ev)


def release(reg, profile_id, *, evict=False) -> bool:
    a = read_assignments(reg)
    ev = read_evicted(reg)
    hit = False
    for f, v in a.items():
        if v and v["profile_id"] == profile_id:
            a[f] = None
            hit = True
            if evict:
                ev[profile_id] = {"folder": f, "evicted_utc": _utc()}
    if hit:
        _write(reg, a, ev)
    return hit


def tree_hashes(folder) -> dict:
    d = Path(folder)
    return {p.relative_to(d).as_posix(): _sha(p) for p in sorted(d.rglob("*")) if p.is_file()}


def extra_files(save_root, folder, template) -> list:
    """Files in the pool folder that the template does not have (an older seed's slots); prepare_for_new_seed archives
    them, but only while Steam is not running."""
    names = set(verify_template(template))
    d = Path(save_root) / folder
    return sorted(p.relative_to(d).as_posix() for p in d.rglob("*") if p.is_file()
                  and p.relative_to(d).as_posix() not in names) if d.is_dir() else []


def folder_files(save_root, folder) -> list:
    d = Path(save_root) / folder
    return sorted(p.relative_to(d).as_posix() for p in d.rglob("*") if p.is_file()) if d.is_dir() else []


def archive_and_clear(save_root, folder, *, steam_running, home) -> dict:
    """Release mode, new seed in a reused pool folder: copy every file to <home>/pool-archive/<folder>-<ts>/ (sha256
    verified), and only then delete the originals; the folder itself stays and ends empty. Refuses while Steam runs."""
    if folder not in POOL_FOLDERS:
        raise PoolError(f"{folder} is not a pool folder")
    d = Path(save_root) / folder
    names = folder_files(save_root, folder)
    if not names:
        return {"folder": folder, "archived": None, "files": []}
    if steam_running:
        raise PoolError("Close Steam once so the old save files can be cleared.")
    arch = Path(home) / "pool-archive" / f"{folder}-{_utc()}"
    n = 1
    while arch.exists():     # never reuse (and overwrite) an earlier archive
        n += 1
        arch = Path(home) / "pool-archive" / f"{folder}-{_utc()}-{n}"
    for rel in names:
        _copy_verified(d / rel, arch / rel)       # raises when the copy does not verify: nothing deleted yet
    for rel in names:
        if _sha(d / rel) != _sha(arch / rel):
            raise PoolError(f"archive of {rel} does not match; nothing was deleted")
    for rel in names:
        (d / rel).unlink()
    return {"folder": folder, "archived": str(arch), "files": names}


def prepare_for_new_seed(save_root, folder, template, *, steam_running, home) -> dict:
    """Overwrite the AP-start files into the pool folder in place. Extra files (old seed slots) are archived to
    <home>/pool-archive/<folder>-<ts>/ only while Steam is not running; with Steam running this refuses."""
    if folder not in POOL_FOLDERS:
        raise PoolError(f"{folder} is not a pool folder")
    names = verify_template(template)
    d = Path(save_root) / folder
    extras = sorted(p.relative_to(d).as_posix() for p in d.rglob("*") if p.is_file()
                    and p.relative_to(d).as_posix() not in names) if d.is_dir() else []
    archived = None
    if extras:
        if steam_running:
            raise PoolError("Close Steam once so the old save files can be cleared.")
        arch = Path(home) / "pool-archive" / f"{folder}-{_utc()}"
        for rel in extras:
            dst = arch / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(d / rel), str(dst))
        archived = str(arch)
    for n in names:
        _copy_verified(Path(template) / n, d / n)
    return {"folder": folder, "files": names, "archived": archived, "extras": extras}
