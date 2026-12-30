"""Options for the PRAGMATA world. Keys mirror data.LOCATION_SETS / ITEM_POOL_MODES."""

from __future__ import annotations

from dataclasses import dataclass

from Options import Choice, OptionDict, OptionList, OptionSet, PerGameCommonOptions, Range, Toggle, Visibility

from . import data


class LocationSet(Choice):
    """Which locations become checks.

    detectable_now: only locations the mod can already detect reliably.
    default_enabled: every location that is enabled by default.
    all: every known location, including experimental ones.
    """

    display_name = "Location Set"
    visibility = Visibility.none  # fixed at default_enabled for players
    option_detectable_now = 0
    option_default_enabled = 1
    option_all = 2
    default = 1  # default_enabled (it differs from detectable_now only by the loose pickups)


class ItemPoolMode(Choice):
    """Which items are shuffled into the item pool.

    proven_broad (default): the full pool - resources, Red Gate Keys, Earth Memories, abilities, hacking nodes,
    weapons (including the Pulse Carbine), Cabin Coins, Pure Lunum and mods. Field Unit Printers in the levels stay
    locked until you receive their weapon.
    The other modes are smaller test pools: proven_delivery_only (only Lunafilament and Upgrade Components, the rest
    becomes filler), vanilla_shuffle (every vanilla reward stays in the pool), proven_resources,
    proven_plus_keys_perks, proven_plus_keys_perks_weapons, proven_plus_keys_perks_weapons_inventory and
    proven_plus_keys_perks_weapons_inventory_mods (each adds the named item families).
    Rewards behind Red Gates need a Red Gate Key in every mode that includes the keys.
    """

    display_name = "Item Pool Mode"
    visibility = Visibility.none  # fixed at proven_broad for players
    option_proven_delivery_only = 0
    option_vanilla_shuffle = 1
    option_proven_resources = 2
    option_proven_plus_keys_perks = 3
    option_proven_plus_keys_perks_weapons = 4
    option_proven_plus_keys_perks_weapons_inventory = 5
    option_proven_plus_keys_perks_weapons_inventory_mods = 6
    option_proven_broad = 7
    default = 7


class VanillaRewards(Choice):
    """What happens to the game's own rewards at check locations.

    suppress (default): the game's reward is suppressed and the location's AP item is sent instead. Cabin Coins,
    Training Data and Red Gate Keys become progression items: Stamp Club cells need Cabin Coins, gated training sims
    need their Training Data.
    keep: developer option only; generation refuses it unless a hidden developer switch is set.
    """

    display_name = "Vanilla Rewards"
    visibility = Visibility.none  # fixed at suppress for players
    option_suppress = 0
    option_keep = 1
    default = 0


class ScanUpgrades(Choice):
    """How the scan upgrades Object Scan and Bot Scan are obtained.

    with_scan (default): they are not in the item pool; the mod unlocks both as soon as you own the story ability
    Scan.
    in_pool: both are AP items; their printer entries stay hidden until you receive them.
    """

    display_name = "Scan Upgrades"
    option_with_scan = 0
    option_in_pool = 1
    default = 0


class LunafilamentPickups(Toggle):
    """Make the loose Lunafilament pickups in the levels checks (about 140 locations).

    Off (default): they stay normal pickups and no locations are created for them. Treasure boxes, containers and
    data logs that contain Lunafilament are not affected by this option.
    """

    display_name = "Lunafilament Pickups"
    visibility = Visibility.none  # fixed off for players


class StampClubChecks(Toggle):
    """Make the Stamp Club cells and bingo rewards checks (69 checks).

    On (default): every Stamp Club cell and bingo reward is a check, and its normal reward is replaced by a randomized item.
    Off: the Stamp Club is left exactly as in the normal game and has no checks.
    """

    display_name = "Stamp Club Checks"
    default = 1


