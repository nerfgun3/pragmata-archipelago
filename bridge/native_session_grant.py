"""Session delivery: N sequential native item grants through one running Lua state.

Python counterpart of ``lua/delivery/item_delivery.lua``. For each receipt it builds a fresh single-use
coordinator on top of :mod:`bridge.native_grant_transport` (one delivery_id, one attempt_key, one sequence) and
runs claim -> publish -> wait -> validate -> record before moving to the next sequence. A timeout or any
non-clean disposition records the delivery ambiguous and halts the session: no retry, no later publication.

This module only publishes requests; the Lua runner holds its own gate. A ``delivered`` row is in-memory
evidence, not proof that the game saved it.
"""

from __future__ import annotations

import dataclasses
import json
import math
import os
import re
import time
from dataclasses import dataclass
from typing import Any, Callable, Optional

from .allocation_attempts import AttemptBinding
from .run_envelope import build_run_envelope, parse_run_envelope
from .grant_descriptors import (
    PublishCollision,
    exclusive_write_json,
    read_capped_json,
    FAMILY_PROVEN,
    GRANT_DESCRIPTOR,
    GrantDescriptor,
    GrantSchemaError,
    GRANT_FAMILIES,
    family_for_descriptor,
    grant_descriptor_for_item,
)
from .native_grant_transport import (
    NATIVE_DISPOSITION_AMBIGUOUS,
    NATIVE_DISPOSITION_DELIVERED_IN_MEMORY,
    SESSION_GRANT_PURPOSE,
    GrantAuthorizationError,
    GrantTransportError,
    GrantTransportMode,
    GrantTransportStateError,
    JournalTransportStore,
    NativeGrantAuthorization,
    NativeGrantResponse,
    NativeGrantTransportCoordinator,
    derive_grant_transport_key,
    native_disposition_for_response,
    prepare_recorded_receipt_grant,
)

__all__ = [
    "SESSION_GRANT_PURPOSE", "SESSION_HELLO_FILENAME", "SESSION_AUTH_FILENAME",
    "MAX_SESSION_SEQUENCE", "SESSION_STATUS_FILENAME", "SESSION_BOOTSTRAP_FILENAME",
    "READY_DEADLINE_SECONDS", "WEAPON_READY_DEADLINE_SECONDS",
    "session_request_filename", "session_response_filename",
    "SessionGrantAuthorization", "SessionDeliveryResult", "SessionGrantCoordinator",
    "FAMILY_KEY_ITEM", "FAMILY_PERK_UNLOCK", "SESSION_GRANT_FAMILIES", "KEY_ITEM_ALLOWLIST", "PERK_ALLOWLIST",
    "STORY_CRITICAL_REFUSED", "key_item_descriptor", "perk_unlock_descriptor", "descriptor_from_contract",
    "extended_descriptor_for_item", "session_descriptor_for_item", "session_family_for_descriptor",
    "FAMILY_WEAPON", "KIND_WEAPON", "FAMILY_MOD", "KIND_MOD", "MOD_AP_BASE", "MOD_ITEM_ID", "MOD_ALLOWLIST",
    "MOD_RESULTS", "MOD_DELIVERED_RESULTS", "mod_descriptor", "SHELTER_SCENES", "WEAPON_UNLOCK_RESULTS",
    "WEAPON_AP_BASE", "WEAPON_ALLOWLIST", "WEAPON_EXCLUDED", "WEAPON_RESULTS",
    "weapon_descriptor", "WEAPON_GADGET_IDS",
    "WEAPON_DELIVERED_RESULTS",
    "FAMILY_CAPACITY", "KIND_CAPACITY", "CAPACITY_AP_BASE", "CAPACITY_ITEMS", "CAPACITY_ALLOWLIST", "CAPACITY_RESULTS",
    "CAPACITY_DELIVERED_RESULTS", "capacity_descriptor",
]

# Extended grant kinds (same descriptor contract as the Lua session runner). The wire form is the 8-field
# GrantDescriptor; ap_item_id is self-describing, so the Lua side derives the descriptor itself:
#   inventory_key_item: KEY_ITEM_AP_BASE + inventory id, quantity 1, acquireInventoryItemMain
#   perk_unlock:        PERK_AP_BASE + perk id, quantity 1 (0 -> 1 _Unlock), unlockPerk(UInt32)
#   weapon_acquire:     WEAPON_AP_BASE + weapon id, quantity 1 (unit 0x80 0 -> 1). Gadget with a vacant slot:
#                       InventoryManager.acquireItem(AcquisitionItemInfo.generateNewWeapon(id), nil); otherwise
#                       WeaponManager.unlockWeapon(id) only. acquireWeaponItem is never called: its nil
#                       callback raises a null reference and crashes.
FAMILY_KEY_ITEM = "key_item"
FAMILY_PERK_UNLOCK = "perk_unlock"
KIND_KEY_ITEM = "inventory_key_item"
KIND_PERK_UNLOCK = "perk_unlock"
FAMILY_WEAPON = "weapon"
KIND_WEAPON = "weapon_acquire"
FAMILY_MOD = "mod"
KIND_MOD = "mod_acquire"
# capacity_item: CAPACITY_AP_BASE + source item id, quantity 1, via acquireInventoryItem(src, 1, nil). Unlike
# acquireInventoryItemMain it also runs the ItemConversion, which turns the source item into +1 level of a
# capacity perk (no max clamp) plus a destination item. The source quantity returns to 0, so the read-back is
# the perk _Level (exactly +1, else "unconfirmed" = ambiguous); the destination delta is only reported.
FAMILY_CAPACITY = "capacity"
KIND_CAPACITY = "capacity_item"
EXTENDED_FAMILIES = frozenset((FAMILY_KEY_ITEM, FAMILY_PERK_UNLOCK, FAMILY_WEAPON, FAMILY_MOD, FAMILY_CAPACITY))
SESSION_GRANT_FAMILIES = frozenset(GRANT_FAMILIES | EXTENDED_FAMILIES)
KEY_ITEM_AP_BASE = 1 << 46
PERK_AP_BASE = 1 << 47
WEAPON_AP_BASE = 1 << 48
MOD_AP_BASE = 1 << 49                 # MOD_AP_BASE + mod perk id (the item hash is always MOD_ITEM_ID)
MOD_ITEM_ID = 629542793
CAPACITY_AP_BASE = 1 << 50            # CAPACITY_AP_BASE + source item id
# Source item id -> (capacity perk selector id, destination item id, destination quantity): the
# app.ItemConversionUserData rows; mirrors CAPACITY_ITEMS in the Lua runner.
CAPACITY_ITEMS = {
    3940343410: (1908354787, 2870192522, 1),   # Cartridge Holder -> Repair Cartridge x1 + capacity perk
    1931569026: (1596387545, 644722379, 0),    # Storage Expander -> storage capacity perk (no item)
}
CAPACITY_ALLOWLIST = frozenset(CAPACITY_ITEMS)
CAPACITY_METHOD_NAME = "acquireInventoryItem"
CAPACITY_METHOD_PARAM_TYPES = ("System.UInt32", "System.Int32", "app.InventoryManager.AcquireItemOptions")
# acquired: the perk _Level read exactly before+1. unconfirmed: a fault after issuance, or no exact +1 in the
# post-check window (ambiguous, never delivered). capacity_unavailable: signature or level not verifiable, no
# call. already_present: redelivery guard for a receipt with an earlier DELIVERED row (e.g. re-issued after a
# load): the level is already >= that row's after_qty, so no call is made and it counts as delivered. This
# prefers under-delivery over a permanent double +1. First deliveries have no guard.
CAPACITY_RESULTS = frozenset(("acquired", "unconfirmed", "capacity_unavailable", "already_present"))
CAPACITY_DELIVERED_RESULTS = frozenset(("acquired",))
CAPACITY_FLOOR_ROLE = "capacity_floor"            # sidecar capacity_floor_<seq>.json, written before req_<seq>.json


