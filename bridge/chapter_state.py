"""Strict parser and transition differ for the observer's opt-in ``chapter_state`` block.

Producer: ``lua/autorun/pragmata_ap/chapter_state_observer.lua``; consumers: the chapter check source and the goal
tracker. Shape::

    {"schema": "pragmata.chapter_state/1", "known": bool, "version": int|null,
     "incomplete": bool, "truncated": bool, "read_sequence": int, "reads": int,
     "error_count": int, "contexts_total": int|null, "digest": "8hex"|null,
     "contexts": [{"chapter_hash": uint32, "status_hash": uint32, "started": int,
                   "cleared": int, "failed": int, "flag_count": int,
                   "flags": "0101..." (index-ordered), "guid_digest": "8hex"}, ...]}

``known`` false means the read failed (nulls, no contexts, ``incomplete`` true). ``read_sequence`` is the poll that
really read the block (the observer re-emits the last block in between), so a block is fresh only when it equals
its snapshot's ``sequence`` (:func:`is_fresh`). ``guid_digest`` / ``digest`` is ``h = (h*31 + byte) % 2**32`` over
each lowercase GUID followed by ``"\\n"`` (:func:`guid_digest`).

:func:`diff_chapter_state` reports transitions between two fresh snapshots but PARKs the step unless it is
mode-qualified (as in :mod:`bridge.state_unit_detector`) with no discontinuity or bulk change. Never sends or
grants anything.
"""

from __future__ import annotations

import dataclasses
import re
from typing import Any, Optional

from .ipc import ObserverSnapshot
from .snapshot_checks import bounded_int, inventory_is_readable, is_mode_qualified, is_same_boot_step, is_strict_int
from .training_sim import in_training_sim

__all__ = [
    "SCHEMA", "BLOCK_KEY", "STATUS_CLEARED", "STATUS_START", "STATUS_NAMES",
    "LOG", "PARK", "ChapterStateError", "ChapterContext", "ChapterStateBlock", "Transition",
    "StepResult", "guid_digest", "parse_chapter_state", "block_from_snapshot", "is_fresh",
    "diff_chapter_state",
]

SCHEMA = "pragmata.chapter_state/1"
BLOCK_KEY = "chapter_state"
STATUS_CLEARED = 171426688  # status hash of a cleared chapter
STATUS_START = 2098060668
STATUS_RESET = 2649943348  # every context at the title screen
MAX_TRANSITION_CONTEXTS = 3
STATUS_NAMES = {STATUS_CLEARED: "Cleared", STATUS_START: "Start"}
MAX_CONTEXTS = 128
MAX_FLAGS_PER_CONTEXT = 1024
FLAG_BUDGET = 4096
UINT32_MAX = 0xFFFFFFFF
INT32_MAX = 0x7FFFFFFF
SEQ_MAX = 2**53 - 1
LOG = "LOG"
PARK = "PARK"
_BLOCK_KEYS = frozenset({"schema", "known", "version", "incomplete", "truncated", "read_sequence",
                         "reads", "error_count", "contexts_total", "digest", "contexts"})
_CTX_KEYS = frozenset({"chapter_hash", "status_hash", "started", "cleared", "failed",
                       "flag_count", "flags", "guid_digest"})
_HEX8 = re.compile(r"^[0-9a-f]{8}$")
_BITS = re.compile(r"^[01]*$")


class ChapterStateError(ValueError):
    """A ``chapter_state`` block is malformed."""


@dataclasses.dataclass(frozen=True)
class ChapterContext:
    chapter_hash: int
    status_hash: int
    started: int
    cleared: int
    failed: int
    flags: str
    guid_digest: str

    @property
    def flag_count(self) -> int:
        return len(self.flags)

    def true_indices(self) -> tuple[int, ...]:
        return tuple(i for i, c in enumerate(self.flags) if c == "1")


@dataclasses.dataclass(frozen=True)
class ChapterStateBlock:
    known: bool
    version: Optional[int]
    incomplete: bool
    truncated: bool
    read_sequence: int
    reads: int
    error_count: int
    contexts_total: Optional[int]
    digest: Optional[str]
    contexts: tuple[ChapterContext, ...]

    def by_chapter(self) -> dict[int, ChapterContext]:
        return {c.chapter_hash: c for c in self.contexts}


def guid_digest(guids: "list[str] | tuple[str, ...]") -> str:
    """The observer's stable digest of an ordered GUID list (lowercased)."""
    h = 0
    for g in guids:
        for b in (g.lower() + "\n").encode("ascii"):
            h = (h * 31 + b) % 2**32
    return f"{h:08x}"


