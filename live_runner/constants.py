"""Shared constants, file names and error types of the live-session runner."""

from __future__ import annotations

import re


class SessionError(RuntimeError):
    """A refused configuration (nothing is created when raised before the run dir)."""


class ReconnectBudgetExhausted(RuntimeError):
    """Transient reconnect failures outlasted ``--reconnect-budget`` for one outage."""


DECODE_PERK_ID = 1585667794                     # tutorial node Decode: randomized like every other node
HACKING_NODE_FAMILY_ITEM = 2943986455           # every node pickup grants this family item (perk = selector)
VANILLA_PERK_IDS_MAX = 64
PERK_PENDING_SECONDS = 30.0      # an AP-delivered perk counts as owned this long, until enhance_levels shows it
# suppress_keys primary_weapon_block: the Pulse Carbine, the only pooled primary weapon. Its vanilla container and two
# racks are withheld while the AP item is pooled and not unlocked.
PRIMARY_BLOCK_WEAPON_ID = 1028629837
# suppress_keys story_ability_block_ids (overdrive_block.lua): the story's free grant of these perks is skipped while
# the AP item is pooled and the perk is not owned. The story Scan perk (2481915581) stays vanilla.
RED_GATE_SYNC_SCHEMA = "pragmata.red_gate_sync/1"    # suppress_keys.json block for red_gate_sync.lua
STAMP_SHOP_SCHEMA = "pragmata.stamp_shop/1"          # pragmata_ap/stamp_shop.json (shop display and reserve)
STAMP_SHOP_FILE = "stamp_shop.json"
STAMP_COIN_ITEM_NAME = "Cabin Coin"
STAMP_SHOP_MIN_PERIOD = 1.0                          # seconds between stamp_shop rebuilds
STAMP_SCOUT_FLAG_PROGRESSION = 1                     # NetworkItem.flags bit 0 (AP network protocol)

RED_GATE_GENERIC_KEY_ID = 2429803748                 # the vanilla generic "Red Gate Key" inventory item
RED_GATE_RADIUS_M = 20.0
STORY_ABILITY_BLOCK_PERK_IDS = (1908363473, 3553535700, 4251594225, 3372994762)

ALLOWED_HOSTS = ("127.0.0.1", "localhost")
MAX_INTERVAL = 0.25
DEFAULT_INTERVAL = 0.2
MAX_OBSERVER_BYTES = 16 * 1024 * 1024
# The Lua runner refuses a lifetime above 3600 s measured against its whole-second clock; keep a 60 s margin.
GRANT_WINDOW_SECONDS = 3540.0
# The authorization is a lease of --valid-seconds (at most GRANT_WINDOW_SECONDS), rewritten every
# --lease-renew-seconds (default lease/3) until --max-session-seconds (at most the Lua 12 h ceiling).
MAX_SESSION_SECONDS = 43200.0
LEASE_RETRY_SECONDS = 2.0                # after a transient renewal write failure
BOOT_DIR, CHILD_DIR = "pragmata_ap", "session_grant"
STATUS_EVERY_SECONDS = 5.0
MAX_GRANT_QUEUE = 8
RECONNECT_BACKOFF = (0.5, 30.0)
RECONNECT_BUDGET_SECONDS = 600.0
SESSION_SCHEMA = "pragmata.v3_session/1"
LOCK_NAME = "session.lock"
ACQ_BASE_NAME, ACQ_SETTLED_NAME = "acquisition_baseline.json", "acquisition_settled.json"
SI_BASE_NAME, SU_BASE_NAME = "stage_item_baseline.json", "state_unit_baseline.json"
CH_BASE_NAME, GOAL_NAME = "chapter_baseline.json", "goal_state.json"
MS_BASE_NAME, WL_BASE_NAME = "mission_baseline.json", "weapon_baseline.json"
CP_BASE_NAME, EL_BASE_NAME = "checkpoint_baseline.json", "enhance_baseline.json"
WR_BASE_NAME, WR_SETTLED_NAME = "weapon_rack_baseline.json", "weapon_rack_settled.json"
STATE_FILES = (ACQ_BASE_NAME, ACQ_SETTLED_NAME, SI_BASE_NAME, SU_BASE_NAME, CH_BASE_NAME, GOAL_NAME,
               MS_BASE_NAME, WL_BASE_NAME, CP_BASE_NAME, EL_BASE_NAME, WR_BASE_NAME, WR_SETTLED_NAME)