def capacity_floor_filename(sequence: int) -> str:
    return f"capacity_floor_{int(sequence)}.json"


_AFTER_RE = re.compile(r"(?:^|; )after=(\d+)(?:;|$)")


def capacity_redelivery_floor(journal: Any, receipt_idx: int) -> Optional[int]:
    """Highest ``after_qty`` of an earlier DELIVERED row of this receipt, or None for a first delivery.

    Raises GrantTransportStateError if such a row has no readable level, so it is never re-issued without its guard.
    """
    rows = journal._conn.execute(  # noqa: SLF001 - read-only access to the journal connection
        "SELECT tr_detail FROM deliveries WHERE receipt_idx = ? AND state = 'delivered'",
        (int(receipt_idx),),
    ).fetchall()
    floor = None
    for row in rows:
        text = row["tr_detail"] if isinstance(row["tr_detail"], str) else ""
        m = _AFTER_RE.search(text.split(" | ")[0]) if "native_disposition=delivered_in_memory" in text else None
        if m is None:
            raise GrantTransportStateError(f"capacity redelivery guard: receipt {receipt_idx} has a DELIVERED row "
                                           "without a recorded post-delivery level; not re-issued")
        floor = max(floor or 0, int(m.group(1)))
    return floor
_EXT_SPAN = 1 << 32
RED_GATE_KEY = 2429803748
# Earth Memory gift hashes of the 15 AP Earth Memories (the story REM 1449550544 is vanilla, not an AP item).
REM_ITEM_IDS = frozenset((
    2817286685, 2716541145, 1591402201, 3929263919, 3084090558, 60698712, 1123299822,
    1966150077, 1951767408, 546576816, 3440652198, 3970737334, 1650242729, 3136906403, 1010019990))
# The 6 sim-unlock Training Data items (suppress mode, key_item grant).
TRAINING_DATA_IDS = frozenset((1942031930, 3090659029, 558265447, 3036423139, 1887847758, 3746788365))
KEY_ITEM_ALLOWLIST = frozenset(REM_ITEM_IDS | {RED_GATE_KEY} | TRAINING_DATA_IDS)
# Story-critical ids (Gen Chip, Shelter License Key): refused even if a server sends them.
STORY_CRITICAL_REFUSED = frozenset((594303752, 1802091743, 3549133694, 1764290202, 37185847, 3018310814))
# Lim Eraser, Cleanse, Deletion Protocol, Overdrive. Story Scan 2481915581 is not allowlisted
# (see bridge.grant_mapping.PERK_IDS).
STORY_ABILITY_PERKS = frozenset((3553535700, 4251594225, 3372994762, 1908363473))
ABILITY_PURCHASE_PERKS = frozenset((1189307844, 1379549660, 690202999, 2253119052, 4133191251,
                                    1147259676, 3345336964, 2544407042, 3575509088, 3735227779,
                                    2960685315))
HACKING_NODE_PERKS = frozenset((155565408, 3074270727, 3889127890, 1317660761, 1585667794,
                                4085891812, 911942583, 4063943238))
PERK_ALLOWLIST = frozenset(STORY_ABILITY_PERKS | ABILITY_PURCHASE_PERKS | HACKING_NODE_PERKS)
PERK_METHOD_NAME = "unlockPerk"
PERK_METHOD_PARAM_TYPES = ("System.UInt32",)
PERK_RESULTS = frozenset(("already_owned", "unlocked", "unconfirmed"))
# The 16 deliverable catalog weapons (the 17 catalog weapons minus WEAPON_EXCLUDED); mirrors WEAPONS /
# EXCLUDED_WEAPONS in the Lua runner.
WEAPON_EXCLUDED = {  # never delivered, whatever the catalog or server says
    3516715133: "unresolved weapon (no GUI name; not known to be an obtainable weapon)",
}
WEAPON_ALLOWLIST = frozenset((163051433, 494541585, 713657173, 775612873, 860467045, 1028629837,
                              1107688515, 1504483110, 2427932221, 2600790876, 2620883957, 2629333698,
                              3183340999, 3320209826, 3613536690, 4281100518))
# The 39 mod perk ids; mirrors the MODS table in lua/delivery/item_delivery.lua. They include the 11 Stamp
# Club cell reward mods (their reward id is the perk id).
MOD_ALLOWLIST = frozenset((
    3734386231, 4281630528, 222351683, 37602704, 1938336626, 2347484546, 1682595396, 1761034779, 3859450247,
    4157252743, 165076990, 1950198017, 1588745493, 3857238058, 2152001721, 2117905163, 3174905212, 118750749,
    1230148579, 2358530045, 3421969443, 1705037834, 964231482, 1142009978, 733229435, 2023588539, 4140706821,
    2331413654,
    203929731, 4131381329, 3141323042, 3830507477, 1860837313, 3694508579, 1079416751, 1964482894, 3957590275,
    2569583910, 1565446360))
