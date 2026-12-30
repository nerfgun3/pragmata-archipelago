"""Pure catalog loading, validation and pool logic for the "PRAGMATA" world.

Stdlib only, no relative imports and no AP core imports: the catalog build and ``tests/test_world.py`` load this
file by path. ``world.py`` is the only AP-facing module.

The catalog (``pragmata.catalog/3``) is bundled as ``catalog.json``; the catalog build records its SHA-256 in
``catalog_manifest.json``. Resources are read through the module loader (``__loader__.get_data``) so the package also
works from inside an ``.apworld`` zip, where ``__file__`` is a virtual path. Ids are the catalog ap_codes.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections import namedtuple
from functools import lru_cache
from typing import Any, Iterable

GAME = "PRAGMATA"
CATALOG_SCHEMA = "pragmata.catalog/3"
SLOT_SCHEMA = "pragmata.slot/3"
MANIFEST_SCHEMA = "pragmata.world-catalog-manifest/1"
PROTOCOL_VERSION = 1
MAX_AP_ID = 2**53 - 1

CATALOG_FILE = "catalog.json"
MANIFEST_FILE = "catalog_manifest.json"
WORLD_MANIFEST_FILE = "archipelago.json"

ORIGIN_REGION = "Menu"
GOAL_LOCATION = "Defeat Abiosis"  # goal: clearing chapter chp_m070
GOAL_ITEM = "Victory"

# Option keys, in Choice value order (index == option value). options.py mirrors these.
LOCATION_SETS = ("detectable_now", "default_enabled", "all")
ITEM_POOL_MODES = ("proven_delivery_only", "vanilla_shuffle", "proven_resources", "proven_plus_keys_perks",
                   "proven_plus_keys_perks_weapons", "proven_plus_keys_perks_weapons_inventory",
                   "proven_plus_keys_perks_weapons_inventory_mods", "proven_broad")
SCAN_UPGRADE_PERK_IDS = (2544407042, 2960685315)  # Ability: Object Scan, Ability: Bot Scan (printer scan abilities)
VANILLA_MODES = ("suppress", "keep")  # option values in order (suppress is the default, keep is developer-only)
GRANT_MODE = "proven_plus_keys_perks"  # proven_resources + REM / Red Gate Key / perk / node grant items
WEAPON_GRANT_MODE = "proven_plus_keys_perks_weapons"  # GRANT_MODE + the weapon_acquire grant items
INVENTORY_GRANT_MODE = "proven_plus_keys_perks_weapons_inventory"  # WEAPON_GRANT_MODE + Cabin Coin / Pure Lunum
# INVENTORY_GRANT_MODE + 3 mod_acquire items (test-only)
MOD_GRANT_MODE = "proven_plus_keys_perks_weapons_inventory_mods"
BROAD_GRANT_MODE = "proven_broad"  # MOD_GRANT_MODE minus primary weapons (the default)
GRANT_MODES = (GRANT_MODE, WEAPON_GRANT_MODE, INVENTORY_GRANT_MODE, MOD_GRANT_MODE, BROAD_GRANT_MODE)
PER_GATE_MODEL = "per_gate_v1"  # catalog red_gate.model: one key item per Red Gate
CLASSIFICATIONS = frozenset({"filler", "useful", "progression", "trap"})
# StateManager unit first-acquire bit (== bridge.delivery_echo.UNIT_FIRST_ACQUIRE_MASK): a state_unit_bit row on a
# deliverable item's own hash with this mask is set by the delivery itself (see grant_echo_location_ids).
UNIT_FIRST_ACQUIRE_MASK = 0x80

# Developer-only test placement (options test_placement_items / test_placement_regions): location types whose
# detection is reliable (StageItem got-state boxes / containers / Mini Cabin props, data-log state units, released
# hatch checkpoints). Excluded: pickup (x1 Lunafilament drift), chapter_clear, story_ability, archive_entry, *_level,
# training_*. A candidate must also be detectable_now (container / box acquisition_hook rows are).
TEST_PLACEMENT_TYPES = frozenset({"box", "container", "data_log", "escape_hatch", "stage_item_prop"})
TEST_PLACEMENT_DEFAULT_REGIONS = ("st12", "st13", "st14")  # prologue + Sector 1

# location_name_groups (passive; used only when a YAML references a group): catalog region -> readable
# group name (sector names from the catalog build's scene area list)
REGION_GROUPS = {
    "cabin_or_story": "Shelter", "st12": "Intro", "st13": "Intro", "st14": "Sector 1 - Solar Power Plant",
    "st20": "Sector 2 - Mass Production Array", "st20_block05": "Sector 2 - Mass Production Array",
    "st20_post_creator": "Sector 2 - Mass Production Array", "st30": "Sector 3 - Terra Dome",
    "st40": "Sector 4 - Lunum Mines", "st50": "Sector 5 - Experimental Pragmatics", "st60": "Sector 6 - Central Port",
    "story_final": "Final", "st72": "Hidden Chamber", "st80": "Training Simulator", "unknown_stage": "Unknown Stage",
}
TYPE_GROUPS = {
    "Treasure Boxes": lambda loc: loc["type"] == "box",
    "Data Logs": lambda loc: loc["type"] == "data_log",
    "Stamp Club": lambda loc: loc["type"] in ("stamp_cell", "stamp_bingo"),
    "Training Sims": lambda loc: loc["type"] in ("training_sim", "training_objective"),
    "Weapon Acquisitions": lambda loc: loc["type"] == "weapon",
    "Escape Hatches": lambda loc: loc["type"] == "escape_hatch",
    "Earth Memories": lambda loc: (loc["type"] == "story_rem_pickup"
                                   or str((loc.get("kind") or {}).get("label", "")).startswith("Earth Memory")),
    "Hand-ins": lambda loc: loc["type"] == "shelter_event" and "Hand-in" in loc["name"],
}


def location_groups(catalog: dict) -> dict:
    """{group name: set of AP location names}: one group per sector/area (catalog region) plus the type groups."""
    groups: dict = {}
    for loc in catalog["locations"]:
        name = ap_name(loc)
        group = REGION_GROUPS.get(loc["region"])
        if group:
            groups.setdefault(group, set()).add(name)
        for gname, pred in TYPE_GROUPS.items():
            if pred(loc):
                groups.setdefault(gname, set()).add(name)
    return groups


SLOT_DATA_KEYS = frozenset({
    "schema", "catalog_sha256", "protocol_version", "world_version", "options",
    "location_ids", "item_ids_in_pool", "auto_client_goal",
})

_HERE = os.path.dirname(os.path.abspath(__file__))

Bundle = namedtuple("Bundle", "catalog sha256 world_version manifest")


class CatalogError(ValueError):
    """The bundled catalog (or its manifest) is unusable for generation."""


def _is_id(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= MAX_AP_ID


def ap_name(entry: dict) -> str:
    """The Archipelago-visible name of a catalog location / item: ``ap_name``, else the internal ``name``."""
    return entry.get("ap_name") or entry["name"]


def item_ap_names(catalog: dict) -> dict:
    """{internal item name: AP item name}; logic_suppress requires / counts and tooling use the internal names."""
    return {item["name"]: ap_name(item) for item in catalog["items"]}


def _named_entries(catalog: dict, key: str) -> list:
    entries = catalog.get(key)
    if not isinstance(entries, list) or not entries:
        raise CatalogError(f"catalog {key!r} must be a non-empty list")
    names: set = set()
    for idx, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise CatalogError(f"catalog {key}[{idx}] must be an object")
        name = entry.get("name")
        if not isinstance(name, str) or not name:
            raise CatalogError(f"catalog {key}[{idx}]: 'name' must be a non-empty string")
        if name in names:
            raise CatalogError(f"catalog {key}[{idx}]: duplicate name {name!r}")
        names.add(name)
    ap_names: set = set()
    for idx, entry in enumerate(entries):
        if "ap_name" in entry:
            shown = entry["ap_name"]
            if not isinstance(shown, str) or not shown or shown in ap_names:
                raise CatalogError(f"catalog {key}[{idx}]: 'ap_name' {shown!r} must be a unique non-empty string")
            ap_names.add(shown)
    return entries


def validate_catalog(catalog: Any) -> dict:
    """Check what generation relies on; return the catalog unchanged. Unknown fields are allowed."""
    if not isinstance(catalog, dict):
        raise CatalogError("catalog top level must be a JSON object")
    if catalog.get("schema") != CATALOG_SCHEMA:
        raise CatalogError(f"catalog schema {catalog.get('schema')!r} != {CATALOG_SCHEMA!r}")

    region_names = {entry["name"] for entry in _named_entries(catalog, "regions")}
    items = _named_entries(catalog, "items")
    locations = _named_entries(catalog, "locations")

    seen_ids: dict = {}

    def claim(where: str, ap_code: Any) -> None:
        if not _is_id(ap_code):
            raise CatalogError(f"{where}: ap_code {ap_code!r} must be an integer in [1, 2**53-1]")
        if ap_code in seen_ids:
            raise CatalogError(f"{where}: ap_code {ap_code} duplicates {seen_ids[ap_code]}")
        seen_ids[ap_code] = where

    proven_by_id: dict = {}
    for idx, item in enumerate(items):
        where = f"items[{idx}] {item['name']!r}"
        claim(where, item.get("ap_code"))
        classification = item.get("classification")
        if not isinstance(classification, str) or classification not in CLASSIFICATIONS:
            raise CatalogError(f"{where}: classification {classification!r} not in {sorted(CLASSIFICATIONS)}")
        delivery = item.get("delivery")
        if not isinstance(delivery, dict) or not isinstance(delivery.get("proven"), bool):
            raise CatalogError(f"{where}: 'delivery.proven' must be a boolean")
        proven_by_id[item["ap_code"]] = delivery["proven"]

    for idx, loc in enumerate(locations):
        where = f"locations[{idx}] {loc['name']!r}"
        claim(where, loc.get("ap_code"))
        region = loc.get("region")
        if region not in region_names:
            raise CatalogError(f"{where}: region {region!r} is not a catalog region")
        if region == ORIGIN_REGION:
            raise CatalogError(f"{where}: locations may not live in the origin region {ORIGIN_REGION!r}")
        for flag in ("default_enabled", "detectable_now"):
            if not isinstance(loc.get(flag), bool):
                raise CatalogError(f"{where}: {flag!r} must be a boolean")
        reward = loc.get("vanilla_reward")
        if reward is not None and reward not in proven_by_id:
            raise CatalogError(f"{where}: vanilla_reward {reward!r} does not resolve to a catalog item")

    modes = catalog.get("item_pool_modes")
    filler = modes.get("proven_delivery_only", {}).get("filler_item") if isinstance(modes, dict) else None
    if filler not in proven_by_id:
        raise CatalogError(f"item_pool_modes.proven_delivery_only.filler_item {filler!r} is not a catalog item")
    if proven_by_id[filler] is not True:
        raise CatalogError(f"proven_delivery_only filler item {filler} is not delivery-proven")

    taken = {ap_name(e) for e in items} | {ap_name(e) for e in locations}
    events = story_events(catalog)
    for event in events:
        for event_name in (event["location"], event["item"]):
            if event_name in taken:
                raise CatalogError(f"event name {event_name!r} collides with a catalog item/location name")
            taken.add(event_name)
        if event["region"] not in region_names:
            raise CatalogError(f"event {event['location']!r}: region {event['region']!r} is not a catalog region")
    event_items = {event["item"] for event in events}
    for entry in [*catalog["regions"], *locations, *events]:
        unknown = set(_requires_of(entry)) - event_items
        if unknown:
            raise CatalogError(f"{entry['name']!r}: requires unknown events {sorted(unknown)}")
    for region in catalog["regions"]:
        entrance = region.get("entrance")
        if entrance is not None and entrance.get("from") not in region_names:
            raise CatalogError(f"region {region['name']!r}: entrance from unknown region")
    for mode in GRANT_MODES:
        spec = modes.get(mode)
        if spec is not None:
            _validate_grant_mode(spec, proven_by_id, {loc["ap_code"] for loc in locations}, event_items, mode)
    return catalog


def _validate_grant_mode(spec: Any, item_ids: dict, location_ids: set, event_items: set,
                         mode: str = GRANT_MODE) -> None:
    where = f"item_pool_modes.{mode}"
    if not isinstance(spec, dict) or spec.get("base_mode") != "proven_resources":
        raise CatalogError(f"{where}: must be an object with base_mode 'proven_resources'")
    grants = spec.get("grant_items")
    if not isinstance(grants, list) or not grants:
        raise CatalogError(f"{where}.grant_items must be a non-empty list")
    seen: set = set()
    for g in grants:
        if not isinstance(g, dict) or g.get("item") not in item_ids or g.get("count") != 1 \
                or g.get("classification") not in CLASSIFICATIONS or g["item"] in seen:
            raise CatalogError(f"{where}: bad grant item {g!r}")
        seen.add(g["item"])
    gate = spec.get("red_gate")
    if not isinstance(gate, dict) or gate.get("item") not in item_ids or gate["item"] in seen \
            or gate.get("classification") != "progression" or not isinstance(gate.get("gate_locations"), list) \
            or not set(gate["gate_locations"]) <= location_ids:
        raise CatalogError(f"{where}.red_gate is invalid")
    rewards = gate.get("reward_locations", [])
    if not isinstance(rewards, list) or not set(rewards) <= location_ids or set(rewards) & set(gate["gate_locations"]):
        raise CatalogError(f"{where}.red_gate.reward_locations is invalid")
    if gate.get("model") is not None:  # per-gate model
        _validate_per_gate(gate, item_ids, location_ids, where)
    for alt in spec.get("event_alternatives") or []:
        if not isinstance(alt, dict) or alt.get("event") not in event_items or not alt.get("all_of") \
                or not set(alt["all_of"]) <= seen:
            raise CatalogError(f"{where}: bad event alternative {alt!r}")


def _validate_per_gate(gate: dict, item_ids: dict, location_ids: set, where: str) -> None:
    gates, rules = gate.get("gates"), gate.get("rules")
    if gate["model"] != PER_GATE_MODEL or not isinstance(gates, list) or not gates or not isinstance(rules, dict) \
            or gate.get("generic_key_item") not in item_ids:
        raise CatalogError(f"{where}.red_gate: bad per-gate model")
    keys = [g.get("key_item") for g in gates if isinstance(g, dict)]
    if len(keys) != len(gates) or len(set(keys)) != len(keys) or not set(keys) <= set(item_ids) \
            or gate["generic_key_item"] in keys or not {g.get("gate_location") for g in gates} <= location_ids:
        raise CatalogError(f"{where}.red_gate.gates is invalid")
    for code, needed in rules.items():
        if not str(code).isdigit() or int(code) not in location_ids or not isinstance(needed, list) or not needed \
                or not set(needed) <= set(keys):
            raise CatalogError(f"{where}.red_gate.rules[{code!r}] is invalid")


def red_gate_per_gate(spec: dict) -> bool:
    """Per-gate model (one key item per gate, ``red_gate.rules``); False = the rank model."""
    return (spec["red_gate"].get("model") == PER_GATE_MODEL)


def red_gate_gate_keys(spec: dict) -> list:
    """The per-gate key item ap_codes in gate order ([] for the rank model)."""
    return [g["key_item"] for g in spec["red_gate"].get("gates") or []] if red_gate_per_gate(spec) else []


def grant_mode_spec(catalog: dict, item_pool_mode: str) -> dict | None:
    """The catalog's grant-mode spec when ``item_pool_mode`` is a grant mode, else None (the non-grant modes)."""
    if item_pool_mode not in GRANT_MODES:
        return None
    spec = (catalog.get("item_pool_modes") or {}).get(item_pool_mode)
    if spec is None:
        raise ValueError(f"catalog has no {item_pool_mode!r} spec (catalog revision < 3.11 / 3.12)")
    return spec


