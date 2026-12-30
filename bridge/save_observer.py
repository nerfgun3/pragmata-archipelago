"""Parser for the observer's optional ``save_observer`` block, plus the save fingerprint helpers.

Producer: ``lua/autorun/pragmata_ap/save_observer.lua``. Log-only: a post-hook on
``app.SaveDataManager.notifyProcessResult`` (kind and slot come from pre-hooks on ``saveGameData(int)`` /
``loadGameData(int)``), else a busy->idle poll. Shape: {"schema":1, "enabled":bool, "boot_id":str|null,
"hook_installed":bool, "hook_target":str|null, "save_count":int, "saves":[{"seq","slot","time","clock","source"}],
"load_count":int, "loads":[...], "errors":[str]}. Never sends or grants anything.
"""
from __future__ import annotations

import dataclasses
from typing import Any, Optional

BLOCK_KEY = "save_observer"
_INSTALL_ERRORS = ("hook_failed", "no_method", "no_type", "sdk_unavailable")


class SaveObserverError(ValueError):
    """A ``save_observer`` block is malformed."""


@dataclasses.dataclass(frozen=True)
class SaveEvent:
    seq: int
    slot: Optional[int]
    time: float
    source: str


@dataclasses.dataclass(frozen=True)
class SaveObserverBlock:
    enabled: bool
    boot_id: Optional[str]
    hook_installed: bool
    save_count: int
    saves: tuple
    load_count: int
    loads: tuple
    errors: tuple = ()

    def healthy_for(self, boot_id: Optional[str]) -> bool:
        """Saves in this boot are observable: enabled, a hook or poll source, same boot."""
        broken = any(e.startswith(_INSTALL_ERRORS) for e in self.errors)
        return self.enabled and not broken and isinstance(boot_id, str) and self.boot_id == boot_id and (
            self.hook_installed or any(e.source == "poll" for e in self.saves))

    def last_load_event(self) -> Optional[SaveEvent]:
        """Latest load of any slot (slot 0 is the autosave data000.bin); loads with a None slot are skipped."""
        for e in reversed(self.loads):
            if e.slot is not None:
                return e
        return None

    def last_game_load(self) -> Optional[SaveEvent]:
        """Latest load of a manual save slot (slot >= 1); slot 0 (autosave) loads are classified by the runner."""
        for e in reversed(self.loads):
            if e.slot is not None and e.slot >= 1:
                return e
        return None

    def last_load_slot(self) -> Optional[int]:
        e = self.last_game_load()
        return e.slot if e is not None else None


def _checked_int(v: Any, name: str) -> int:
    if type(v) is not int or v < 0:
        raise SaveObserverError(f"{name} must be a non-negative int, got {v!r}")
    return v


def _events(v: Any, name: str) -> tuple:
    if not isinstance(v, list):
        raise SaveObserverError(f"{name} must be a list")
    out = []
    for e in v:
        if not isinstance(e, dict):
            raise SaveObserverError(f"{name} entry must be an object")
        slot = e.get("slot")
        if slot is not None and type(slot) is not int:
            raise SaveObserverError(f"{name}.slot must be int or null")
        t = e.get("time")
        if isinstance(t, bool) or not isinstance(t, (int, float)):
            raise SaveObserverError(f"{name}.time must be a number")
        out.append(SaveEvent(_checked_int(e.get("seq"), name + ".seq"), slot, float(t), str(e.get("source"))))
    return tuple(out)


def parse_save_observer(raw: Any) -> Optional[SaveObserverBlock]:
    """The block of a raw observer.json document; None when absent (feature off)."""
    blk = raw.get(BLOCK_KEY) if isinstance(raw, dict) else None
    if blk is None:
        return None
    if not isinstance(blk, dict) or blk.get("schema") != 1:
        raise SaveObserverError("save_observer must be an object with schema 1")
    boot = blk.get("boot_id")
    return SaveObserverBlock(
        enabled=blk.get("enabled") is True, boot_id=boot if isinstance(boot, str) else None,
        hook_installed=blk.get("hook_installed") is True,
        save_count=_checked_int(blk.get("save_count", 0), "save_count"),
        saves=_events(blk.get("saves", []), "saves"),
        load_count=_checked_int(blk.get("load_count", 0), "load_count"),
        loads=_events(blk.get("loads", []), "loads"),
        errors=(tuple(str(e) for e in blk.get("errors", []) if isinstance(e, str))
                if isinstance(blk.get("errors", []), list) else ("errors_malformed",)))


FINGERPRINT_FIELDS = ("slot", "campaign_hash", "playthrough_count")
MAX_CLEARED_SET = 64


