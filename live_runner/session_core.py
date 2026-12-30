"""Construction and bookkeeping of the runner session: state, slot attach, log, summary and status."""

from __future__ import annotations

import collections
import concurrent.futures
import json
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional

from bridge import stage_item_detector as sid, state_unit_detector as sud
from bridge.acquisition_check_source import AcquisitionCheckSource
from bridge.campaign_state import CampaignTracker
from bridge.catalog import CHAPTER_METHOD, GOAL_CAMPAIGN_CLEAR, GOAL_CHAPTER_FLAG, GOAL_CHAPTER_STARTED
from bridge.chapter_check_source import ChapterCheckSource
from bridge.checkpoint_check_source import CheckpointCheckSource
from bridge.delivery_echo import EchoGuard
from bridge.enhance_level_check_source import EnhanceLevelCheckSource
from bridge.ipc import ObserverSnapshot
from bridge.journal import init_grant_binding, init_save_tracking, Journal
from bridge.mission_check_source import MissionCheckSource
from bridge.native_session_grant import SessionGrantCoordinator, WEAPON_ALLOWLIST
from bridge.stage_item_check_source import slot_scope, StageItemCheckSource
from bridge.weapon_level_check_source import WeaponLevelCheckSource
from bridge.weapon_pickup_check_source import load_weapon_rack_bindings, WeaponRackCheckSource
from live_runner.constants import (
    ACQ_BASE_NAME, ACQ_SETTLED_NAME, CH_BASE_NAME, CP_BASE_NAME, ECHO_FILE_NAME, EL_BASE_NAME, GOAL_NAME,
    MS_BASE_NAME, SessionError, SI_BASE_NAME, SU_BASE_NAME, UNLOCK_ONLY_FILE_NAME, WEAPON_SCENE_STABLE_SECONDS,
    WEAPON_SCENE_STABLE_SHELTER_SECONDS, WEAPON_SETTLE_SECONDS, WEAPON_SPACING_SECONDS, WEAPON_UI_QUIET_SECONDS,
    WL_BASE_NAME, WR_BASE_NAME, WR_BASE_SCHEMA, WR_SETTLED_NAME, WR_SETTLED_SCHEMA,
)
from live_runner.grant_config import GrantConfig
from live_runner.session_store import (
    load_acq_baseline, load_acq_settled, load_chapter_baseline, load_checkpoint_baseline, load_enhance_baseline,
    load_goal_state, load_mission_baseline, load_unlock_only, load_weapon_baseline, verify_state_files,
    write_slot_info,
)