WR_BASE_SCHEMA, WR_SETTLED_SCHEMA = "pragmata.v3_weapon_rack_baseline/1", "pragmata.v3_weapon_rack_settled/1"
CH_BASE_SCHEMA, GOAL_SCHEMA = "pragmata.v3_chapter_baseline/1", "pragmata.v3_goal_state/1"
MS_BASE_SCHEMA, WL_BASE_SCHEMA = "pragmata.v3_mission_baseline/1", "pragmata.v3_weapon_baseline/1"
CP_BASE_SCHEMA = "pragmata.v3_checkpoint_baseline/1"
EL_BASE_SCHEMA = "pragmata.v3_enhance_baseline/1"
MAX_ABILITY_LOG = 16
MAX_LOGGED_TRANSITIONS = 8
ACQ_BASE_SCHEMA, ACQ_SETTLED_SCHEMA = "pragmata.v3_acq_baseline/1", "pragmata.v3_acq_settled/1"
MAX_STATE_BYTES = 1024 * 1024
MAX_BASELINE_BOOTS = 4096
MAX_SETTLED_BOOTS = 8
MAX_SETTLED_PER_BOOT = 256
MAX_ASEQ = 2 ** 53
MAX_BOOT_ID_LEN = 256
SAFE_NAME = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
SHA_HEX = re.compile(r"^[0-9a-f]{64}$")

ECHO_FILE_NAME = "delivery_echo.jsonl"
# Receipts delivered unlock-only (weapon_result unlocked_printable) never set the game's found bit 0x80, so the
# save-guard lineage must not count them as missing.
UNLOCK_ONLY_FILE_NAME, UNLOCK_ONLY_SCHEMA = "weapon_unlock_only.jsonl", "pragmata.weapon_unlock_only/1"
ARRIVING_SUFFIX = " - arriving shortly"   # receive toast text written at the first gate deferral of a receipt

SLOT_INFO_NAME = "slot_info.json"

# Python-side weapon pre-gate, a little stricter than the Lua gates (scene unchanged 5 s, or 20 s in the Shelter;
# pause list empty; UI quiet 5 s; 15 s between weapon calls), so a sent request rarely meets a closed Lua gate.
WEAPON_SETTLE_SECONDS = 6.0             # game mode ready continuously
WEAPON_UI_QUIET_SECONDS = 8.0
WEAPON_SCENE_STABLE_SECONDS = 6.0       # same scene id this long (Lua: 5 s)
WEAPON_SCENE_STABLE_SHELTER_SECONDS = 25.0   # ... in the Shelter (Lua: 20 s)
WEAPON_SPACING_SECONDS = 20.0           # between two weapon publishes (Lua: 15 s since the previous weapon call)
# Every family: a request published at boot would wait out the Lua readiness deadline (120 s) at the title screen and
# halt the session. Publish nothing until game mode has been ready this long.
GRANT_READY_SECONDS = 5.0
SAVE_GUARD_LINEAGE_EXTRA_POLLS = 20      # save-guard: extra ready polls to wait for readable ownership bits
SAVE_GUARD_SYSTEM_WINDOW = 8.0          # save-guard: a slot-0 load this soon after another load = system data
SAVE_GUARD_SETTLE_POLLS = 3            # save-guard: ready polls after a load before the fingerprint is evaluated
SAVE_BOOT_DEAD_SECONDS = 20.0           # save-aware: observer.json unchanged this long = the boot ended
# Boot-bound grant sessions: the Lua runner reads the bootstrap once per game boot, so a session is bound to one boot.
# No grant job or delivery intent is written unless the observer shows a live boot (sequence advanced within this
# window) whose Lua runner announced itself on the current bootstrap. A pause only defers.
GRANT_BOOT_ALIVE_SECONDS = 5.0
BOOTSTRAP_REARM_RETRY_SECONDS = 30.0    # a failed re-bootstrap write is retried this much later
GRANT_BIND_SLACK_SECONDS = 5.0          # fallback (unparsable id): boot first seen this soon after hello
# Exact binding: the hello runner_token "sess-<os.time>-<os.clock>-<salt>" and the observer boot_id
# "<os.time>-<floor(os.clock*1000)>" come from the same game process. os.clock is wall seconds since process start,
# so os.time - os.clock is the process start time; a later process starts far more than the tolerance later.
BOOT_MATCH_TOLERANCE_SECONDS = 1.5      # os.time is whole seconds on each side
RUNNER_TOKEN_RE = re.compile(r"sess-(\d{1,12})-(\d{1,9}(?:\.\d{1,9})?)-[A-Za-z0-9._-]{1,128}")
OBSERVER_BOOT_RE = re.compile(r"(\d{1,12})-(\d{1,12})")

# New-game start: the intro is chapter chp_m010 (hash 713143283, catalog region st12). It is done when that chapter's
# cleared count is at least 1, or the game is ready in the Shelter scene (st13_100, reachable only after the intro).
# Either condition latches for the profile.
TUTORIAL_CHAPTER_HASH = 713143283
TUTORIAL_RELEASE_MARKER = "release_tutorial_hold"      # creating this file in the run dir releases the hold once
