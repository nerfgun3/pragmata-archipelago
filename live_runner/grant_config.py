"""Settings of one native-grant session and the bootstrap file that starts it."""

from __future__ import annotations

import datetime
import json
import os
import re
import uuid
from pathlib import Path
from typing import Any, Optional

from bridge.native_grant_transport import SESSION_GRANT_PURPOSE
from bridge.native_session_grant import (
    MAX_SESSION_SEQUENCE, SESSION_BOOTSTRAP_FILENAME, SESSION_GRANT_FAMILIES,
)
from live_runner.constants import (
    BOOT_DIR, CHILD_DIR, GRANT_WINDOW_SECONDS, MAX_SESSION_SECONDS, SessionError, OBSERVER_BOOT_RE,
    RUNNER_TOKEN_RE,
)


class GrantConfig:
    def __init__(self, *, data_root: str, nonce: str, runner_id: str, build_id: str, run_label: str,
                 operator_attestation: str, operator_authorization_ref: str, exe_sha256: str,
                 loader_sha256: str, code_pointer_hex: str, session_label: str = "v3-live",
                 max_sequence: int = MAX_SESSION_SEQUENCE, valid_seconds: float = GRANT_WINDOW_SECONDS,
                 hello_timeout: float = 30.0, response_timeout: Optional[float] = None,
                 poll_interval: float = 0.05, families: frozenset = frozenset(("proven",)),
                 lease_renew_seconds: Optional[float] = None,
                 max_session_seconds: float = MAX_SESSION_SECONDS) -> None:
        if not families or not frozenset(families) <= SESSION_GRANT_FAMILIES:
            raise SessionError("--grant-families must be a non-empty subset of "
                               + ",".join(sorted(SESSION_GRANT_FAMILIES)))
        if not 1 <= max_sequence <= MAX_SESSION_SEQUENCE:
            raise SessionError(f"--max-sequence must be in [1, {MAX_SESSION_SEQUENCE}]")
        if not 0 < valid_seconds <= GRANT_WINDOW_SECONDS:
            raise SessionError(f"--valid-seconds must be in (0, {GRANT_WINDOW_SECONDS:g}]")
        if lease_renew_seconds is None:
            lease_renew_seconds = valid_seconds / 3.0
        if not 0 < lease_renew_seconds < valid_seconds:
            raise SessionError("--lease-renew-seconds must be in (0, --valid-seconds)")
        if not 0 < max_session_seconds <= MAX_SESSION_SECONDS:
            raise SessionError(f"--max-session-seconds must be in (0, {MAX_SESSION_SECONDS:g}]")
        if not Path(data_root).is_dir():
            raise SessionError("--data-root is not an existing directory")
        self.__dict__.update(locals())
        del self.__dict__["self"]


def _keep_previous_bootstrap(boot: Path) -> None:
    """Copy the bootstrap about to be replaced to ``<name>.aside-<nonce>-<utc>`` (exclusive create).

    Copying instead of moving keeps a bootstrap on disk at every instant, so a Lua runner loading now finds one."""
    try:
        data = boot.read_bytes()
    except FileNotFoundError:
        return
    try:
        old = json.loads(data.decode("ascii")).get("nonce")
    except Exception:  # noqa: BLE001 - an unparseable file is still kept, byte-exact, under a neutral tag
        old = None
    tag = old if isinstance(old, str) and re.fullmatch(r"[A-Za-z0-9._-]{1,128}", old) else "unreadable"
    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    with open(boot.with_name(f"{boot.name}.aside-{tag}-{ts}"), "xb") as fh:
        fh.write(data)


def write_bootstrap(cfg: GrantConfig, nonce: str) -> tuple[Path, dict]:
    """Create the nonce directory and bootstrap record for ``nonce``; the previous bootstrap is copied aside first."""
    base = Path(cfg.data_root) / BOOT_DIR
    child = base / CHILD_DIR / nonce
    if child.exists():
        raise SessionError("nonce directory already exists; a FRESH unique nonce is required")
    record = {"protocol_version": 1, "purpose": SESSION_GRANT_PURPOSE, "role": "bootstrap",
              "nonce": nonce, "attempt_key": "sess-" + uuid.uuid4().hex,
              "runner_id": cfg.runner_id, "build_id": cfg.build_id, "run_label": cfg.run_label,
              "session_nonce": "sn-" + uuid.uuid4().hex}
    child.mkdir(parents=True)
    boot = base / SESSION_BOOTSTRAP_FILENAME
    _keep_previous_bootstrap(boot)
    tmp = boot.with_name(boot.name + ".tmp-" + uuid.uuid4().hex)
    tmp.write_text(json.dumps(record, sort_keys=True), encoding="ascii")
    os.replace(tmp, boot)
    if json.loads(boot.read_text(encoding="ascii")) != record:
        raise SessionError("bootstrap re-read does not match what was written")
    return child, record


# Process start times encoded in the Lua runner token and the observer boot id.
def runner_process_start(token: Any) -> Optional[float]:
    """Process start (epoch s) named by a session hello runner_token, or None if it does not parse strictly."""
    m = RUNNER_TOKEN_RE.fullmatch(token) if isinstance(token, str) else None
    return None if m is None else int(m.group(1)) - float(m.group(2))


def observer_process_start(boot_id: Any) -> Optional[float]:
    """Process start (epoch s) named by an observer boot_id, or None if it does not parse strictly."""
    m = OBSERVER_BOOT_RE.fullmatch(boot_id) if isinstance(boot_id, str) else None
    return None if m is None else int(m.group(1)) - int(m.group(2)) / 1000.0
