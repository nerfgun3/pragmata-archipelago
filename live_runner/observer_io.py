"""Reading observer.json and watching the launcher's stop file."""

from __future__ import annotations

import collections
import json
import os
import time
from typing import Callable, Optional

from bridge.ipc import ObserverSnapshot, ObserverValidationError, validate_observer_blob
from live_runner.constants import MAX_OBSERVER_BYTES


class ObserverFileReader:
    """Reads the live observer.json on every poll; an unchanged file is detected as stale downstream."""

    exhausted = False

    def __init__(self, path: str, not_before: Optional[float] = None) -> None:
        self.path = path
        # not_before (epoch s, the runner's start): a file with an older mtime is left over from an earlier game
        # boot and is ignored. The mtime is the test because a dead process's boot_id looks like a live one.
        self.not_before = not_before
        self.counts: collections.Counter = collections.Counter()

    def read(self) -> Optional[tuple[dict, ObserverSnapshot]]:
        self.counts["polls"] += 1
        if self.not_before is not None:
            try:
                if os.stat(self.path).st_mtime < self.not_before:
                    self.counts["stale_file"] += 1
                    return None
            except OSError:
                self.counts["missing"] += 1
                return None
        try:
            with open(self.path, "rb") as fh:
                data = fh.read(MAX_OBSERVER_BYTES + 1)
            if len(data) > MAX_OBSERVER_BYTES:
                raise ValueError("observer file too large")
            raw = json.loads(data.decode("utf-8"))
        except FileNotFoundError:
            self.counts["missing"] += 1
            return None
        except (OSError, ValueError):
            self.counts["read_errors"] += 1          # partial write or junk: keep the prior state
            return None
        try:
            return raw, validate_observer_blob(raw)
        except ObserverValidationError:
            self.counts["invalid"] += 1
            return None


def status_line(s: dict) -> str:
    keys = ("obs_steps", "si_auto_new", "si_park_new", "acq_accept_new", "acq_quarantine_new",
            "su_auto_new", "su_park_new", "pending", "sent_distinct", "confirmed", "receipts",
            "grant_clean", "pending_unproven", "connection_lost", "reconnects", "reconnect_failures")
    return "status " + " ".join(f"{k}={s.get(k, 0)}" for k in keys)


class StopRequested(KeyboardInterrupt):
    """The --stop-file appeared: handled like Ctrl-C (same clean shutdown), with stopped="stop_request"."""


class StopFileWatch:
    """Throttled existence check of the launcher's stop file; it never deletes the file."""

    def __init__(self, path: str, log: Callable[..., None], every: float = 0.5) -> None:
        self.path, self._log, self._every, self._t = str(path), log, every, None

    def check(self) -> None:
        now = time.monotonic()
        if self._t is not None and now - self._t < self._every:
            return
        self._t = now
        if os.path.exists(self.path):
            self._log("stop_requested", file=os.path.basename(self.path))
            raise StopRequested()