MOD_METHOD_NAME = "acquirePerk"
MOD_METHOD_PARAM_TYPES = ("app.PerkItemInfo", "app.InventoryManager.AcquireItemOptions")
# mod_unavailable: PerkItemInfo factory or acquirePerk not verifiable, so no call. A fault after issuance, or a
# mod missing from the passive skill list afterwards, is "unconfirmed" = ambiguous (never delivered).
MOD_RESULTS = frozenset(("already_owned", "acquired", "unconfirmed", "mod_unavailable"))
MOD_DELIVERED_RESULTS = frozenset(("acquired",))
WEAPON_METHOD_NAME = "acquireWeaponItem"   # descriptor identity only (journal/catalog contract); never called
# The 2nd parameter is a typed callback, not System.Object.
WEAPON_METHOD_PARAM_TYPES = ("app.WeaponItemInfo", "System.Action`1<app.WeaponItemInfo>",
                             "app.InventoryManager.AcquireItemOptions")
# weapon_unavailable: argument construction or signature not verifiable, so no call.
# acquired: acquireItem returned cleanly and hasGadgetFromID went false -> true. unlocked_printable: no acquire
# call, only WeaponManager.unlockWeapon, isUnlockWeapon false -> true (equipped at the Tram Terminal). A fault in
# either call, or a clean acquireItem return with the weapon still absent, is "unconfirmed" = ambiguous (hard
# stop). The runner no longer emits acquired_partial; it is still accepted so older journals validate.
# acquired_not_slotted (plan "acquire_swap": gadget, all secondary slots full): the native swap menu was shown and
# declined (found bit 0x80 set, weapon not in a slot), then the runner unlocked it for the Tram Terminal. A
# swap-in reads plain "acquired"; no decision within the window is "unconfirmed".
WEAPON_RESULTS = frozenset(("already_owned", "acquired", "unlocked_printable", "acquired_partial", "unconfirmed",
                            "weapon_unavailable", "acquired_not_slotted"))
WEAPON_DELIVERED_RESULTS = frozenset(("acquired", "unlocked_printable", "acquired_partial", "acquired_not_slotted"))
WEAPON_SWAP_DECISION_SECONDS = 300.0   # mirrors the Lua wait for the player's swap-menu decision
# Gadget-class weapons: hasGadgetFromID is true after the vanilla acquire (secondary slots). Every other weapon
# (Pulse Carbine 1028629837, Grip Gun 775612873, any unknown category) is primary-like and unlock-only. Mirrors
# GADGET_WEAPONS in the Lua runner. If hasGadgetFromID never turns true the result is "unconfirmed" = ambiguous.
WEAPON_GADGET_IDS = frozenset((163051433, 713657173, 3183340999, 1107688515, 860467045, 2427932221,
                               494541585, 3613536690, 3320209826, 2620883957, 2600790876, 4281100518,
                               1504483110, 2629333698))
# Loadout unlock after a confirmed acquire (WeaponManager.unlockWeapon). Reported only: an unlock problem never
# makes the delivery ambiguous.
WEAPON_UNLOCK_RESULTS = frozenset(("unlocked", "already_unlocked", "unlock_unavailable", "unlock_unconfirmed",
                                   "unlock_faulted"))
# Scene hashes of the Shelter (st13_100): weapons wait for a longer unchanged scene there (Lua 20 s vs 5 s).
# The Lua runner is the authority; this only avoids publishing early.
SHELTER_SCENES = frozenset((3062156525,))


def key_item_descriptor(item_id: int) -> GrantDescriptor:
    if type(item_id) is not int or item_id in STORY_CRITICAL_REFUSED or item_id not in KEY_ITEM_ALLOWLIST:
        raise GrantSchemaError(f"key item {item_id!r} is not in the key-item allowlist")
    return dataclasses.replace(GRANT_DESCRIPTOR, ap_item_id=KEY_ITEM_AP_BASE + item_id,
                               inventory_resource_id=item_id, quantity=1)


def perk_unlock_descriptor(perk_id: int) -> GrantDescriptor:
    if type(perk_id) is not int or perk_id in STORY_CRITICAL_REFUSED or perk_id not in PERK_ALLOWLIST:
        raise GrantSchemaError(f"perk {perk_id!r} is not in the perk allowlist")
    return GrantDescriptor(
        ap_item_id=PERK_AP_BASE + perk_id, inventory_resource_id=perk_id, quantity=1,
        method_name=PERK_METHOD_NAME, method_param_types=PERK_METHOD_PARAM_TYPES,
        method_return_type="System.Void", options_proposal="none", options_tested=False)


def weapon_descriptor(weapon_id: int) -> GrantDescriptor:
    if type(weapon_id) is int and weapon_id in WEAPON_EXCLUDED:
        raise GrantSchemaError(f"weapon {weapon_id} is excluded from delivery: {WEAPON_EXCLUDED[weapon_id]}")
    if type(weapon_id) is not int or weapon_id not in WEAPON_ALLOWLIST:
        raise GrantSchemaError(f"weapon {weapon_id!r} is not in the weapon allowlist")
    return GrantDescriptor(
        ap_item_id=WEAPON_AP_BASE + weapon_id, inventory_resource_id=weapon_id, quantity=1,
        method_name=WEAPON_METHOD_NAME, method_param_types=WEAPON_METHOD_PARAM_TYPES,
        method_return_type="System.Void", options_proposal="nil", options_tested=False)


def mod_descriptor(perk_id: int) -> GrantDescriptor:
    if type(perk_id) is not int or perk_id not in MOD_ALLOWLIST:
        raise GrantSchemaError(f"mod {perk_id!r} is not in the mod allowlist")
    return GrantDescriptor(
        ap_item_id=MOD_AP_BASE + perk_id, inventory_resource_id=perk_id, quantity=1,
        method_name=MOD_METHOD_NAME, method_param_types=MOD_METHOD_PARAM_TYPES,
        method_return_type="app.PerkItemInfo", options_proposal="nil", options_tested=False)


def capacity_descriptor(item_id: int) -> GrantDescriptor:
    """capacity_item: acquireInventoryItem(src, 1, nil) (Main + ItemConversion) in the capacity band."""
    if type(item_id) is not int or item_id in STORY_CRITICAL_REFUSED or item_id not in CAPACITY_ALLOWLIST:
        raise GrantSchemaError(f"capacity item {item_id!r} is not in the capacity allowlist")
    return GrantDescriptor(
        ap_item_id=CAPACITY_AP_BASE + item_id, inventory_resource_id=item_id, quantity=1,
        method_name=CAPACITY_METHOD_NAME, method_param_types=CAPACITY_METHOD_PARAM_TYPES,
        method_return_type="System.Void", options_proposal="nil", options_tested=False)


