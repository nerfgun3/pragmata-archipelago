"""The persistent session directory: lock, state files, baselines and the journal."""

from __future__ import annotations

import datetime
import hashlib
import json
import os
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Optional

from bridge import AP_GAME
from bridge.journal import Identity, IdentityConflict, Journal
from bridge.slot_key import slot_key, slot_name_error
from bridge.native_session_grant import FAMILY_WEAPON, SESSION_GRANT_FAMILIES, WEAPON_ALLOWLIST
from bridge.snapshot_checks import reject_duplicate_keys
from live_runner.constants import (
    ACQ_BASE_SCHEMA, ACQ_SETTLED_SCHEMA, CH_BASE_SCHEMA, CP_BASE_SCHEMA, EL_BASE_SCHEMA, GOAL_SCHEMA, LOCK_NAME,
    MAX_ASEQ, MAX_BASELINE_BOOTS, MAX_BOOT_ID_LEN, MAX_SETTLED_BOOTS, MAX_SETTLED_PER_BOOT, MAX_STATE_BYTES,
    MS_BASE_SCHEMA, SESSION_SCHEMA, SLOT_INFO_NAME, STATE_FILES, SessionError, UNLOCK_ONLY_SCHEMA, WL_BASE_SCHEMA,
    SAFE_NAME, SHA_HEX,
)
from live_runner.grant_config import GrantConfig


def utc_stamp() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")


def session_dir_for(session_root: str, seed: str, slot: str) -> Path:
    if not SAFE_NAME.match(seed):
        raise SessionError("seed must match [A-Za-z0-9._-]{1,64} for the persistent session path")
    err = slot_name_error(slot)
    if err:
        raise SessionError(err)
    return Path(session_root) / f"{seed}-{slot_key(slot)}"


def _pid_alive(pid: int) -> bool:
    """Check liveness without signalling the process (``os.kill`` would terminate it on Windows)."""
    if pid == os.getpid():
        return True
    if os.name == "nt":
        import ctypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        h = k32.OpenProcess(0x1000, False, pid)          # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return ctypes.get_last_error() == 5           # access denied: it exists
        try:
            code = ctypes.c_ulong()
            return bool(k32.GetExitCodeProcess(h, ctypes.byref(code))) and code.value == 259
        finally:
            k32.CloseHandle(h)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class SessionLock:
    """The ``<session dir>/session.lock`` file: created exclusively (pid, start time, token); never auto-cleared."""

    def __init__(self, path: Path, token: str, broken: Optional[str] = None) -> None:
        self.path, self.token, self.broken = path, token, broken

    @classmethod
    def acquire(cls, session_dir: Path, *, break_stale: bool = False,
                break_unreadable: bool = False) -> "SessionLock":
        """Take the lock. A stale one (parseable pid, not alive) is broken only with ``break_stale``, an empty or
        unparseable one only with ``break_unreadable``. ``broken`` records which, for the run log."""
        path = session_dir / LOCK_NAME
        broken = None
        if path.exists():
            try:
                held = json.loads(path.read_text(encoding="utf-8"))
                pid = held["pid"] if type(held.get("pid")) is int else None
            except (OSError, ValueError, AttributeError, KeyError):
                held, pid = {}, None
            if not isinstance(held, dict):
                held, pid = {}, None
            desc = f"pid={pid} started={str(held.get('started_utc'))[:40]}"
            if pid is None:
                if not break_unreadable:
                    raise SessionError("session lock has no readable pid (maybe mid-write by another "
                                       "run); not breaking it. If no other run is active, rerun with "
                                       "--break-unreadable-lock")
                broken = "unreadable"
            else:
                if not break_stale:
                    raise SessionError(f"session lock held ({desc}); another run may be using this "
                                       "session. If it is stale, rerun with --break-stale-lock")
                if _pid_alive(pid):
                    raise SessionError(f"session lock holder looks alive ({desc}); not breaking it")
                broken = "stale"
            path.unlink()
        token = uuid.uuid4().hex
        rec = {"pid": os.getpid(), "started_utc": utc_stamp(), "token": token}
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except FileExistsError:
            raise SessionError("session lock taken concurrently; refusing") from None
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, sort_keys=True))
        return cls(path, token, broken)

    def release(self) -> None:
        try:
            if json.loads(self.path.read_text(encoding="utf-8")).get("token") == self.token:
                self.path.unlink()
        except (OSError, ValueError, AttributeError):
            pass


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _read_state_json(path: Path) -> Any:
    with open(path, "rb") as fh:
        data = fh.read(MAX_STATE_BYTES + 1)
    if len(data) > MAX_STATE_BYTES:
        raise SessionError(f"{path.name}: too large")
    try:
        return json.loads(data.decode("utf-8"), object_pairs_hook=reject_duplicate_keys)
    except ValueError:
        raise SessionError(f"{path.name}: not valid UTF-8 JSON") from None