def red_gate_ranks(spec: dict) -> dict:
    """{location ap_code: rank} of the Red Gate rank model (``red_gate.ranks``; {} for an older catalog)."""
    return {int(code): rank for code, rank in (spec["red_gate"].get("ranks") or {}).items()}


def red_gate_key_count(spec: dict, locations: Iterable[dict]) -> int:
    """Red Gate Keys a grant-mode pool places. Rank model: at least the highest rank any included gate /
    reward row needs (minimum 1); an older catalog (no ranks): one per included gate location."""
    gates = set(spec["red_gate"]["gate_locations"]) | set(spec["red_gate"].get("reward_locations") or [])
    ranks = red_gate_ranks(spec)
    if ranks:
        return max([1] + [ranks[loc["ap_code"]] for loc in locations
                          if loc["ap_code"] in gates and loc["ap_code"] in ranks])
    gates = set(spec["red_gate"]["gate_locations"])
    return max(1, sum(loc["ap_code"] in gates for loc in locations))


def mode_classifications(catalog: dict, item_pool_mode: str, vanilla_rewards: str = "keep") -> dict:
    """{item ap_code: classification} overrides for the grant mode; {} for the other modes.

    vanilla_rewards="suppress" also makes the 6 Training Data items and Cabin Coin progression."""
    spec = grant_mode_spec(catalog, item_pool_mode)
    if spec is None:
        return {}
    out = {g["item"]: g["classification"] for g in spec["grant_items"]}
    out[spec["red_gate"]["item"]] = spec["red_gate"]["classification"]
    for code in red_gate_gate_keys(spec):
        out[code] = "progression"
    if vanilla_rewards == "suppress":
        sup = suppress_spec(catalog, item_pool_mode)
        # the REM items and the bingo reward nodes / weapons that logic_suppress requires are progression too
        for code in list(sup["training_data"]) + [sup["coin"]["item"]] + list(sup.get("progression_items") or []):
            out[code] = "progression"
    return out


