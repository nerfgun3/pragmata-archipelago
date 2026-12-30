"""Map a catalog AP item id to the native grant descriptor (catalog mode only).

An item maps to a descriptor only when the catalog marks it ``delivery.proven``; its ``legacy_v2_ap_code`` then
selects one of the two legacy descriptors (9900001 Lunafilament x100, 9900002 Upgrade Components x1) and the
catalog's resource and quantity must match it exactly, else :class:`GrantMappingRefused`. The journal receipt
mapper journals a proven item under its legacy id (the grant chain requires it) and every other item under its raw
id, except family items the session ceiling maps. A raw id in the legacy v2 band that is not a catalog item is refused.
"""

from __future__ import annotations

import hashlib
import json
from typing import Callable, Optional

from .catalog import Catalog, SlotAgreement
from .config import ITEM_ID_BASE, ITEM_ID_MAX
from .grant_descriptors import (
    FAMILY_AP_BASE,
    FAMILY_INVENTORY_RESOURCE,
    FAMILY_PROVEN,
    FAMILY_PROVEN_RESOURCE,
    FAMILY_RESOURCE_TABLE,
    GRANT_FAMILIES,
    SUPPORTED_GRANT_ITEM_IDS,
    GrantDescriptor,
    family_descriptor,
    GrantSchemaError,
    grant_descriptor_for_item,
)
from .native_session_grant import (
    CAPACITY_ALLOWLIST, MOD_ALLOWLIST, PERK_AP_BASE, descriptor_from_contract, perk_unlock_descriptor,
)

__all__ = [
    "GRANT_FAMILIES", "FAMILY_PROVEN", "FAMILY_PROVEN_RESOURCE", "FAMILY_INVENTORY_RESOURCE",
    "family_descriptor_for_catalog_item",
    "GrantMappingRefused", "descriptor_for_catalog_item", "journal_item_id_for_receipt",
    "receipt_item_id_mapper",
    "FAMILY_KEY_ITEM", "FAMILY_PERK_UNLOCK", "KEY_ITEM_IDS", "PERK_IDS", "REFUSED_INVENTORY_IDS",
    "grant_descriptor_dict_for_catalog_item", "extended_descriptor_for_catalog_item",
    "FAMILY_WEAPON", "WEAPON_IDS", "WEAPON_AP_BASE", "weapon_journal_item_id",
    "EXCLUDED_WEAPON_IDS", "DELIVERABLE_WEAPON_IDS", "FAMILY_MOD", "KIND_MOD", "MOD_PERK_IDS",
    "FAMILY_CAPACITY", "KIND_CAPACITY", "CAPACITY_ITEM_IDS",
]

# ---- Key-item and perk grants (shared descriptor contract) ----
FAMILY_KEY_ITEM = "key_item"
FAMILY_PERK_UNLOCK = "perk_unlock"
KIND_KEY_ITEM = "inventory_key_item"  # InventoryManager.acquireInventoryItemMain(uint, int, nil), quantity 1
KIND_PERK_UNLOCK = "perk_unlock"  # EnhanceManager.unlockPerk(System.UInt32)
# Story-critical inventory items: never granted, whatever the catalog or the server says.
REFUSED_INVENTORY_IDS = frozenset({594303752, 1802091743})  # Gen Chip, Shelter License Key
# The 15 AP Earth Memories (gift hashes). The story REM 'Globe' 1449550544 stays vanilla: the door needs it.
REM_INVENTORY_IDS = frozenset({
    2817286685, 2716541145, 1591402201, 3929263919, 3084090558, 60698712, 1123299822,
    1966150077, 1951767408, 546576816, 3440652198, 3970737334, 1650242729, 3136906403, 1010019990})
