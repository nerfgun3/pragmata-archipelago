"""AP save library: verified generations of the AP save folder.

Layout (all on the same volume):
  live    <app_dir>/remote/win64_save
  library <home>/profiles/<pid>/saves/gen-NNNN/  (files + manifest.sha256)
  lock    <home>/saves.lock

Nothing is deleted unless every file in it has a verified copy elsewhere.
Stdlib only.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import stat
import time
from pathlib import Path
from typing import Callable, Optional, Protocol

MANIFEST = "manifest.sha256"
_GEN_RE = re.compile(r"^gen-(\d{4})$")


class SaveError(Exception):
    pass


class SwapRefused(SaveError):
    """A guard refused the operation; nothing was changed."""


class VerifyFailed(SaveError):
    """A copy or move did not match its expected hashes."""


class Probes(Protocol):
    def game_processes(self) -> list: ...
    def running_app_id(self) -> int: ...
    def cloud_confirmed(self, profile_id: str) -> bool: ...


# ---------------------------------------------------------------- helpers

def _pid_alive(pid: int) -> bool:
    if os.name == "nt":
        import ctypes
        k32 = ctypes.windll.kernel32
        h = k32.OpenProcess(0x1000, False, int(pid))
        if not h:
            return k32.GetLastError() == 5  # access denied: it exists
        try:
            code = ctypes.c_ulong()
            if not k32.GetExitCodeProcess(h, ctypes.byref(code)):
                return True
            return code.value == 259
        finally:
            k32.CloseHandle(h)
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def _fsync_dir(path: Path) -> None:
    try:
        fd = os.open(str(path), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _names(folder: Path, ignore_manifest: bool = False) -> set:
    out = set()
    for root, _dirs, files in os.walk(folder):
        for f in files:
            rel = (Path(root) / f).relative_to(folder).as_posix()
            if not (ignore_manifest and rel == MANIFEST):
                out.add(rel)
    return out


def hash_dir(path: Path) -> dict:
    """relative posix path -> sha256 of every file (recursive)."""
    out = {}
    for rel in sorted(_names(path)):
        if rel == MANIFEST:
            raise SwapRefused(f"A save file may not be named {MANIFEST}.")
        out[rel] = _sha256(Path(path) / rel)
    return out


def _copy_file(src: Path, dst: Path) -> None:
    with open(src, "rb") as fi, open(dst, "wb") as fo:
        for chunk in iter(lambda: fi.read(1 << 20), b""):
            fo.write(chunk)
        fo.flush()
        os.fsync(fo.fileno())
    shutil.copystat(src, dst)


def _copy_files(src: Path, dst: Path, names) -> None:
    dst.mkdir()
    for n in names:
        t = dst / n
        t.parent.mkdir(parents=True, exist_ok=True)
        _copy_file(Path(src) / n, t)
    _fsync_dir(dst)


def _unlink(path) -> None:
    try:
        os.chmod(path, stat.S_IWRITE)
    except OSError:
        pass
    os.unlink(path)


def _remove_files(folder: Path) -> None:
    """Delete files then (empty) folders bottom-up. Callers prove copies exist first."""
    for root, dirs, files in os.walk(folder, topdown=False):
        for f in files:
            _unlink(os.path.join(root, f))
        for d in dirs:
            os.rmdir(os.path.join(root, d))
    os.rmdir(folder)


def _write_manifest(folder: Path, manifest: dict) -> None:
    text = "".join(f"{h} *{n}\n" for n, h in sorted(manifest.items()))
    with open(folder / MANIFEST, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())


def _read_manifest(folder: Path) -> dict:
    out = {}
    try:
        for line in (folder / MANIFEST).read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            h, rest = line.split(" ", 1)
            out[rest[1:] if rest[:1] in "* " else rest] = h
    except (OSError, ValueError) as e:
        raise VerifyFailed(f"Cannot read the manifest of {folder}: {e}")
    return out


def _verify(folder: Path, manifest: dict, what: str, ignore_manifest=False) -> None:
    if not Path(folder).is_dir():
        raise VerifyFailed(f"{what}: folder {folder} is missing.")
    names = _names(folder, ignore_manifest)
    if names != set(manifest):
        raise VerifyFailed(f"{what}: file list differs in {folder} "
                           f"(missing {sorted(set(manifest) - names)}, extra {sorted(names - set(manifest))}).")
    for n, h in manifest.items():
        if _sha256(Path(folder) / n) != h:
            raise VerifyFailed(f"{what}: file '{n}' in {folder} does not match its hash.")


# ---------------------------------------------------------------- manager

class SaveManager:
    def __init__(self, app_dir, home, probes, clock: Callable[[], float] = time.time,
                 pid_alive: Callable[[int], bool] = _pid_alive):
        self.app_dir = Path(app_dir)
        self.home = Path(home)
        self.probes = probes
        self.clock = clock
        self.pid_alive = pid_alive
        self.live = self.app_dir / "remote" / "win64_save"

    # ---- paths
    def _lib(self, pid: str) -> Path:
        return self.home / "profiles" / pid / "saves"

    # ---- lock
    @contextlib.contextmanager
    def _locked(self):
        self.home.mkdir(parents=True, exist_ok=True)
        lock = self.home / "saves.lock"
        fd = None
        for attempt in (0, 1):
            try:
                fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                break
            except FileExistsError:
                if attempt == 0 and self._lock_stale(lock):
                    try:
                        os.unlink(lock)
                    except OSError:
                        pass
                    continue
                raise SwapRefused("another launcher operation is running")
        try:
            os.write(fd, json.dumps({"pid": os.getpid(), "t": self.clock()}).encode())
            os.close(fd)
            yield
        finally:
            try:
                os.unlink(lock)
            except OSError:
                pass

    def _lock_stale(self, lock: Path) -> bool:
        try:
            pid = int(json.loads(lock.read_text(encoding="utf-8"))["pid"])
        except (OSError, ValueError, KeyError, TypeError):
            return False  # cannot tell: stay closed
        try:
            return not self.pid_alive(pid)
        except Exception:
            return False

    # ---- library
    def list_gens(self, pid: str) -> list:
        d = self._lib(pid)
        if not d.is_dir():
            return []
        return sorted(int(m.group(1)) for e in os.scandir(d)
                      if e.is_dir() and (m := _GEN_RE.match(e.name)))

    def latest_gen(self, pid: str) -> Optional[int]:
        g = self.list_gens(pid)
        return g[-1] if g else None

    def gen_dir(self, pid: str, n: int) -> Path:
        return self._lib(pid) / f"gen-{n:04d}"

    def _store_gen(self, pid: str, src: Path, manifest: dict) -> int:
        """Copy `src` into a new verified gen (built as .partial, then renamed)."""
        lib = self._lib(pid)
        lib.mkdir(parents=True, exist_ok=True)
        gens = self.list_gens(pid)
        n = gens[-1] + 1 if gens else 0
        final = self.gen_dir(pid, n)
        part = lib / f"gen-{n:04d}.partial"
        if part.exists():
            _remove_files(part)  # only ever an incomplete derived copy; the source still exists
        _copy_files(src, part, sorted(manifest))
        _write_manifest(part, manifest)
        _fsync_dir(part)
        _verify(part, manifest, "new library generation", ignore_manifest=True)
        os.rename(part, final)
        _fsync_dir(lib)
        _verify(final, manifest, "new library generation", ignore_manifest=True)
        return n

    def init_library(self, pid: str, source) -> int:
        with self._locked():
            if self.list_gens(pid):
                raise SwapRefused(f"Profile {pid} already has a save library.")
            if source == "empty":
                src, manifest = self.app_dir, {}
            else:
                src = self.live if source == "current" else Path(source)
                if not src.is_dir():
                    if source == "current":
                        src, manifest = self.app_dir, {}
                    else:
                        raise SwapRefused(f"Template folder {src} does not exist.")
                else:
                    manifest = hash_dir(src)
            return self._store_gen(pid, src, manifest)

    def snapshot_dir(self, pid: str, src) -> int:
        """Backup copy of any folder (the redirect's AP folder) as a new verified library gen. Read-only on src."""
        src = Path(src)
        with self._locked():
            return self._store_gen(pid, src, hash_dir(src))

    def verify_gen(self, pid: str, n: int) -> dict:
        d = self.gen_dir(pid, n)
        m = _read_manifest(d)
        _verify(d, m, f"library gen-{n:04d}", ignore_manifest=True)
        return m

    # ---- status
    def status(self) -> dict:
        profiles = self.home / "profiles"
        gens = {e.name: self.list_gens(e.name) for e in os.scandir(profiles)
                if e.is_dir()} if profiles.is_dir() else {}
        return {"gens": gens}