def suppress_spec(catalog: dict, item_pool_mode: str) -> dict:
    """The catalog's suppress spec (grant pool mode with a ``suppress`` block); ValueError otherwise."""
    spec = grant_mode_spec(catalog, item_pool_mode)
    sup = (spec or {}).get("suppress")
    if sup is None:
        raise ValueError(f"vanilla_rewards=suppress needs a grant item_pool_mode with a catalog suppress spec "
                         f"(item_pool_mode {item_pool_mode!r}; catalog 3.28+)")
    return sup


def effective_location(loc: dict, vanilla_rewards: str = "keep", item_names: dict | None = None) -> dict:
    """The location entry as the world sees it.

    In suppress mode the row's ``logic_suppress`` {region, requires, counts} replaces its region / requires (on a
    copy). Keep mode, or no override, returns ``loc``."""
    over = loc.get("logic_suppress") if vanilla_rewards == "suppress" else None
    if not over:
        return loc
    names = item_names or {}  # the suppress requires name catalog items by internal name -> the AP item name
    return dict(loc, region=over["region"], requires=[names.get(n, n) for n in over.get("requires") or []])


def suppress_count_rules(locations: Iterable[dict], vanilla_rewards: str = "suppress",
                         item_names: dict | None = None) -> dict:
    """{location name: [(item name, count)]} from ``logic_suppress.counts`` (suppress mode only; {} for keep)."""
    if vanilla_rewards != "suppress":
        return {}
    names = item_names or {}
    return {ap_name(loc): sorted((names.get(n, n), c)
                                 for n, c in (loc.get("logic_suppress") or {}).get("counts", {}).items())
            for loc in locations if (loc.get("logic_suppress") or {}).get("counts")}


