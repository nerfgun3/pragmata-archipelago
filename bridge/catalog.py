"""Strict loader for the catalog (``pragmata.catalog/3``) and the slot_data check.

:func:`load_catalog` reads a size-capped file, rejects duplicate JSON keys and NaN/Infinity, and validates ids
(unique, positive, <= 2**53-1, outside the legacy v2 band), names, references and delivery data.

:func:`validate_slot_data` checks ``Connected.slot_data`` against the ``pragmata.slot/3`` contract; its
``catalog_sha256`` must equal the loaded catalog file's. A match proves configuration consistency only.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import re
from typing import Any, Mapping, Optional

from .config import ITEM_ID_BASE, ITEM_ID_MAX, LOCATION_ID_BASE, LOCATION_ID_MAX
from .stage_guid_match import StageItemKey

__all__ = [
    "CATALOG_SCHEMA", "SLOT_SCHEMA", "SLOT_PROTOCOL_VERSION", "ROOM_GAME",
    "SLOT_LOCATION_SETS", "SLOT_ITEM_POOL_MODES", "STAGE_ITEM_METHOD", "CHAPTER_METHOD", "CHAPTER_FLAG_METHOD",
    "CHAPTER_CONDITION", "GoalSpec",
    "MISSION_CLEAR_METHOD", "WEAPON_LEVEL_METHOD", "CHAPTER_STARTED_METHOD", "CHECKPOINT_METHOD",
    "GOAL_CAMPAIGN_CLEAR", "GOAL_CHAPTER_STARTED", "GOAL_CHAPTER_FLAG", "GOAL_ANY_OF", "AP_ID_MAX",
    "MAX_CATALOG_BYTES",
    "CatalogError", "SlotError", "CatalogItem", "CatalogLocation", "Catalog",
    "SlotAgreement", "load_catalog", "validate_slot_data",
]

CATALOG_SCHEMA = "pragmata.catalog/3"
SLOT_SCHEMA = "pragmata.slot/3"
SLOT_PROTOCOL_VERSION = 1
# The AP game the world registers (equals ``GAME`` in worlds/pragmata/data.py). Used only for Connect/RoomInfo;
# the Journal identity game stays ``bridge.AP_GAME``, which the grant path checks.
ROOM_GAME = "PRAGMATA"
# Option keys the world can generate (worlds/pragmata/data.py LOCATION_SETS / ITEM_POOL_MODES).
SLOT_LOCATION_SETS = ("detectable_now", "default_enabled", "all")
SLOT_ITEM_POOL_MODES = ("proven_delivery_only", "vanilla_shuffle", "proven_resources", "proven_plus_keys_perks",
                           "proven_plus_keys_perks_weapons", "proven_plus_keys_perks_weapons_inventory",
                           "proven_plus_keys_perks_weapons_inventory_mods", "proven_broad")
STAGE_ITEM_METHOD = "stage_item_got_state"
CHAPTER_METHOD = "chapter_state"
CHAPTER_CONDITION = "cleared_increase"
CHAPTER_FLAG_METHOD = "chapter_flag"
MAX_FLAG_INDEX = 1023
MISSION_CLEAR_METHOD = "mission_clear"
CHAPTER_STARTED_METHOD = "chapter_started"
CHECKPOINT_METHOD = "checkpoint_released"
WEAPON_LEVEL_METHOD = "weapon_level"
MAX_WEAPON_LEVEL = 1000
GOAL_CAMPAIGN_CLEAR = "campaign_clear"
GOAL_CHAPTER_STARTED = "chapter_started"
GOAL_CHAPTER_FLAG = "chapter_flag"
GOAL_ANY_OF = "any_of"
MAX_GOAL_LEAVES = 16
AP_ID_MAX = 2**53 - 1
MAX_CATALOG_BYTES = 16 * 1024 * 1024
MAX_ENTRIES = 20_000
MAX_STR_LEN = 512
UINT32_MAX = 0xFFFFFFFF
_SHA256_RE = re.compile(r"\A[0-9a-f]{64}\Z")
# The legacy v2 id bands; current ids must stay outside them.
_V2_BANDS = ((ITEM_ID_BASE, ITEM_ID_MAX), (LOCATION_ID_BASE, LOCATION_ID_MAX))


class CatalogError(ValueError):
    """The catalog file is missing, oversized or fails validation."""


class SlotError(ValueError):
    """``slot_data`` does not satisfy the slot contract for this catalog."""


@dataclasses.dataclass(frozen=True)
class CatalogItem:
    ap_id: int
    name: str
    family_type: str
    classification: str
    delivery_proven: bool
    legacy_v2_ap_code: Optional[int]
    inventory_resource: Optional[int]
    quantity: Optional[int]
    ap_name: Optional[str] = None  # the Archipelago-visible name (name stays the internal one)

    @property
    def shown(self) -> str:
        return self.ap_name or self.name


@dataclasses.dataclass(frozen=True)
class CatalogLocation:
    ap_id: int
    name: str
    type: str
    region: str
    vanilla_reward: Optional[int]
    detection_method: str
    detection_implemented: bool
    stage_item_key: Optional[StageItemKey]
    detectable_now: bool
    default_enabled: bool
    chapter_hash: Optional[int] = None      # detection.method == "chapter_state" / "chapter_flag" rows only
    flag_index: Optional[int] = None        # detection.method == "chapter_flag" rows only
    mission_id: Optional[int] = None        # detection.method == "mission_clear" rows only
    weapon_id: Optional[int] = None         # detection.method == "weapon_level" rows only
    checkpoint_id: Optional[int] = None     # detection.method == "checkpoint_released" rows only
    weapon_level: Optional[int] = None      # detection.method == "weapon_level" rows only
    ap_name: Optional[str] = None  # the Archipelago-visible name (name stays the internal one)

    @property
    def shown(self) -> str:
        return self.ap_name or self.name


# delivery.grant.kind of the per-gate keys: synced by the mod, never a native grant.
RED_GATE_KEY_KIND = "red_gate_key"
RED_GATE_FAMILY = "red_gate"


@dataclasses.dataclass(frozen=True)
class RedGateKey:
    """One per-gate Red Gate Key item, the key of the gate scene ``gate`` (e.g. ``st60_403``).

    ``unit`` is the gate StageItem unit hash (bit 0x2 = gate opened); ``gate_location_ap_id`` is the gate's check
    row; ``position`` is the gate world position (x, y, z) or None.
    """
    item_ap_id: int
    ap_name: str
    gate: str
    unit: int
    gate_location_ap_id: Optional[int] = None
    position: Optional[tuple] = None


@dataclasses.dataclass(frozen=True)
class GoalSpec:
    """Catalog goal.

    ``method`` is ``chapter_state`` (the ``cleared`` count of ``chapter_hash`` increases), ``chapter_started``
    (``chapter_hash`` goes Inactive -> Started), ``campaign_clear`` (``game_clear`` increases), ``any_of`` (fires when
    any child in ``any_of`` fires) or ``chapter_flag`` (flag ``flag_index`` of ``chapter_hash`` goes 0 -> 1 after the
    ``boss_end_object_id`` boss end edge; None = no end edge required).
    """

    method: str
    chapter_hash: Optional[int]
    condition: Optional[str]
    provisional: bool
    name: str
    any_of: tuple = ()
    flag_index: Optional[int] = None
    boss_end_object_id: Optional[int] = None

    def leaves(self) -> tuple:
        if self.method != GOAL_ANY_OF:
            return (self,)
        return tuple(l for child in self.any_of for l in child.leaves())


@dataclasses.dataclass(frozen=True)
class Catalog:
    sha256: str
    source_path: str
    items: tuple[CatalogItem, ...]
    locations: tuple[CatalogLocation, ...]
    item_pool_modes: tuple[str, ...]
    goal: Optional[GoalSpec] = None
    red_gate_keys: tuple = ()  # RedGateKey per gate in gate order (empty for a catalog without gate keys)
    _items_by_id: Mapping[int, CatalogItem] = dataclasses.field(init=False, repr=False, compare=False)
    _locs_by_id: Mapping[int, CatalogLocation] = dataclasses.field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "_items_by_id", {i.ap_id: i for i in self.items})
        object.__setattr__(self, "_locs_by_id", {l.ap_id: l for l in self.locations})

    def is_known_item(self, ap_id: object) -> bool:
        return type(ap_id) is int and ap_id in self._items_by_id

    def is_known_location(self, ap_id: object) -> bool:
        return type(ap_id) is int and ap_id in self._locs_by_id

    def item_by_ap_id(self, ap_id: int) -> Optional[CatalogItem]:
        return self._items_by_id.get(ap_id) if type(ap_id) is int else None

    def location_by_ap_id(self, ap_id: int) -> Optional[CatalogLocation]:
        return self._locs_by_id.get(ap_id) if type(ap_id) is int else None

    def item_by_legacy_v2_code(self, code: int) -> Optional[CatalogItem]:
        """The proven item whose ``legacy_v2_ap_code`` is ``code`` (reverse map)."""
        for item in self.items:
            if item.delivery_proven and item.legacy_v2_ap_code == code:
                return item
        return None

    def red_gate_key_item_ids(self) -> frozenset[int]:
        """AP item ids of the per-gate Red Gate Keys (empty if the catalog has none). They are never native grants."""
        return frozenset(k.item_ap_id for k in self.red_gate_keys)

    def red_gate_key_by_item(self) -> dict:
        """{AP item id: RedGateKey} of the per-gate keys."""
        return {k.item_ap_id: k for k in self.red_gate_keys}

    @property
    def location_ap_ids(self) -> frozenset[int]:
        return frozenset(self._locs_by_id)

    @property
    def item_ap_ids(self) -> frozenset[int]:
        return frozenset(self._items_by_id)

    def stage_item_bindings(self) -> dict[StageItemKey, int]:
        """``StageItemKey -> AP location id`` for implemented StageItem rows (fresh dict)."""
        return {l.stage_item_key: l.ap_id for l in self.locations
                if l.detection_method == STAGE_ITEM_METHOD and l.detection_implemented
                and l.stage_item_key is not None}

    def chapter_bindings(self) -> dict[int, int]:
        """``chapter_hash -> AP location id`` for implemented ``chapter_state`` rows (fresh dict)."""
        return {l.chapter_hash: l.ap_id for l in self.locations
                if l.detection_method == CHAPTER_METHOD and l.detection_implemented
                and l.chapter_hash is not None}

    def chapter_started_bindings(self) -> dict[int, int]:
        """``chapter_hash -> AP location id`` for implemented ``chapter_started`` rows (fresh dict)."""
        return {l.chapter_hash: l.ap_id for l in self.locations
                if l.detection_method == CHAPTER_STARTED_METHOD and l.detection_implemented
                and l.chapter_hash is not None}

    def checkpoint_bindings(self) -> dict[int, int]:
        """``checkpoint_id -> AP location id`` for implemented ``checkpoint_released`` rows."""
        return {l.checkpoint_id: l.ap_id for l in self.locations
                if l.detection_method == CHECKPOINT_METHOD and l.detection_implemented
                and l.checkpoint_id is not None}

    def mission_bindings(self) -> dict[int, int]:
        """``mission_id -> AP location id`` for implemented ``mission_clear`` rows (fresh dict)."""
        return {l.mission_id: l.ap_id for l in self.locations
                if l.detection_method == MISSION_CLEAR_METHOD and l.detection_implemented
                and l.mission_id is not None}

    def weapon_level_bindings(self) -> dict[tuple[int, int], int]:
        """``(weapon_id, level) -> AP location id`` for implemented ``weapon_level`` rows."""
        return {(l.weapon_id, l.weapon_level): l.ap_id for l in self.locations
                if l.detection_method == WEAPON_LEVEL_METHOD and l.detection_implemented
                and l.weapon_id is not None and l.weapon_level is not None}

    def chapter_flag_bindings(self) -> dict[tuple[int, int], int]:
        """``(chapter_hash, flag_index) -> AP location id`` for implemented ``chapter_flag`` rows."""
        return {(l.chapter_hash, l.flag_index): l.ap_id for l in self.locations
                if l.detection_method == CHAPTER_FLAG_METHOD and l.detection_implemented
                and l.chapter_hash is not None and l.flag_index is not None}


# Loader
def _fail(msg: str) -> None:
    raise CatalogError(msg)


def _no_dup_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in pairs:
        if k in out:
            raise CatalogError(f"duplicate JSON key {k!r}")
        out[k] = v
    return out


def _no_constants(name: str) -> Any:
    raise CatalogError(f"non-finite JSON constant {name!r}")


def _plain_int(v: object) -> bool:
    return type(v) is int


def _ap_id(v: object, where: str) -> int:
    if not _plain_int(v) or not 0 < v <= AP_ID_MAX:  # type: ignore[operator]
        _fail(f"{where}: ap_code must be an int in [1, 2**53-1]")
    if any(lo <= v <= hi for lo, hi in _V2_BANDS):  # type: ignore[operator]
        _fail(f"{where}: ap_code {v} falls in the legacy v2 band")
    return v  # type: ignore[return-value]


def _str(obj: Mapping[str, Any], key: str, where: str) -> str:
    v = obj.get(key)
    if not isinstance(v, str) or not v or len(v) > MAX_STR_LEN:
        _fail(f"{where}: {key!r} must be a nonempty bounded string")
    return v  # type: ignore[return-value]


def _bool(obj: Mapping[str, Any], key: str, where: str) -> bool:
    v = obj.get(key)
    if not isinstance(v, bool):
        _fail(f"{where}: {key!r} must be a bool")
    return v  # type: ignore[return-value]


def _opt_uint(v: object, where: str, *, hi: int = UINT32_MAX) -> Optional[int]:
    if v is None:
        return None
    if not _plain_int(v) or not 0 <= v <= hi:  # type: ignore[operator]
        _fail(f"{where}: must be null or an int in [0, {hi}]")
    return v  # type: ignore[return-value]


def _list(raw: Mapping[str, Any], key: str) -> list:
    v = raw.get(key)
    if not isinstance(v, list) or not v or len(v) > MAX_ENTRIES:
        _fail(f"catalog: {key!r} must be a nonempty bounded list")
    return v  # type: ignore[return-value]


def _parse_item(row: object, idx: int) -> CatalogItem:
    where = f"items[{idx}]"
    if not isinstance(row, dict):
        _fail(f"{where}: must be an object")
    ap_id = _ap_id(row.get("ap_code"), where)
    delivery = row.get("delivery")
    native = row.get("native")
    if not isinstance(delivery, dict) or not isinstance(native, dict):
        _fail(f"{where}: 'delivery' and 'native' must be objects")
    proven = _bool(delivery, "proven", where + ".delivery")
    legacy = delivery.get("legacy_v2_ap_code")
    if legacy is not None and (not _plain_int(legacy) or not ITEM_ID_BASE <= legacy <= ITEM_ID_MAX):
        _fail(f"{where}: legacy_v2_ap_code must be null or in the v2 item band")
    resource = _opt_uint(native.get("inventory_resource"), where + ".native.inventory_resource")
    quantity = _opt_uint(native.get("quantity"), where + ".native.quantity", hi=1_000_000)
    if proven and (legacy is None or resource is None or not quantity):
        _fail(f"{where}: a delivery-proven item needs legacy_v2_ap_code, "
              "inventory_resource and a positive quantity")
    return CatalogItem(ap_id=ap_id, name=_str(row, "name", where),
                  family_type=_str(row, "family_type", where),
                  classification=_str(row, "classification", where),
                  delivery_proven=proven, legacy_v2_ap_code=legacy,
                  inventory_resource=resource, quantity=quantity,
                  ap_name=(_str(row, "ap_name", where) if "ap_name" in row else None))


def _parse_key(spec: object, where: str) -> StageItemKey:
    if not isinstance(spec, dict) or set(spec) != {"guid", "stage_id", "item_id"}:
        _fail(f"{where}: stage_item_key must be an object {{guid, stage_id, item_id}}")
    try:
        return StageItemKey(spec["guid"], spec["stage_id"], spec["item_id"])  # type: ignore[index]
    except (TypeError, ValueError) as exc:
        raise CatalogError(f"{where}: invalid stage_item_key: {exc}") from None


def _parse_location(row: object, idx: int, item_ids: frozenset[int]) -> CatalogLocation:
    where = f"locations[{idx}]"
    if not isinstance(row, dict):
        _fail(f"{where}: must be an object")
    ap_id = _ap_id(row.get("ap_code"), where)
    reward = row.get("vanilla_reward")
    if reward is not None and (not _plain_int(reward) or reward not in item_ids):
        _fail(f"{where}: vanilla_reward does not resolve to a catalog item")
    det = row.get("detection")
    if not isinstance(det, dict):
        _fail(f"{where}: 'detection' must be an object")
    method = _str(det, "method", where + ".detection")
    implemented = _bool(det, "implemented", where + ".detection")
    key = None
    if method == STAGE_ITEM_METHOD:
        key = _parse_key(det.get("stage_item_key"), where + ".detection")
    elif det.get("stage_item_key") is not None:
        _fail(f"{where}: stage_item_key on a non-{STAGE_ITEM_METHOD} row")
    chapter = None
    if method == CHAPTER_METHOD:
        chapter = det.get("chapter_hash")
        if not _plain_int(chapter) or not 0 <= chapter <= UINT32_MAX:  # type: ignore[operator]
            _fail(f"{where}: chapter_hash must be an int in [0, 2**32-1]")
        if det.get("condition") != CHAPTER_CONDITION:
            _fail(f"{where}: chapter_state condition must be {CHAPTER_CONDITION!r}")
    flag_index = None
    if method == CHAPTER_STARTED_METHOD:
        chapter = det.get("chapter_hash")
        if not _plain_int(chapter) or not 0 <= chapter <= UINT32_MAX:  # type: ignore[operator]
            _fail(f"{where}: chapter_hash must be an int in [0, 2**32-1]")
    if method == CHAPTER_FLAG_METHOD:
        chapter = det.get("chapter_hash")
        if not _plain_int(chapter) or not 0 <= chapter <= UINT32_MAX:  # type: ignore[operator]
            _fail(f"{where}: chapter_hash must be an int in [0, 2**32-1]")
        flag_index = det.get("flag_index")
        if not _plain_int(flag_index) or not 0 <= flag_index <= MAX_FLAG_INDEX:  # type: ignore[operator]
            _fail(f"{where}: flag_index must be an int in [0, {MAX_FLAG_INDEX}]")
    mission = None
    if method == MISSION_CLEAR_METHOD:
        mission = det.get("mission_id")
        if not _plain_int(mission) or not 0 <= mission <= UINT32_MAX:  # type: ignore[operator]
            _fail(f"{where}: mission_id must be an int in [0, 2**32-1]")
    checkpoint = None
    if method == CHECKPOINT_METHOD:
        checkpoint = det.get("checkpoint_id")
        if not _plain_int(checkpoint) or not 0 <= checkpoint <= UINT32_MAX:  # type: ignore[operator]
            _fail(f"{where}: checkpoint_id must be an int in [0, 2**32-1]")
    weapon = wlevel = None
    if method == WEAPON_LEVEL_METHOD:
        weapon, wlevel = det.get("weapon_id"), det.get("level")
        if not _plain_int(weapon) or not 0 <= weapon <= UINT32_MAX:  # type: ignore[operator]
            _fail(f"{where}: weapon_id must be an int in [0, 2**32-1]")
        if not _plain_int(wlevel) or not 1 <= wlevel <= MAX_WEAPON_LEVEL:  # type: ignore[operator]
            _fail(f"{where}: level must be an int in [1, {MAX_WEAPON_LEVEL}]")
    detectable = _bool(row, "detectable_now", where)
    enabled = _bool(row, "default_enabled", where)
    if detectable and not (enabled and implemented):
        _fail(f"{where}: detectable_now requires default_enabled and an implemented detector")
    return CatalogLocation(ap_id=ap_id, name=_str(row, "name", where), type=_str(row, "type", where),
                      region=_str(row, "region", where), vanilla_reward=reward,
                      detection_method=method, detection_implemented=implemented,
                      stage_item_key=key, detectable_now=detectable, default_enabled=enabled,
                      chapter_hash=chapter, flag_index=flag_index, mission_id=mission, checkpoint_id=checkpoint,
                      weapon_id=weapon, weapon_level=wlevel,
                      ap_name=(_str(row, "ap_name", where) if "ap_name" in row else None))


def _parse_red_gate_keys(raw: Mapping[str, Any], items: list) -> tuple:
    """Per-gate keys: items with delivery.grant.kind red_gate_key, joined to the red_gate spec's gates."""
    gates: dict = {}
    for mode in (raw.get("item_pool_modes") or {}).values():
        spec = mode.get("red_gate") if isinstance(mode, dict) else None
        if isinstance(spec, dict) and spec.get("model") == "per_gate_v1" and isinstance(spec.get("gates"), list):
            for g in spec["gates"]:
                if isinstance(g, dict) and isinstance(g.get("scene"), str):
                    gates.setdefault(g["scene"], g)
    names = {i.ap_id: i.shown for i in items}
    out = []
    for n, row in enumerate(_list(raw, "items")):
        grant = (row.get("delivery") or {}).get("grant") if isinstance(row, dict) else None
        if not isinstance(grant, dict) or grant.get("kind") != RED_GATE_KEY_KIND:
            continue
        where = f"items[{n}].delivery.grant"
        if (grant.get("family") != RED_GATE_FAMILY or not isinstance(grant.get("gate"), str)
                or not _plain_int(grant.get("unit")) or not 0 <= grant["unit"] <= UINT32_MAX):
            _fail(f"{where}: malformed {RED_GATE_KEY_KIND} descriptor")
        g = gates.get(grant["gate"]) or {}
        pos = g.get("position")
        out.append(RedGateKey(
            item_ap_id=row["ap_code"], ap_name=names[row["ap_code"]], gate=grant["gate"], unit=grant["unit"],
            gate_location_ap_id=g.get("gate_location") if _plain_int(g.get("gate_location")) else None,
            position=tuple(float(x) for x in pos) if isinstance(pos, list) and len(pos) == 3 else None))
    out.sort(key=lambda k: k.gate)
    _unique([k.gate for k in out], "red_gate_key gate")
    _unique([k.unit for k in out], "red_gate_key unit")
    return tuple(out)