RED_GATE_KEY_ID = 2429803748
# The 6 sim-unlock Training Data items (suppress mode, key_item grant).
TRAINING_DATA_IDS = frozenset((1942031930, 3090659029, 558265447, 3036423139, 1887847758, 3746788365))
KEY_ITEM_IDS = REM_INVENTORY_IDS | {RED_GATE_KEY_ID} | TRAINING_DATA_IDS
ABILITY_PERK_IDS = frozenset({  # 4 story abilities + 11 ability_purchase perks
    3553535700, 4251594225, 3372994762, 1908363473,  # Lim Eraser, Cleanse, Deletion Protocol, Overdrive
    690202999, 1147259676, 1189307844, 1379549660, 2253119052, 2544407042, 2960685315, 3345336964,
    3575509088, 3735227779, 4133191251})
HACKING_NODE_PERK_IDS = frozenset({  # the 8 hacking nodes (Decode 1585667794)
    4085891812, 1317660761, 155565408, 3889127890, 3074270727, 911942583, 4063943238, 1585667794})
PERK_IDS = ABILITY_PERK_IDS | HACKING_NODE_PERK_IDS
# ---- Weapon items (kind weapon_acquire, family weapon; journal band 2**48 + weapon id) ----
FAMILY_WEAPON = "weapon"
# Delivered by the Lua session runner via InventoryManager.acquireWeaponItem(
# WeaponItemInfo{_ID, _RemainingBulletNum}, nil, nil), checking unit 0x80 before and after.
KIND_WEAPON = "weapon_acquire"
WEAPON_AP_BASE = 1 << 48  # above KEY_ITEM_AP_BASE (2**46) and PERK_AP_BASE (2**47)
WEAPON_IDS = frozenset({  # the 17 catalog weapon ids (StateManager unit hash = WeaponManager id)
    1028629837, 1107688515, 1504483110, 163051433, 2427932221, 2600790876, 2620883957, 2629333698, 3183340999,
    3320209826, 3516715133, 3613536690, 4281100518, 494541585, 713657173, 775612873, 860467045})
# Catalog weapons that are never delivered (refused when the weapon family is requested).
EXCLUDED_WEAPON_IDS = {3516715133: "unresolved weapon (no GUI name; not known to be an obtainable weapon)"}
DELIVERABLE_WEAPON_IDS = WEAPON_IDS - frozenset(EXCLUDED_WEAPON_IDS)
# ---- Mod items (kind mod_acquire, family mod, off by default; journal band 2**49 + mod perk id) ----
# Delivered by InventoryManager.acquirePerk(PerkItemInfo(629542793, perk), nil); enabled with --grant-families ...,mod.
FAMILY_MOD = "mod"
KIND_MOD = "mod_acquire"
MOD_PERK_IDS = MOD_ALLOWLIST  # the 39 mod perk ids
# ---- Capacity items (kind capacity_item, family capacity; journal band 2**50 + source item id) ----
# Cartridge Holder 3940343410 and Storage Expander 1931569026: acquireInventoryItemMain(src, 1, nil) converts the
# item and raises the capacity perk _Level by 1 (read back). Enabled with --grant-families ...,capacity.
FAMILY_CAPACITY = "capacity"
KIND_CAPACITY = "capacity_item"
CAPACITY_ITEM_IDS = CAPACITY_ALLOWLIST
EXTENDED_GRANT_FAMILIES = frozenset(
    (FAMILY_KEY_ITEM, FAMILY_PERK_UNLOCK, FAMILY_WEAPON, FAMILY_MOD, FAMILY_CAPACITY))
_GRANT_CACHE: dict = {}
# Per-gate Red Gate Key: delivered by the mod-side key sync, never a native descriptor.
KIND_RED_GATE_KEY = "red_gate_key"


class GrantMappingRefused(ValueError):
    """The catalog item has no proven native delivery path (or the catalog drifted)."""


