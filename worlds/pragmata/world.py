"""The "PRAGMATA" world, generated from the bundled catalog.

Vanilla-derived pool and story logic (regions in chapter order, locked ability events, goal = locked Victory at
"Defeat Abiosis"). The goal is not auto-completed by any client. Hidden developer-only options pin test items into
exact locations.
"""

from __future__ import annotations

from typing import Any

from BaseClasses import Item, ItemClassification, Location, LocationProgressType, Region
from Options import OptionError
from rule_builder.rules import And, Has, Or
from worlds.generic.Rules import add_item_rule
from worlds.AutoWorld import WebWorld, World

from . import data
from .options import PragmataOptions

_BUNDLE = data.load_bundled()
_CATALOG = _BUNDLE.catalog
_ITEMS_BY_NAME = {data.ap_name(item): item for item in _CATALOG["items"]}  # keyed by AP name (catalog ap_name)
_ITEM_NAME_BY_ID = {item["ap_code"]: data.ap_name(item) for item in _CATALOG["items"]}
_AP_ITEM_NAMES = data.item_ap_names(_CATALOG)
_CLASSIFICATION = {
    "filler": ItemClassification.filler,
    "useful": ItemClassification.useful,
    "progression": ItemClassification.progression,
    "trap": ItemClassification.trap,
}

# Progression locks: in the grant modes the runner blocks the vanilla Lim Eraser / Cleanse grants, so the player only
# gets the AP items, and the story events that stand for them are replaced by these items.
LIM_ERASER_ITEM = "Ability: Lim Eraser"
CLEANSE_ITEM = "Ability: Cleanse"
# The dead-filament barrier opens with any one of these items.
DEAD_FILAMENT_ANY_OF = (CLEANSE_ITEM,)
# Stamp Club progression reserve: the shop is paid in Cabin Coins, so an own Cabin Coin never sits on a Stamp Club
# cell / bingo row (the coin it would hand out is needed to buy that very row).
STAMP_LOCATION_TYPES = frozenset(("stamp_cell", "stamp_bingo"))
COIN_ITEM_NAME = "Cabin Coin"
EVENT_TO_ITEMS = {"Lim Eraser": (LIM_ERASER_ITEM,), "Dead Filament Removal": DEAD_FILAMENT_ANY_OF}
# Vanilla story-grant checks stay reachable without the item (their region's other rows need it).
LIM_GRANT_CHECKS = frozenset({330810682108})  # Ability Acquired: Lim Eraser (st20_block05)
LIM_ENTRANCES = {("st20_block05", "st20_post_creator")}  # everything after the Lim Eraser grant stage needs the item
# Sector 5 (st50) is enterable and fully checkable without Cleanse (the mod opens its exit barriers when Cleanse is
# withheld); the Cleanse lock is the st50 -> st60 entrance.
CLEANSE_ENTRANCES = {("st50", "st60")}


class PragmataItem(Item):
    game = data.GAME


class PragmataLocation(Location):
    game = data.GAME


class PragmataWeb(WebWorld):
    rich_text_options_doc = True