def mode_logic(catalog: dict, item_pool_mode: str, locations: Iterable[dict]) -> tuple:
    """(event alternatives {event item: [item names]}, gate rules {location name: [(key item name, count), ...]}).

    Grant mode only: an ability event is also met by holding all its AP perk items. Per-gate model
    (``red_gate.rules``): every included row behind Red Gate G (the gate row, its reward rows, sealed Stamp Club
    tiles) needs Has(key of G) for every key listed. Rank model: one entry (Red Gate Key, rank(G)) per row (any key
    opens any gate, each gate consumes one key). Both are empty for the other modes."""
    spec = grant_mode_spec(catalog, item_pool_mode)
    if spec is None:
        return {}, {}
    names = {item["ap_code"]: ap_name(item) for item in catalog["items"]}
    alternatives = {alt["event"]: [names[i] for i in alt["all_of"]] for alt in spec.get("event_alternatives") or []}
    locations = list(locations)
    if red_gate_per_gate(spec):
        rules = {int(code): needed for code, needed in spec["red_gate"]["rules"].items()}
        return alternatives, {ap_name(loc): [(names[k], 1) for k in rules[loc["ap_code"]]]
                              for loc in locations if loc["ap_code"] in rules}
    count = red_gate_key_count(spec, locations)
    ranks = red_gate_ranks(spec)
    gates = set(spec["red_gate"]["gate_locations"]) | set(spec["red_gate"].get("reward_locations") or [])
    key = names[spec["red_gate"]["item"]]
    return alternatives, {ap_name(loc): [(key, ranks.get(loc["ap_code"], count))]
                          for loc in locations if loc["ap_code"] in gates}


def _requires_of(entry: dict) -> list:
    requires = (entry.get("entrance") or {}).get("requires") if "entrance" in entry else entry.get("requires")
    return list(requires or [])


def story_events(catalog: dict) -> list:
    """Locked events (name/item/location/region/requires); a catalog without them gets the legacy goal."""
    events = catalog.get("events")
    if events:
        return [dict(e) for e in events]
    return [{"name": GOAL_LOCATION, "item": GOAL_ITEM, "location": GOAL_LOCATION, "region": ORIGIN_REGION,
             "requires": [], "kind": "goal"}]