def descriptor_from_contract(rec: Any) -> GrantDescriptor:
    """Strict shared-contract dict -> GrantDescriptor (extended kinds only; else GrantSchemaError)."""
    if not isinstance(rec, dict):
        raise GrantSchemaError("grant contract must be a dict")
    kind = rec.get("kind")
    if kind == KIND_KEY_ITEM:
        if set(rec) != {"kind", "item_id", "quantity", "family"} or rec["family"] != FAMILY_KEY_ITEM \
                or type(rec["quantity"]) is not int or rec["quantity"] != 1:
            raise GrantSchemaError("inventory_key_item contract must be {kind,item_id,quantity:1,family:key_item}")
        return key_item_descriptor(rec["item_id"])
    if kind == KIND_PERK_UNLOCK:
        if set(rec) != {"kind", "perk_id", "family"} or rec["family"] != FAMILY_PERK_UNLOCK:
            raise GrantSchemaError("perk_unlock contract must be {kind,perk_id,family:perk_unlock}")
        return perk_unlock_descriptor(rec["perk_id"])
    if kind == KIND_WEAPON:
        if set(rec) != {"kind", "weapon_id", "family"} or rec["family"] != FAMILY_WEAPON:
            raise GrantSchemaError("weapon_acquire contract must be {kind,weapon_id,family:weapon}")
        return weapon_descriptor(rec["weapon_id"])
    if kind == KIND_MOD:
        if set(rec) != {"kind", "perk_id", "family"} or rec["family"] != FAMILY_MOD:
            raise GrantSchemaError("mod_acquire contract must be {kind,perk_id,family:mod}")
        return mod_descriptor(rec["perk_id"])
    if kind == KIND_CAPACITY:
        if set(rec) != {"kind", "item_id", "family"} or rec["family"] != FAMILY_CAPACITY:
            raise GrantSchemaError("capacity_item contract must be {kind,item_id,family:capacity}")
        return capacity_descriptor(rec["item_id"])
    raise GrantSchemaError(f"unknown grant contract kind {kind!r}")


def extended_descriptor_for_item(item_id: Any) -> GrantDescriptor:
    """Decode a key-item / perk / weapon / mod / capacity band ap_item_id (GrantSchemaError otherwise)."""
    if type(item_id) is int and CAPACITY_AP_BASE <= item_id < CAPACITY_AP_BASE + _EXT_SPAN:
        return capacity_descriptor(item_id - CAPACITY_AP_BASE)
    if type(item_id) is int and MOD_AP_BASE <= item_id < MOD_AP_BASE + _EXT_SPAN:
        return mod_descriptor(item_id - MOD_AP_BASE)
    if type(item_id) is int and WEAPON_AP_BASE <= item_id < WEAPON_AP_BASE + _EXT_SPAN:
        return weapon_descriptor(item_id - WEAPON_AP_BASE)
    if type(item_id) is int and PERK_AP_BASE <= item_id < PERK_AP_BASE + _EXT_SPAN:
        return perk_unlock_descriptor(item_id - PERK_AP_BASE)
    if type(item_id) is int and KEY_ITEM_AP_BASE <= item_id < KEY_ITEM_AP_BASE + _EXT_SPAN:
        return key_item_descriptor(item_id - KEY_ITEM_AP_BASE)
    raise GrantSchemaError(f"{item_id!r} is not an extended-kind grant id")


def is_extended_item(item_id: Any) -> bool:
    return type(item_id) is int and (KEY_ITEM_AP_BASE <= item_id < KEY_ITEM_AP_BASE + _EXT_SPAN
                                     or PERK_AP_BASE <= item_id < PERK_AP_BASE + _EXT_SPAN
                                     or WEAPON_AP_BASE <= item_id < WEAPON_AP_BASE + _EXT_SPAN
                                     or MOD_AP_BASE <= item_id < MOD_AP_BASE + _EXT_SPAN
                                     or CAPACITY_AP_BASE <= item_id < CAPACITY_AP_BASE + _EXT_SPAN)


def is_capacity_item(item_id: Any) -> bool:
    return type(item_id) is int and CAPACITY_AP_BASE <= item_id < CAPACITY_AP_BASE + _EXT_SPAN


def session_descriptor_for_item(item_id: Any) -> GrantDescriptor:
    return extended_descriptor_for_item(item_id) if is_extended_item(item_id) else grant_descriptor_for_item(item_id)


def grant_kind_of(descriptor: GrantDescriptor) -> str:
    if descriptor.method_name == PERK_METHOD_NAME:
        return KIND_PERK_UNLOCK
    if descriptor.method_name == WEAPON_METHOD_NAME:
        return KIND_WEAPON
    if descriptor.method_name == MOD_METHOD_NAME:
        return KIND_MOD
    if descriptor.method_name == CAPACITY_METHOD_NAME:
        return KIND_CAPACITY
    return KIND_KEY_ITEM if is_extended_item(descriptor.ap_item_id) else "inventory_resource"


def session_family_for_descriptor(descriptor: GrantDescriptor) -> str:
    if is_extended_item(descriptor.ap_item_id):
        if extended_descriptor_for_item(descriptor.ap_item_id) != descriptor:
            raise GrantSchemaError("extended descriptor differs from its derived form")
        kind = grant_kind_of(descriptor)
        return {KIND_PERK_UNLOCK: FAMILY_PERK_UNLOCK, KIND_WEAPON: FAMILY_WEAPON, KIND_MOD: FAMILY_MOD,
                KIND_CAPACITY: FAMILY_CAPACITY}.get(kind, FAMILY_KEY_ITEM)
    return family_for_descriptor(descriptor)