def _aseq_ok(v: Any) -> bool:
    return type(v) is int and 0 <= v <= MAX_ASEQ


def _boots_of(path: Path, schema: str, scope: str, max_boots: int) -> dict:
    rec = _read_state_json(path)
    if (not isinstance(rec, dict) or set(rec) != {"schema", "scope", "boots"} or rec["schema"] != schema
            or not isinstance(rec["boots"], dict) or len(rec["boots"]) > max_boots):
        raise SessionError(f"{path.name}: schema / fields invalid")
    if rec["scope"] != scope:
        raise SessionError(f"{path.name}: scope (seed / slot) mismatch")
    for boot in rec["boots"]:
        if not (isinstance(boot, str) and 0 < len(boot) <= MAX_BOOT_ID_LEN):
            raise SessionError(f"{path.name}: boot id invalid")
    return rec["boots"]


def load_acq_baseline(path: Path, scope: str, schema: str = ACQ_BASE_SCHEMA) -> dict[str, int]:
    boots = _boots_of(path, schema, scope, MAX_BASELINE_BOOTS)
    if not all(_aseq_ok(v) for v in boots.values()):
        raise SessionError(f"{path.name}: next_aseq out of bounds")
    return dict(boots)


def load_acq_settled(path: Path, scope: str, schema: str = ACQ_SETTLED_SCHEMA) -> dict[str, list[int]]:
    boots = _boots_of(path, schema, scope, MAX_SETTLED_BOOTS)
    for v in boots.values():
        if (not isinstance(v, list) or len(v) > MAX_SETTLED_PER_BOOT or not all(_aseq_ok(a) for a in v)
                or v != sorted(set(v))):
            raise SessionError(f"{path.name}: settled aseqs invalid")
    return {b: list(v) for b, v in boots.items()}


def load_chapter_baseline(path: Path, scope: str, schema: str = CH_BASE_SCHEMA) -> dict[int, int]:
    rec = _read_state_json(path)
    if (not isinstance(rec, dict) or set(rec) != {"schema", "scope", "cleared"} or rec["schema"] != schema
            or not isinstance(rec["cleared"], dict) or len(rec["cleared"]) > 4096):
        raise SessionError(f"{path.name}: schema / fields invalid")
    if rec["scope"] != scope:
        raise SessionError(f"{path.name}: scope (seed / slot) mismatch")
    out: dict[int, int] = {}
    for k, v in rec["cleared"].items():
        if not (isinstance(k, str) and k.isdigit() and int(k) <= 0xFFFFFFFF and type(v) is int
                and 0 <= v <= 2 ** 31 - 1):
            raise SessionError(f"{path.name}: entry invalid")
        out[int(k)] = v
    return out


def load_mission_baseline(path: Path, scope: str) -> dict[int, int]:
    return load_chapter_baseline(path, scope, MS_BASE_SCHEMA)


def load_weapon_baseline(path: Path, scope: str) -> dict[int, int]:
    return load_chapter_baseline(path, scope, WL_BASE_SCHEMA)


def load_checkpoint_baseline(path: Path, scope: str) -> dict[int, int]:
    return load_chapter_baseline(path, scope, CP_BASE_SCHEMA)


def load_enhance_baseline(path: Path, scope: str) -> dict[int, int]:
    return load_chapter_baseline(path, scope, EL_BASE_SCHEMA)


def load_goal_state(path: Path, scope: str) -> bool:
    rec = _read_state_json(path)
    if (not isinstance(rec, dict) or set(rec) != {"schema", "scope", "goal_sent"}
            or rec["schema"] != GOAL_SCHEMA or type(rec["goal_sent"]) is not bool):
        raise SessionError(f"{path.name}: schema / fields invalid")
    if rec["scope"] != scope:
        raise SessionError(f"{path.name}: scope (seed / slot) mismatch")
    return rec["goal_sent"]