def story_regions(catalog: dict, locations: Iterable[dict]) -> list:
    """[(region name, entered-from region, required event items)] in catalog order, never the origin.

    With story entrances every region is kept (empty ones link the chain); otherwise only the used regions, all open."""
    if any(r.get("entrance") for r in catalog["regions"]):
        return [(r["name"], r["entrance"]["from"], list(r["entrance"].get("requires") or []))
                for r in catalog["regions"] if r.get("entrance")]
    return [(name, ORIGIN_REGION, []) for name in region_names_for(catalog, locations)]


def filler_item_id(catalog: dict) -> int:
    return catalog["item_pool_modes"]["proven_delivery_only"]["filler_item"]


def grant_echo_location_ids(catalog: dict, item_pool_mode: str | None) -> frozenset:
    """Grant mode only: location ids whose detection shares a deliverable grant item's own state.

    ``state_unit_bit`` rows whose ``unit_hash`` is a grant item's native id (item_id / weapon_id / non-perk_unlock
    perk_id, e.g. a mod) with the first-acquire mask: delivering that item sets the state, so the vanilla check could
    never fire afterwards. ``perk_unlock`` items (printer abilities, hacking nodes) are not echoes: unlockPerk sets no
    StateManager unit bit, so their 'Ability Purchased' / 'Hacking Node Acquired' rows stay checks; the runner
    auto-sends such a row when its perk is delivered. ``enhance_level`` rows are not included: every level row needs
    raw level >= 1, which only a later purchase reaches. Empty for the other modes."""
    spec = grant_mode_spec(catalog, item_pool_mode) if item_pool_mode is not None else None
    if spec is None:
        return frozenset()
    items = {item["ap_code"]: item for item in catalog["items"]}
    native: set = set()
    for code in [g["item"] for g in spec["grant_items"]] + [spec["red_gate"]["item"]]:
        grant = (items[code].get("delivery") or {}).get("grant") or {}
        keys = ("item_id", "weapon_id") if grant.get("kind") == "perk_unlock" else ("perk_id", "item_id", "weapon_id")
        native |= {grant[k] for k in keys if _is_id(grant.get(k))}
    # inventory_resource items (Cabin Coin / Pure Lunum): no grant dict, the native resource id is the unit
    for code in (spec.get("inventory_items") or {}).get("items") or []:
        res = items[code]["native"].get("inventory_resource")
        if _is_id(res):
            native.add(res)
    out = set()
    for loc in catalog["locations"]:
        det = loc.get("detection") or {}
        # a weapon row bound to an implemented world-pickup detector keeps 0x80 only as corroboration (kept)
        if (det.get("world_pickup") or {}).get("implemented") is True:
            continue
        if det.get("method") == "state_unit_bit" and det.get("unit_hash") in native \
                and det.get("mask") == UNIT_FIRST_ACQUIRE_MASK:
            out.add(loc["ap_code"])
    return frozenset(out)


# Every Lunafilament bundle (catalog item ap_codes x1..x2500): a container (not a treasure box) holding only
# Lunafilament is loose level Lunafilament (Lunafilament is a check only from chests).
LOOSE_LUNAFILAMENT_REWARDS = frozenset({212556573739, 210824151232, 210330180144, 212680167208, 211270023981,
                                        214274351939, 210984977105, 212740252915, 212671181201, 213323897172,
                                        212664596533, 210819393838, 211062463824, 213704191280})


def is_lunafilament_pickup(loc: dict) -> bool:
    """A placed loose Lunafilament row: catalog type pickup 'Lunafilament Pickup' (140 default-enabled x1 / x10), or a
    container whose vanilla reward is only Lunafilament. Treasure boxes (chests) and data logs that
    merely contain Lunafilament are not these."""
    if loc.get("type") == "pickup" and " Lunafilament Pickup" in loc["name"]:
        return True
    return loc.get("type") == "container" and loc.get("vanilla_reward") in LOOSE_LUNAFILAMENT_REWARDS


def included_locations(catalog: dict, location_set: str, item_pool_mode: str | None = None,
                       lunafilament_pickups: bool = False, vanilla_rewards: str | None = None,
                       excluded_types: Iterable[str] = ()) -> list:
    """Catalog location entries included by ``location_set``, in catalog order.

    With ``item_pool_mode`` the grant mode also drops :func:`grant_echo_location_ids`; every other mode (and
    ``None``) is the plain location set. Unless ``lunafilament_pickups`` (option, default off) the loose
    Lunafilament pickup rows are dropped (their vanilla reward is filler, so the pool shrinks by filler only)."""
    if location_set not in LOCATION_SETS:
        raise ValueError(f"unknown location_set {location_set!r}")
    if location_set == "all":
        out = list(catalog["locations"])
    else:
        out = [loc for loc in catalog["locations"] if loc[location_set] is True]
    if not lunafilament_pickups:
        out = [loc for loc in out if not is_lunafilament_pickup(loc)]
    excluded_types = frozenset(excluded_types)  # player toggles (stamp club, training sims, data logs): no rows
    if excluded_types:
        out = [loc for loc in out if loc.get("type") not in excluded_types]
    if vanilla_rewards is not None and vanilla_rewards != "suppress":
        # World Red Gate Key cases (detection reward_gate_prop) are detected only by the suppress skip event; in the
        # developer-only keep mode (neutral key file, no state holder) they would be uncheckable, so they are dropped
        out = [loc for loc in out if (loc.get("detection") or {}).get("method") != "reward_gate_prop"]
    drop = grant_echo_location_ids(catalog, item_pool_mode)
    return [loc for loc in out if loc["ap_code"] not in drop] if drop else out