def _parse_goal(spec: object, *, depth: int = 0) -> Optional[GoalSpec]:
    if spec is None:
        return None
    if not isinstance(spec, dict):
        _fail("goal: must be an object")
    prov = spec.get("provisional", True)
    if not isinstance(prov, bool):
        _fail("goal: provisional must be a bool")
    name = spec.get("name", "Goal")
    if not isinstance(name, str) or len(name) > MAX_STR_LEN:
        _fail("goal: name must be a bounded string")
    method = spec.get("method", GOAL_ANY_OF if "any_of" in spec else None)

    def chapter() -> int:
        ch = spec.get("chapter_hash")
        if not _plain_int(ch) or not 0 <= ch <= UINT32_MAX:  # type: ignore[operator]
            _fail("goal: chapter_hash must be an int in [0, 2**32-1]")
        return ch  # type: ignore[return-value]

    if method == GOAL_ANY_OF:
        kids = spec.get("any_of")
        if depth >= 2 or not isinstance(kids, list) or not kids or len(kids) > MAX_GOAL_LEAVES:
            _fail("goal: any_of must be a nonempty bounded list (nesting <= 2)")
        children = tuple(_parse_goal(k, depth=depth + 1) for k in kids)
        goal = GoalSpec(GOAL_ANY_OF, None, None, prov, name, children)  # type: ignore[arg-type]
        if len(goal.leaves()) > MAX_GOAL_LEAVES:
            _fail("goal: too many leaves")
        return goal
    if "any_of" in spec:
        _fail("goal: any_of requires method 'any_of' (or no method)")
    if method == CHAPTER_METHOD:
        if spec.get("condition") != CHAPTER_CONDITION:
            _fail(f"goal: method must be {CHAPTER_METHOD!r} and condition {CHAPTER_CONDITION!r}")
        return GoalSpec(CHAPTER_METHOD, chapter(), CHAPTER_CONDITION, prov, name)
    if method == GOAL_CHAPTER_STARTED:
        cond = spec.get("condition")
        if cond is not None and cond != "inactive_to_started":
            _fail("goal: chapter_started condition must be 'inactive_to_started'")
        return GoalSpec(GOAL_CHAPTER_STARTED, chapter(), "inactive_to_started", prov, name)
    if method == GOAL_CAMPAIGN_CLEAR:
        cond = spec.get("condition")
        if cond is not None and cond != "game_clear_increase":
            _fail("goal: campaign_clear condition must be 'game_clear_increase'")
        if spec.get("chapter_hash") is not None:
            _fail("goal: campaign_clear takes no chapter_hash")
        return GoalSpec(GOAL_CAMPAIGN_CLEAR, None, "game_clear_increase", prov, name)
    if method == GOAL_CHAPTER_FLAG:
        flag = spec.get("flag_index")
        if not _plain_int(flag) or not 0 <= flag <= MAX_FLAG_INDEX:  # type: ignore[operator]
            _fail(f"goal: chapter_flag flag_index must be an int in [0, {MAX_FLAG_INDEX}]")
        boss = spec.get("boss_end_object_id")
        if boss is not None and (not _plain_int(boss) or not 0 <= boss <= UINT32_MAX):  # type: ignore[operator]
            _fail("goal: boss_end_object_id must be an int in [0, 2**32-1]")
        if spec.get("condition") is not None:
            _fail("goal: chapter_flag takes no condition")
        return GoalSpec(GOAL_CHAPTER_FLAG, chapter(), None, prov, name, (), flag, boss)  # type: ignore[arg-type]
    _fail(f"goal: unknown method {method!r}")