def family_result_error(descriptor: GrantDescriptor, data: Any, clean: bool) -> Optional[str]:
    """Return an error for an inconsistent weapon/mod/capacity/perk result in a validated response, else None.

    Checked before the journal row is written, so an inconsistent response is recorded ambiguous.
    """
    data = data if isinstance(data, dict) else {}
    kind = grant_kind_of(descriptor)
    weapon_result, perk_result = data.get("weapon_result"), data.get("perk_result")
    mod_result = data.get("mod_result")
    if kind == KIND_MOD:
        if mod_result is not None and mod_result not in MOD_RESULTS:
            return "mod response carries an unknown mod_result"
        if clean and mod_result not in MOD_DELIVERED_RESULTS:
            return "mod delivery claimed without mod_result=acquired"
    elif mod_result is not None:
        return "mod_result on a non-mod response"
    capacity_result = data.get("capacity_result")
    if kind == KIND_CAPACITY:
        if capacity_result is not None and capacity_result not in CAPACITY_RESULTS:
            return "capacity response carries an unknown capacity_result"
        if clean and capacity_result not in CAPACITY_DELIVERED_RESULTS:
            return "capacity delivery claimed without capacity_result=acquired"
    elif capacity_result is not None:
        return "capacity_result on a non-capacity response"
    if kind == KIND_WEAPON:
        if weapon_result is not None and weapon_result not in WEAPON_RESULTS:
            return "weapon response carries an unknown weapon_result"
        if clean and weapon_result not in WEAPON_DELIVERED_RESULTS:
            return "weapon delivery claimed without weapon_result=acquired/acquired_partial"
        if weapon_result == "acquired_partial" and not clean:
            return "acquired_partial without a clean delivered response"
    elif weapon_result is not None:
        return "weapon_result on a non-weapon response"
    if kind == KIND_PERK_UNLOCK:
        if perk_result is not None and perk_result not in PERK_RESULTS:
            return "perk response carries an unknown perk_result"
        if clean and perk_result != "unlocked":
            return "perk delivery claimed without perk_result=unlocked"
    return None


SESSION_HELLO_FILENAME = "session_grant_hello.json"
SESSION_AUTH_FILENAME = "session_grant_auth.json"
SESSION_STATUS_FILENAME = "session_status.json"
SESSION_BOOTSTRAP_FILENAME = "session_grant_bootstrap.json"
# The limits below mirror the constants of the Lua runner.
READY_DEADLINE_SECONDS = 120.0           # per-request ready deadline
WEAPON_READY_DEADLINE_SECONDS = 300.0    # weapon_acquire deadline (settle and UI-quiet gates)
MAX_IDLE_SECONDS = 3600.0                # SESSION_MAX_SECONDS
MAX_SESSION_SEQUENCE = 1024              # MAX_SEQUENCE_HARD
_MAX_WINDOW_SECONDS = 3600.0             # AUTH_MAX_WINDOW_SECONDS
MAX_SESSION_HARD_SECONDS = 43200.0       # SESSION_HARD_MAX_SECONDS (12 h absolute ceiling)


def session_request_filename(sequence: int) -> str:
    return f"req_{int(sequence)}.json"


def session_response_filename(sequence: int) -> str:
    return f"resp_{int(sequence)}.json"


@dataclass(frozen=True)
class SessionGrantAuthorization:
    """Session-level bounded authorization, written once for the Lua runner, which latches it.

    Bound to the session nonce, the live run_token, a finite deadline and ``max_sequence``.
    """

    session_nonce: str
    run_token: str
    not_valid_after: float
    max_sequence: int
    authorizes_native: bool = True
    purpose: str = SESSION_GRANT_PURPOSE
    idle_timeout_seconds: Optional[float] = None   # None: the runner defaults to the session lifetime
    # Grant families the Lua runner may serve; it refuses (no native call) any request whose family is not listed.
    authorized_families: frozenset = frozenset((FAMILY_PROVEN,))

    def validate(self, *, now: Optional[float] = None) -> "SessionGrantAuthorization":
        if self.authorizes_native is not True:
            raise GrantAuthorizationError("session authorization must assert authorizes_native strict True")
        if self.purpose != SESSION_GRANT_PURPOSE:
            raise GrantAuthorizationError("session authorization purpose mismatch")
        for name in ("session_nonce", "run_token"):
            v = getattr(self, name)
            if isinstance(v, bool) or not isinstance(v, str) or not v:
                raise GrantAuthorizationError(f"{name} must be a non-empty string")
        if isinstance(self.max_sequence, bool) or not isinstance(self.max_sequence, int) \
                or not 1 <= self.max_sequence <= MAX_SESSION_SEQUENCE:
            raise GrantAuthorizationError(f"max_sequence must be an int in [1, {MAX_SESSION_SEQUENCE}]")
        nva = self.not_valid_after
        if isinstance(nva, bool) or not isinstance(nva, (int, float)) or not math.isfinite(nva):
            raise GrantAuthorizationError("not_valid_after must be a finite number")
        idle = self.idle_timeout_seconds
        if idle is not None and (isinstance(idle, bool) or not isinstance(idle, (int, float))
                                 or not math.isfinite(idle) or not 0 < idle <= MAX_IDLE_SECONDS):
            raise GrantAuthorizationError(
                f"idle_timeout_seconds must be a finite number in (0, {MAX_IDLE_SECONDS}]"
            )
        fams = self.authorized_families
        if not isinstance(fams, (frozenset, set, tuple, list)) or not fams \
                or any(type(f) is not str or f not in SESSION_GRANT_FAMILIES for f in fams):
            raise GrantAuthorizationError(
                f"authorized_families must be a non-empty subset of {sorted(SESSION_GRANT_FAMILIES)}"
            )
        current = time.time() if now is None else float(now)
        if not math.isfinite(current) or current > nva:
            raise GrantAuthorizationError("session authorization is expired or the clock is unknown")
        if nva - current > _MAX_WINDOW_SECONDS:
            raise GrantAuthorizationError("session authorization lifetime exceeds the bounded window")
        return self

    def to_record(self) -> dict[str, Any]:
        rec = {
            "authorizes_native": self.authorizes_native, "purpose": self.purpose,
            "session_nonce": self.session_nonce, "run_token": self.run_token,
            "not_valid_after": self.not_valid_after, "max_sequence": self.max_sequence,
        }
        if self.idle_timeout_seconds is not None:
            rec["idle_timeout_seconds"] = self.idle_timeout_seconds
        if tuple(sorted(self.authorized_families)) != (FAMILY_PROVEN,):
            rec["authorized_families"] = sorted(self.authorized_families)
        return rec


@dataclass(frozen=True)
class SessionDeliveryResult:
    sequence: int
    delivery_id: int
    attempt_key: str
    disposition: str            # a NATIVE_DISPOSITION_* string, or "timeout"
    clean: bool                 # True only for an exact in-memory delivery
    response: Optional[NativeGrantResponse]
    halted: bool
    weapon_unlock: Optional[str] = None  # WEAPON_UNLOCK_RESULTS (weapon deliveries only), informational
    weapon_partial: bool = False         # weapon_result == acquired_partial (delivered, 0x80 never set)
    refusal_class: Optional[str] = None  # REFUSAL_* for a validated no-call refusal, else None
    refusal_reason: Optional[str] = None # the response reason (bounded string), shown in status and run_log