def build_fingerprint(raw: Any, block: Optional[SaveObserverBlock], slot: Optional[int] = None) -> dict:
    """{slot, cleared (sorted chapter hashes, None if too large), cleared_count, total_clear_count,
    playthrough_count}; each is None when unreadable. campaign_hash is not an identity (equal across saves)."""
    campaign = raw.get("campaign_state") if isinstance(raw, dict) else None
    fields = campaign.get("fields") if isinstance(campaign, dict) and campaign.get("known") is True else None
    fields = fields if isinstance(fields, dict) else {}

    def _i(v: Any) -> Optional[int]:
        return v if type(v) is int else None
    ch = raw.get("chapter_state") if isinstance(raw, dict) else None
    cleared = cleared_count = None
    if isinstance(ch, dict) and ch.get("known") is True and isinstance(ch.get("contexts"), list):
        hs = sorted({c["chapter_hash"] for c in ch["contexts"] if isinstance(c, dict)
                     and type(c.get("chapter_hash")) is int and c.get("cleared")})
        cleared_count = len(hs)
        cleared = hs if len(hs) <= MAX_CLEARED_SET else None
    return {"slot": slot if slot is not None else (block.last_load_slot() if block is not None else None),
            "cleared": cleared, "cleared_count": cleared_count,
            "total_clear_count": _i(fields.get("total_clear_count")),
            "playthrough_count": _i(fields.get("playthrough_count"))}


def compare_fingerprints(stored: dict, current: dict) -> list:
    """Progress mismatch reasons (fields readable in both): fewer cleared chapters or lower total clears give
    "older:"; a different playthrough_count gives "playthrough:". The slot is not a reason."""
    out = []
    a, b = stored.get("cleared"), current.get("cleared")
    ac, bc = stored.get("cleared_count"), current.get("cleared_count")
    if isinstance(a, list) and isinstance(b, list):
        if not set(a) <= set(b):
            out.append(f"older:cleared {len(a)}->{len(b)}")
    elif ac is not None and bc is not None and bc < ac:
        out.append(f"older:cleared_count {ac}->{bc}")
    a, b = stored.get("total_clear_count"), current.get("total_clear_count")
    if a is not None and b is not None and b < a:
        out.append(f"older:total_clear_count {a}->{b}")
    a, b = stored.get("playthrough_count"), current.get("playthrough_count")
    if a is not None and b is not None and a != b:
        out.append(f"playthrough:{a}->{b}")
    return out


def classify_fingerprint(stored: dict, current: dict) -> tuple:
    """('ok'|'warn_slot'|'block', reasons). Same slot with the same or higher progress is ok; another slot with
    not-lower progress (a copy) only warns; lower progress or another playthrough blocks."""
    why = compare_fingerprints(stored, current)
    if why:
        return "block", why
    a, b = stored.get("slot"), current.get("slot")
    if a is not None and b is not None and a != b:
        # Slot 0 (Auto) and the last loaded or saved manual slot are one lineage: Continue loads Auto and the
        # game autosaves after every load.
        ms = stored.get("manual_slot")
        if a >= 1 and b == 0:
            return "ok", []
        if a == 0 and type(ms) is int and ms >= 1 and b == ms:
            return "ok", []
        return "warn_slot", [f"slot:{a}->{b}"]
    return "ok", []


def manual_slot_after(stored: Optional[dict], current_slot: Optional[int]) -> Optional[int]:
    """The manual (>= 1) slot of the bound lineage after a load of ``current_slot``."""
    if type(current_slot) is int and current_slot >= 1:
        return current_slot
    ms = (stored or {}).get("manual_slot")
    if type(ms) is int and ms >= 1:
        return ms
    s = (stored or {}).get("slot")
    return s if type(s) is int and s >= 1 else None


def lineage_status(units: list, masks: dict, bits: Optional[dict], any_mask: int = 0xFFFFFFFF) -> dict:
    """Lineage check input: ``units`` = [(receipt_idx, unit_hash)] of unique deliveries marked saved.

    A unit is present when its watched mask is set in ``bits`` (hash -> bits, None = block unreadable), missing
    when the bits are readable and the mask is clear, and unknown when unwatched or unreadable. Unknown is never
    missing."""
    present, missing, unknown = [], [], []
    for idx, h in units:
        mask, b = masks.get(h), (bits or {}).get(h)
        if mask is None or b is None:
            unknown.append(idx)
        elif (b != 0) if mask == any_mask else (b & mask) != 0:
            present.append(idx)
        else:
            missing.append((idx, h))
    return {"present": present, "missing": missing, "unknown": unknown, "total": len(units)}


def missing_markers(saved_key_items: set, quantities: dict, inventory_known: bool) -> Optional[list]:
    """Saved key-item resource ids absent (quantity <= 0) from a KNOWN inventory; None if unknown."""
    if not inventory_known:
        return None
    return sorted(r for r in saved_key_items if int(quantities.get(r, 0) or 0) <= 0)