def _unique(values: list, what: str) -> None:
    seen: set = set()
    for v in values:
        if v in seen:
            _fail(f"duplicate {what}: {v!r}")
        seen.add(v)


def load_catalog(path: str) -> Catalog:
    """Load and strictly validate a ``pragmata.catalog/3`` file. Raises :class:`CatalogError`."""
    try:
        if os.path.getsize(path) > MAX_CATALOG_BYTES:
            _fail("catalog v3 file too large")
        with open(path, "rb") as fh:
            data = fh.read(MAX_CATALOG_BYTES + 1)
    except OSError as exc:
        raise CatalogError(f"catalog v3 unreadable: {exc}") from None
    if len(data) > MAX_CATALOG_BYTES:
        _fail("catalog v3 file too large")
    try:
        raw = json.loads(data.decode("utf-8"), object_pairs_hook=_no_dup_keys,
                         parse_constant=_no_constants)
    except (UnicodeDecodeError, ValueError) as exc:
        if isinstance(exc, CatalogError):
            raise
        raise CatalogError("catalog v3 is not valid UTF-8 JSON") from None
    if not isinstance(raw, dict) or raw.get("schema") != CATALOG_SCHEMA:
        _fail(f"catalog schema must be {CATALOG_SCHEMA!r}")

    items = [_parse_item(r, i) for i, r in enumerate(_list(raw, "items"))]
    _unique([i.ap_id for i in items], "item ap_code")
    _unique([i.name for i in items], "item name")
    _unique([i.legacy_v2_ap_code for i in items if i.legacy_v2_ap_code is not None],
            "legacy_v2_ap_code")
    item_ids = frozenset(i.ap_id for i in items)

    locations = [_parse_location(r, i, item_ids) for i, r in enumerate(_list(raw, "locations"))]
    _unique([l.ap_id for l in locations], "location ap_code")
    _unique([l.name for l in locations], "location name")
    _unique([l.stage_item_key for l in locations if l.stage_item_key is not None], "stage_item_key")
    _unique([l.chapter_hash for l in locations
             if l.detection_method == CHAPTER_METHOD and l.detection_implemented
             and l.chapter_hash is not None], "chapter_hash")
    _unique([l.chapter_hash for l in locations
             if l.detection_method == CHAPTER_STARTED_METHOD and l.detection_implemented
             and l.chapter_hash is not None], "chapter_started chapter_hash")
    _unique([l.checkpoint_id for l in locations
             if l.detection_method == CHECKPOINT_METHOD and l.detection_implemented
             and l.checkpoint_id is not None], "checkpoint_id")
    _unique([l.mission_id for l in locations
             if l.detection_method == MISSION_CLEAR_METHOD and l.detection_implemented
             and l.mission_id is not None], "mission_id")
    _unique([(l.weapon_id, l.weapon_level) for l in locations
             if l.detection_method == WEAPON_LEVEL_METHOD and l.detection_implemented
             and l.weapon_id is not None], "weapon_level (weapon_id, level)")
    _unique([(l.chapter_hash, l.flag_index) for l in locations
             if l.detection_method == CHAPTER_FLAG_METHOD and l.detection_implemented
             and l.chapter_hash is not None], "chapter_flag (chapter_hash, flag_index)")
    goal = _parse_goal(raw.get("goal"))

    modes = raw.get("item_pool_modes")
    if not isinstance(modes, dict) or not modes or len(modes) > 64:
        _fail("catalog: 'item_pool_modes' must be a nonempty object")
    for name, mode in modes.items():
        if not isinstance(mode, dict):
            _fail(f"item_pool_modes[{name!r}] must be an object")
        filler = mode.get("filler_item")
        if filler is not None and (not _plain_int(filler) or filler not in item_ids):
            _fail(f"item_pool_modes[{name!r}].filler_item does not resolve to a catalog item")

    return Catalog(sha256=hashlib.sha256(data).hexdigest(), source_path=os.path.abspath(path),
                     items=tuple(items), locations=tuple(locations),
                     item_pool_modes=tuple(sorted(modes)), goal=goal, red_gate_keys=_parse_red_gate_keys(raw, items))