def load_watch_names(path: str) -> dict[int, tuple]:
    """Return hash -> (name, kind) from the watch file; best effort, used to decorate log lines only."""
    try:
        units = json.loads(Path(path).read_text(encoding="utf-8")).get("units", [])
        return {u["hash"]: (u.get("name"), u.get("kind")) for u in units
                if isinstance(u, dict) and type(u.get("hash")) is int}
    except (OSError, ValueError, AttributeError):
        return {}


def _read_meta(meta: Path) -> dict:
    try:
        stored = json.loads(meta.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise SessionError("session dir without a readable session.json; refusing to resume") from None
    if not isinstance(stored, dict):
        raise SessionError("session.json is not an object; refusing to resume")
    return stored


def _write_meta(meta: Path, rec: dict) -> None:
    tmp = meta.with_name(meta.name + ".tmp")
    tmp.write_text(json.dumps(rec, sort_keys=True), encoding="utf-8")
    os.replace(tmp, meta)


def commit_state_file(state_dir: Path, name: str, write: Callable[[Path], None],
                      meta: Optional[Path]) -> None:
    """Write ``<name>.pending``, record its sha256 in session.json (if any), then replace ``<name>``."""
    pend = state_dir / (name + ".pending")
    pend.unlink(missing_ok=True)
    write(pend)
    if meta is not None:
        rec = _read_meta(meta)
        rec["baselines"] = dict(rec.get("baselines", {}), **{name: _sha256_file(pend)})
        _write_meta(meta, rec)
    os.replace(pend, state_dir / name)


def verify_state_files(state_dir: Path, meta: Path) -> None:
    """Check that every state file matches its session.json sha256; a completed ``.pending`` file is finished."""
    recorded = _read_meta(meta).get("baselines")
    if (not isinstance(recorded, dict) or not set(recorded) <= set(STATE_FILES)
            or not all(isinstance(v, str) and SHA_HEX.match(v) for v in recorded.values())):
        raise SessionError("session.json baselines record invalid; refusing to resume")
    for name in STATE_FILES:
        final, pend, sha = state_dir / name, state_dir / (name + ".pending"), recorded.get(name)
        if sha is None:
            if final.exists():
                raise SessionError(f"{name}: not recorded in session.json; refusing to resume")
            pend.unlink(missing_ok=True)                  # never committed: discard
        elif final.is_file() and _sha256_file(final) == sha:
            pend.unlink(missing_ok=True)
        elif pend.is_file() and _sha256_file(pend) == sha:
            os.replace(pend, final)                       # interrupted after the session.json write: finish it
        else:
            raise SessionError(f"{name}: sha256 does not match session.json (edited / missing); "
                               "refusing to resume")


def open_session(session_dir: Path, *, seed: str, slot: str, team: int, attestation: Optional[str],
                 catalog_sha256: str, break_stale_lock: bool = False,
                 break_unreadable_lock: bool = False,
                 grant_families: Optional[frozenset] = None) -> tuple[Journal, bool, SessionLock]:
    """Open the single persistent Journal of (seed, slot): created once, resumed only on a matching identity.

    The session lock is taken before session.json or the Journal are touched; the caller releases it.
    ``grant_families`` (None for ``--grants off``) is persisted in session.json as a ceiling: a resume may
    authorize any subset of it (a session without the key counts as ``{"proven"}``) but never widen it, because
    the Journal's receipt ids depend on it."""
    ident = {"schema": SESSION_SCHEMA, "game": AP_GAME, "seed": seed, "slot": slot, "team": team,
             "catalog_sha256": catalog_sha256}
    meta, jpath = session_dir / "session.json", session_dir / "journal.sqlite"
    resumed = session_dir.exists()
    if not resumed:
        session_dir.mkdir(parents=True)                  # a FileExistsError from a race is refused
    lock = SessionLock.acquire(session_dir, break_stale=break_stale_lock,
                               break_unreadable=break_unreadable_lock)
    try:
        if resumed:
            stored = _read_meta(meta)
            if ({k: v for k, v in stored.items() if k not in ("baselines", "grant_families")} != ident
                    or "baselines" not in stored or not jpath.is_file()):
                raise SessionError("Journal identity mismatch (seed / slot / team / game / catalog sha); "
                                   "refusing to resume")
            if grant_families is not None:
                old = stored.get("grant_families", ["proven"])
                if (not isinstance(old, list) or not set(old) <= SESSION_GRANT_FAMILIES
                        or not frozenset(grant_families) <= set(old)):
                    raise SessionError("--grant-families widens the persisted family set; refusing to resume")
        else:
            with open(meta, "x", encoding="utf-8") as fh:
                rec0 = dict(ident, baselines={})
                if grant_families is not None:
                    rec0["grant_families"] = sorted(grant_families)
                fh.write(json.dumps(rec0, sort_keys=True))
        journal = Journal(str(jpath))
        try:
            journal.bind_identity(Identity(schema_version=1, game=AP_GAME, seed=seed, team=team,
                                           slot=slot, save_attestation=attestation))
        except IdentityConflict:
            journal.close()
            raise SessionError("Journal identity mismatch; refusing to resume")
    except BaseException:
        lock.release()
        raise
    return journal, resumed, lock


def ceiling_of(meta: Optional[Path], cfg: Optional[GrantConfig]) -> Optional[frozenset]:
    if cfg is None:
        return None
    if meta is None:
        return frozenset(cfg.families)
    return frozenset(_read_meta(meta).get("grant_families", ["proven"]))


def write_slot_info(state_dir, seed: str, slot: str, agreement) -> Path:
    """Write the launcher tracker input: the validated slot's location ids and options.

    Rewritten atomically at every attach, next to the journal."""
    info = {"schema": "pragmata.slot_info/1", "seed": str(seed), "slot": str(slot),
            "catalog_sha256": agreement.catalog_sha256, "world_version": agreement.world_version,
            "location_set": agreement.location_set, "item_pool_mode": agreement.item_pool_mode,
            "vanilla_rewards": agreement.vanilla_rewards, "scan_upgrades": agreement.scan_upgrades,
            "location_ids": sorted(int(x) for x in agreement.location_ids),
            "item_ids_in_pool": sorted(int(x) for x in agreement.item_ids_in_pool),
            "written_at": time.time()}
    path = Path(state_dir) / SLOT_INFO_NAME
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(info, indent=1) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return path


def load_unlock_only(path: Path) -> set:
    """Return the receipt indices in the unlock-only record; empty when absent or unreadable, bad lines skipped."""
    out: set = set()
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except OSError:
        return out
    for line in lines:
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict) and rec.get("schema") == UNLOCK_ONLY_SCHEMA and type(rec.get("receipt")) is int:
            out.add(rec["receipt"])
    return out


