"""Bug report collector.

Writes <home>/reports/pragmata-ap-report-<UTC>.zip (created exclusively, never overwritten) with
redacted logs and state. Never included: .bin saves, journal.sqlite*, service.json, session.lock.
Stdlib only. Reads only; nothing is written outside the zip.
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import re
import zipfile
from pathlib import Path

from bridge.slot_key import slot_key
from launcher import paths as _paths
from launcher.journal_dump import journal_text

LOG_CAP = 2 * 1024 * 1024
RUN_LOG_CAP = 5 * 1024 * 1024
OBSERVER_CAP = 16 * 1024 * 1024
RECORDS_KEEP = 5
REDACTED = "<redacted>"
NEVER = ("journal.sqlite", "service.json", "session.lock")  # name prefixes; also any *.bin
REMINDER = "Check the file before you share it: it is redacted automatically, but you should still look."

_ATTEST_RE = re.compile(
    r'(--operator-(?:attestation|authorization-ref)(?:=|\s+|"\s*,\s*))'
    r'("(?:[^"\\]|\\.)*"|\'[^\']*\'|(?:(?! --)[^\r\n"\]])+)')
_TOKEN_RE = re.compile(r'("token"\s*:\s*)"(?:[^"\\]|\\.)*"', re.I)
_USERS_RE = re.compile(r'(?i)(\busers)((?:\\\\|\\|/)+)([^\\/"*?<>|:,\r\n]+)')
_STEAM64_RE = re.compile(r"\b7656119\d{10}\b")
_URL_USERINFO_RE = re.compile(r"(?i)(\b[a-z][a-z0-9+.-]*://)[^/\s\"']*@")   # up to the LAST '@' of the authority
_PASSWORD_ARG_RE = re.compile(
    r"""(?i)((?:--)?\b(?:password|passwd|pwd)\b['"]?\s*[=:]\s*|--password\s+)"""
    r"""("(?:[^"\\]|\\.)*"|'[^']*'|[^\s,;}&)\]]+)""")
_STEAM_BARE_RE = re.compile(r"(?i)(\bsteam\s*_?\s*id\b['\"]?\s*[:=]\s*['\"]?)\d{9,17}")
_PASSWORD_RE = re.compile(r'(?i)("(?:password|passwd|pw)"\s*:\s*)"(?:[^"\\]|\\.)*"')
_LAN_IP_RE = re.compile(
    r"\b(?:10\.\d{1,3}|192\.168|172\.(?:1[6-9]|2\d|3[01])|169\.254|100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7]))"
    r"\.\d{1,3}\.\d{1,3}\b")
_STEAMID_RE = re.compile(r'(?i)(userdata(?:\\\\|\\|/)+)(\d{5,})')


def _utc_stamp(now) -> str:
    now = now or _dt.datetime.now(_dt.timezone.utc)
    return now.strftime("%Y%m%dT%H%M%SZ")


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class _Redactor:
    def __init__(self, redact):
        self.values = sorted({str(v) for v in redact if v and len(str(v)) >= 1}, key=len, reverse=True)
        u = os.environ.get("USERNAME") or os.environ.get("USER") or ""
        self.username = u if len(u) >= 3 else ""
        names = set()
        for raw in (os.path.expanduser("~"), os.environ.get("USERPROFILE") or ""):
            b = os.path.basename(raw.rstrip("\\/")) if raw else ""
            if len(b) >= 3 and b != "~":
                names.add(b)
        self.profile_names = sorted(names, key=len, reverse=True)
        self.onedrive = [
            os.path.basename(v.rstrip("\\/")) for k in ("ONEDRIVE", "ONEDRIVECOMMERCIAL", "ONEDRIVECONSUMER")
            for v in [os.environ.get(k) or ""] if v and os.path.basename(v.rstrip("\\/")) not in ("", "OneDrive")]
        pc = os.environ.get("COMPUTERNAME") or ""
        self.computer = pc if len(pc) >= 3 else ""
        self.counts = {"values": 0, "username": 0, "steam_id": 0, "attestation": 0, "token": 0, "password": 0,
                       "network": 0, "computer": 0}

    def apply(self, text: str) -> str:
        for v in self.values:
            n = text.count(v)
            if n:
                self.counts["values"] += n
                text = text.replace(v, REDACTED)
        text, n = _ATTEST_RE.subn(lambda m: m.group(1) + (
            '"' + REDACTED + '"' if m.group(2).startswith(('"', "'")) else REDACTED), text)
        self.counts["attestation"] += n
        text, n = _TOKEN_RE.subn(lambda m: m.group(1) + '"' + REDACTED + '"', text)
        self.counts["token"] += n
        text, n = _STEAMID_RE.subn(lambda m: m.group(1) + REDACTED, text)
        self.counts["steam_id"] += n
        text, n = _STEAM64_RE.subn(REDACTED, text)
        self.counts["steam_id"] += n
        text, n = _PASSWORD_RE.subn(lambda m: m.group(1) + '"' + REDACTED + '"', text)
        text, n2 = _URL_USERINFO_RE.subn(lambda m: m.group(1) + REDACTED + "@", text)
        text, n3 = _PASSWORD_ARG_RE.subn(lambda m: m.group(1) + (
            REDACTED if not m.group(2).startswith(('"', "'")) else m.group(2)[0] + REDACTED + m.group(2)[0]), text)
        self.counts["password"] += n + n2 + n3
        text, n = _STEAM_BARE_RE.subn(lambda m: m.group(1) + REDACTED, text)
        self.counts["steam_id"] += n
        text, n = _LAN_IP_RE.subn("<lan-ip>", text)
        self.counts["network"] += n
        if self.computer:
            text, n = re.compile(re.escape(self.computer), re.I).subn("<pc>", text)
            self.counts["computer"] += n
        n_total = 0

        def users(m):
            nonlocal n_total
            if m.group(3) == "<user>":
                return m.group(0)
            n_total += 1
            return m.group(1) + m.group(2) + "<user>"
        text = _USERS_RE.sub(users, text)
        self.counts["username"] += n_total
        for nm in self.profile_names:
            text, n = re.compile(re.escape(nm), re.I).subn("<user>", text)
            self.counts["username"] += n
        for od in self.onedrive:
            text, n = re.compile(re.escape(od), re.I).subn("OneDrive", text)
            self.counts["username"] += n
        if self.username:
            pat = re.compile(re.escape(self.username), re.I)
            text, n = pat.subn("<user>", text)
            self.counts["username"] += n
        return text


def _tail(path: Path, cap: int):
    """Returns (bytes, truncated) or raises OSError."""
    size = path.stat().st_size
    with open(path, "rb") as f:
        if size > cap:
            f.seek(size - cap)
            return f.read(cap), True
        return f.read(), False


def _looks_binary(data: bytes) -> bool:
    return b"\x00" in data[:8192]


def _excluded(name: str) -> bool:
    n = name.lower()
    return n.endswith(".bin") or any(n.startswith(p) for p in NEVER)


def _read_versions(repo: Path) -> dict:
    v = {"launcher": None, "world": None, "catalog": None}
    try:
        m = re.search(r'LAUNCHER_VERSION\s*=\s*"([^"]+)"',
                      (repo / "launcher" / "supervisor.py").read_text(encoding="utf-8", errors="replace"))
        v["launcher"] = m.group(1) if m else None
    except OSError:
        pass
    for key, name, field in (("world", "archipelago.json", "world_version"),
                             ("catalog", "catalog.json", "catalog_revision")):
        try:
            v[key] = json.loads((repo / "worlds" / "pragmata" / name).read_text(encoding="utf-8")).get(field)
        except (OSError, ValueError):
            pass
    return v


def _journal_text(repo: Path, session_dir, home=None):
    """Returns (text or None, skip reason or None)."""
    if session_dir is None:
        return None, "no session"
    try:
        st = json.loads((Path(session_dir) / "state.json").read_text(encoding="utf-8"))
        sc = st.get("scope") or {}
        seed, slot = sc.get("seed"), sc.get("slot")
        if not seed or not slot:
            return None, "session state has no seed/slot"
        if re.search(r'[\\/]|\.\.', str(seed)):
            return None, "unsafe seed/slot"
        jp = _paths.sessions_root(repo, home) / f"{seed}-{slot_key(str(slot))}" / "journal.sqlite"
        if not jp.is_file():
            return None, "journal not found"
        return journal_text(jp), None
    except Exception as e:  # skip, never fail the report
        return None, f"{type(e).__name__}: {e}"


def collect(*, home, repo, game_dir, session_dir=None, redact=(), include_observer=False, out_dir=None,
            now=None) -> Path:
    home, repo, game_dir = Path(home), Path(repo), Path(game_dir)
    session_dir = Path(session_dir) if session_dir else None
    red = _Redactor(redact)
    entries: dict = {}   # zip name -> bytes
    included, skipped = [], []

    def add_text(name, data: bytes, note=""):
        if _excluded(Path(name).name):
            skipped.append({"name": name, "reason": "never included"})
            return
        if _looks_binary(data):
            skipped.append({"name": name, "reason": "binary content"})
            return
        text = red.apply(data.decode("utf-8", errors="replace"))
        raw = text.encode("utf-8")
        entries[name] = raw
        rec = {"name": name, "sha256": _sha(raw), "bytes": len(raw)}
        if note:
            rec["note"] = note
        included.append(rec)

    def add_file(name, path, cap=None, whole_only=False, why=""):
        path = Path(path)
        if _excluded(path.name):
            skipped.append({"name": name, "reason": "never included"})
            return
        try:
            if whole_only:
                if path.stat().st_size > cap:
                    skipped.append({"name": name, "reason": f"larger than {cap} bytes"})
                    return
                data, trunc = path.read_bytes(), False
            else:
                data, trunc = _tail(path, cap) if cap else (path.read_bytes(), False)
        except FileNotFoundError:
            skipped.append({"name": name, "reason": why or "missing"})
            return
        except OSError as e:
            skipped.append({"name": name, "reason": f"unreadable: {type(e).__name__}"})
            return
        add_text(name, data, f"truncated to the last {cap} bytes" if trunc else "")

    for nm in ("re2_framework_log.txt", "re2_framework_log.prev.txt"):
        add_file("game/" + nm, game_dir / nm, LOG_CAP)

    run_dir = None
    if session_dir is not None:
        for nm in ("state.json", "events.jsonl", "swap.json", "runner.json"):
            add_file("session/" + nm, session_dir / nm)
        add_file("session/runner.stdout.log", session_dir / "runner.stdout.log", LOG_CAP)
        try:
            run_dir = Path(json.loads((session_dir / "runner.json").read_text(encoding="utf-8"))["run_dir"])
        except (OSError, ValueError, KeyError, TypeError):
            skipped.append({"name": "run/", "reason": "runner.json missing or has no run_dir"})
        if run_dir is not None:
            add_file("run/run_log.jsonl", run_dir / "run_log.jsonl", RUN_LOG_CAP)
            for nm in ("status.json", "summary.json"):
                add_file("run/" + nm, run_dir / nm)
        text, why = _journal_text(repo, session_dir, home=home)
        if text is not None:
            add_text("session/journal_summary.txt", text.encode("utf-8"))
        else:
            skipped.append({"name": "session/journal_summary.txt", "reason": why})
    else:
        skipped.append({"name": "session/", "reason": "no session given"})

    rec_dir = home / "install" / "records"
    try:
        recs = sorted((p for p in rec_dir.glob("*.json") if p.is_file()),
                      key=lambda p: (p.stat().st_mtime_ns, p.name), reverse=True)[:RECORDS_KEEP]
    except OSError:
        recs = []
    if not recs:
        skipped.append({"name": "install/records", "reason": "no install records"})
    for p in recs:
        add_file("install/records/" + p.name, p)

    if include_observer:
        add_file("game/observer.json", game_dir / "reframework" / "data" / "pragmata_ap" / "observer.json",
                 OBSERVER_CAP, whole_only=True)
    else:
        skipped.append({"name": "game/observer.json", "reason": "not requested (opt-in)"})

    stamp = _utc_stamp(now)
    for sk in skipped:
        sk["reason"] = red.apply(str(sk["reason"]))
    manifest = {"created_utc": stamp, "versions": _read_versions(repo), "included": included,
                "skipped": skipped, "redaction_counts": dict(red.counts),
                "note": "Values are never recorded here, only counts. " + REMINDER}
    # redaction counts are final only after every entry went through apply()
    odir = Path(out_dir) if out_dir else home / "reports"
    odir.mkdir(parents=True, exist_ok=True)
    n = 0
    while True:
        p = odir / (f"pragmata-ap-report-{stamp}" + (f"-{n}" if n else "") + ".zip")
        try:
            fh = open(p, "xb")
            break
        except FileExistsError:
            n += 1
    try:
        with fh, zipfile.ZipFile(fh, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("manifest.json", json.dumps(manifest, indent=1) + "\n")
            for name, data in entries.items():
                z.writestr(name, data)
    except BaseException:
        try:
            p.unlink()
        except OSError:
            pass
        raise
    return p


def summary_text(zip_path) -> str:
    zp = Path(zip_path)
    lines = [f"Report: {zp}", f"Size: {zp.stat().st_size / 1024:.0f} KiB"]
    with zipfile.ZipFile(zp) as z:
        try:
            m = json.loads(z.read("manifest.json"))
        except (KeyError, ValueError):
            m = {}
        lines.append("Inside:")
        for i in z.infolist():
            lines.append(f"  {i.filename} ({i.file_size} bytes)")
    for s in m.get("skipped", []):
        lines.append(f"Not included: {s.get('name')} ({s.get('reason')})")
    rc = m.get("redaction_counts") or {}
    if rc:
        lines.append("Redacted: " + (", ".join(f"{k} x{v}" for k, v in rc.items() if v) or "nothing found"))
    lines.append(REMINDER)
    return "\n".join(lines)