# --------------------------------------------------------------------------
# slot_data (contract pragmata.slot/3)
# --------------------------------------------------------------------------
@dataclasses.dataclass(frozen=True)
class SlotAgreement:
    catalog_sha256: str
    world_version: str
    location_set: str
    item_pool_mode: str
    location_ids: frozenset[int]
    item_ids_in_pool: frozenset[int]
    vanilla_rewards: str = ""  # options.vanilla_rewards when present and 'suppress'|'keep', else "" (absent)
    scan_upgrades: str = "in_pool"  # options.scan_upgrades 'with_scan'|'in_pool'; absent or invalid = in_pool


_SLOT_KEYS = frozenset({"schema", "catalog_sha256", "protocol_version", "world_version",
                        "options", "location_ids", "item_ids_in_pool", "auto_client_goal"})


def _slot_fail(msg: str) -> None:
    raise SlotError(msg)


def _sorted_ids(value: object, label: str, known: frozenset[int]) -> frozenset[int]:
    if not isinstance(value, list) or not value or len(value) > MAX_ENTRIES:
        _slot_fail(f"{label} must be a nonempty bounded list")
    if any(not _plain_int(v) or not 0 < v <= AP_ID_MAX for v in value):  # type: ignore[union-attr]
        _slot_fail(f"{label} contains a non-int or out-of-range id")
    if any(a >= b for a, b in zip(value, value[1:])):  # type: ignore[index]
        _slot_fail(f"{label} must be strictly ascending (sorted, unique)")
    ids = frozenset(value)  # type: ignore[arg-type]
    if not ids <= known:
        _slot_fail(f"{label} contains {len(ids - known)} id(s) unknown to the catalog")
    return ids