class TrainingSimChecks(Toggle):
    """Make clearing a Training Sim a check (30 checks).

    Each training sim's clear is one check. Individual sim objectives are not checks, so you never have to complete
    all of them.
    On (default): clearing each sim sends a check, and the Training Data you need to unlock sims is randomized.
    Off: no sim checks and Training Data is not randomized; sims keep their normal rewards.
    """

    display_name = "Training Sim Checks"
    default = 1


class DataLogChecks(Toggle):
    """Make reading a Data Log a check (53 checks).

    On (default): every data log is a check.
    Off: data logs are left as in the normal game and have no checks.
    """

    display_name = "Data Log Checks"
    default = 1


class EarlyAbilities(OptionSet):
    """Abilities that Archipelago should place early, among the first checks you can reach.

    Pick any of: Ability: Overdrive, Ability: Lim Eraser, Ability: Cleanse, Ability: Deletion Protocol.
    Leave empty for normal item placement. The ability is still a randomized item that you receive from a check.
    """

    display_name = "Early Abilities"
    valid_keys = frozenset(data.EARLY_ABILITY_NAMES)
    default = frozenset()


class DevAllowKeepRewards(Toggle):
    """Developer option: allow vanilla_rewards: keep."""

    display_name = "Dev: Allow Keep Rewards"
    visibility = Visibility.none


class SuppressSpareCoins(Range):
    """Hidden / advanced: extra Cabin Coins (replacing filler) beyond the counted stamp club coin target in suppress mode."""

    display_name = "Suppress Spare Coins"
    visibility = Visibility.none
    range_start = 0
    range_end = 10
    default = 2


class TestPlacementItems(OptionList):
    """Developer option: catalog item names forced, in order, into eligible locations of test_placement_regions.

    Each name takes one copy out of this item_pool_mode's pool (generation fails when the pool has no copy left) and is
    locked into an unused location of a supported detection type (data.TEST_PLACEMENT_TYPES, detectable_now, no
    ability requirement), picked with the world's seeded random. Region-restricted, not early_items. Empty = off.
    slot_data is unchanged.
    """

    display_name = "Test Placement Items"
    visibility = Visibility.none
    default = ()


class TestPlacementRegions(OptionList):
    """Developer option: catalog regions test_placement_items / test_placement_pins may use (default prologue +
    Sector 1)."""

    display_name = "Test Placement Regions"
    visibility = Visibility.none
    valid_keys = data.test_placement_region_keys(data.load_bundled().catalog)
    default = list(data.TEST_PLACEMENT_DEFAULT_REGIONS)


class TestPlacementPins(OptionDict):
    """Developer option: {catalog item name: catalog location name} test items locked into an exact location.

    Pins are placed before test_placement_items. Each pin takes one copy of its item out of this item_pool_mode's pool
    and is locked into exactly that location, which must pass the same eligibility rule as the random placements: an
    included location of a supported detection type (data.TEST_PLACEMENT_TYPES, detectable_now, no ability
    requirement) in test_placement_regions, not a Red Gate location, pinned only once. Independent of
    test_placement_items: an item listed in both needs two pool copies. Unknown item / location, an ineligible or
    duplicate location, or an item without a pool copy -> OptionError. Empty = off (no extra random draw).
    slot_data is unchanged. The developer's local-session tool takes it as: generate --test-placement-pin "Item=Location" (repeatable).
    """

    display_name = "Test Placement Pins"
    visibility = Visibility.none
    default = {}


@dataclass
class PragmataOptions(PerGameCommonOptions):
    location_set: LocationSet
    item_pool_mode: ItemPoolMode
    vanilla_rewards: VanillaRewards
    scan_upgrades: ScanUpgrades
    stamp_club_checks: StampClubChecks
    training_sim_checks: TrainingSimChecks
    data_log_checks: DataLogChecks
    early_abilities: EarlyAbilities
    lunafilament_pickups: LunafilamentPickups
    dev_allow_keep_rewards: DevAllowKeepRewards
    suppress_spare_coins: SuppressSpareCoins
    test_placement_items: TestPlacementItems
    test_placement_regions: TestPlacementRegions
    test_placement_pins: TestPlacementPins
