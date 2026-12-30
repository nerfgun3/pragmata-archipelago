"""Strict parser and differ for the observer's opt-in ``campaign_state`` block.

Producer: ``lua/autorun/pragmata_ap/campaign_state_observer.lua``; consumer: the campaign goal tracker. Shape::

    {"schema": "pragmata.campaign_state/1", "known": bool, "read_sequence": int, "reads": int,
     "error_count": int, "fields": {<resolved keys only>}, "unresolved": [<keys>]}

Field keys: total_clear_count (int), ngp_cleared / cp_cleared (bool), campaign_hash, sub_mode_hash,
inherit_mode_hash (uint32), playthrough_count (int). A key is in ``fields`` xor ``unresolved`` (no exact raw field
on app.CampaignManager). ``known`` false means the read failed (both empty).

:func:`diff_campaign_state` emits ``game_clear_increase`` when ``total_clear_count`` rises or ``ngp_cleared`` /
``cp_cleared`` flips false -> true between two fresh snapshots. It is mode-qualified like :mod:`bridge.mission_state`
but tolerates a same-boot level transition with a readable inventory (the final boss clear leaves gameplay); a
decrease (title reload or another save) is a discontinuity and parks. Never sends or grants anything.
"""

from __future__ import annotations

import dataclasses
from typing import Any, Optional

from .ipc import ObserverSnapshot
from .snapshot_checks import bounded_int, inventory_is_readable, is_mode_qualified, is_same_boot_step, is_strict_int

__all__ = ["SCHEMA", "BLOCK_KEY", "LOG", "PARK", "CampaignStateError", "CampaignStateBlock",
           "StepResult", "parse_campaign_state", "block_from_snapshot", "is_fresh",
           "diff_campaign_state", "CampaignStep", "CampaignTracker"]

SCHEMA = "pragmata.campaign_state/1"
BLOCK_KEY = "campaign_state"
LOG = "LOG"
PARK = "PARK"
SEQ_MAX = 2**53 - 1
_KINDS = {"total_clear_count": "i32", "ngp_cleared": "bool", "cp_cleared": "bool",
          "campaign_hash": "u32", "sub_mode_hash": "u32", "inherit_mode_hash": "u32",
          "playthrough_count": "i32"}
_BLOCK_KEYS = frozenset({"schema", "known", "read_sequence", "reads", "error_count", "fields",
                         "unresolved"})


class CampaignStateError(ValueError):
    """A ``campaign_state`` block is malformed."""


@dataclasses.dataclass(frozen=True)
class CampaignStateBlock:
    known: bool
    read_sequence: int
    reads: int
    error_count: int
    fields: dict
    unresolved: tuple

    def get(self, key: str):
        return self.fields.get(key)


def parse_campaign_state(raw: Any) -> CampaignStateBlock:
    if not isinstance(raw, dict) or set(raw) != _BLOCK_KEYS:
        raise CampaignStateError("campaign_state must be an object with exactly the schema keys")
    if raw["schema"] != SCHEMA:
        raise CampaignStateError(f"campaign_state schema must be {SCHEMA!r}")
    if not isinstance(raw["known"], bool):
        raise CampaignStateError("campaign_state.known must be a bool")
    seq = bounded_int(raw["read_sequence"], 1, SEQ_MAX, "campaign_state.read_sequence", CampaignStateError)
    reads = bounded_int(raw["reads"], 0, SEQ_MAX, "campaign_state.reads", CampaignStateError)
    errors = bounded_int(raw["error_count"], 0, SEQ_MAX, "campaign_state.error_count", CampaignStateError)
    fields, unresolved = raw["fields"], raw["unresolved"]
    # An empty Lua table may encode as [] when no key is resolved.
    if fields == []:
        fields = {}
    if not isinstance(fields, dict) or not isinstance(unresolved, list):
        raise CampaignStateError("campaign_state.fields/unresolved have wrong types")
    if not raw["known"]:
        if fields or unresolved:
            raise CampaignStateError("unknown campaign_state must be empty")
        return CampaignStateBlock(False, seq, reads, errors, {}, ())
    if len(set(unresolved)) != len(unresolved) or any(u not in _KINDS for u in unresolved):
        raise CampaignStateError("campaign_state.unresolved has unknown/duplicate keys")
    if set(fields) & set(unresolved) or set(fields) | set(unresolved) != set(_KINDS):
        raise CampaignStateError("campaign_state keys must be resolved XOR unresolved")
    for k, v in fields.items():
        kind = _KINDS[k]
        if kind == "bool":
            if not isinstance(v, bool):
                raise CampaignStateError(f"campaign_state.fields.{k} must be a bool")
        else:
            bounded_int(v, 0, 0xFFFFFFFF if kind == "u32" else 0x7FFFFFFF,
                        f"campaign_state.fields.{k}", CampaignStateError)
    return CampaignStateBlock(True, seq, reads, errors, dict(fields), tuple(unresolved))