def validate_slot_data(slot_data: object, catalog: Catalog) -> SlotAgreement:
    """Validate ``slot_data`` against the slot contract and this exact catalog file.

    Extra keys are tolerated; every contract key is required and strictly typed. Raises :class:`SlotError`.
    """
    if not isinstance(catalog, Catalog):
        _slot_fail("a loaded Catalog is required")
    if not isinstance(slot_data, dict):
        _slot_fail("slot_data must be an object")
    missing = _SLOT_KEYS - set(slot_data)  # type: ignore[arg-type]
    if missing:
        _slot_fail(f"slot_data missing keys: {sorted(missing)}")
    sd: dict = slot_data  # type: ignore[assignment]
    if sd["schema"] != SLOT_SCHEMA:
        _slot_fail(f"slot_data schema must be {SLOT_SCHEMA!r}")
    sha = sd["catalog_sha256"]
    if not isinstance(sha, str) or not _SHA256_RE.match(sha):
        _slot_fail("catalog_sha256 must be 64 lowercase hex chars")
    if sha != catalog.sha256:
        _slot_fail("catalog_sha256 does not match the loaded catalog file")
    if not _plain_int(sd["protocol_version"]) or sd["protocol_version"] != SLOT_PROTOCOL_VERSION:
        _slot_fail(f"protocol_version must be the int {SLOT_PROTOCOL_VERSION}")
    world_version = sd["world_version"]
    if not isinstance(world_version, str) or not world_version or len(world_version) > MAX_STR_LEN:
        _slot_fail("world_version must be a nonempty bounded string")
    if sd["auto_client_goal"] is not False:
        _slot_fail("auto_client_goal must be false")
    options = sd["options"]
    if not isinstance(options, dict):
        _slot_fail("options must be an object")
    location_set = options.get("location_set")
    if not isinstance(location_set, str) or location_set not in SLOT_LOCATION_SETS:
        _slot_fail(f"options.location_set must be one of {SLOT_LOCATION_SETS}")
    mode = options.get("item_pool_mode")
    if not isinstance(mode, str) or mode not in SLOT_ITEM_POOL_MODES:
        _slot_fail(f"options.item_pool_mode must be one of {SLOT_ITEM_POOL_MODES}")
    if mode not in catalog.item_pool_modes:
        _slot_fail("options.item_pool_mode is not a catalog item_pool_mode")
    return SlotAgreement(
        catalog_sha256=sha, world_version=world_version, location_set=location_set,
        item_pool_mode=mode,
        location_ids=_sorted_ids(sd["location_ids"], "location_ids", catalog.location_ap_ids),
        item_ids_in_pool=_sorted_ids(sd["item_ids_in_pool"], "item_ids_in_pool", catalog.item_ap_ids),
        vanilla_rewards=(options.get("vanilla_rewards")
                         if options.get("vanilla_rewards") in ("suppress", "keep") else ""),
        scan_upgrades="with_scan" if options.get("scan_upgrades") == "with_scan" else "in_pool",
    )