def descriptor_for_catalog_item(
    catalog: Catalog, item_id: int, *, slot: Optional[SlotAgreement] = None,
) -> GrantDescriptor:
    """Return the legacy descriptor for a delivery-proven item, else refuse.

    With ``slot``, the item must also be in the slot's ``item_ids_in_pool``.
    """
    if not isinstance(catalog, Catalog):
        raise GrantMappingRefused("a loaded Catalog is required")
    if type(item_id) is not int:
        raise GrantMappingRefused(f"item id must be an int, got {type(item_id).__name__}")
    item = catalog.item_by_ap_id(item_id)
    if item is None:
        raise GrantMappingRefused(f"item {item_id} is not in the catalog")
    if slot is not None and item_id not in slot.item_ids_in_pool:
        raise GrantMappingRefused(f"item {item_id} is not in this slot's item pool")
    if not item.delivery_proven:
        raise GrantMappingRefused(f"item {item_id} ({item.name}) is not delivery-proven")
    legacy = item.legacy_v2_ap_code
    if legacy not in SUPPORTED_GRANT_ITEM_IDS:
        raise GrantMappingRefused(f"item {item_id}: legacy code {legacy!r} has no descriptor")
    try:
        descriptor = grant_descriptor_for_item(legacy)
    except GrantSchemaError as exc:
        raise GrantMappingRefused(str(exc)) from None
    if (descriptor.inventory_resource_id != item.inventory_resource
            or descriptor.quantity != item.quantity):
        raise GrantMappingRefused(
            f"item {item_id}: catalog resource/quantity differ from descriptor {legacy}")
    return descriptor


def family_descriptor_for_catalog_item(
    catalog: Catalog, item_id: int, families: frozenset = frozenset((FAMILY_PROVEN,)),
    *, slot: Optional[SlotAgreement] = None,
) -> Optional[GrantDescriptor]:
    """Descriptor for ``item_id`` if it falls in one of the authorized ``families``, else None.

    ``proven``: the delivery-proven item. ``proven_resource`` / ``inventory_resource``: any catalog item whose
    native resource is in that family's bounded table and whose quantity is within [1, max]. Other items,
    over-max quantities and unauthorized families return None. The other families go through
    :func:`extended_descriptor_for_catalog_item`.
    """
    if not isinstance(families, (frozenset, set)) or not families <= GRANT_FAMILIES | EXTENDED_GRANT_FAMILIES:
        raise GrantMappingRefused("families must be a subset of the resource and extended grant families")
    if not isinstance(catalog, Catalog) or type(item_id) is not int:
        return None
    item = catalog.item_by_ap_id(item_id)
    if item is None or (slot is not None and item_id not in slot.item_ids_in_pool):
        return None
    if FAMILY_PROVEN in families and item.delivery_proven:
        try:
            return descriptor_for_catalog_item(catalog, item_id, slot=slot)
        except GrantMappingRefused:
            pass
    if families & EXTENDED_GRANT_FAMILIES:
        extended = extended_descriptor_for_catalog_item(catalog, item_id, families, slot=slot)
        if extended is not None:
            return extended
    entry = FAMILY_RESOURCE_TABLE.get(item.inventory_resource)
    if entry is None or entry[0] not in families or entry[0] == FAMILY_PROVEN:
        return None
    try:
        return family_descriptor(item.inventory_resource, item.quantity)
    except GrantSchemaError:
        return None


def journal_item_id_for_receipt(catalog: Catalog, item_id: int) -> int:
    """The item id to journal for one received item.

    A proven item maps to its legacy descriptor id. Any other id is unchanged, except a raw id in the legacy v2
    band or the synthetic family band (>= FAMILY_AP_BASE) that is not a catalog item: that raises
    :class:`GrantMappingRefused`, so a server-sent synthetic id never reaches the Journal as deliverable.
    """
    if type(item_id) is not int:
        raise GrantMappingRefused(f"item id must be an int, got {type(item_id).__name__}")
    try:
        return descriptor_for_catalog_item(catalog, item_id).ap_item_id
    except GrantMappingRefused:
        if ITEM_ID_BASE <= item_id <= ITEM_ID_MAX:
            raise GrantMappingRefused(
                f"raw item {item_id} is in the legacy v2 band but not a catalog item") from None
        if item_id >= FAMILY_AP_BASE and catalog.item_by_ap_id(item_id) is None:
            raise GrantMappingRefused(
                f"raw item {item_id} is in the synthetic family band but not a catalog item") from None
        return item_id