def pool_item_ids(catalog: dict, locations: Iterable[dict], item_pool_mode: str) -> list:
    """One item id per location, parallel to ``locations``.

    A null ``vanilla_reward`` always becomes the filler. In ``proven_delivery_only`` a reward
    whose item has ``delivery.proven`` false becomes the filler too.
    """
    if item_pool_mode not in ITEM_POOL_MODES:
        raise ValueError(f"unknown item_pool_mode {item_pool_mode!r}")
    spec = grant_mode_spec(catalog, item_pool_mode)
    if spec is not None:  # proven_resources, then the first filler slots become the grant items (one each) + keys
        locations = list(locations)
        pool = pool_item_ids(catalog, locations, spec["base_mode"])
        filler = filler_item_id(catalog)
        grants = [g["item"] for g in spec["grant_items"]]
        grants += (red_gate_gate_keys(spec) if red_gate_per_gate(spec)
                   else [spec["red_gate"]["item"]] * red_gate_key_count(spec, locations))
        slots = [n for n, item in enumerate(pool) if item == filler]
        if len(slots) < len(grants):
            raise ValueError(f"{item_pool_mode}: {len(grants)} grant items need {len(grants)} filler slots, "
                             f"only {len(slots)} available")
        for n, item in zip(slots, grants):
            pool[n] = item
        return pool
    filler = filler_item_id(catalog)
    key = "same_resource_as_proven" if item_pool_mode == "proven_resources" else "proven"
    proven = {item["ap_code"]: item["delivery"].get(key) is True or item["delivery"]["proven"] is True
              for item in catalog["items"]}
    pool = []
    for loc in locations:
        reward = loc["vanilla_reward"]
        if reward is None or (item_pool_mode != "vanilla_shuffle" and not proven[reward]):
            pool.append(filler)
        else:
            pool.append(reward)
    return pool


def suppress_pool_ids(catalog: dict, locations: Iterable[dict], item_pool_mode: str, spare_coins: int = 2) -> list:
    """Suppress-mode pool, one item id per location parallel to ``locations``.

    Every location's deliverable vanilla reward (grant family, or a proven resource; not an excluded weapon) becomes
    its AP item; undeliverable / null rewards become the filler, except the null-reward coin sources (catalog
    suppress.coin.sources), which become Cabin Coin. Then one copy of every grant item (and the Red Gate Keys) not
    already present replaces filler slots, and filler slots are topped up with Cabin Coins until the pool holds the
    coin target (66, never below the largest counted rank) + ``spare_coins``."""
    sup = suppress_spec(catalog, item_pool_mode)
    spec = grant_mode_spec(catalog, item_pool_mode)
    locations = list(locations)
    items = {item["ap_code"]: item for item in catalog["items"]}
    filler = filler_item_id(catalog)
    coin = sup["coin"]["item"]
    excluded = {e["item"] for e in (spec.get("weapons") or {}).get("excluded") or []}
    if red_gate_per_gate(spec):  # the generic Red Gate Key is never an AP item (its 9 vanilla sources become filler)
        excluded.add(spec["red_gate"]["generic_key_item"])
    resources = set(spec.get("items") or [])

    def deliverable(code: int) -> bool:
        item = items[code]
        return code not in excluded and not item["delivery"].get("grant_excluded") and \
            (item["delivery"].get("grant_family") is not None or code in resources)

    coin_sources = set(sup["coin"]["sources"])
    unique = {code for code, item in items.items()
              if (item["delivery"].get("grant") or {}).get("kind") == "perk_unlock"}
    seen = set()  # one copy per perk_unlock item (13 Multihack / 4 Confuse / 4 Heat vanilla rewards); extras: filler
    pool = []
    for loc in locations:
        reward = loc["vanilla_reward"]
        if reward is not None:
            if reward in unique and deliverable(reward):
                pool.append(filler if reward in seen else reward)
                seen.add(reward)
            else:
                pool.append(reward if deliverable(reward) else filler)
        else:
            pool.append(coin if loc["ap_code"] in coin_sources else filler)
    wanted = [g["item"] for g in spec["grant_items"] if g["item"] not in set(pool)]
    key = spec["red_gate"]["item"]
    # every in-game Red Gate (9) consumes a key, whether or not its own row is an included check: all 9 keys are placed
    if red_gate_per_gate(spec):  # one key item per gate, placed once each
        wanted += [k for k in red_gate_gate_keys(spec) if k not in set(pool)]
    else:
        wanted += [key] * max(0, len(spec["red_gate"]["gate_locations"]) - pool.count(key))
    target = max([n for loc in locations for k, n in ((loc.get("logic_suppress") or {}).get("counts") or {}).items()
                  if k == "Cabin Coin"] or [0])
    if target:  # the spec's coin target (62-66 campaign coins incl. Board 4) when an included row counts coins
        target = max(target, sup["coin"].get("target") or 0)
        wanted += [coin] * max(0, target + spare_coins - pool.count(coin))
    slots = [n for n, item in enumerate(pool) if item == filler]
    if len(slots) < len(wanted):
        raise ValueError(f"suppress/{item_pool_mode}: {len(wanted)} extra items need {len(wanted)} filler slots, "
                         f"only {len(slots)} available")
    for n, item in zip(slots, wanted):
        pool[n] = item
    return pool