def block_from_snapshot(snapshot: Optional[ObserverSnapshot]) -> Optional[CampaignStateBlock]:
    if snapshot is None or not isinstance(snapshot.raw, dict):
        return None
    raw = snapshot.raw.get(BLOCK_KEY)
    if raw is None:
        return None
    try:
        return parse_campaign_state(raw)
    except CampaignStateError:
        return None


def is_fresh(snapshot: Optional[ObserverSnapshot]) -> bool:
    block = block_from_snapshot(snapshot)
    return block is not None and snapshot is not None and block.read_sequence == snapshot.sequence


@dataclasses.dataclass(frozen=True)
class StepResult:
    skipped: Optional[str]            # untrusted_current | stale_block | None
    action: str                       # LOG | PARK
    reason: str
    events: tuple[str, ...]           # ("game_clear_increase",) or ()
    mode_qualified: bool
    discontinuity: bool
    tolerant: bool = False


def _skip(reason: str) -> StepResult:
    return StepResult(reason, PARK, reason, (), False, False)


def diff_campaign_state(previous: Optional[ObserverSnapshot],
                        current: ObserverSnapshot) -> StepResult:
    """``game_clear_increase`` between two fresh-read snapshots (pure)."""
    cur = block_from_snapshot(current)
    if cur is None or not cur.known:
        return _skip("untrusted_current")
    prev = block_from_snapshot(previous)
    if not (is_fresh(current) and (previous is None or is_fresh(previous))):
        return _skip("stale_block")
    if prev is None or not prev.known:
        return StepResult(None, PARK, "not_mode_qualified", (), False, False)
    assert previous is not None
    qualified = (is_same_boot_step(previous, current) and is_mode_qualified(previous.raw)
                 and is_mode_qualified(current.raw))
    discontinuity = False
    increase = False
    for key in ("total_clear_count", "ngp_cleared", "cp_cleared"):
        p, c = prev.get(key), cur.get(key)
        if p is None or c is None:
            continue
        if key == "total_clear_count":
            if c > p:
                increase = True
            elif c < p:
                discontinuity = True
        elif c and not p:
            increase = True
        elif p and not c:
            discontinuity = True
    events = ("game_clear_increase",) if increase else ()
    if not qualified and not discontinuity and is_same_boot_step(previous, current) \
            and inventory_is_readable(previous.raw) and inventory_is_readable(current.raw):
        return StepResult(None, LOG, "ok", events, True, False, True)
    if not qualified:
        reason = "not_mode_qualified"
    elif discontinuity:
        reason = "state_discontinuity"
    else:
        reason = "ok"
    return StepResult(None, LOG if reason == "ok" else PARK, reason, events, qualified,
                      discontinuity)


# Stateful tracker used by the live runner
_WATCHED = ("total_clear_count", "ngp_cleared", "cp_cleared")


@dataclasses.dataclass(frozen=True)
class CampaignStep:
    skipped: Optional[str] = None
    action: str = ""
    reason: str = ""
    changes: tuple = ()               # (key, old, new) field changes between fresh reads
    goal_triggered: bool = False
    unresolved: tuple = ()
    boss_evidence: Optional[dict] = None   # set only when the goal fired via the final-boss fallback


FINAL_BOSS_OBJECT_ID = 3750647664  # object id of the final boss


def _final_boss_end(snap: ObserverSnapshot) -> Optional[tuple]:
    """(tseq, game_timestamp) of the newest final-boss ``end`` transition in the raw boss_battle block."""
    bb = snap.raw.get("boss_battle") if isinstance(snap.raw, dict) else None
    tr = bb.get("transitions") if isinstance(bb, dict) else None
    best = None
    for t in tr if isinstance(tr, list) else ():
        if (isinstance(t, dict) and t.get("edge") == "end" and t.get("boss_object_id") == FINAL_BOSS_OBJECT_ID
                and is_strict_int(t.get("tseq"))):
            if best is None or t["tseq"] > best[0]:
                best = (t["tseq"], t.get("game_timestamp"))
    return best