REFUSAL_SESSION = "session"          # halts the session
REFUSAL_PER_REQUEST = "per_request"  # construction, family or readiness: this receipt failed, the session continues
_SESSION_REASON_MARKERS = (
    "session", "terminal", "nonce", "run token", "run_token", "sequence", "authoriz", "expired", "halt", "hello",
)
_PER_REQUEST_REASON_MARKERS = (
    "not verified", "unverified", "unavailable", "readiness deadline", "no native call", "unsupported",
    "not supported", "family", "signature", "construction",
)


def classify_no_call_refusal(reason: Optional[str]) -> str:
    """Session-level markers win; only a recognised per-request reason avoids the halt (unknown halts)."""
    low = (reason or "").lower()
    if any(m in low for m in _SESSION_REASON_MARKERS):
        return REFUSAL_SESSION
    if any(m in low for m in _PER_REQUEST_REASON_MARKERS):
        return REFUSAL_PER_REQUEST
    return REFUSAL_SESSION


class SessionHelloTimeout(GrantTransportStateError):
    """No Lua hello within the bounded wait. Nothing was published, so open() may be called again."""


class SessionGrantCoordinator:
    """One hello, one run_token, one session_nonce; N strictly sequential deliveries."""

    def __init__(
        self, directory: str, journal: Any, binding_template: AttemptBinding, *,
        session_label: str, session_nonce: str, max_sequence: int, not_valid_after: float,
        response_timeout: float = READY_DEADLINE_SECONDS + 30.0, poll_interval: float = 0.05,
        pump: Optional[Callable[[], None]] = None, idle_timeout_seconds: Optional[float] = None,
        hello_timeout: float = 5.0, authorized_families: frozenset = frozenset((FAMILY_PROVEN,)),
        descriptor_for_receipt: Optional[Callable[[Any], Any]] = None,
        lease_seconds: Optional[float] = None, max_session_seconds: float = MAX_SESSION_HARD_SECONDS,
    ) -> None:
        from .journal import Journal

        if not isinstance(journal, Journal):
            raise GrantTransportStateError("journal must be a bridge.journal.Journal")
        if not isinstance(directory, str) or not directory:
            raise GrantTransportStateError("directory must be a non-empty path string")
        if not isinstance(session_label, str) or not session_label:
            raise GrantTransportStateError("session_label must be a non-empty string")
        if not float(response_timeout) > READY_DEADLINE_SECONDS:
            raise GrantTransportStateError("response_timeout must exceed the runner's ready deadline")
        if lease_seconds is not None and (
                isinstance(lease_seconds, bool) or not isinstance(lease_seconds, (int, float))
                or not math.isfinite(lease_seconds) or not 0 < lease_seconds <= _MAX_WINDOW_SECONDS):
            raise GrantTransportStateError(f"lease_seconds must be a finite number in (0, {_MAX_WINDOW_SECONDS:g}]")
        if isinstance(max_session_seconds, bool) or not isinstance(max_session_seconds, (int, float)) \
                or not math.isfinite(max_session_seconds) or not 0 < max_session_seconds <= MAX_SESSION_HARD_SECONDS:
            raise GrantTransportStateError(
                f"max_session_seconds must be a finite number in (0, {MAX_SESSION_HARD_SECONDS:g}]"
            )
        self._lease_seconds = None if lease_seconds is None else float(lease_seconds)
        self._max_session_seconds = float(max_session_seconds)
        self._opened_wall: Optional[float] = None
        self._lease_stopped: Optional[str] = None       # why renewals ended (halt, terminal, ceiling, ...)
        self.lease_renewals = 0
        self._idle_timeout = idle_timeout_seconds
        self._families = frozenset(authorized_families)
        self._descriptor_for_receipt = descriptor_for_receipt or (lambda r: grant_descriptor_for_item(r.item_id))
        self._hello_timeout = float(hello_timeout)
        self._dir = directory
        self._journal = journal
        self._template = binding_template.validate()
        self._label = session_label
        self._session_nonce = session_nonce
        self._max_sequence = max_sequence
        self._not_valid_after = not_valid_after
        self._timeout = float(response_timeout)
        self._poll_interval = float(poll_interval)
        self._pump = pump
        self._hello = None
        self._live: Optional[AttemptBinding] = None
        self._auth: Optional[SessionGrantAuthorization] = None
        self._next_sequence = 1
        self._halted = False
        self._results: list[SessionDeliveryResult] = []

    # properties
    @property
    def halted(self) -> bool:
        return self._halted

    @property
    def next_sequence(self) -> int:
        return self._next_sequence

    @property
    def results(self) -> tuple:
        return tuple(self._results)

    @property
    def live_run_token(self) -> str:
        if self._live is None:
            raise GrantTransportStateError("session not opened")
        return self._live.run_token

    # open: read the hello, bind the live run token, write the session auth
    def open(self) -> SessionGrantAuthorization:
        from .run_envelope import RunnerHello

        if self._hello is not None:
            raise GrantTransportStateError("session already opened")
        boot_path = os.path.join(os.path.dirname(os.path.dirname(self._dir)), SESSION_BOOTSTRAP_FILENAME)
        try:
            boot = read_capped_json(boot_path)
            boot_mtime = os.stat(boot_path).st_mtime_ns
        except Exception as exc:  # noqa: BLE001
            raise GrantTransportStateError(f"session bootstrap unreadable; cannot establish freshness: {exc}") from exc
        if not isinstance(boot, dict) or boot.get("nonce") != os.path.basename(os.path.normpath(self._dir)):
            raise GrantTransportStateError("bootstrap nonce does not name this session directory")
        hello_path = os.path.join(self._dir, SESSION_HELLO_FILENAME)
        deadline = time.monotonic() + self._hello_timeout
        hello = None
        last: Optional[BaseException] = None
        while True:
            if self._pump is not None:
                self._pump()
            try:
                data = read_capped_json(hello_path)      # a torn or partial write raises or is None: retry
                if data is not None:
                    hello = RunnerHello.validate(data)
                    break
                last = GrantTransportStateError("no session hello present")
            except Exception as exc:  # noqa: BLE001
                last = exc
            if time.monotonic() >= deadline:
                raise SessionHelloTimeout(f"no valid session hello within the bounded wait: {last}") from last
            time.sleep(self._poll_interval)
        raw = hello.raw
        if raw.get("nonce") != boot.get("nonce") or raw.get("attempt_key") != boot.get("attempt_key"):
            raise GrantTransportStateError("hello does not echo this bootstrap (stale or foreign runner); refused")
        if os.stat(hello_path).st_mtime_ns < boot_mtime:
            raise GrantTransportStateError("hello predates the bootstrap (stale); refused")
        env = parse_run_envelope(self._template.run_token)
        if env is None or env["rid"] != hello.runner_id or env["bld"] != hello.build_id:
            raise GrantTransportStateError("binding template run_token does not name the announced runner/build")
        live_token = build_run_envelope(
            env["run"], hello.runner_id, hello.runner_token, hello.build_id)
        self._opened_wall = time.time()
        if self._lease_seconds is not None:               # the lease clock starts when the session opens
            self._not_valid_after = self._opened_wall + self._lease_seconds
        auth = SessionGrantAuthorization(
            session_nonce=self._session_nonce, run_token=live_token,
            not_valid_after=self._not_valid_after, max_sequence=self._max_sequence,
            idle_timeout_seconds=self._idle_timeout, authorized_families=self._families,
        ).validate()
        try:
            exclusive_write_json(self._dir, SESSION_AUTH_FILENAME, auth.to_record())
        except PublishCollision as exc:
            raise GrantTransportStateError("session authorization file already exists; not overwritten") from exc
        self._hello = hello
        self._live = dataclasses.replace(self._template, run_token=live_token)
        self._auth = auth
        return auth

    # lease renewal
    @property
    def lease_deadline(self) -> Optional[float]:
        return None if self._auth is None else self._auth.not_valid_after

    @property
    def lease_stopped(self) -> Optional[str]:
        return self._lease_stopped

    def renew_lease(self, *, now: Optional[float] = None) -> bool:
        """Atomically rewrite the session authorization with a later ``not_valid_after``.

        Returns True when a new deadline was published, False when renewals do not apply or have ended (the
        permanent cases set ``lease_stopped``). A transient write failure (e.g. the Lua side holds the file open)
        raises OSError; the caller retries later while the old lease keeps running down.
        """
        if self._lease_seconds is None or self._auth is None or self._opened_wall is None:
            return False
        if self._lease_stopped is not None:
            return False
        if self._halted:
            self._lease_stopped = "halted"
            return False
        st = self.read_status()
        if st is not None and (st.get("terminal") is True or st.get("halted") is True):
            self._lease_stopped = "runner_terminal_or_halted"
            return False
        t = time.time() if now is None else float(now)
        ceiling = self._opened_wall + self._max_session_seconds
        new_nva = min(t + self._lease_seconds, ceiling)
        if t >= ceiling or new_nva <= self._auth.not_valid_after:
            if t >= ceiling:
                self._lease_stopped = "max_session_seconds"
            return False
        new_auth = dataclasses.replace(self._auth, not_valid_after=new_nva).validate(now=t)
        target = os.path.join(self._dir, SESSION_AUTH_FILENAME)
        tmp = f"{target}.tmp-{os.getpid()}"
        try:
            with open(tmp, "w", encoding="utf-8") as handle:
                handle.write(json.dumps(new_auth.to_record(), sort_keys=True))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, target)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        self._auth = new_auth                       # per-request deadlines use the renewed lease
        self.lease_renewals += 1
        return True

    # status file, written by the Lua runner on halt or terminal state
    def read_status(self) -> Optional[dict]:
        """The runner's terminal status record, or None if absent or unreadable (unknown end)."""
        try:
            data = read_capped_json(os.path.join(self._dir, SESSION_STATUS_FILENAME))
        except Exception:  # noqa: BLE001
            return None
        return data if isinstance(data, dict) else None

    def end_state(self) -> str:
        """'clean_end' (terminal/halted with no unresolved call), 'unresolved_call', or 'unknown'."""
        st = self.read_status()
        if st is None:
            return "unknown"
        return "unresolved_call" if st.get("call_issued_unresolved") else "clean_end"

    # one delivery
    def _halt(self, *, ambiguous: bool) -> None:
        """Halt the session; ``ambiguous`` (unknown outcome) also marks unresolved INTENT rows ambiguous."""
        self._halted = True
        if ambiguous:
            self._journal.mark_unresolved_deliveries_ambiguous()

    def deliver_receipt(self, receipt_idx: int, *, operator_authorization_ref: str) -> SessionDeliveryResult:
        if self._hello is None or self._live is None or self._auth is None:
            raise GrantTransportStateError("open() the session first")
        if self._halted:
            raise GrantTransportStateError("session is halted; no further grants are published")
        if self._journal.has_blocking_ambiguous_delivery():
            self._halted = True
            raise GrantTransportStateError("an ambiguous delivery blocks the session")
        seq = self._next_sequence
        if seq > self._max_sequence:
            raise GrantTransportStateError("sequence exceeds the session's max_sequence")
        receipt = next((r for r in self._journal.iter_receipts() if r.index == receipt_idx), None)
        if receipt is None:
            raise GrantTransportStateError(f"receipt {receipt_idx} is not recorded")
        descriptor = self._descriptor_for_receipt(receipt)       # default: the "proven" family only
        if session_family_for_descriptor(descriptor) not in self._families:
            raise GrantTransportStateError("descriptor family is not authorized for this session")
        # Everything that can fail on shape or time is validated before the INTENT is recorded.
        cur_auth = self._auth                       # a renewal may swap self._auth concurrently
        cur_auth.validate()
        label = f"{self._label}|session={self._session_nonce}|delivery={seq}"
        key = derive_grant_transport_key(caller_label=label, binding=self._live, descriptor=descriptor)
        auth_deadline = min(cur_auth.not_valid_after, time.time() + _MAX_WINDOW_SECONDS)
        NativeGrantAuthorization(
            authorizes_native=True, purpose=SESSION_GRANT_PURPOSE,
            session_nonce=self._session_nonce, grant_delivery_id=0,
            run_token=self._live.run_token, attempt_key=key, sequence=seq,
            not_valid_after=auth_deadline)
        # Capacity redelivery guard, read before the INTENT: None means a first delivery (no sidecar).
        cap_floor = capacity_redelivery_floor(self._journal, receipt_idx) \
            if grant_kind_of(descriptor) == KIND_CAPACITY else None
        validated = prepare_recorded_receipt_grant(
            self._journal, receipt_idx=receipt_idx, attempt_binding=self._template,
            operator_authorization_ref=operator_authorization_ref)
        delivery_id = validated.delivery_id
        self._next_sequence = seq + 1                  # the sequence is consumed regardless of outcome
        try:
            if validated.binding.descriptor != descriptor:
                raise GrantTransportStateError("committed descriptor differs from the allowlist descriptor")
            if cap_floor is not None:                  # the Lua runner reads it before any capacity call of this seq
                exclusive_write_json(self._dir, capacity_floor_filename(seq), {
                    "role": CAPACITY_FLOOR_ROLE, "sequence": seq, "grant_delivery_id": delivery_id,
                    "perk_id": CAPACITY_ITEMS[descriptor.inventory_resource_id][0], "min_level": cap_floor})
            auth = NativeGrantAuthorization(
                authorizes_native=True, purpose=SESSION_GRANT_PURPOSE,
                session_nonce=self._session_nonce, grant_delivery_id=delivery_id,
                run_token=self._live.run_token, attempt_key=key, sequence=seq,
                not_valid_after=auth_deadline,
            )
            store = JournalTransportStore(
                self._journal, delivery_id=delivery_id, expected_attempt_key=key,
                native_requested=True, sequence=seq)
            coord = NativeGrantTransportCoordinator(
                self._dir, store, self._journal, label, self._live,
                session_nonce=self._session_nonce, mode=GrantTransportMode.ARMED_NATIVE,
                authorization=auth, descriptor=descriptor, purpose=SESSION_GRANT_PURPOSE,
                hello_filename=SESSION_HELLO_FILENAME,
                request_filename=session_request_filename(seq),
                response_filename=session_response_filename(seq))
            coord.baseline_existing_hello(None)
            coord.accept_fresh_hello(self._hello)
            coord.claim(chosen=True)
            coord.publish_request(seq, grant_delivery_id=delivery_id, native=True)
        except Exception:
            self._halt(ambiguous=True)                 # the INTENT exists; the outcome is unknown
            raise
        # Wait for resp_<seq>.json; the pump lets an in-process host poll.
        wait = self._timeout
        if grant_kind_of(descriptor) in (KIND_WEAPON, KIND_MOD):     # the Lua runner waits up to 300 s for these gates
            wait = max(
                wait,
                WEAPON_READY_DEADLINE_SECONDS
                + (WEAPON_SWAP_DECISION_SECONDS if grant_kind_of(descriptor) == KIND_WEAPON else 0.0)
                + 90.0,
            )
        deadline = time.monotonic() + wait
        data = None
        while True:
            if self._pump is not None:
                self._pump()
            try:
                data = read_capped_json(coord.response_path)
            except Exception:  # a torn or partial write: keep waiting within the deadline
                data = None
            if data is not None or time.monotonic() >= deadline:
                break
            time.sleep(self._poll_interval)
        if data is None:
            self._halt(ambiguous=True)
            result = SessionDeliveryResult(seq, delivery_id, key, "timeout", False, None, True)
            self._results.append(result)
            return result
        try:
            response = NativeGrantResponse.validate(data, purpose=SESSION_GRANT_PURPOSE)
            disposition, _ = native_disposition_for_response(response, coord.published_request)
            clean = disposition == NATIVE_DISPOSITION_DELIVERED_IN_MEMORY
            # Checked before the journal row is written: an inconsistent response (e.g. a delta claim without the
            # post-check verdict) leaves the INTENT unresolved, so the halt below records it ambiguous.
            ferr = family_result_error(descriptor, data, clean)
            if ferr is not None:
                raise GrantTransportStateError(ferr)
            coord.record_response_outcome(response)
        except Exception:
            self._halt(ambiguous=True)                 # invalid, unbound or inconsistent response: unknown outcome
            raise
        perk_result = data.get("perk_result") if isinstance(data, dict) else None
        weapon_result = data.get("weapon_result") if isinstance(data, dict) else None
        if grant_kind_of(descriptor) == KIND_WEAPON:
            if (weapon_result == "already_owned" and not clean and response.accepted
                    and response.call_issued is False and response.native_performed is False):
                result = SessionDeliveryResult(seq, delivery_id, key, "already_owned", True, response, False)
                self._results.append(result)
                return result
        if grant_kind_of(descriptor) == KIND_MOD:
            if (data.get("mod_result") == "already_owned" and not clean and response.accepted
                    and response.call_issued is False and response.native_performed is False):
                result = SessionDeliveryResult(seq, delivery_id, key, "already_owned", True, response, False)
                self._results.append(result)
                return result
        if grant_kind_of(descriptor) == KIND_CAPACITY and cap_floor is not None:
            if (data.get("capacity_result") == "already_present" and not clean and response.accepted
                    and response.call_issued is False and response.native_performed is False):
                # Redelivery guard: the level already holds this receipt's earlier delivery.
                result = SessionDeliveryResult(seq, delivery_id, key, "already_present", True, response, False)
                self._results.append(result)
                return result
        if grant_kind_of(descriptor) == KIND_PERK_UNLOCK:
            if (perk_result == "already_owned" and not clean and response.accepted
                    and response.call_issued is False and response.native_performed is False):
                # Owned before the call: no native call, counts as delivered.
                result = SessionDeliveryResult(seq, delivery_id, key, "already_owned", True, response, False)
                self._results.append(result)
                return result
        rclass = rreason = None
        if not clean:
            # A validated refusal proving no native call is recorded FAILED without journal-wide ambiguity; an
            # ambiguous row was already recorded by the coordinator.
            no_call = (response.accepted and response.call_issued is False
                       and response.native_performed is False
                       and disposition != NATIVE_DISPOSITION_AMBIGUOUS)
            if no_call:
                rreason = response.reason
                rclass = classify_no_call_refusal(rreason)
            if rclass != REFUSAL_PER_REQUEST:
                self._halt(ambiguous=False)
        unlock = data.get("weapon_unlock_result") if isinstance(data, dict) else None
        unlock = (unlock if clean and grant_kind_of(descriptor) == KIND_WEAPON
                  and unlock in WEAPON_UNLOCK_RESULTS else None)
        partial = bool(clean and grant_kind_of(descriptor) == KIND_WEAPON and weapon_result == "acquired_partial")
        result = SessionDeliveryResult(seq, delivery_id, key, disposition, clean, response, self._halted and not clean,
                                       unlock, partial, rclass, rreason)
        self._results.append(result)
        return result