def test_placement_region_keys(catalog: dict) -> list:
    """Valid ``test_placement_regions`` keys: catalog region names in catalog order, never the origin."""
    return [r["name"] for r in catalog["regions"] if r["name"] != ORIGIN_REGION]


def test_placement_eligible(loc: dict, regions: Iterable[str]) -> bool:
    """Developer-only: may a forced test item go to ``loc``? Region in ``regions``, type in TEST_PLACEMENT_TYPES,
    detectable_now, and no ability ``requires`` (a locked item must never need itself)."""
    return (loc.get("type") in TEST_PLACEMENT_TYPES and loc.get("region") in set(regions)
            and loc.get("detectable_now") is True and not loc.get("requires"))


def plan_test_placement(catalog: dict, locations: Iterable[dict], pool_ids: Iterable[int], item_names: Iterable[str],
                        regions: Iterable[str], choose, exclude_names: Iterable[str] = (),
                        pins: dict | None = None) -> list:
    """Developer-only: [(item ap_code, location entry)] for the forced test items, ``pins`` first, then ``item_names``.

    ``pins`` ({item name: location name}) fix the location: it must be an included location that passes
    ``test_placement_eligible(loc, regions)``, is not in ``exclude_names`` and is pinned only once. Each pin takes one
    pool copy before the requested items do. Each requested name then takes one pool copy (ValueError when none is
    left) and one eligible, unused location picked by ``choose(candidates)``. ``exclude_names`` are locations that
    must not hold a locked item. Unknown names, an ineligible or duplicate pin location and invalid regions raise
    ValueError. Empty ``item_names`` and ``pins`` -> [] without calling ``choose``."""
    names = list(item_names)
    pins = dict(pins or {})
    regions = list(regions)
    if not names and not pins:
        return []
    by_name = {ap_name(item): item["ap_code"] for item in catalog["items"]}
    unknown = [n for n in names if n not in by_name]
    if unknown:
        raise ValueError(f"test_placement_items: unknown item name(s) {unknown}")
    if not all(isinstance(k, str) and isinstance(v, str) for k, v in pins.items()):
        raise ValueError("test_placement_pins: keys (item names) and values (location names) must be strings")
    unknown = [n for n in pins if n not in by_name]
    if unknown:
        raise ValueError(f"test_placement_pins: unknown item name(s) {unknown}")
    valid_regions = set(test_placement_region_keys(catalog))
    bad = [r for r in regions if r not in valid_regions]
    if bad or not regions:
        raise ValueError(f"test_placement_regions: invalid region(s) {bad or regions}; valid: {sorted(valid_regions)}")
    locations = list(locations)
    remaining = list(pool_ids)
    exclude = set(exclude_names)
    catalog_locations = {ap_name(loc) for loc in catalog["locations"]}
    included = {ap_name(loc): loc for loc in locations}
    out = []
    for name, where in pins.items():
        if where not in catalog_locations:
            raise ValueError(f"test_placement_pins: unknown location name {where!r} (pin of {name!r})")
        loc = included.get(where)
        if loc is None:
            raise ValueError(f"test_placement_pins: location {where!r} is not included in this location_set / "
                             "item_pool_mode")
        if not test_placement_eligible(loc, regions) or where in exclude:
            raise ValueError(f"test_placement_pins: location {where!r} ({loc.get('type')}, {loc.get('region')}) is "
                             f"not eligible for a test placement in {regions}")
        if any(ap_name(used) == where for _, used in out):
            raise ValueError(f"test_placement_pins: location {where!r} is pinned more than once")
        code = by_name[name]
        if code not in remaining:
            raise ValueError(f"test_placement_pins: no copy of {name!r} in this item_pool_mode's pool")
        remaining.remove(code)
        out.append((code, loc))
    pinned = {ap_name(loc) for _, loc in out}
    free = [loc for loc in locations if test_placement_eligible(loc, regions) and ap_name(loc) not in exclude
            and ap_name(loc) not in pinned]
    for name in names:
        code = by_name[name]
        if code not in remaining:
            raise ValueError(f"test_placement_items: no (more) copy of {name!r} in this item_pool_mode's pool")
        if not free:
            raise ValueError(f"test_placement_items: no eligible location left in {regions} for {name!r}")
        remaining.remove(code)
        loc = choose(free)
        free.remove(loc)
        out.append((code, loc))
    return out


# Player check toggles (stamp_club_checks / training_sim_checks / data_log_checks): location types dropped when off.
STAMP_CLUB_TYPES = frozenset(("stamp_cell", "stamp_bingo"))
TRAINING_SIM_TYPES = frozenset(("training_sim", "training_objective"))
DATA_LOG_TYPES = frozenset(("data_log",))
# AP names of the abilities a player may ask for early (never Object / Bot Scan: not in the pool with with_scan).
EARLY_ABILITY_NAMES = ("Ability: Overdrive", "Ability: Lim Eraser", "Ability: Cleanse", "Ability: Deletion Protocol")


def drop_training_data(catalog: dict, pool: list, item_pool_mode: str) -> list:
    """Training sim checks off: the 6 Training Data items (only useful to open sims) become filler."""
    drop = set(suppress_spec(catalog, item_pool_mode)["training_data"])
    filler = filler_item_id(catalog)
    return [filler if code in drop else code for code in pool]


def region_names_for(catalog: dict, locations: Iterable[dict]) -> list:
    """Catalog regions (catalog order) that hold at least one of ``locations``; never the origin."""
    used = {loc["region"] for loc in locations}
    return [r["name"] for r in catalog["regions"] if r["name"] in used and r["name"] != ORIGIN_REGION]