def parse_chapter_state(raw: Any) -> ChapterStateBlock:
    """Strictly validate one decoded block; raise :class:`ChapterStateError`."""
    if not isinstance(raw, dict) or set(raw) != _BLOCK_KEYS:
        raise ChapterStateError("chapter_state must be an object with exactly the schema keys")
    if raw["schema"] != SCHEMA:
        raise ChapterStateError(f"chapter_state schema must be {SCHEMA!r}")
    known, incomplete, truncated = raw["known"], raw["incomplete"], raw["truncated"]
    for name, v in (("known", known), ("incomplete", incomplete), ("truncated", truncated)):
        if not isinstance(v, bool):
            raise ChapterStateError(f"chapter_state.{name} must be a bool")
    read_sequence = bounded_int(raw["read_sequence"], 1, SEQ_MAX, "chapter_state.read_sequence", ChapterStateError)
    reads = bounded_int(raw["reads"], 0, SEQ_MAX, "chapter_state.reads", ChapterStateError)
    error_count = bounded_int(raw["error_count"], 0, SEQ_MAX, "chapter_state.error_count", ChapterStateError)
    rows = raw["contexts"]
    if not isinstance(rows, list) or len(rows) > MAX_CONTEXTS:
        raise ChapterStateError(f"chapter_state.contexts must be a list of <= {MAX_CONTEXTS}")
    if not known:
        if (raw["version"] is not None or raw["contexts_total"] is not None
                or raw["digest"] is not None or rows or not incomplete or truncated):
            raise ChapterStateError("unknown chapter_state must be empty, incomplete and null-valued")
        return ChapterStateBlock(False, None, True, False, read_sequence, reads, error_count,
                                 None, None, ())
    version = bounded_int(raw["version"], 0, INT32_MAX, "chapter_state.version", ChapterStateError)
    total = bounded_int(raw["contexts_total"], 0, MAX_CONTEXTS, "chapter_state.contexts_total", ChapterStateError)
    digest = raw["digest"]
    if not isinstance(digest, str) or not _HEX8.match(digest):
        raise ChapterStateError("chapter_state.digest must be 8 lowercase hex digits")
    if (len(rows) != total) if not truncated else (len(rows) > total):
        raise ChapterStateError("chapter_state.contexts_total disagrees with contexts")
    contexts: list[ChapterContext] = []
    seen: set[int] = set()
    budget = 0
    for idx, row in enumerate(rows):
        where = f"chapter_state.contexts[{idx}]"
        if not isinstance(row, dict) or set(row) != _CTX_KEYS:
            raise ChapterStateError(f"{where} must be an object with exactly the context keys")
        ch = bounded_int(row["chapter_hash"], 0, UINT32_MAX, where + ".chapter_hash", ChapterStateError)
        if ch in seen:
            raise ChapterStateError("duplicate chapter_hash")
        seen.add(ch)
        flags, gd = row["flags"], row["guid_digest"]
        if not isinstance(flags, str) or not _BITS.match(flags) or len(flags) > MAX_FLAGS_PER_CONTEXT:
            raise ChapterStateError(f"{where}.flags must be a bounded 0/1 string")
        if bounded_int(row["flag_count"], 0, MAX_FLAGS_PER_CONTEXT, where + ".flag_count",
                       ChapterStateError) != len(flags):
            raise ChapterStateError(f"{where}.flag_count disagrees with flags")
        if not isinstance(gd, str) or not _HEX8.match(gd):
            raise ChapterStateError(f"{where}.guid_digest must be 8 lowercase hex digits")
        budget += len(flags)
        contexts.append(ChapterContext(
            ch, bounded_int(row["status_hash"], 0, UINT32_MAX, where + ".status_hash", ChapterStateError),
            bounded_int(row["started"], 0, INT32_MAX, where + ".started", ChapterStateError),
            bounded_int(row["cleared"], 0, INT32_MAX, where + ".cleared", ChapterStateError),
            bounded_int(row["failed"], 0, INT32_MAX, where + ".failed", ChapterStateError), flags, gd))
    if budget > FLAG_BUDGET:
        raise ChapterStateError("chapter_state flag budget exceeded")
    return ChapterStateBlock(True, version, incomplete, truncated, read_sequence, reads,
                             error_count, total, digest, tuple(contexts))


def block_from_snapshot(snapshot: Optional[ObserverSnapshot]) -> Optional[ChapterStateBlock]:
    """The snapshot's parsed block, or ``None`` if absent or malformed (fail closed)."""
    if snapshot is None or not isinstance(snapshot.raw, dict):
        return None
    raw = snapshot.raw.get(BLOCK_KEY)
    if raw is None:
        return None
    try:
        return parse_chapter_state(raw)
    except ChapterStateError:
        return None


