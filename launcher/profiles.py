"""Launcher profiles: one profile = one slot in one seed.

Stdlib only. A profile stores no password: there is no password field and ``load``/``save`` reject unknown keys.
Store layout: ``<home>/profiles/<id>/profile.json`` (atomic writes).
"""

from __future__ import annotations

import dataclasses
import json
import os
import re
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path

from bridge.config import REMOTE_HOSTS

LOOPBACK_HOSTS = ("localhost", "127.0.0.1")
ALLOWED_HOSTS = tuple(REMOTE_HOSTS) + LOOPBACK_HOSTS
DEFAULT_PORT = 38281
_ID_RE = re.compile(r"[A-Za-z0-9._-]{1,64}\Z")
_SEED_RE = _ID_RE  # same pattern as the runner's --seed
_SLOT_RE = re.compile(r"[A-Za-z0-9_-]{1,16}\Z")


class ProfileError(ValueError):
    pass


def _check_host_port(host, port):
    if not isinstance(host, str) or host.lower() not in ALLOWED_HOSTS:
        raise ProfileError(f"host {host!r} not allowed: use {' or '.join(ALLOWED_HOSTS)}")
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise ProfileError(f"port {port!r} must be 1-65535")


@dataclass
class Profile:
    id: str
    label: str
    slot: str
    seed_name: str
    host: str
    port: int
    yaml_name: str = ""
    save_source: str = ""
    created_utc: str = ""
    notes: str = ""
    # Dev-only entry flags for one test session (launcher.install.DEV_OPT_FLAGS allow-list); empty = normal play.
    dev_opt_flags: list = field(default_factory=list)

    def validate(self) -> None:
        for f in dataclasses.fields(self):
            if f.name not in ("port", "dev_opt_flags") and not isinstance(getattr(self, f.name), str):
                raise ProfileError(f"{f.name} must be a string")
        if not isinstance(self.dev_opt_flags, list) or not all(isinstance(x, str) for x in self.dev_opt_flags):
            raise ProfileError("dev_opt_flags must be a list of flag names")
        from launcher import install as _install  # lazy: keeps profiles importable without the install module
        try:
            _install.check_dev_opt_flags(self.dev_opt_flags)
        except _install.BundleError as exc:
            raise ProfileError(str(exc)) from None
        if not _ID_RE.match(self.id) or self.id in (".", ".."):
            raise ProfileError(f"id {self.id!r} must match [A-Za-z0-9._-]{{1,64}}")
        if not self.label.strip():
            raise ProfileError("label must not be empty")
        if not _SLOT_RE.match(self.slot):
            raise ProfileError(f"slot {self.slot!r} must be 1-16 letters, digits, '-' or '_'")
        if not _SEED_RE.match(self.seed_name):
            raise ProfileError(f"seed_name {self.seed_name!r} must match [A-Za-z0-9._-]{{1,64}}")
        _check_host_port(self.host, self.port)

    def to_dict(self) -> dict:
        return dataclasses.asdict(self)


_FIELDS = tuple(f.name for f in dataclasses.fields(Profile))


def profile_from_dict(data) -> Profile:
    if not isinstance(data, dict):
        raise ProfileError("profile must be a JSON object")
    unknown = sorted(set(data) - set(_FIELDS))
    if unknown:
        raise ProfileError(f"unknown profile keys {unknown} (passwords are never stored)")
    p = Profile(**data) if all(k in data for k in ("id", "label", "slot", "seed_name", "host", "port")) else None
    if p is None:
        raise ProfileError("profile is missing required keys")
    p.validate()
    return p


def profile_dir(home, profile_id: str) -> Path:
    if not isinstance(profile_id, str) or not _ID_RE.match(profile_id) or profile_id in (".", ".."):
        raise ProfileError(f"id {profile_id!r} must match [A-Za-z0-9._-]{{1,64}}")
    return Path(home) / "profiles" / profile_id


def save_profile(home, profile: Profile) -> Path:
    profile.validate()
    d = profile_dir(home, profile.id)
    d.mkdir(parents=True, exist_ok=True)
    path = d / "profile.json"
    tmp = d / "profile.json.tmp"
    data = (json.dumps(profile.to_dict(), indent=2, sort_keys=True) + "\n").encode("utf-8")
    with open(tmp, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)
    return path


def load_profile(home, profile_id: str) -> Profile:
    path = profile_dir(home, profile_id) / "profile.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ProfileError(f"cannot read profile {profile_id!r}: {exc}") from None
    p = profile_from_dict(data)
    if p.id != profile_id:
        raise ProfileError(f"profile id {p.id!r} does not match its folder {profile_id!r}")
    return p


def list_profiles(home) -> list:
    """Valid profiles sorted by id; unreadable or invalid ones are skipped."""
    root = Path(home) / "profiles"
    out = []
    if not root.is_dir():
        return out
    for d in sorted(root.iterdir()):
        if (d / "profile.json").is_file():
            try:
                out.append(load_profile(home, d.name))
            except ProfileError:
                continue
    return out


def parse_address(text: str):
    """``host[:port]`` or ``archipelago://slot:pass@host[:port]`` -> ``(host, port, slot|None, password|None)``.

    The password is for in-memory use only; never persist it."""
    if not isinstance(text, str) or not text.strip():
        raise ProfileError("address is empty")
    text = text.strip()
    if "://" in text:
        if not text.lower().startswith("archipelago://"):
            raise ProfileError("only archipelago://slot:password@host:port links are supported")
        netloc = text[len("archipelago://"):]
    else:
        netloc = text
    if any(ord(c) < 0x21 or ord(c) == 0x7F for c in netloc.replace("%20", "")):
        raise ProfileError("address must not contain whitespace or control characters")
    try:
        parts = urllib.parse.urlsplit("//" + netloc)
        host, port = parts.hostname, parts.port
    except ValueError:
        raise ProfileError("invalid address or port") from None
    if parts.path not in ("", "/") or parts.query or parts.fragment:
        raise ProfileError("address must be host:port (no path)")
    slot = urllib.parse.unquote(parts.username) if parts.username else None
    password = urllib.parse.unquote(parts.password) if parts.password else None
    if not host:
        raise ProfileError("address has no host")
    port = DEFAULT_PORT if port is None else port
    _check_host_port(host, port)
    return host.lower(), port, slot, password
