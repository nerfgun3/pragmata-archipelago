"""Save-path redirect support: the launcher side of lua/autorun/pragmata_ap_save_redirect.lua.

The Lua module redirects the game's save mount path to ./win64_ap_<id> only while a valid flag file exists
(reframework/data/pragmata_ap/save_redirect.json). The launcher writes the flag before the game starts and removes it
after the game exits. win64_save is only read here (backup_live, compare_live); restore_live is the one writer, used
only when the redirect did not engage and the normal saves changed: it puts back the verified pre-session copy and
keeps the changed files aside. Stdlib only.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import time
from pathlib import Path

FLAG_SCHEMA = "pragmata.save_redirect/1"
FLAG_REL = ("reframework", "data", "pragmata_ap", "save_redirect.json")
FLAG_KEYS = ("schema", "dir", "nonce", "created_utc")
# The Lua module's own report (overwritten in place at script load).
STATUS_SCHEMA = "pragmata.save_redirect_status/1"
STATUS_REL = ("reframework", "data", "pragmata_ap", "save_redirect_status.json")
APPLIED_STATES = ("applied", "already_set")   # S.applied == true in the Lua module
PENDING_STATES = ("starting",)                # written before the module has decided
LUA_DIR_RE = re.compile(r"^\./win64_ap_[A-Za-z0-9_-]{1,40}$")  # what the Lua module accepts
_NAME_RE = re.compile(r"^win64_ap_[A-Za-z0-9_-]{1,40}$")
MAX_ID = 40
LIVE_DIR_NAME = "win64_save"


class RedirectError(Exception):
    pass


def ap_dir_name(profile_id: str) -> str:
    """'win64_ap_<8 lowercase hex of sha256(profile_id)>' (17 chars).

    The game fails to load the system save under a long name with a hyphen and capitals, so the name is short,
    lowercase and [a-z0-9_] only. Stable per profile id; the profile keeps the mapping readable.
    """
    return "win64_ap_" + hashlib.sha256(str(profile_id).encode("utf-8")).hexdigest()[:8]


def valid_dir_name(dir_name) -> bool:
    return isinstance(dir_name, str) and bool(_NAME_RE.match(dir_name))


def flag_path(game_dir) -> Path:
    return Path(game_dir).joinpath(*FLAG_REL)


def _utc(t=None) -> str:
    return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(time.time() if t is None else t))


def read_flag(game_dir):
    """The flag as a dict, None when absent, or {'invalid': True, 'error': ...} when unreadable/malformed."""
    p = flag_path(game_dir)
    try:
        raw = p.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as e:
        return {"invalid": True, "error": str(e)}
    try:
        d = json.loads(raw.decode("utf-8"))
        if not isinstance(d, dict):
            raise ValueError("not an object")
    except ValueError as e:
        return {"invalid": True, "error": str(e)}
    return d


def write_flag(game_dir, dir_name, *, replace_stale=False, now=None) -> str:
    """Atomically write the flag; returns the nonce. Refuses when a flag with another nonce exists."""
    if not valid_dir_name(dir_name) or dir_name == LIVE_DIR_NAME:
        raise RedirectError(f"bad AP folder name: {dir_name!r}")
    existing = read_flag(game_dir)
    if existing is not None and not replace_stale:
        raise RedirectError("a save-redirect flag already exists (nonce "
                            f"{existing.get('nonce', '?')}); another session may be active")
    nonce = secrets.token_hex(8)
    body = {"schema": FLAG_SCHEMA, "dir": "./" + dir_name, "nonce": nonce, "created_utc": _utc(now)}
    data = (json.dumps(body, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")
    p = flag_path(game_dir)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, p)
    return nonce


def remove_flag(game_dir, nonce=None) -> str:
    """Remove the flag if its nonce matches (nonce=None: whatever is there, recovery only).
    Returns 'absent', 'removed' or 'kept_foreign'."""
    p = flag_path(game_dir)
    cur = read_flag(game_dir)
    if cur is None:
        return "absent"
    if nonce is not None and cur.get("nonce") != nonce:
        return "kept_foreign"
    try:
        os.unlink(p)
    except FileNotFoundError:
        return "absent"
    return "removed"


def _sha(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for c in iter(lambda: f.read(1 << 20), b""):
            h.update(c)
    return h.hexdigest()


def _files(folder: Path):
    return sorted(p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file())


def ensure_ap_folder(save_root, dir_name, source) -> dict:
    """Create <save_root>/<dir_name> if missing. A directory `source` is copied in (sha256 verified) only when the
    folder is empty; "empty"/None leaves it empty. An existing non-empty folder is never modified."""
    if not valid_dir_name(dir_name) or dir_name == LIVE_DIR_NAME:
        raise RedirectError(f"bad AP folder name: {dir_name!r}")
    dest = Path(save_root) / dir_name
    created = not dest.exists()
    dest.mkdir(parents=True, exist_ok=True)
    existing = _files(dest)
    out = {"dir": str(dest), "created": created, "seeded": False, "files": len(existing)}
    if existing or source in (None, "empty"):
        return out
    src = Path(source)
    if not src.is_dir():
        raise RedirectError(f"template folder {src} does not exist")
    names = [n for n in _files(src) if n != "manifest.sha256"]  # a library gen carries its manifest
    for rel in names:
        d = dest / rel
        d.parent.mkdir(parents=True, exist_ok=True)
        with open(src / rel, "rb") as fi, open(d, "wb") as fo:
            while True:
                c = fi.read(1 << 20)
                if not c:
                    break
                fo.write(c)
            fo.flush()
            os.fsync(fo.fileno())
        # Harmless: timestamps play no role. A "Failed to load system save data" error comes from Steam's file index
        # (a folder created after Steam's once-per-session scan is invisible), see pool.py.
        shutil.copystat(src / rel, d)
    for rel in names:
        if _sha(src / rel) != _sha(dest / rel):
            raise RedirectError(f"copy of {rel} into {dest} failed verification")
    out.update(seeded=True, files=len(names))
    return out


def quiet_age(save_root, dir_name, now=None):
    """Seconds since the newest file change in the AP folder (None when it has no files)."""
    d = Path(save_root) / dir_name
    now = time.time() if now is None else now
    mts = [os.stat(d / r).st_mtime for r in _files(d)] if d.is_dir() else []
    mts = [m for m in mts if m <= now]
    return (now - max(mts)) if mts else None


def snapshot_ap_folder(save_manager, profile_id, save_root, dir_name) -> int:
    """Backup only: copy the AP folder into the profile's library as a new verified gen; returns the gen number."""
    if not valid_dir_name(dir_name) or dir_name == LIVE_DIR_NAME:
        raise RedirectError(f"bad AP folder name: {dir_name!r}")
    src = Path(save_root) / dir_name
    if not src.is_dir():
        raise RedirectError(f"AP folder {src} does not exist")
    return save_manager.snapshot_dir(profile_id, src)