def receipt_item_id_mapper(catalog: Catalog) -> Callable[[int], int]:
    """The ``APConnection(receipt_item_id=...)`` callable for catalog mode."""
    if not isinstance(catalog, Catalog):
        raise GrantMappingRefused("a loaded Catalog is required")
    return lambda item_id: journal_item_id_for_receipt(catalog, item_id)


def _catalog_grants(catalog: Catalog) -> dict:
    """{ap id: delivery.grant} from the catalog file, re-read and pinned to ``catalog.sha256``."""
    key = (catalog.source_path, catalog.sha256)
    cached = _GRANT_CACHE.get(key)
    if cached is not None:
        return cached
    try:
        with open(catalog.source_path, "rb") as fh:
            raw = fh.read()
    except OSError as exc:
        raise GrantMappingRefused(f"catalog file unreadable: {exc}") from None
    if hashlib.sha256(raw).hexdigest() != catalog.sha256:
        raise GrantMappingRefused("catalog file changed since it was loaded (sha256 mismatch)")
    grants = {}
    for row in json.loads(raw.decode("utf-8")).get("items") or []:
        grant = (row.get("delivery") or {}).get("grant") if isinstance(row, dict) else None
        if grant is not None:
            grants[row.get("ap_code")] = grant
    _GRANT_CACHE.clear()
    _GRANT_CACHE[key] = grants
    return grants


def checked_grant(grant: object, item_id: int) -> dict:
    """The contract shape of one catalog grant descriptor, or GrantMappingRefused."""
    plain = lambda v: type(v) is int and 0 <= v <= 0xFFFFFFFF
    if not isinstance(grant, dict):
        raise GrantMappingRefused(f"item {item_id}: grant descriptor must be an object")
    kind = grant.get("kind")
    if kind == KIND_KEY_ITEM:
        if set(grant) != {"kind", "item_id", "quantity", "family"} or grant["family"] != FAMILY_KEY_ITEM \
                or not plain(grant["item_id"]) or grant["quantity"] != 1 or type(grant["quantity"]) is not int:
            raise GrantMappingRefused(f"item {item_id}: malformed {KIND_KEY_ITEM} descriptor")
        if grant["item_id"] in REFUSED_INVENTORY_IDS:
            raise GrantMappingRefused(f"item {item_id}: inventory {grant['item_id']} is story-critical, never granted")
        if grant["item_id"] not in KEY_ITEM_IDS:
            raise GrantMappingRefused(f"item {item_id}: inventory {grant['item_id']} is not an allowlisted key item")
    elif kind == KIND_PERK_UNLOCK:
        if set(grant) != {"kind", "perk_id", "family"} or grant["family"] != FAMILY_PERK_UNLOCK \
                or not plain(grant["perk_id"]):
            raise GrantMappingRefused(f"item {item_id}: malformed {KIND_PERK_UNLOCK} descriptor")
        if grant["perk_id"] not in PERK_IDS:
            raise GrantMappingRefused(f"item {item_id}: perk {grant['perk_id']} is not allowlisted")
    elif kind == KIND_WEAPON:
        if set(grant) != {"kind", "weapon_id", "family"} or grant["family"] != FAMILY_WEAPON \
                or not plain(grant["weapon_id"]):
            raise GrantMappingRefused(f"item {item_id}: malformed {KIND_WEAPON} descriptor")
        if grant["weapon_id"] not in WEAPON_IDS:
            raise GrantMappingRefused(f"item {item_id}: weapon {grant['weapon_id']} is not allowlisted")
    elif kind == KIND_MOD:
        if set(grant) != {"kind", "perk_id", "family"} or grant["family"] != FAMILY_MOD \
                or not plain(grant["perk_id"]):
            raise GrantMappingRefused(f"item {item_id}: malformed {KIND_MOD} descriptor")
        if grant["perk_id"] not in MOD_PERK_IDS:
            raise GrantMappingRefused(f"item {item_id}: mod {grant['perk_id']} is not allowlisted")
    elif kind == KIND_CAPACITY:
        if set(grant) != {"kind", "item_id", "family"} or grant["family"] != FAMILY_CAPACITY \
                or not plain(grant["item_id"]):
            raise GrantMappingRefused(f"item {item_id}: malformed {KIND_CAPACITY} descriptor")
        if grant["item_id"] in REFUSED_INVENTORY_IDS:
            raise GrantMappingRefused(f"item {item_id}: inventory {grant['item_id']} is story-critical, never granted")
        if grant["item_id"] not in CAPACITY_ITEM_IDS:
            raise GrantMappingRefused(f"item {item_id}: capacity item {grant['item_id']} is not allowlisted")
    else:
        raise GrantMappingRefused(f"item {item_id}: unknown grant kind {kind!r}")
    return dict(grant)