class SessionCoreMixin:
    _deliver_after_goal = False
    _goal_sent = False
    _goal_enabled = False
    _goal_source: Optional[str] = None
    _goal_disabled_logged = False
    _goal_summary: Optional[tuple] = None

    def __init__(self, *, journal: Journal, catalog, table, masks: dict[int, int],
                 state_unit_bindings: dict[int, int], seed: str, slot_name: str, run_dir: Path,
                 grants: str = "off", grant_cfg: Optional[GrantConfig] = None,
                 grant_pump_factory: Optional[Callable[[Path], Optional[Callable[[], None]]]] = None,
                 state_dir: Optional[Path] = None, journal_path: Optional[str] = None,
                 team: int = 0, session_meta: Optional[Path] = None, goal: str = "on",
                 watch_names: Optional[dict] = None, grant_ceiling: Optional[frozenset] = None,
                 notify: str = "off",
                 weapon_items: Optional[dict] = None, weapon_settle_seconds: float = WEAPON_SETTLE_SECONDS,
                 weapon_ui_quiet_seconds: float = WEAPON_UI_QUIET_SECONDS,
                 clock: Callable[[], float] = time.monotonic, save_aware: bool = False,
                 save_guard: bool = False,
                 redeliver_weapons: bool = False, boot_gate: Optional[bool] = None,
                 deliver_after_goal: bool = False, tutorial_hold: bool = False) -> None:
        # Tutorial hold: no receipt is delivered until the intro is finished. Checks are never held.
        self._tutorial_hold = bool(tutorial_hold)
        # After the goal fired there are no more native deliveries: a release burst would pop acquisition UI
        # during the credits and steal input. goal_sent is persisted, so a resumed runner is held too.
        # deliver_after_goal opts out.
        self._deliver_after_goal = bool(deliver_after_goal)
        self._goal_source: Optional[str] = None
        self._goal_disabled_logged = False
        self._goal_summary: Optional[tuple] = None       # (count, clock) of the last summary feed line
        self._wg_settle, self._wg_quiet, self._wg_clock = (
            float(weapon_settle_seconds), float(weapon_ui_quiet_seconds), clock)
        # Boot-bound sessions are on for the real game. An in-process mock host is one Lua state for the whole
        # run, so it keeps the single-bootstrap flow unless a test asks for the gate.
        self._boot_gate = (grants == "proven" and grant_pump_factory is None) if boot_gate is None else bool(boot_gate)
        self._gb_last: Any = None                        # (boot_id, sequence) of the last observer read
        self._gb_boot: Optional[str] = None              # boot whose sequence advanced last (main thread)
        self._gb_fresh_at: Optional[float] = None        # clock of that advance
        self._gb_first_seen: dict = {}                   # boot -> clock it was first read (bounded)
        self._hs_armed: Optional[dict] = None            # bootstrap on disk (its hello not yet taken into a session)
        self._hs_session: Optional[dict] = None          # handshake of the open session (nonce, child, bound boot)
        self._rearm_n = 0
        self._rearm_next: Optional[float] = None
        self._nosess_logged: set = set()                 # (boot, reason) of no-session deferrals already logged
        self._redeliver_logged: set = set()              # (receipt, boot) whose grant_redeliver line was written
        self._log_lock = threading.Lock()                # the worker logs from its own thread
        self._wg_ready_since: Optional[float] = None     # game mode ready continuously since (clock)
        self._rg_reason: Optional[str] = None             # last logged general ready-gate reason
        self._wg_pc_key: Any = None                      # (boot_id, next_pseq) last seen in a known popup_capture block
        self._wg_pc_change: Optional[float] = None       # clock of the last snapshot in which that key advanced
        self._wg_pc_ok = False
        self._wg_reason: Optional[str] = None
        self._defer_logged: dict = {}                    # receipt index -> (event, normalised reason) last logged
        self._wg_stable, self._wg_stable_shelter, self._wg_spacing = (
            WEAPON_SCENE_STABLE_SECONDS, WEAPON_SCENE_STABLE_SHELTER_SECONDS, WEAPON_SPACING_SECONDS)
        self._wg_scene_key: Any = None                   # sorted current scene hashes (None = unknown / not ready)
        self._wg_scene_since: Optional[float] = None     # clock when that scene identity was first seen
        self._wg_pause_n: Optional[int] = None           # warp_state pause list_count, when present
        self._wg_last_pub: Optional[float] = None        # clock of the last weapon publish
        self._weapon_items = {int(k): int(v) for k, v in (weapon_items or {}).items()
                              if int(v) in WEAPON_ALLOWLIST}
        if notify not in ("on", "off"):
            raise SessionError("--notify must be on or off")
        self._notify = notify
        # Save-aware delivery and the wrong-save guard are off by default.
        self._save_aware, self._save_guard = bool(save_aware), bool(save_guard)
        self._redeliver_weapons = bool(redeliver_weapons)   # re-deliver weapon grants lost unsaved too
        self._guard_seen: Any = None
        self._guard_polls = 0
        self._guard_pending = False
        self._guard_slot: Optional[int] = None           # slot and classification of the load being evaluated
        self._guard_kind = "manual"
        self._guard_notready = 0                         # not-ready polls since the last load; non-zero: a reload
        self._guard_last_load_at: Optional[float] = None
        self._guard_nomark: set = set()                  # (boot, seq) of system or ambiguous slot-0 loads: no marking
        self._save_load_key: Any = None                 # (boot_id, load seq) of the last evaluated real-slot load
        self._guard_load_seq = 0                         # snapshot sequence at which the pending load was first seen
        self._mark_seen: Any = None                      # (boot_id, load_count) whose marking is pending or done
        self._mark_pending = False
        self._save_obs_bad = False                       # a malformed save_observer block was logged
        self._save_seen: set = set()                     # (boot_id, kind, seq) already journalled this run
        self._save_boot: Optional[str] = None            # boot of the last fresh snapshot
        self._save_fresh_at: Optional[float] = None
        self._save_complete: set = set()                 # boots this run marked complete
        self._wrong_save: Optional[str] = None           # mismatch reasons while grants are blocked
        self._wrong_save_load_seq: Any = None            # load event seq the block was judged on
        self._wrong_save_lineage_only = False            # the block rests only on missing_saved
        self._lineage_seen_present: set = set()          # unit hashes whose watched mask was observed set this run
        self.rack_placeholder_qty = 0                    # above 0: a Lunafilament placeholder per accepted rack check
        self.rem_echo_enabled = False                    # --rem-echo: _rem_delivery_echo sends the check, else it logs
        self.rack_check_on_inspect = False              # True: the first rack_inspect sends the weapon check
        self.rack_markers_root: Optional[str] = None     # data root: write pragmata_ap/rack_markers.json when set
        self._rack_markers_last: Optional[list] = None
        self._node_markers_last: Optional[list] = None   # last pending_node_perk_ids written (node_markers.json)
        self.suppress_keys_root: Optional[str] = None    # data root: write pragmata_ap/suppress_keys.json when set
        self._suppress_keys_last: Optional[dict] = None
        self._suppress_keys_t = 0.0                      # wall time of the last file write (written_at refresh)
        self.stamp_shop_root: Optional[str] = None       # data root: write pragmata_ap/stamp_shop.json when set
        self.stamp_shop_hint = 0                         # LocationScouts create_as_hint value (0 is silent)
        self.stamp_scout: dict = {}                      # location id -> {item, player, flags}, shared by connections
        self._stamp_static: Optional[tuple] = None       # (rows, coin catalog item), derived once from the catalog file
        self._stamp_shop_last: Optional[dict] = None
        self._stamp_shop_t = 0.0                         # wall time of the last file write
        self._stamp_shop_check_t = 0.0                   # monotonic time of the last rebuild
        self._stamp_shop_cleared = False                 # a stale file of an earlier run was removed
        self.draft_positions: dict = {}                  # draft guid -> world_position, set by the entry point
        self._owned_perks: Optional[frozenset] = None    # perk ids unlocked per the last fresh block (None = unknown)
        self._owned_perks_boot: Optional[str] = None
        self._ap_perks_pending: dict = {}                # perk id -> clock of an AP delivery, until a block shows it
        self._unlocked_weapons: Optional[frozenset] = None   # weapon ids unlocked per the last fresh block
        self._unlocked_weapons_boot: Optional[str] = None
        self._perk_rows: Optional[dict] = None           # perk id -> own 'Ability Purchased' / node row ap code
        self._supp_static: Optional[dict] = None         # per-slot static key lists (built at attach_slot)
        self._rs_floor: dict[str, int] = {}              # boot -> next reward_suppress seq (in-memory run baseline)
        self._save_guard_logged: Optional[str] = None
        if self._save_aware or self._save_guard:
            init_save_tracking(journal)
        if goal not in ("on", "off"):
            raise SessionError("--goal must be on or off")
        if grants not in ("off", "proven"):
            raise SessionError("--grants must be off or proven")
        if grants == "proven" and grant_cfg is None:
            raise SessionError("--grants proven needs the session grant arguments")
        self.journal, self.catalog, self.table = journal, catalog, table
        self._tutorial_held: set = set()                 # receipt indexes held by the tutorial hold
        self._tutorial_intro_boots: set = set()          # boots with a ready poll before the intro-finished signal
        self._tutorial_done = self._tutorial_hold and self._tutorial_meta_get() == "1"
        self.masks, self._state_unit_all = masks, state_unit_bindings
        self.seed, self.slot_name, self.run_dir = seed, slot_name, run_dir
        self.scope = slot_scope(seed, slot_name)
        self.grants, self.grant_cfg, self._pump_factory = grants, grant_cfg, grant_pump_factory
        self.counters: collections.Counter = collections.Counter()
        self._baseline_block_reasons: dict = {}
        self.slot = None
        self._last: Optional[tuple[str, int]] = None
        self._prev: Optional[ObserverSnapshot] = None
        self._stage: Optional[StageItemCheckSource] = None
        self._acq: Optional[AcquisitionCheckSource] = None
        self._state_unit_base: Optional[frozenset[int]] = None
        self._state_unit_prev: Optional[ObserverSnapshot] = None
        # Sim residue hold: see _state_unit_sim_residue.
        self._state_unit_last_bits: Optional[dict] = None        # unit -> bits of the last fresh known non-sim block
        self._state_unit_presim: Optional[dict] = None           # the above, frozen at the sim entry (None = unknown)
        self._state_unit_hold: dict[int, int] = {}               # held binding key -> its bits when held
        self._state_unit_hold_pending: set[int] = set()          # bound keys of a sim exit not yet compared
        self._state_unit_released: dict[int, int] = {}           # released key -> its residue bits
        self._sent: set[int] = set()
        self._handled: set[int] = set()
        self._session: Optional[SessionGrantCoordinator] = None
        self._lease_next: Optional[float] = None         # monotonic time of the next lease renewal
        self._session_pending: Optional[SessionGrantCoordinator] = None   # built, hello not seen yet
        self._hello_wait_logged = False
        self._grants_stopped: Optional[str] = None
        self.team = team
        self.state_dir = state_dir or run_dir           # persistent baselines live here
        self._meta = session_meta                       # session.json (sha256 of every state file)
        self._journal_path = journal_path
        # Validate every persisted state file before anything is opened or marked.
        if session_meta is not None:
            verify_state_files(self.state_dir, session_meta)
        p = self.state_dir / ACQ_BASE_NAME
        self._acq_base: dict[str, int] = load_acq_baseline(p, self.scope) if p.is_file() else {}
        p = self.state_dir / ACQ_SETTLED_NAME
        self._acq_settled: dict[str, list[int]] = load_acq_settled(p, self.scope) if p.is_file() else {}
        for name, mod in ((SI_BASE_NAME, sid), (SU_BASE_NAME, sud)):
            if (self.state_dir / name).is_file():
                try:
                    mod.load_baseline(str(self.state_dir / name), scope=self.scope)
                except (mod.BaselineError, OSError) as exc:
                    raise SessionError(f"{name}: {exc}") from None
        self._acq_first_read = True
        # Weapon rack source state: boot -> next_wseq ring floor, and boot -> settled wseqs.
        p = self.state_dir / WR_BASE_NAME
        self._wr_base: dict[str, int] = load_acq_baseline(p, self.scope, WR_BASE_SCHEMA) if p.is_file() else {}
        p = self.state_dir / WR_SETTLED_NAME
        self._wr_settled: dict[str, list[int]] = (load_acq_settled(p, self.scope, WR_SETTLED_SCHEMA)
                                                  if p.is_file() else {})
        self._wr: Optional[WeaponRackCheckSource] = None
        self._wr_bad: Optional[str] = None
        self._goal_mode, self._names = goal, dict(watch_names or {})
        self._chapter: Optional[ChapterCheckSource] = None
        p = self.state_dir / CH_BASE_NAME
        self._ch_base: Optional[dict[int, int]] = load_chapter_baseline(p, self.scope) if p.is_file() else None
        p = self.state_dir / GOAL_NAME
        self._goal_sent: bool = load_goal_state(p, self.scope) if p.is_file() else False
        self._ab_prev: Optional[ObserverSnapshot] = None
        self._goal_on_wire = False
        self._ceiling = frozenset(grant_ceiling) if grant_ceiling else self.families
        self._goal_hash: Optional[int] = None
        self._goal_cleared_hashes: frozenset = frozenset()
        self._goal_enabled = False
        self._mission: Optional[MissionCheckSource] = None
        self._campaign: Optional[CampaignTracker] = None
        self._weapon: Optional[WeaponLevelCheckSource] = None
        self._enhance: Optional[EnhanceLevelCheckSource] = None
        p = self.state_dir / EL_BASE_NAME
        self._el_base: Optional[dict[int, int]] = load_enhance_baseline(p, self.scope) if p.is_file() else None
        self._checkpoint: Optional[CheckpointCheckSource] = None
        p = self.state_dir / CP_BASE_NAME
        self._cp_base: Optional[dict[int, int]] = load_checkpoint_baseline(p, self.scope) if p.is_file() else None
        p = self.state_dir / WL_BASE_NAME
        self._wl_base: Optional[dict[int, int]] = load_weapon_baseline(p, self.scope) if p.is_file() else None
        p = self.state_dir / MS_BASE_NAME
        self._ms_base: Optional[dict[int, int]] = load_mission_baseline(p, self.scope) if p.is_file() else None
        self._echo = EchoGuard(Path(self.state_dir) / ECHO_FILE_NAME)
        self._unlock_only_path = Path(self.state_dir) / UNLOCK_ONLY_FILE_NAME
        self._unlock_only: set = load_unlock_only(self._unlock_only_path)   # receipts delivered unlock-only
        self._early_toasted: set = set()                 # receipts whose receive toast was written in this run
        self._echo_shared: dict = {}
        self._in_sim = False
        self._in_shelter = False                         # known-Shelter scene (longer weapon gate)
        self._sim_deferred: set[int] = set()
        self._defer_lock = threading.Lock()              # worker adds to _sim_deferred, the main thread swaps it
        self._executor: Optional[concurrent.futures.ThreadPoolExecutor] = None
        self._futs: list[concurrent.futures.Future] = []
        self._stop_evt = threading.Event()
        self._wj: Optional[Journal] = None              # worker-thread-only Journal connection
        self._log = open(run_dir / "run_log.jsonl", "a", encoding="utf-8")
        if grants == "proven":
            init_grant_binding(journal)
            self.counters["resume_marked_ambiguous"] = journal.mark_unresolved_deliveries_ambiguous()
            if self.counters["resume_marked_ambiguous"]:        # boot and nonce: previous run's grant_intent_context
                self.log("resume_marked_ambiguous", count=self.counters["resume_marked_ambiguous"])

    def attach_slot(self, agreement) -> None:
        """Build the check sources for a validated slot agreement (after the handshake, or a synthetic slot)."""
        self.slot = agreement
        try:  # slot info is tracker input only; never fatal
            write_slot_info(self.state_dir, self.seed, self.slot_name, agreement)
        except Exception as e:  # noqa: BLE001
            self.log("slot_info_write_failed", error=str(e)[:200])
        self._si_bind = {k: v for k, v in self.catalog.stage_item_bindings().items()
                         if v in agreement.location_ids}
        self._state_unit_bind = {h: a for h, a in self._state_unit_all.items() if a in agreement.location_ids}
        self._log_echo_shared()
        self._acq = AcquisitionCheckSource(self.journal, self.catalog, agreement, self.table,
                                           seed=self.seed, slot_name=self.slot_name)
        if not all(hasattr(self._acq, a) for a in ("_ctx_boot", "_box_opens", "_settled")):
            raise SessionError("AcquisitionCheckSource internals changed; settled persistence unavailable")
        goal = getattr(self.catalog, "goal", None)
        leaves = goal.leaves() if (goal is not None and self._goal_mode == "on") else ()
        cleared = [l.chapter_hash for l in leaves if l.method == CHAPTER_METHOD]
        started = [l.chapter_hash for l in leaves if l.method == GOAL_CHAPTER_STARTED]
        chapters = cleared + started
        goal_flags = [(l.chapter_hash, l.flag_index, l.boss_end_object_id)
                      for l in leaves if l.method == GOAL_CHAPTER_FLAG]
        self._goal_cleared_hashes = frozenset(cleared)
        self._goal_enabled = bool(leaves)
        self._goal_hash = chapters[0] if chapters else None
        self._chapter = ChapterCheckSource(self.journal, self.catalog, agreement, seed=self.seed,
                                           slot_name=self.slot_name, baseline=self._ch_base,
                                           goal_chapter=cleared, goal_started=started, goal_flags=goal_flags)
        self._mission = MissionCheckSource(self.journal, self.catalog, agreement, seed=self.seed,
                                           slot_name=self.slot_name, baseline=self._ms_base)
        self._weapon = WeaponLevelCheckSource(self.journal, self.catalog, agreement, seed=self.seed,
                                              slot_name=self.slot_name, baseline=self._wl_base)
        self._checkpoint = CheckpointCheckSource(self.journal, self.catalog, agreement, seed=self.seed,
                                                 slot_name=self.slot_name, baseline=self._cp_base)
        self._enhance = EnhanceLevelCheckSource(self.journal, self.catalog, agreement, seed=self.seed,
                                                slot_name=self.slot_name, baseline=self._el_base)
        self._campaign = CampaignTracker() if any(l.method == GOAL_CAMPAIGN_CLEAR for l in leaves) else None
        try:
            wr_bind = load_weapon_rack_bindings(self.catalog, agreement.location_ids)
        except ValueError as exc:                        # CatalogError: fail closed, nothing bound
            raise SessionError(f"weapon rack bindings: {exc}") from None
        self._wr = WeaponRackCheckSource(self.journal, self.catalog, agreement, seed=self.seed,
                                         slot_name=self.slot_name, bindings=wr_bind,
                                         baseline=self._wr_base, settled=self._wr_settled)
        self.counters["weapon_rack_bindings"] = len(self._wr.bindings)
        self.log("weapon_rack_bindings", weapons=len(self._wr.bindings),
                 racks=sum(len(b.racks) for b in self._wr.bindings.values()))
        self.counters.update(chapter_bindings=len(self._chapter.bindings), goal_enabled=int(self._goal_enabled),
                      mission_bindings=len(self._mission.bindings),
                      weapon_bindings=len(self._weapon.bindings), enhance_bindings=len(self._enhance.bindings),
                      checkpoint_bindings=len(self._checkpoint.bindings), campaign_goal=int(self._campaign is not None),
                      goal_sent=int(self._goal_sent))
        self.counters.update(si_bindings=len(self._si_bind), su_bindings=len(self._state_unit_bind),
                      acq_slot_locations=len(self._acq.slot_location_ids),
                      slot_locations=len(agreement.location_ids))
        self.log("slot", si_bindings=len(self._si_bind), su_bindings=len(self._state_unit_bind),
                 acq_locations=len(self._acq.slot_location_ids))
        self.write_suppress_keys()
        self.write_stamp_shop()
        if self.grants == "proven":
            self._child = self._arm_bootstrap(first=True)["child"]
            self._pump = self._pump_factory(Path(self.grant_cfg.data_root)) if self._pump_factory else None
            self.log("grant_bootstrap_prepared", nonce=self._hs_armed["nonce"], boot_gate=self._boot_gate)

    def log(self, event: str, **counts: Any) -> None:
        line = json.dumps(dict(counts, event=event, t=round(time.time(), 3)), sort_keys=True) + "\n"
        with self._log_lock:
            self.last_event_t = time.time()
            if event in ("connected", "reconnected"):
                self.connected = True
            elif event == "connection_lost":
                self.connected = False
            self._log.write(line)
            self._log.flush()

    def summary(self) -> dict:
        out = dict(sorted(self.counters.items()))
        th, thn, sg = self.tutorial_status()
        out.update(tutorial_hold=th, tutorial_held_count=thn, save_guard=sg)
        out.update(pending=len(self.journal.pending_checks()), sendable=len(self.sendable()) if self.slot else 0,
                   sent_distinct=len(self._sent), confirmed=len(self.journal.confirmed_checks()),
                   receipts_journalled=self.journal.receipt_count(),
                   accepted_events=self.journal.accepted_event_count(),
                   quarantine=len(self.journal.quarantine_entries()),
                   grants=self.grants, grants_stopped=self._grants_stopped or "",
                   weapon_gate_reason=self._wg_reason or "",
                   grant_families=sorted(self.families) if self.grants == "proven" else [],
                   connected=bool(getattr(self, "connected", False)),
                   last_event_t=round(getattr(self, "last_event_t", 0.0), 3))
        return out

    def write_status(self, name: str = "status.json", **extra: Any) -> dict:
        s = dict(self.summary(), **extra)
        tmp = self.run_dir / (name + ".tmp")
        tmp.write_text(json.dumps(s, sort_keys=True), encoding="utf-8")
        os.replace(tmp, self.run_dir / name)
        return s

    def close(self) -> None:
        self.shutdown_grants()
        self._log.close()
