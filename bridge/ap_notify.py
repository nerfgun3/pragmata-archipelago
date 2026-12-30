"""Writer for the in-game AP receive toast (schema pragmata.ap_notify/1).

Writes <data_root>/pragmata_ap/notify/<seq:08d>.json atomically (tmp file + os.replace), then latest.json
({schema: pragmata.ap_notify_latest/1, seq}). The Lua overlay (ap_notify_overlay.lua) reads latest.json once on
its first poll and then follows seq+1, so a game restart never replays old toasts. tools/live_session.py calls
init_session() at start and write_notification() after clean grants.
"""
from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from .snapshot_checks import is_strict_int

SCHEMA = "pragmata.ap_notify/1"
LATEST_SCHEMA = "pragmata.ap_notify_latest/1"
LATEST_NAME = "latest.json"
MAX_FILES = 32
MAX_ITEM = 80
MAX_SENDER = 40
MAX_LOCATION = 40
_NAME_RE = re.compile(r"^(\d{8})\.json$")
_last_seq: dict[str, int] = {}


def classify(flags: int) -> str:
    """AP NetworkItem flags -> progression|useful|trap|filler."""
    flags = int(flags or 0)
    if flags & 1:
        return "progression"
    if flags & 2:
        return "useful"
    if flags & 4:
        return "trap"
    return "filler"


_SCENE_PREFIX_RE = re.compile(r"^st\d+_[A-Za-z0-9_]*\s+")
_HEX_SUFFIX_RE = re.compile(r"(?:\s*\[[0-9a-fA-F]{8}\])+\s*$")
# older catalogs name some locations "... (inferred: same StageItem kind)"
_INFERRED_RE = re.compile(r"\s*\(inferred:[^)]*\)")


def display_name(name) -> str:
    """Strip a leading scene prefix ('st14_105 '), a trailing ' [xxxxxxxx]' hex id and '(inferred: ...)' from a name.

    For toast text of this world's own names only, never other games' names, journal or log values."""
    s = "" if name is None else str(name)
    for _ in range(4):
        t = _INFERRED_RE.sub("", s)
        t = _HEX_SUFFIX_RE.sub("", t)
        t = _SCENE_PREFIX_RE.sub("", t).strip()
        if t == s:
            break
        s = t
    return s


def _bound(s, n: int) -> str:
    s = "" if s is None else str(s)
    s = "".join(c if 32 <= ord(c) < 127 else "?" for c in s)  # the overlay needs ASCII
    return s[:n]


def notify_dir(data_root) -> Path:
    return Path(data_root) / "pragmata_ap" / "notify"


def _existing(d: Path) -> list[tuple[int, Path]]:
    out = []
    if d.is_dir():
        for p in d.iterdir():
            m = _NAME_RE.match(p.name)
            if m:
                out.append((int(m.group(1)), p))
    return sorted(out)


def _read_latest(d: Path) -> int:
    try:
        doc = json.loads((d / LATEST_NAME).read_text(encoding="ascii"))
    except (OSError, ValueError):
        return 0
    seq = doc.get("seq") if isinstance(doc, dict) and doc.get("schema") == LATEST_SCHEMA else None
    return seq if type(seq) is int and 0 <= seq <= 99999999 else 0


def highest_seq(data_root) -> int:
    """Highest seq seen in this process, the notify files and latest.json, so pruned files never lower it."""
    d = notify_dir(data_root)
    return max([_last_seq.get(str(d.resolve()), 0), _read_latest(d)] + [s for s, _ in _existing(d)])


def _atomic_write(final: Path, doc: dict, retries: int = 1) -> None:
    tmp = final.with_name(final.name + ".tmp")
    try:
        with open(tmp, "w", encoding="ascii", newline="\n") as f:
            json.dump(doc, f, ensure_ascii=True, separators=(",", ":"))
            f.flush()
            os.fsync(f.fileno())
        for i in range(retries):
            try:
                os.replace(tmp, final)
                break
            except PermissionError:  # Windows: the overlay may hold latest.json open briefly
                if i == retries - 1:
                    raise
                time.sleep(0.05)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _write_latest(d: Path, seq: int) -> None:
    _atomic_write(d / LATEST_NAME, {"schema": LATEST_SCHEMA, "seq": seq}, retries=10)


def init_session(data_root) -> int:
    """Create the notify dir and write latest.json with the highest seq; returns it."""
    d = notify_dir(data_root)
    d.mkdir(parents=True, exist_ok=True)
    high = highest_seq(data_root)
    _write_latest(d, high)
    _last_seq[str(d.resolve())] = high
    return high


def write_notification(data_root, seq: int, item_name, sender, classification, ts=None, message: bool = False,
                       sender_is_self=None, location=None) -> Path:
    """Atomically write one notification; `classification` is a name or an int flags value.

    message=True writes kind "message": the overlay shows `item` verbatim. `sender_is_self` and `location`
    are optional fields, omitted when None or empty.
    """
    if not is_strict_int(seq) or not (1 <= seq <= 99999999):
        raise ValueError("seq must be an int in 1..99999999")
    if isinstance(classification, int):
        classification = classify(classification)
    if classification not in ("progression", "useful", "trap", "filler"):
        classification = "filler"
    d = notify_dir(data_root)
    key = str(d.resolve())
    high = highest_seq(data_root)
    if seq <= high:
        raise ValueError(f"seq {seq} not greater than highest {high}")
    d.mkdir(parents=True, exist_ok=True)
    if ts is None:
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    doc = {"schema": SCHEMA, "seq": seq, "item": _bound(item_name, MAX_ITEM),
           "sender": _bound(sender, MAX_SENDER), "classification": classification,
           "kind": "message" if message else "received", "ts": _bound(ts, 32)}
    if isinstance(sender_is_self, bool):
        doc["sender_is_self"] = sender_is_self
    loc = _bound(location, MAX_LOCATION)
    if loc:
        doc["location"] = loc
    final = d / f"{seq:08d}.json"
    _atomic_write(final, doc)
    _last_seq[key] = seq
    _write_latest(d, seq)
    files = _existing(d)
    for _, p in files[:-MAX_FILES] if len(files) > MAX_FILES else []:
        try:
            p.unlink()
        except OSError:
            pass
    return final