def weapon_journal_item_id(weapon_id: int) -> int:
    """Journal band id of a weapon_acquire delivery: ``2**48 + weapon id`` (deliverable weapon ids only)."""
    if type(weapon_id) is int and weapon_id in EXCLUDED_WEAPON_IDS:
        raise GrantMappingRefused(f"weapon {weapon_id} is excluded from delivery: {EXCLUDED_WEAPON_IDS[weapon_id]}")
    if type(weapon_id) is not int or weapon_id not in DELIVERABLE_WEAPON_IDS:
        raise GrantMappingRefused(f"weapon {weapon_id!r} is not allowlisted")
    return WEAPON_AP_BASE + weapon_id


def grant_descriptor_dict_for_catalog_item(
    catalog: Catalog, item_id: int, families: frozenset, *, slot: Optional[SlotAgreement] = None,
) -> Optional[dict]:
    """The catalog grant descriptor dict of ``item_id`` when its family is authorized, else None.

    Kinds: ``inventory_key_item``, ``perk_unlock``, ``weapon_acquire``, ``mod_acquire`` and ``capacity_item``
    (see ``checked_grant`` for the exact shapes). Items without a grant, outside the slot pool or in an
    unauthorized family return None. A malformed, non-allowlisted, story-critical or excluded-weapon descriptor
    raises :class:`GrantMappingRefused`.
    """
    if not isinstance(families, (frozenset, set)) or not families <= GRANT_FAMILIES | EXTENDED_GRANT_FAMILIES:
        raise GrantMappingRefused("families must be a subset of the resource and extended grant families")
    if not isinstance(catalog, Catalog) or type(item_id) is not int:
        return None
    if catalog.item_by_ap_id(item_id) is None or (slot is not None and item_id not in slot.item_ids_in_pool):
        return None
    grant = _catalog_grants(catalog).get(item_id)
    if grant is None:
        return None
    if isinstance(grant, dict) and grant.get("kind") == KIND_RED_GATE_KEY:
        # No native grant: the runner journals it and red_gate_sync.lua hands out the generic key.
        return None
    checked = checked_grant(grant, item_id)
    if checked["family"] not in families:
        return None
    if checked["kind"] == KIND_WEAPON and checked["weapon_id"] in EXCLUDED_WEAPON_IDS:
        raise GrantMappingRefused(f"item {item_id}: weapon {checked['weapon_id']} is excluded from delivery: "
                                  f"{EXCLUDED_WEAPON_IDS[checked['weapon_id']]}")
    return checked


def extended_descriptor_for_catalog_item(
    catalog: Catalog, item_id: int, families: frozenset, *, slot: Optional[SlotAgreement] = None,
) -> Optional[GrantDescriptor]:
    """The session GrantDescriptor of a key-item or perk item, else None (fail closed, never raises).

    Built from the catalog grant dict (:func:`grant_descriptor_dict_for_catalog_item`, slot pool and family
    checked there) via :func:`bridge.native_session_grant.descriptor_from_contract`.
    """
    try:
        grant = grant_descriptor_dict_for_catalog_item(catalog, item_id, frozenset(families), slot=slot)
        return None if grant is None else descriptor_from_contract(grant)
    except (GrantMappingRefused, GrantSchemaError):
        return None

