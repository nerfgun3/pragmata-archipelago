"""Release-aware path resolution (stdlib only).

DEV mode (no ``<root>/release.json``): everything is where the dev repo keeps it
(``<root>/runtime/...``, ``<root>/.venv``). RELEASE mode (``release.json`` present at the root, written by the
release export): run data lives under the launcher home (default %LOCALAPPDATA%\\PragmataAP) and the interpreter is
the bundled ``<root>/python``.
"""
from __future__ import annotations

import os
from pathlib import Path

MARKER = "release.json"
DRAFT_REL = "data/location_positions.json"
SESSIONS_REL = "runtime/v3-sessions"


def repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


PYTHON_REL = "python/python.exe"
LOADER_REL = "third_party/reframework/dinput8.dll"
BROKEN_RELEASE_TEXT = ("This PRAGMATA AP folder is incomplete or damaged: release.json is present but {missing} "
                       "is missing. Download and unpack the release again (or, if this is a development checkout, "
                       "delete release.json).")


def release_missing(root=None) -> list:
    """Release parts missing under the root ([] = nothing missing). Only meaningful when release.json exists."""
    r = Path(root) if root is not None else repo_root()
    return [rel for rel in (PYTHON_REL, LOADER_REL) if not r.joinpath(rel).is_file()]


def is_release(root=None) -> bool:
    """Release mode needs release.json, the bundled python and the bundled REFramework dll.

    release.json alone (a stray file in a dev checkout, or a damaged release) is not release mode."""
    r = Path(root) if root is not None else repo_root()
    return r.joinpath(MARKER).is_file() and not release_missing(r)


def broken_release(root=None):
    """The player-facing error text when release.json exists but the release parts do not, else None."""
    r = Path(root) if root is not None else repo_root()
    if r.joinpath(MARKER).is_file():
        miss = release_missing(r)
        if miss:
            return BROKEN_RELEASE_TEXT.format(missing=", ".join(miss))
    return None


def default_home() -> Path:
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return Path(base) / "PragmataAP"


def sessions_root(root=None, home=None) -> Path:
    """Dir holding one ``<seed>-<slot>`` folder per profile (journal, slot_info.json)."""
    root = Path(root) if root is not None else repo_root()
    if is_release(root):
        return Path(home) / "runs" / "v3-sessions" if home is not None else default_home() / "runs" / "v3-sessions"
    return root / "runtime" / "v3-sessions"


def sessions_arg(root=None, home=None) -> str:
    """The runner's ``--session-root`` value: DEV keeps the repo-relative string, RELEASE is absolute."""
    root = Path(root) if root is not None else repo_root()
    if is_release(root):
        return sessions_root(root, home).as_posix()
    return SESSIONS_REL


def python_exe(root=None, windowless=False) -> Path:
    """Interpreter for child processes: bundled ``python/`` in a release, ``.venv`` in dev."""
    root = Path(root) if root is not None else repo_root()
    name = "pythonw.exe" if windowless else "python.exe"
    if is_release(root):
        return root / "python" / name
    return root / ".venv" / "Scripts" / name
