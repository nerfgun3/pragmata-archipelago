"""Delivery echo guard.

A delivery can set the delivered item's own first-acquire state (StateManager unit bit 0x80, or EnhanceManager
``_Unlock``) and so fire the location bound to that state (e.g. "Hacking Node Acquired: Freeze"), a false check.

Before publishing a request the runner registers an expected echo ``{target id, mask, locations}``. When the
delivery returns, :meth:`EchoGuard.settle` starts the ``window`` for a confirmed outcome, or holds the
expectation open (persisted) until an operator releases the locations. A location that first becomes pending
while an expectation is open is quarantined instead of sent (``pragmata.delivery_echo/1`` JSONL, logged as
``delivery_echo``). Pure bookkeeping: no native access, no AP traffic.
"""
from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional

__all__ = [
    "SCHEMA", "ECHO_WINDOW_SECONDS", "UNIT_FIRST_ACQUIRE_MASK", "PERK_UNLOCK_MASK",
    "EchoExpectation", "EchoGuard", "shared_state_locations",
]

SCHEMA = "pragmata.delivery_echo/1"
ECHO_WINDOW_SECONDS = 10.0
UNIT_FIRST_ACQUIRE_MASK = 0x80       # StateManager unit first-acquire bit
PERK_UNLOCK_MASK = 0x1               # EnhanceManager _PossessionPerkDict[perk]._Unlock (bool)


def shared_state_locations(bindings: Mapping[int, Any], deliverable_ids: Iterable[int]) -> dict:
    """``{deliverable id: sorted location ids}`` whose detection is keyed by that same id.

    ``bindings`` maps a detection state key (state-unit hash == item/perk id) to one location id or several.
    """
    out: dict = {}
    for i in sorted(set(int(x) for x in deliverable_ids)):
        locs = bindings.get(i)
        if locs is None:
            continue
        locs = [locs] if isinstance(locs, int) else list(locs)
        if locs:
            out[i] = tuple(sorted(int(x) for x in locs))
    return out


@dataclass
class EchoExpectation:
    target_id: int
    kind: str                  # grant kind (inventory_key_item / perk_unlock / ...)
    mask: int
    location_ids: frozenset
    registered_at: float
    window: float
    delivery_ref: str
    closes_at: Optional[float] = None   # None: open (delivery in flight, or held for operator release)
    held: bool = False                  # unresolved outcome: open until each location is released