def load_weapon_items(catalog_path) -> dict[int, int]:
    """Return ``{item ap_code: weapon_id}`` for the catalog's deliverable weapons.

    A weapon qualifies if its family_type is "weapon", its ``native.weapon_id`` is in WEAPON_ALLOWLIST and its
    ``delivery.grant`` is exactly the weapon_acquire contract for that id."""
    data = json.loads(Path(catalog_path).read_text(encoding="utf-8"))
    out: dict[int, int] = {}
    for it in data.get("items", []):
        native = it.get("native") or {}
        wid, ap = native.get("weapon_id"), it.get("ap_code")
        grant = (it.get("delivery") or {}).get("grant")
        if (it.get("family_type") == "weapon" and type(wid) is int and wid in WEAPON_ALLOWLIST and type(ap) is int
                and grant == {"kind": "weapon_acquire", "weapon_id": wid, "family": FAMILY_WEAPON}):
            out[ap] = wid
    return out


def load_draft_positions(path: str) -> dict:
    """Return guid (lowercase) -> [x, y, z] from the location draft's 'locations' object; {} on any problem."""
    try:
        locs = json.loads(Path(path).read_bytes().decode("utf-8")).get("locations")
        return {g.lower(): [float(x) for x in r["world_position"]] for g, r in locs.items()
                if isinstance(g, str) and isinstance(r, dict) and isinstance(r.get("world_position"), list)
                and len(r["world_position"]) == 3}
    except Exception:  # noqa: BLE001
        return {}


def delivery_states(journal: Journal, receipt_index: int) -> list[str]:
    """Return the delivery row states recorded for one receipt, oldest first."""
    return [r["state"] for r in journal._conn.execute(
        "SELECT state FROM deliveries WHERE receipt_idx = ? ORDER BY delivery_id", (receipt_index,))]