class CampaignTracker:
    """``campaign_clear`` goal evidence: ``game_clear_increase`` on a LOG step strictly above the in-memory
    high-water of (total_clear_count, ngp_cleared, cp_cleared). The first fresh read is the baseline and never
    fires, nor do unresolved fields. Never sends."""

    def __init__(self) -> None:
        self._prev: Optional[ObserverSnapshot] = None
        self._hw: Optional[dict] = None
        self._boss_spent: set = set()
        self._boot: Optional[str] = None
        self._boss_end: dict = {}          # boot_id -> (tseq, game_timestamp) of the final-boss end edge

    def observe(self, snap: ObserverSnapshot) -> CampaignStep:
        if self._boot is not None and snap.boot_id != self._boot:
            # New boot: restart the baseline, or a stale high-water would hide this boot's 0 -> 1 clear.
            self._prev = None
            self._hw = None
        self._boot = snap.boot_id
        be = _final_boss_end(snap)
        if be is not None and isinstance(snap.boot_id, str) and snap.boot_id:
            if (snap.boot_id, be[0]) not in self._boss_spent:
                self._boss_end.setdefault(snap.boot_id, be)
        return self._observe(snap)

    def _observe(self, snap: ObserverSnapshot) -> CampaignStep:
        if not is_fresh(snap):
            return CampaignStep(skipped="stale_block")
        cur = block_from_snapshot(snap)
        if cur is None or not cur.known:
            self._prev = None
            return CampaignStep(skipped="untrusted_current")
        prev, self._prev = self._prev, snap
        res = diff_campaign_state(prev, snap)
        if res.skipped:
            self._prev = None if res.skipped == "untrusted_current" else prev
            return CampaignStep(skipped=res.skipped)
        pb = block_from_snapshot(prev) if prev is not None else None
        changes = ()
        if pb is not None and pb.known:
            changes = tuple((k, pb.fields[k], cur.fields[k]) for k in _KINDS
                            if k in pb.fields and k in cur.fields and pb.fields[k] != cur.fields[k])
        goal = False
        if self._hw is not None and res.action == LOG and "game_clear_increase" in res.events:
            goal = ((cur.get("total_clear_count") or 0) > self._hw["total_clear_count"]
                    or (bool(cur.get("ngp_cleared")) and not self._hw["ngp_cleared"])
                    or (bool(cur.get("cp_cleared")) and not self._hw["cp_cleared"]))
        evidence = None
        if (not goal and self._hw is not None and res.action == PARK and res.reason == "not_mode_qualified"
                and not res.discontinuity and "game_clear_increase" in res.events and prev is not None
                and pb is not None and is_same_boot_step(prev, snap)
                and snap.boot_id in self._boss_end
                and isinstance(pb.get("total_clear_count"), int) and isinstance(cur.get("total_clear_count"), int)
                and cur.get("total_clear_count") == pb.get("total_clear_count") + 1
                and cur.get("total_clear_count") > self._hw["total_clear_count"]):
            # Final-boss fallback: +1 total_clear_count after the final boss's end edge in the same boot; the
            # credits/save flow is not mode-qualified.
            tseq, ts = self._boss_end.pop(snap.boot_id)
            self._boss_spent.add((snap.boot_id, tseq))
            goal = True
            evidence = {"old": pb.get("total_clear_count"), "new": cur.get("total_clear_count"),
                        "boss_end_tseq": tseq, "boss_end_game_timestamp": ts, "boot_id": snap.boot_id}
        hw = self._hw or {"total_clear_count": 0, "ngp_cleared": False, "cp_cleared": False}
        self._hw = {"total_clear_count": max(hw["total_clear_count"], cur.get("total_clear_count") or 0),
                    "ngp_cleared": hw["ngp_cleared"] or bool(cur.get("ngp_cleared")),
                    "cp_cleared": hw["cp_cleared"] or bool(cur.get("cp_cleared"))}
        return CampaignStep(action=res.action, reason=res.reason, changes=changes, goal_triggered=goal,
                            unresolved=cur.unresolved, boss_evidence=evidence)