class PragmataWorld(World):
    """The PRAGMATA world, built from the bundled catalog."""

    game = data.GAME
    web = PragmataWeb()
    options_dataclass = PragmataOptions
    options: PragmataOptions

    item_name_to_id = {data.ap_name(item): item["ap_code"] for item in _CATALOG["items"]}
    location_name_to_id = {data.ap_name(loc): loc["ap_code"] for loc in _CATALOG["locations"]}
    origin_region_name = data.ORIGIN_REGION

    location_name_groups = data.location_groups(_CATALOG)  # sector + type groups (catalog regions)

    included_locations: list
    pool_ids: list

    def generate_early(self) -> None:
        location_set = self.options.location_set.current_key
        mode = self.options.item_pool_mode.current_key
        vanilla = self.options.vanilla_rewards.current_key
        self.vanilla_rewards = vanilla
        if vanilla == "keep" and not self.options.dev_allow_keep_rewards.value:
            raise OptionError(f"PRAGMATA player {self.player}: vanilla_rewards keep is DEV-ONLY "
                              "(set dev_allow_keep_rewards); the default is suppress")
        if vanilla == "suppress" and mode != data.BROAD_GRANT_MODE:
            raise OptionError(f"PRAGMATA player {self.player}: vanilla_rewards suppress needs the grant "
                              f"item_pool_mode {data.BROAD_GRANT_MODE} (its pool carries the suppress spec), "
                              f"not {mode}")
        # grant mode drops the 19 locations its own deliveries would make uncheckable (data.grant_echo_location_ids)
        # suppress: the rows' logic_suppress region / requires replace the catalog's (data.effective_location)
        self.included_locations = [data.effective_location(loc, vanilla, _AP_ITEM_NAMES)
                                   for loc in data.included_locations(_CATALOG, location_set, mode,
                                                                    bool(self.options.lunafilament_pickups.value),
                                                                    vanilla, self._excluded_types())]
        try:
            if vanilla == "suppress":
                self.pool_ids = data.suppress_pool_ids(_CATALOG, self.included_locations, mode,
                                                       self.options.suppress_spare_coins.value)
            else:
                self.pool_ids = data.pool_item_ids(_CATALOG, self.included_locations, mode)
        except ValueError as exc:
            raise OptionError(f"PRAGMATA player {self.player}: {exc}") from None
        self.scan_upgrades = self.options.scan_upgrades.current_key  # with_scan drops Object/Bot Scan from the pool
        self.pool_ids = data.apply_scan_upgrades(_CATALOG, self.pool_ids, self.scan_upgrades)
        # No sims to open: Training Data leaves the pool.
        if not self.options.training_sim_checks.value and vanilla == "suppress":
            self.pool_ids = data.drop_training_data(_CATALOG, self.pool_ids, mode)
        # Placed in the first reachable spheres (Fill.distribute_early_items).
        for name in sorted(self.options.early_abilities.value):
            if name in data.EARLY_ABILITY_NAMES:
                self.multiworld.early_items[self.player][name] = 1
        self.count_rules = data.suppress_count_rules(self.included_locations, vanilla, _AP_ITEM_NAMES)
        # Grant mode only (all empty for the other modes): classification overrides, ability-event alternatives
        # (AP perk items), Red Gate Key rules on the included gate locations.
        self.mode_classes = data.mode_classifications(_CATALOG, mode, vanilla)
        self.event_alternatives, self.gate_rules = data.mode_logic(_CATALOG, mode, self.included_locations)
        self.ability_locks = bool(self.event_alternatives)  # grant modes (the pools carry the ability items)
        # Developer-only test placement (hidden options): pins first, then random items. pool_ids and slot_data keep
        # the full pool; placed copies are locked into their locations in create_items.
        pins = self.options.test_placement_pins.value
        try:
            self.test_placements = data.plan_test_placement(
                _CATALOG, self.included_locations, self.pool_ids, self.options.test_placement_items.value,
                self.options.test_placement_regions.value, self.random.choice, exclude_names=self.gate_rules,
                pins=pins)
        except ValueError as exc:
            raise OptionError(f"PRAGMATA player {self.player}: {exc}") from None
        self.test_pinned_locations = frozenset(pins.values())

    def _excluded_types(self) -> frozenset:
        out = set()
        if not self.options.stamp_club_checks.value:
            out |= data.STAMP_CLUB_TYPES
        if not self.options.training_sim_checks.value:
            out |= data.TRAINING_SIM_TYPES
        if not self.options.data_log_checks.value:
            out |= data.DATA_LOG_TYPES
        return frozenset(out)

    def create_regions(self) -> None:
        menu = Region(data.ORIGIN_REGION, self.player, self.multiworld)
        self.multiworld.regions.append(menu)
        by_region: dict = {}
        for loc in self.included_locations:
            by_region.setdefault(loc["region"], {})[data.ap_name(loc)] = loc["ap_code"]
        regions = {data.ORIGIN_REGION: menu}
        self._missable = {data.ap_name(loc) for loc in self.included_locations if loc.get("missable")}
        for name, _parent, _requires in data.story_regions(_CATALOG, self.included_locations):
            region = Region(name, self.player, self.multiworld)
            self.multiworld.regions.append(region)
            region.add_locations(by_region.get(name, {}), PragmataLocation)
            for location in region.locations:  # no-revisit rows (Sector 5) take filler only
                if location.name in self._missable:
                    location.progress_type = LocationProgressType.EXCLUDED
            regions[name] = region
        for name, parent, requires in data.story_regions(_CATALOG, self.included_locations):
            extra = []
            if self.ability_locks and (parent, name) in LIM_ENTRANCES:
                extra.append(Has(LIM_ERASER_ITEM))
            if self.ability_locks and (parent, name) in CLEANSE_ENTRANCES:
                extra.append(Has(CLEANSE_ITEM))
            regions[parent].connect(regions[name], f"{parent} to {name}", self._rule(requires, extra))
        self._requires = {data.ap_name(loc): loc.get("requires") or [] for loc in self.included_locations}
        self._lock_extra = {}
        if self.ability_locks:
            for loc in self.included_locations:
                if loc["region"] == "st20_block05" and loc["ap_code"] not in LIM_GRANT_CHECKS:
                    self._lock_extra[data.ap_name(loc)] = [Has(LIM_ERASER_ITEM)]
        for event in data.story_events(_CATALOG):
            if self.ability_locks and event["name"] in EVENT_TO_ITEMS:
                continue  # replaced by the AP item (no free event)
            spot = PragmataLocation(self.player, event["location"], None, regions[event["region"]])
            spot.place_locked_item(
                PragmataItem(event["item"], ItemClassification.progression, None, self.player)
            )
            spot.event_requires = list(event.get("requires") or [])
            regions[event["region"]].locations.append(spot)

    def _has(self, name: str):
        if self.ability_locks and name in EVENT_TO_ITEMS:
            items = [Has(item) for item in EVENT_TO_ITEMS[name]]
            return items[0] if len(items) == 1 else Or(*items)
        alternative = self.event_alternatives.get(name)
        if not alternative:
            return Has(name)
        perks = [Has(item) for item in alternative]
        return Or(Has(name), perks[0] if len(perks) == 1 else And(*perks))

    def _rule(self, requires: list, extra: list = ()):
        rules = [self._has(name) for name in requires or []] + list(extra)
        if not rules:
            return None
        return rules[0] if len(rules) == 1 else And(*rules)

    def create_items(self) -> None:
        pool_ids = list(self.pool_ids)
        # Developer-only test placement: one pool copy each, locked into its location.
        for item_id, loc in self.test_placements:
            pool_ids.remove(item_id)
            self.get_location(data.ap_name(loc)).place_locked_item(self.create_item(_ITEM_NAME_BY_ID[item_id]))
        pool = [self.create_item(_ITEM_NAME_BY_ID[item_id]) for item_id in pool_ids]
        if len(pool) + len(self.test_placements) != len(self.included_locations):
            raise RuntimeError("PRAGMATA pool size does not match its location count")
        self.multiworld.itempool += pool

    def set_rules(self) -> None:
        for location in self.get_locations():
            requires = self._requires.get(location.name) or getattr(location, "event_requires", None)
            extra = [Has(name, count=count) for name, count in self.gate_rules.get(location.name, ())]  # per-gate keys
            extra += self._lock_extra.get(location.name, [])
            extra += [Has(name, count=count) for name, count in self.count_rules.get(location.name, ())]
            if requires or extra:
                self.set_rule(location, self._rule(requires, extra))
        stamp_names = {data.ap_name(loc) for loc in self.included_locations if loc.get("type") in STAMP_LOCATION_TYPES}
        player = self.player
        for location in self.get_locations():
            if location.name in stamp_names:
                add_item_rule(location, lambda item, player=player: not (
                    item.player == player and item.name == COIN_ITEM_NAME))
        self.set_completion_rule(Has(data.GOAL_ITEM))

    def create_item(self, name: str) -> PragmataItem:
        entry = _ITEMS_BY_NAME[name]
        classification = getattr(self, "mode_classes", {}).get(entry["ap_code"], entry["classification"])
        return PragmataItem(name, _CLASSIFICATION[classification], entry["ap_code"], self.player)

    def get_filler_item_name(self) -> str:
        return _ITEM_NAME_BY_ID[data.filler_item_id(_CATALOG)]

    def fill_slot_data(self) -> dict[str, Any]:
        return data.build_slot_data(
            catalog_sha256=_BUNDLE.sha256,
            world_version=_BUNDLE.world_version,
            location_set=self.options.location_set.current_key,
            item_pool_mode=self.options.item_pool_mode.current_key,
            location_ids=[loc["ap_code"] for loc in self.included_locations],
            pool_item_ids=self.pool_ids,
            vanilla_rewards=self.vanilla_rewards,
            scan_upgrades=self.scan_upgrades,
        )