def is_fresh(snapshot: Optional[ObserverSnapshot]) -> bool:
    """True iff the snapshot carries a valid block that its own poll really read."""
    block = block_from_snapshot(snapshot)
    return block is not None and snapshot is not None and block.read_sequence == snapshot.sequence


@dataclasses.dataclass(frozen=True)
class Transition:
    kind: str                 # status | started | cleared | failed | flag
    chapter_hash: int
    index: Optional[int]      # flag index (kind == "flag")
    old: Optional[int]
    new: Optional[int]


@dataclasses.dataclass(frozen=True)
class StepResult:
    skipped: Optional[str]            # untrusted_current | stale_block | None
    action: str                       # LOG | PARK
    reason: str                       # "ok" or the park reason
    transitions: tuple[Transition, ...]
    mode_qualified: bool
    discontinuity: bool
    bulk: bool
    tolerant: bool = False            # accepted as a same-boot level-transition step (not playable)


def _skip(reason: str) -> StepResult:
    return StepResult(reason, PARK, reason, (), False, False, False)


def is_qualified_step(prev: ObserverSnapshot, cur: ObserverSnapshot) -> bool:
    """True when ``cur`` follows ``prev`` in the same boot (gaps allowed) and both are mode-qualified."""
    return is_same_boot_step(prev, cur) and is_mode_qualified(prev.raw) and is_mode_qualified(cur.raw)


def diff_chapter_state(previous: Optional[ObserverSnapshot], current: ObserverSnapshot, *,
                       max_changes: int = 4) -> StepResult:
    """Observed chapter transitions between two fresh-read snapshots (pure).

    Both snapshots must be fresh (:func:`is_fresh`) or the step is skipped. PARK reasons, in precedence order: not
    mode-qualified, discontinuity (context set, GUID mapping, incomplete/truncated read, counter/flag decrease),
    bulk (more than ``max_changes`` transitions, e.g. a load or title screen).
    """
    if not is_strict_int(max_changes) or max_changes < 0:
        raise ValueError("max_changes must be a non-negative int")
    cur = block_from_snapshot(current)
    if cur is None or not cur.known:
        return _skip("untrusted_current")
    prev = block_from_snapshot(previous)
    if not (is_fresh(current) and (previous is None or is_fresh(previous))):
        return _skip("stale_block")
    if prev is None or not prev.known:
        return StepResult(None, PARK, "not_mode_qualified", (), False, False, False)
    assert previous is not None
    qualified = is_qualified_step(previous, current)
    pc, cc = prev.by_chapter(), cur.by_chapter()
    discontinuity = (set(pc) != set(cc) or prev.incomplete or cur.incomplete
                     or prev.truncated or cur.truncated)
    out: list[Transition] = []
    for ch in sorted(set(pc) & set(cc)):
        p, c = pc[ch], cc[ch]
        if p.guid_digest != c.guid_digest or len(p.flags) != len(c.flags):
            discontinuity = True
            continue
        if p.status_hash != c.status_hash:
            out.append(Transition("status", ch, None, p.status_hash, c.status_hash))
        for kind in ("started", "cleared", "failed"):
            pv, cv = getattr(p, kind), getattr(c, kind)
            if cv > pv:
                out.append(Transition(kind, ch, None, pv, cv))
            elif cv < pv:
                discontinuity = True
        for i, (a, b) in enumerate(zip(p.flags, c.flags)):
            if a == "0" and b == "1":
                out.append(Transition("flag", ch, i, 0, 1))
            elif a == "1" and b == "0":
                discontinuity = True
    bulk = len(out) > max_changes and len({t.chapter_hash for t in out}) > MAX_TRANSITION_CONTEXTS
    in_sim = in_training_sim(previous.raw) or in_training_sim(current.raw)
    if in_sim:
        return StepResult(None, PARK, "training_sim", tuple(out), False, discontinuity, bulk)
    if not qualified and not discontinuity and is_same_boot_step(previous, current) \
            and inventory_is_readable(previous.raw) and inventory_is_readable(current.raw) \
            and not any(t.kind == "status" and t.new == STATUS_RESET for t in out) \
            and len({t.chapter_hash for t in out}) <= MAX_TRANSITION_CONTEXTS:
        # Level transition inside one boot (boss or sector clear): not playable, but the inventory stayed
        # readable, nothing reset and only a few contexts changed.
        return StepResult(None, LOG, "ok", tuple(out), True, False, False, True)
    if not qualified:
        reason = "not_mode_qualified"
    elif discontinuity:
        reason = "state_discontinuity"
    elif bulk:
        reason = "bulk_change"
    else:
        reason = "ok"
    return StepResult(None, LOG if reason == "ok" else PARK, reason, tuple(out), qualified,
                      discontinuity, bulk)
