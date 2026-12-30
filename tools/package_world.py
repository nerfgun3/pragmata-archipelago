#!/usr/bin/env python3
"""Package the world ``worlds/pragmata`` as ``dist/pragmata.apworld``.

The package's own ``catalog.json`` and ``catalog_manifest.json`` are bundled byte-for-byte, after checking that
the manifest's ``catalog_sha256`` matches the catalog bytes; nothing is regenerated. ``__pycache__``, ``.git``, test
dirs and ``.pyc`` / ``.pyo`` files are excluded. Stdlib only. Run with an isolated interpreter::

    python -I tools/package_world.py
    python -I tools/package_world.py --verify   # also sanity-check the zip layout
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import zipfile
from pathlib import Path

WORKSPACE_ROOT = Path(__file__).resolve().parent.parent
WORLD_NAME = "pragmata"
WORLD_DIR = WORKSPACE_ROOT / "worlds" / WORLD_NAME
DIST_DIR = WORKSPACE_ROOT / "dist"
CATALOG_FILE = "catalog.json"
MANIFEST_FILE = "catalog_manifest.json"
REQUIRED_FILES = ("__init__.py", "archipelago.json", CATALOG_FILE, MANIFEST_FILE)

EXCLUDE_DIR_NAMES = {"__pycache__", ".git", "test", "tests"}
EXCLUDE_SUFFIXES = {".pyc", ".pyo"}


def _iter_world_files(world_dir: Path) -> list[Path]:
    files: list[Path] = []
    for root, dirs, filenames in os.walk(world_dir):
        dirs[:] = [d for d in dirs if d not in EXCLUDE_DIR_NAMES]
        for fn in filenames:
            p = Path(root) / fn
            if p.suffix in EXCLUDE_SUFFIXES:
                continue
            files.append(p)
    return sorted(files)


def _manifest_problem(catalog_bytes: bytes, manifest_bytes: bytes) -> str | None:
    """None when the manifest describes exactly these catalog bytes, else a reason."""
    try:
        manifest = json.loads(manifest_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        return f"{MANIFEST_FILE} is not JSON: {exc}"
    if not isinstance(manifest, dict):
        return f"{MANIFEST_FILE} is not an object"
    if manifest.get("catalog_file") != CATALOG_FILE:
        return f"{MANIFEST_FILE} catalog_file {manifest.get('catalog_file')!r} != {CATALOG_FILE!r}"
    digest = hashlib.sha256(catalog_bytes).hexdigest()
    if manifest.get("catalog_sha256") != digest:
        return f"{CATALOG_FILE} sha256 {digest} != {MANIFEST_FILE} catalog_sha256 {manifest.get('catalog_sha256')!r}"
    if manifest.get("catalog_size_bytes") != len(catalog_bytes):
        return f"{CATALOG_FILE} size {len(catalog_bytes)} != {MANIFEST_FILE} catalog_size_bytes"
    return None


def build(output: Path, world_dir: Path = WORLD_DIR) -> Path:
    if not world_dir.is_dir():
        raise SystemExit(f"World dir not found: {world_dir}")
    for name in REQUIRED_FILES:
        if not (world_dir / name).is_file():
            raise SystemExit(f"Missing {name} in world dir")
    problem = _manifest_problem((world_dir / CATALOG_FILE).read_bytes(), (world_dir / MANIFEST_FILE).read_bytes())
    if problem:
        raise SystemExit(f"Refusing to package: {problem}; rebuild the catalog and its manifest together")

    output.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as zf:
        for path in _iter_world_files(world_dir):
            zf.write(path, f"{WORLD_NAME}/{path.relative_to(world_dir).as_posix()}")
    return output


def verify(output: Path) -> int:
    problems = 0

    def check(cond: bool, msg: str) -> None:
        nonlocal problems
        if not cond:
            problems += 1
        print(f"  [{'ok ' if cond else 'BAD'}] {msg}")

    with zipfile.ZipFile(output, "r") as zf:
        names = zf.namelist()
        bad = zf.testzip()
        check(bad is None, f"zip integrity ({'ok' if bad is None else bad})")
        check(all(n.startswith(f"{WORLD_NAME}/") for n in names), f"all members under {WORLD_NAME}/")
        for name in REQUIRED_FILES:
            check(f"{WORLD_NAME}/{name}" in names, f"{name} present")
        check(not any("__pycache__" in n for n in names), "no __pycache__")
        check(not any(n.endswith((".pyc", ".pyo")) for n in names), "no .pyc")
        if f"{WORLD_NAME}/{CATALOG_FILE}" in names and f"{WORLD_NAME}/{MANIFEST_FILE}" in names:
            problem = _manifest_problem(zf.read(f"{WORLD_NAME}/{CATALOG_FILE}"),
                                        zf.read(f"{WORLD_NAME}/{MANIFEST_FILE}"))
            check(problem is None, f"bundled manifest sha256 matches catalog ({problem or 'ok'})")
    print(f"  members: {len(names)}")
    print("VERIFY:", "OK" if problems == 0 else f"{problems} problem(s)")
    return 0 if problems == 0 else 2


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main(argv: list[str]) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--output", type=Path, default=DIST_DIR / f"{WORLD_NAME}.apworld")
    p.add_argument("--verify", action="store_true", help="verify the zip layout after building")
    args = p.parse_args(argv)

    out = build(args.output)
    print(f"Wrote {out}")
    print(f"sha256: {_sha256(out)}")
    print(f"size:   {out.stat().st_size} bytes")
    if args.verify:
        return verify(out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