# ---- Weapon-rack suppression placeholder (off by default) ----
# A suppressed rack take delivers a Lunafilament placeholder keyed to the check location: a synthetic journal
# receipt at index RACK_PLACEHOLDER_IDX_BASE + location_id (never collides with server indices).
RACK_PLACEHOLDER_IDX_BASE = 1 << 40
RACK_PLACEHOLDER_RESOURCE = 2227368435  # Lunafilament
RACK_PLACEHOLDER_DEFAULT_QTY = 100


def rack_placeholder_receipt_index(location_id: int) -> int:
    if type(location_id) is not int or not 0 < location_id < RACK_PLACEHOLDER_IDX_BASE:
        raise GrantMappingRefused(f"bad rack placeholder location id {location_id!r}")
    return RACK_PLACEHOLDER_IDX_BASE + location_id


def rack_placeholder_item_id(quantity: int = RACK_PLACEHOLDER_DEFAULT_QTY) -> int:
    """Journal item id (family band) of the Lunafilament placeholder; refuses an out-of-bounds amount."""
    try:
        return family_descriptor(RACK_PLACEHOLDER_RESOURCE, quantity).ap_item_id
    except GrantSchemaError as exc:
        raise GrantMappingRefused(str(exc)) from None


def rack_placeholder_descriptor(receipt_index: int, item_id: int, location_id: int):
    """The Luna descriptor of a synthetic rack placeholder receipt, else None (fail closed)."""
    try:
        if (type(receipt_index) is not int or type(location_id) is not int
                or receipt_index != rack_placeholder_receipt_index(location_id)):
            return None
        d = grant_descriptor_for_item(item_id)
        if d.inventory_resource_id != RACK_PLACEHOLDER_RESOURCE or d.ap_item_id != item_id:
            return None
        return d
    except (GrantMappingRefused, GrantSchemaError):
        return None


# ---- Scan upgrades (option scan_upgrades=with_scan) ----
# Object Scan and Bot Scan are not pooled; once the player owns the story Scan the runner records one synthetic
# perk_unlock receipt per perk: journal index SCAN_UPGRADE_IDX_BASE + perk id (above the rack band, below any
# server index), item id PERK_AP_BASE + perk, location 0, sender 0.
SCAN_STORY_PERK_ID = 2481915581  # the story ability Scan (stays vanilla)
SCAN_UPGRADE_PERK_NAMES = {2544407042: "Object Scan", 2960685315: "Bot Scan"}
SCAN_UPGRADE_IDX_BASE = 1 << 41


def scan_upgrade_receipt_index(perk_id: int) -> int:
    if type(perk_id) is not int or perk_id not in SCAN_UPGRADE_PERK_NAMES:
        raise GrantMappingRefused(f"not a scan upgrade perk: {perk_id!r}")
    return SCAN_UPGRADE_IDX_BASE + perk_id


def scan_upgrade_item_id(perk_id: int) -> int:
    scan_upgrade_receipt_index(perk_id)
    return PERK_AP_BASE + perk_id


def scan_upgrade_perk_of_receipt(receipt_index: int, item_id: int, location_id: int):
    """The perk id of a synthetic scan-upgrade receipt (exact index, item and location scheme), else None."""
    if type(receipt_index) is not int or type(item_id) is not int or location_id != 0:
        return None
    perk = receipt_index - SCAN_UPGRADE_IDX_BASE
    if perk not in SCAN_UPGRADE_PERK_NAMES or item_id != PERK_AP_BASE + perk:
        return None
    return perk


def scan_upgrade_descriptor(receipt_index: int, item_id: int, location_id: int):
    """The perk_unlock descriptor of a synthetic scan-upgrade receipt, else None (fail closed)."""
    perk = scan_upgrade_perk_of_receipt(receipt_index, item_id, location_id)
    if perk is None:
        return None
    try:
        d = perk_unlock_descriptor(perk)
        return d if d.ap_item_id == item_id else None
    except GrantSchemaError:
        return None