def apply_scan_upgrades(catalog: dict, pool: list, scan_upgrades: str) -> list:
    """with_scan: the Object Scan / Bot Scan items leave the pool (each replaced by the filler, total unchanged)."""
    if scan_upgrades != "with_scan":
        return list(pool)
    drop = {item["ap_code"] for item in catalog["items"]
            if (item["delivery"].get("grant") or {}).get("perk_id") in SCAN_UPGRADE_PERK_IDS}
    filler = filler_item_id(catalog)
    return [filler if code in drop else code for code in pool]


def build_slot_data(*, catalog_sha256: str, world_version: str, location_set: str,
                    item_pool_mode: str, location_ids: Iterable[int],
                    pool_item_ids: Iterable[int], vanilla_rewards: str = "suppress",
                    scan_upgrades: str = "with_scan") -> dict:
    """The slot_data contract: the keys the runner reads from the generated slot."""
    return {
        "schema": SLOT_SCHEMA,
        "catalog_sha256": catalog_sha256,
        "protocol_version": PROTOCOL_VERSION,
        "world_version": world_version,
        "options": {"location_set": location_set, "item_pool_mode": item_pool_mode, "vanilla_rewards": vanilla_rewards,
                    "scan_upgrades": scan_upgrades},
        "location_ids": sorted(int(i) for i in location_ids),
        "item_ids_in_pool": sorted({int(i) for i in pool_item_ids}),
        "auto_client_goal": False,
    }


def expected_pool_ids(catalog: dict, locations: list, item_pool_mode: str, vanilla_rewards: str = "suppress",
                      spare_coins: int = 2, scan_upgrades: str = "with_scan") -> list:
    """The pool for ``vanilla_rewards``: suppress_pool_ids over the effective locations, or pool_item_ids for keep."""
    if vanilla_rewards == "suppress":
        pool = suppress_pool_ids(catalog, [effective_location(loc, vanilla_rewards) for loc in locations],
                                 item_pool_mode, spare_coins)
    else:
        pool = pool_item_ids(catalog, locations, item_pool_mode)
    return apply_scan_upgrades(catalog, pool, scan_upgrades)


def expected_slot_data(bundle: Bundle, location_set: str, item_pool_mode: str, vanilla_rewards: str | None = None,
                       spare_coins: int = 2, scan_upgrades: str = "with_scan") -> dict:
    """slot_data a generation with these options must produce, computed without AP core. ``vanilla_rewards`` None =
    the world default for the mode (suppress for proven_broad, the developer-only keep for every other mode)."""
    if vanilla_rewards is None:
        vanilla_rewards = "suppress" if item_pool_mode == BROAD_GRANT_MODE else "keep"
    locations = included_locations(bundle.catalog, location_set, item_pool_mode, vanilla_rewards=vanilla_rewards)
    return build_slot_data(
        vanilla_rewards=vanilla_rewards,
        scan_upgrades=scan_upgrades,
        catalog_sha256=bundle.sha256,
        world_version=bundle.world_version,
        location_set=location_set,
        item_pool_mode=item_pool_mode,
        location_ids=[loc["ap_code"] for loc in locations],
        pool_item_ids=expected_pool_ids(bundle.catalog, locations, item_pool_mode, vanilla_rewards, spare_coins,
                                        scan_upgrades),
    )


def _read_resource(name: str, base_dir: str | None) -> bytes:
    if base_dir is not None:
        with open(os.path.join(base_dir, name), "rb") as fh:
            return fh.read()
    path = os.path.join(_HERE, name)
    loader = globals().get("__loader__")
    if loader is not None and hasattr(loader, "get_data"):
        try:
            return loader.get_data(path)
        except OSError:
            pass
    with open(path, "rb") as fh:
        return fh.read()


def load_bundle(base_dir: str | None = None) -> Bundle:
    """Load the bundled catalog, verify it against the manifest hash, and validate it.

    ``base_dir=None`` reads the resources shipped next to this module (zip-safe).
    """
    raw = _read_resource(CATALOG_FILE, base_dir)
    manifest = json.loads(_read_resource(MANIFEST_FILE, base_dir).decode("utf-8"))
    world_manifest = json.loads(_read_resource(WORLD_MANIFEST_FILE, base_dir).decode("utf-8"))
    digest = hashlib.sha256(raw).hexdigest()
    if not isinstance(manifest, dict) or manifest.get("catalog_sha256") != digest:
        recorded = manifest.get("catalog_sha256") if isinstance(manifest, dict) else None
        raise CatalogError(f"{CATALOG_FILE} sha256 {digest} != {MANIFEST_FILE} catalog_sha256 {recorded!r}; "
                           "rebuild the catalog and its manifest together")
    world_version = world_manifest.get("world_version") if isinstance(world_manifest, dict) else None
    if not isinstance(world_version, str) or not world_version:
        raise CatalogError(f"{WORLD_MANIFEST_FILE} 'world_version' must be a non-empty string")
    if world_manifest.get("game") != GAME:
        raise CatalogError(f"{WORLD_MANIFEST_FILE} game {world_manifest.get('game')!r} != {GAME!r}")
    catalog = validate_catalog(json.loads(raw.decode("utf-8")))
    return Bundle(catalog, digest, world_version, manifest)


@lru_cache(maxsize=1)
def load_bundled() -> Bundle:
    return load_bundle(None)