# ---------------------------------------------------------------- did the redirect engage?
# An error dialog from another autorun script can hold up script loading; the module then refuses (state
# refused_late_load) and the game plays on win64_save. So the launcher reads the module's own report for this boot
# (the flag nonce) and treats "no report" like a refusal.

def status_path(game_dir) -> Path:
    return Path(game_dir).joinpath(*STATUS_REL)


def read_status(game_dir):
    """The module's status file as a dict; None when absent, unreadable or torn (a direct overwrite: retry later)."""
    try:
        d = json.loads(status_path(game_dir).read_bytes().decode("utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    return d if isinstance(d, dict) else None


def redirect_verdict(status, nonce):
    """'applied' | 'pending' | 'refused' for a report about the flag with `nonce`; None when there is no report for
    this nonce (absent, another schema, or a previous boot's file)."""
    if not nonce or not isinstance(status, dict) or status.get("schema") != STATUS_SCHEMA:
        return None
    flag = status.get("flag")
    if not isinstance(flag, dict) or flag.get("nonce") != nonce:
        return None
    state = status.get("state")
    if state in APPLIED_STATES and status.get("applied") is True:
        return "applied"
    if state in PENDING_STATES:
        return "pending"
    return "refused"


def backup_live(live_dir, dest) -> dict:
    """Verified copy of the normal saves (win64_save) into `dest` (must not exist yet). Returns {rel: sha256}."""
    live, dest = Path(live_dir), Path(dest)
    if dest.exists():
        raise RedirectError(f"backup folder {dest} already exists")
    names = _files(live) if live.is_dir() else []
    dest.mkdir(parents=True)
    manifest = {}
    for rel in names:
        d = dest / rel
        d.parent.mkdir(parents=True, exist_ok=True)
        _copy_verified_file(live / rel, d)
        manifest[rel] = _sha(d)
        if _sha(live / rel) != manifest[rel]:
            raise RedirectError(f"{rel} changed while it was being backed up")
    (dest / "manifest.json").write_text(json.dumps(manifest, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    return manifest


def compare_live(live_dir, manifest) -> dict:
    """{'changed': [...], 'missing': [...], 'extra': [...]} of the normal saves against a backup manifest."""
    live = Path(live_dir)
    cur = {rel: _sha(live / rel) for rel in (_files(live) if live.is_dir() else [])}
    return {"changed": sorted(r for r in manifest if r in cur and cur[r] != manifest[r]),
            "missing": sorted(r for r in manifest if r not in cur),
            "extra": sorted(r for r in cur if r not in manifest)}


def restore_live(live_dir, backup_dir, manifest, displaced_dir) -> dict:
    """Put the normal saves back exactly as `manifest` (from backup_live): every changed or extra file is first
    copied aside into `displaced_dir` (verified), then the backup copy is written over it / the extra file removed.
    Verifies the result; raises RedirectError on any mismatch. Returns the comparison plus 'size_changed'
    (a restored file's size differs from what the game had just written: Steam may need a restart)."""
    live, backup, displaced = Path(live_dir), Path(backup_dir), Path(displaced_dir)
    for rel, sha in manifest.items():
        if _sha(backup / rel) != sha:
            raise RedirectError(f"the backup copy of {rel} does not match its manifest; nothing was restored")
    diff = compare_live(live, manifest)
    size_changed = False
    for rel in diff["changed"] + diff["extra"]:
        d = displaced / rel
        d.parent.mkdir(parents=True, exist_ok=True)
        _copy_verified_file(live / rel, d)
    for rel in diff["changed"] + diff["missing"]:
        if rel in diff["changed"] and os.stat(live / rel).st_size != os.stat(backup / rel).st_size:
            size_changed = True
        (live / rel).parent.mkdir(parents=True, exist_ok=True)
        _copy_verified_file(backup / rel, live / rel)
    for rel in diff["extra"]:
        os.unlink(live / rel)
        size_changed = True
    after = compare_live(live, manifest)
    if after["changed"] or after["missing"] or after["extra"]:
        raise RedirectError(f"the normal saves still differ from the backup after the restore: {after}")
    return {**diff, "size_changed": size_changed, "displaced": str(displaced)}


def _copy_verified_file(src: Path, dst: Path) -> None:
    with open(src, "rb") as fi, open(dst, "wb") as fo:
        while True:
            c = fi.read(1 << 20)
            if not c:
                break
            fo.write(c)
        fo.flush()
        os.fsync(fo.fileno())
    shutil.copystat(src, dst)
    if _sha(src) != _sha(dst):
        raise RedirectError(f"copy of {src.name} to {dst} failed verification")