class EchoGuard:
    """Thread-safe: ``expect`` / ``settle`` run on the grant worker, ``filter_sendable`` on the main loop."""

    def __init__(self, path: Optional[Path], *, window: float = ECHO_WINDOW_SECONDS,
                 clock: Callable[[], float] = time.monotonic) -> None:
        if not 0 < float(window) <= 60.0:
            raise ValueError("echo window must be in (0, 60] seconds")
        self._path = Path(path) if path is not None else None
        self._window = float(window)
        self._clock = clock
        self._lock = threading.Lock()
        self._expect: list[EchoExpectation] = []
        self._seen: set = set()
        self._quarantined: dict = {}       # location id -> record
        self._released: set = set()
        if self._path is not None and self._path.is_file():
            for line in self._path.read_text(encoding="utf-8").splitlines():
                rec = json.loads(line)
                if rec.get("schema") != SCHEMA:
                    raise ValueError(f"{self._path}: unexpected record schema")
                event = rec.get("event")
                if event == "held":            # an unresolved delivery: re-open until released
                    self._expect.append(EchoExpectation(
                        int(rec["target_id"]), str(rec["kind"]), int(rec["mask"]),
                        frozenset(int(x) for x in rec["location_ids"]), self._clock(), self._window,
                        str(rec["delivery_ref"]), None, True))
                    continue
                loc = int(rec["location_id"])
                if event == "quarantined":
                    self._quarantined[loc] = rec
                elif event == "released":
                    self._released.add(loc)

    def _append(self, rec: dict) -> None:
        if self._path is not None:
            with open(self._path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, sort_keys=True) + "\n")

    def expect(self, target_id: int, *, kind: str, mask: int, location_ids: Iterable[int],
               delivery_ref: str) -> Optional[EchoExpectation]:
        """Register before the request is published; open until :meth:`settle`. Returns None if nothing to guard."""
        locs = frozenset(int(x) for x in location_ids)
        if not locs:
            return None
        exp = EchoExpectation(int(target_id), str(kind), int(mask), locs, self._clock(),
                              self._window, str(delivery_ref))
        with self._lock:
            self._expect.append(exp)
        return exp

    def settle(self, exp: Optional[EchoExpectation], *, confirmed: bool) -> None:
        """Call once the delivery returned (or raised).

        ``confirmed`` (clean, already owned, or validated no-call refusal) starts the window now; otherwise the
        expectation is held open and persisted until an operator releases its locations.
        """
        if exp is None:
            return
        with self._lock:
            if exp.closes_at is not None or exp.held:
                return
            if confirmed:
                exp.closes_at = self._clock() + exp.window
                return
            exp.held = True
            self._append({"schema": SCHEMA, "event": "held", "target_id": exp.target_id, "kind": exp.kind,
                          "mask": exp.mask, "location_ids": sorted(exp.location_ids),
                          "delivery_ref": exp.delivery_ref, "at": time.time()})

    def _match(self, loc: int, now: float) -> Optional[EchoExpectation]:
        self._expect = [e for e in self._expect if e.closes_at is None or now <= e.closes_at]
        for e in self._expect:
            if loc in e.location_ids:
                return e
        return None

    def is_quarantined(self, loc: int) -> bool:
        with self._lock:
            return loc in self._quarantined and loc not in self._released

    def quarantined(self) -> list:
        with self._lock:
            return sorted(l for l in self._quarantined if l not in self._released)

    def held_locations(self) -> list:
        """Locations still guarded by a held (unresolved-delivery) expectation."""
        with self._lock:
            return sorted({l for e in self._expect if e.held for l in e.location_ids} - self._released)

    def filter_sendable(self, pending: Iterable[int]) -> tuple[list, list]:
        """Split pending location ids into (sendable, newly quarantined records).

        A location is classified once, when first seen pending; seen while an expectation is open, it is quarantined.
        """
        now = self._clock()
        sendable, fresh = [], []
        with self._lock:
            for loc in pending:
                loc = int(loc)
                if loc in self._quarantined and loc not in self._released:
                    continue
                if loc not in self._seen:
                    self._seen.add(loc)
                    e = None if loc in self._released else self._match(loc, now)
                    if e is not None:
                        rec = {"schema": SCHEMA, "event": "quarantined", "location_id": loc,
                               "target_id": e.target_id, "kind": e.kind, "mask": e.mask,
                               "delivery_ref": e.delivery_ref, "held": e.held,
                               "in_flight": e.closes_at is None and not e.held,
                               "age_seconds": round(now - e.registered_at, 3), "at": time.time()}
                        self._quarantined[loc] = rec
                        self._append(rec)
                        fresh.append(rec)
                        continue
                sendable.append(loc)
        return sendable, fresh

    def exempt(self, location_ids: Iterable[int]) -> None:
        """Mark locations as classified-sendable (a runner-initiated send, not a state-unit echo)."""
        with self._lock:
            self._seen.update(int(x) for x in location_ids if int(x) not in self._quarantined)

    def release(self, location_ids: Iterable[int]) -> list:
        """Operator release of quarantined or held locations; idempotent and journalled. Returns the new ids."""
        out = []
        with self._lock:
            held = {l for e in self._expect if e.held for l in e.location_ids}
            for loc in sorted(set(int(x) for x in location_ids)):
                if loc in self._released:
                    continue
                if loc in self._quarantined or loc in held:
                    self._released.add(loc)
                    self._append({"schema": SCHEMA, "event": "released", "location_id": loc,
                                  "at": time.time()})
                    out.append(loc)
        return out
