"""Vanilla reward suppression of the runner session: suppress-keys file, perk tracking, already-checked notices."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Optional

from bridge.enhance_levels import block_from_snapshot as enhance_level_block, is_fresh as enhance_level_is_fresh
from bridge.grant_mapping import (
    SCAN_STORY_PERK_ID, scan_upgrade_item_id, SCAN_UPGRADE_PERK_NAMES, scan_upgrade_receipt_index,
)
from bridge.ipc import ObserverSnapshot
from bridge.native_session_grant import FAMILY_PERK_UNLOCK, REM_ITEM_IDS, WEAPON_AP_BASE
from bridge.weapon_levels import block_from_snapshot as weapon_level_block, is_fresh as weapon_level_is_fresh
from live_runner.constants import (
    PERK_PENDING_SECONDS, PRIMARY_BLOCK_WEAPON_ID, RED_GATE_GENERIC_KEY_ID, RED_GATE_RADIUS_M, RED_GATE_SYNC_SCHEMA,
    STORY_ABILITY_BLOCK_PERK_IDS, VANILLA_PERK_IDS_MAX,
)


class SuppressMixin:
    def _suppress_static(self) -> dict:
        """Build the per-slot key lists once from the catalog file and the acquisition table (slot locations only)."""
        if self._supp_static is not None:
            return self._supp_static
        raw = json.loads(Path(self.catalog.source_path).read_bytes().decode("utf-8"))
        ids = self.slot.location_ids
        pos = {l.ap_id: l.position for l in getattr(self.table, "locations", ())}
        out: dict = {"containers": [], "boxes": [], "props": [], "sims": [], "rem_gifts": [], "shuffled": []}
        # The generic Red Gate key is not pooled, but the four world key cases must still be suppressed and armed
        # so their checks are sent (red_gate_sync.lua hands out the key).
        gk_ap = {it.get("ap_code") for it in raw.get("items", [])
                 if (it.get("native") or {}).get("item_hash") == RED_GATE_GENERIC_KEY_ID} \
            if getattr(self.catalog, "red_gate_keys", ()) else set()
        eff_pool = self.slot.item_ids_in_pool | gk_ap

        def low(v: Any) -> Optional[str]:
            return v.lower() if isinstance(v, str) and v else None
        box_item: dict = {}          # item ap_code -> pickDropItem candidate ids (item_hash, else source_item_hashes)
        node_perk: dict = {}         # hacking-node item ap_code -> node perk id (selector), Decode included
        for it in raw.get("items", []):
            nat = it.get("native") or {}
            if it.get("family_type") == "hacking_node" and type(nat.get("perk_selector_id")) is int:
                node_perk[it.get("ap_code")] = nat["perk_selector_id"]
            if type(nat.get("item_hash")) is int:
                box_item[it.get("ap_code")] = [nat["item_hash"]]
            else:
                src_h = [h for h in (nat.get("source_item_hashes") or []) if type(h) is int and h > 0]
                if src_h:
                    box_item[it.get("ap_code")] = sorted(set(src_h))
        node_ap: dict = {}           # node perk id -> the slot's 'Hacking Node Acquired' location
        for loc in raw.get("locations", []):
            if loc.get("type") == "hacking_node_acquire" and loc.get("ap_code") in ids \
                    and type((loc.get("source") or {}).get("unit_hash")) is int:
                node_ap[loc["source"]["unit_hash"]] = loc["ap_code"]
        for loc in raw.get("locations", []):
            ap, typ, src = loc.get("ap_code"), loc.get("type"), loc.get("source") or {}
            if typ == "shelter_event" and "rem_gift" in (src.get("tags") or []):
                out["rem_total"] = out.get("rem_total", 0) + 1
            if typ in ("pickup", "container") and loc.get("vanilla_reward") in node_perk:
                # Campaign node pickup: keyed with the per-type check as its ap, only when that location is in the
                # slot. The pickup is suppressed regardless.
                perk = node_perk[loc["vanilla_reward"]]
                sid_, p = low(src.get("spawn_id")), pos.get(ap)
                if p is None:
                    p = self.draft_positions.get(low(src.get("guid")))
                nap = node_ap.get(perk)
                if nap is not None and (sid_ is not None or p is not None):
                    ent = {"ap": nap, "spawn_id": sid_, "pos": None if p is None else [float(x) for x in p],
                           "item_ids": list(box_item.get(loc["vanilla_reward"]) or []), "perk_id": perk}
                    if not ent["item_ids"]:
                        del ent["item_ids"]
                    sh = src.get("assign_scene_id_hash")   # the pickup's area scene id (scope of the marker)
                    if type(sh) is int and 0 < sh <= 0xFFFFFFFF:
                        ent["scene"] = sh
                    out["containers"].append(ent)
                continue
            if ap not in ids:
                continue
            if typ in ("pickup", "container"):
                sid_, p = low(src.get("spawn_id")), pos.get(ap)
                if p is None:               # rows outside the acquisition table: use the draft spawner position
                    p = self.draft_positions.get(low(src.get("guid")))
                vr = loc.get("vanilla_reward")
                if sid_ is not None or p is not None:
                    ent = {"ap": ap, "spawn_id": sid_, "pos": None if p is None else [float(x) for x in p]}
                    vi = box_item.get(loc.get("vanilla_reward"))
                    if vi is not None:      # the vanilla reward's candidate ids: pick_pre skips only on an id match
                        ent["item_ids"] = list(vi)
                    out["containers"].append(ent)
            elif typ == "box" and (loc.get("kind") or {}).get("prefab") == "sm72_053_10" and low(src.get("spawn_id")) \
                    and box_item.get(loc.get("vanilla_reward")) \
                    and loc.get("vanilla_reward") in self.slot.item_ids_in_pool:
                # Training Data Switch prop: an armed props entry keyed by the PropSpawnParam _ID (the spawn_id);
                # the skip event sends the check. Only when the item is pooled.
                ent = {"ap": ap, "guid": low(src.get("spawn_id")), "armed": True,
                       "item_ids": list(box_item[loc["vanilla_reward"]])}
                pp = pos.get(ap)
                if pp is not None:
                    ent["pos"] = [float(x) for x in pp]
                out["props"].append(ent)
            elif typ == "box" and low(src.get("guid")):
                bp = pos.get(ap)
                ent = {"ap": ap, "guid": low(src["guid"])}
                if bp is not None:          # exact scene position for the box driver hook
                    ent["pos"] = [float(x) for x in bp]
                vi = box_item.get(loc.get("vanilla_reward"))
                if vi is not None:          # the vanilla reward's candidate item ids (pickDropItem match)
                    ent["item_ids"] = list(vi)
                out["boxes"].append(ent)
            elif typ == "stage_item_prop":
                # The runtime yields the PropSpawnParam _ID (spawn_id, equal to stage_item_key.guid), not source.guid.
                pg = (low(src.get("spawn_id"))
                      or low(((loc.get("detection") or {}).get("stage_item_key") or {}).get("guid")))
                if pg:
                    ent = {"ap": ap, "guid": pg}
                    pp = pos.get(ap)
                    if pp is None:
                        pp = self.draft_positions.get(low(src.get("guid")))
                    if pp is not None:      # scene position: identity fallback for the Storage Expander window
                        ent["pos"] = [float(x) for x in pp]
                    vi = box_item.get(loc.get("vanilla_reward"))
                    det = loc.get("detection") or {}
                    if (det.get("method") == "reward_gate_prop" or det.get("reward_gate_armed") is True) and vi \
                            and loc.get("vanilla_reward") in eff_pool:
                        # A world key case, capacity holder or Storage Expander prop whose vanilla item is pooled
                        # gets an armed entry; reward_gate.lua also needs the id in shuffled_item_ids.
                        ent.update(armed=True, item_ids=list(vi))
                    out["props"].append(ent)
            elif typ == "training_sim" and type(src.get("mission_id")) is int:
                out["sims"].append({"ap": ap, "mission_id": src["mission_id"]})
            elif (typ == "shelter_event" and "rem_gift" in (src.get("tags") or [])
                  and type(src.get("unit_hash")) is int):
                out["rem_gifts"].append({"ap": ap, "rem_id": src["unit_hash"]})
        pool = self.slot.item_ids_in_pool
        out["shuffled"] = sorted({it["native"]["item_hash"] for it in raw.get("items", [])
                                  if (it.get("ap_code") in pool or it.get("ap_code") in gk_ap)
                                  and type((it.get("native") or {}).get("item_hash")) is int})
        # perk ids of the slot's pooled ability and hacking-node items (printer_gate.lua: not sold at the printer)
        out["pool_perks"] = sorted({(it.get("native") or {}).get(k) for it in raw.get("items", [])
                                    for k in ("perk_id", "perk_selector_id")
                                    if it.get("ap_code") in pool
                                    and it.get("family_type") in ("ability", "hacking_node")
                                    and type((it.get("native") or {}).get(k)) is int})
        # perk ids of the slot's pooled mod items (stamp_gate.lua: a Stamp Club mod reward is not granted)
        out["pool_mod_perks"] = sorted({(it.get("native") or {}).get("perk_selector_id") for it in raw.get("items", [])
                                        if it.get("ap_code") in pool and it.get("family_type") == "mod"
                                        and type((it.get("native") or {}).get("perk_selector_id")) is int})
        # a pooled 'Weapon: Pulse Carbine' is the primary_weapon_block candidate
        out["pool_primary_weapons"] = sorted({(it.get("native") or {}).get("weapon_id") for it in raw.get("items", [])
                                              if it.get("ap_code") in pool and it.get("family_type") == "weapon"
                                              and (it.get("native") or {}).get("weapon_id") == PRIMARY_BLOCK_WEAPON_ID})
        # printer_gate.lua field printer hook: (ap_code, native weapon_id) of every pooled weapon-family item
        out["pool_print_weapons"] = sorted({(it["ap_code"], it["native"]["weapon_id"]) for it in raw.get("items", [])
                                            if it.get("ap_code") in pool and it.get("family_type") == "weapon"
                                            and type((it.get("native") or {}).get("weapon_id")) is int})
        # weapon_state_guard.lua sim node restore: (ap_code, node perk id) of every pooled hacking-node item
        out["pool_nodes"] = sorted({(it["ap_code"], it["native"]["perk_selector_id"]) for it in raw.get("items", [])
                                    if it.get("ap_code") in pool and it.get("family_type") == "hacking_node"
                                    and type((it.get("native") or {}).get("perk_selector_id")) is int})
        # stamp_gate.lua: shop ids (unit hashes) of the slot's Stamp Club rows; None when the catalog has none
        stamp = [l for l in raw.get("locations", []) if l.get("type") in ("stamp_cell", "stamp_bingo")]
        out["stamp_shop_ids"] = sorted({l["source"]["unit_hash"] for l in stamp if l.get("ap_code") in ids
                                        and type((l.get("source") or {}).get("unit_hash")) is int}) if stamp else None
        for k in ("containers", "boxes", "props", "sims", "rem_gifts"):
            out[k].sort(key=lambda r: r["ap"])
        self._supp_static = out
        return out

    def suppress_keys_doc(self) -> dict:
        """Return the file content: full lists only for vanilla_rewards == 'suppress', otherwise the neutral form."""
        mode = self.slot.vanilla_rewards if self.slot is not None else ""
        doc = {"schema": "pragmata.suppress_keys/1", "vanilla_rewards": mode or "absent", "slot": self.slot_name,
               "seed": self.seed, "containers": [], "boxes": [], "props": [], "sims": [], "rem_gifts": [],
               "shuffled_item_ids": []}
        if mode == "suppress":
            st = self._suppress_static()
            for k in ("containers", "boxes", "props", "rem_gifts"):
                doc[k] = list(st[k])
            doc["sims"] = [r for r in st["sims"] if self.journal.check_state(r["ap"]) is None]
            doc["shuffled_item_ids"] = list(st["shuffled"])
            if st.get("pool_perks"):            # printer_gate.lua; absent: no printer entry is gated
                doc["pool_perk_ids"] = list(st["pool_perks"])
            if st.get("pool_mod_perks"):        # stamp_gate.lua; absent: Stamp Club mod rewards stay vanilla
                doc["pool_mod_perk_ids"] = list(st["pool_mod_perks"])
            if st.get("stamp_shop_ids") is not None:   # stamp_gate.lua; only these Stamp Club windows may skip
                doc["stamp_shop_ids"] = list(st["stamp_shop_ids"])
            # Perks the player owns (fresh enhance_levels block). Omitting owned ids is the safe direction: the
            # gate then suppresses.
            doc["vanilla_perk_ids"] = sorted(set(self._owned_perks or ()))[:VANILLA_PERK_IDS_MAX]
            # overdrive_block.lua: block the story's free grant of each story ability only while it is a pooled AP
            # item and not yet owned (unknown ownership counts as blocked). overdrive_story_block is the
            # single-perk key for Overdrive.
            owned = self._owned_perks or ()
            doc["story_ability_block_ids"] = sorted(p for p in STORY_ABILITY_BLOCK_PERK_IDS
                                                    if p in (st.get("pool_perks") or ()) and p not in owned)
            doc["overdrive_story_block"] = 1908363473 in doc["story_ability_block_ids"]
            # Withhold the vanilla Pulse Carbine (container and racks) while it is a pooled AP item and not
            # unlocked. An unknown unlock state counts as blocked: the AP copy is unlock-only, so a vanilla
            # pickup only duplicates a weapon the player has, while unblocking would leak the pooled item.
            doc["primary_weapon_block"] = (PRIMARY_BLOCK_WEAPON_ID in (st.get("pool_primary_weapons") or ())
                                           and PRIMARY_BLOCK_WEAPON_ID
                                           not in (getattr(self, "_unlocked_weapons", None) or ()))
            # printer_gate.lua field printer: pooled weapons whose AP item is not received yet (receipts hold the
            # catalog ap_code or WEAPON_AP_BASE + weapon id). Absent: every printer choice stays vanilla.
            bw = []
            if st.get("pool_print_weapons"):
                try:                            # unreadable receipts: field absent, printers stay vanilla
                    got = {r.item_id for r in self.journal.iter_receipts()}
                    bw = sorted({w for ap, w in st["pool_print_weapons"]
                                 if ap not in got and WEAPON_AP_BASE + w not in got})
                except Exception:  # noqa: BLE001
                    bw = []
            if bw:
                doc["blocked_print_weapon_ids"] = bw
            # weapon_state_guard.lua sim node restore: pooled hacking nodes with no journal receipt that the
            # player does not own. Absent: the guard restores nothing.
            bn = []
            if st.get("pool_nodes"):
                try:                            # unreadable receipts: field absent, nothing is restored
                    got = {r.item_id for r in self.journal.iter_receipts()}
                    owned = set(self._owned_perks or ())
                    bn = sorted({p for ap, p in st["pool_nodes"]
                                 if not (self._journal_ids_for(ap) & got) and p not in owned})
                except Exception:  # noqa: BLE001
                    bn = []
            if bn:
                doc["blocked_node_perk_ids"] = bn
            # With every REM hand-in location in the slot, the gate may skip any hand-in's Cabin Coin.
            doc["rem_all_in_slot"] = bool(st["rem_gifts"]) and len(st["rem_gifts"]) == st.get("rem_total", -1)
            rg = self._red_gate_sync_block()
            if rg is not None:                  # red_gate_sync.lua; absent: the module is idle
                doc["red_gate_sync"] = rg
        return doc

    def _red_gate_sync_block(self) -> Optional[dict]:
        """Return the per-gate Red Gate key sync block, or None for a catalog without per-gate keys.

        A gate counts as owned when a journal receipt of its key item exists; with unreadable receipts every gate
        counts as unowned."""
        keys = getattr(self.catalog, "red_gate_keys", ()) or ()
        if not keys:
            return None
        try:
            got = {r.item_id for r in self.journal.iter_receipts()}
        except Exception:  # noqa: BLE001
            got = set()
        gates = [{"scene": k.gate, "unit": k.unit, "pos": [round(float(x), 3) for x in k.position],
                  "owned": k.item_ap_id in got} for k in keys if k.position is not None]
        return {"schema": RED_GATE_SYNC_SCHEMA, "generic_key_id": RED_GATE_GENERIC_KEY_ID,
                "radius_m": RED_GATE_RADIUS_M, "gates": gates}

    def _handle_red_gate_key_receipt(self, r: Any) -> bool:
        """Handle a per-gate Red Gate Key receipt as state only; return True if the receipt was one.

        No delivery intent, native call or delivery row: red_gate_sync.lua hands out the generic key once the
        gate's owned flag flips in the suppress_keys block. Logs one line and shows the receive toast."""
        cat = getattr(self, "catalog", None)
        k = (cat.red_gate_key_by_item() if getattr(cat, "red_gate_keys", ()) else {}).get(r.item_id)
        if k is None:
            return False
        self._handled.add(r.index)
        self.counters["receipts"] += 1
        self.counters["red_gate_key_owned"] += 1
        self.log("red_gate_key_owned", receipt=r.index, gate=k.gate, item_id=r.item_id, native=False)
        self._toast_arriving(r, "")
        self.write_suppress_keys()
        return True

    def write_suppress_keys(self, *, neutral: bool = False) -> None:
        """Atomically write <data-root>/pragmata_ap/suppress_keys.json when the content changed, or every 30 s.

        The refresh keeps written_at current (the Lua side treats a file older than 300 s as neutral).
        neutral=True at shutdown writes the neutral form. Best effort: never affects checks or grants."""
        root = self.suppress_keys_root
        if not root or self.slot is None:
            return
        try:
            doc = self.suppress_keys_doc()
            if neutral:
                doc = dict(doc, vanilla_rewards="absent", containers=[], boxes=[], props=[], sims=[], rem_gifts=[],
                           shuffled_item_ids=[])
                doc.pop("vanilla_perk_ids", None)
            now = time.time()
            if doc == self._suppress_keys_last and now - self._suppress_keys_t < 30.0:
                return
            d = Path(root) / "pragmata_ap"
            d.mkdir(parents=True, exist_ok=True)
            tmp = d / "suppress_keys.json.tmp"
            tmp.write_text(json.dumps(dict(doc, written_at=int(now)), sort_keys=True), encoding="utf-8")
            os.replace(tmp, d / "suppress_keys.json")
            self._suppress_keys_last = doc
            self._suppress_keys_t = now
            self.counters["suppress_keys_written"] += 1
        except Exception as exc:  # noqa: BLE001
            self.counters["suppress_keys_failed"] += 1
            self.log("suppress_keys_failed", error=type(exc).__name__)

    def _track_owned_perks(self, snap: ObserverSnapshot) -> None:
        """Track the perks the player owns, as reported unlocked by the fresh enhance_levels block.

        The observer re-reads the block only every one or two polls, so a fresh known block replaces the set and
        a stale or unknown one keeps the last fresh set of the same boot. Perks AP just delivered and not yet
        confirmed (for at most PERK_PENDING_SECONDS) are added. A stale set can at worst leak one vanilla pickup;
        omitting owned ids would wrongly suppress owned nodes."""
        boot = getattr(snap, "boot_id", None)
        if boot != getattr(self, "_owned_perks_boot", None):
            self._owned_perks, self._owned_perks_boot = None, boot       # another boot: nothing carries over
        blk = enhance_level_block(snap) if enhance_level_is_fresh(snap) else None
        if blk is not None and blk.known:
            self._owned_perks = frozenset(p.perk_id for p in blk.perks if p.unlocked)
            for pid in self._owned_perks:
                self._ap_perks_pending.pop(pid, None)                    # confirmed by the game itself
        now = self._wg_clock()
        for pid, t in list(self._ap_perks_pending.items()):
            if now - t > PERK_PENDING_SECONDS:
                self._ap_perks_pending.pop(pid, None)
        if self._ap_perks_pending:
            self._owned_perks = frozenset(self._owned_perks or ()) | frozenset(self._ap_perks_pending)

    def _scan_upgrades_grant(self) -> None:
        """For scan_upgrades == with_scan, record the Scan upgrades once the story Scan is owned.

        Object Scan and Bot Scan are not pooled in that mode. Once the fresh owned-perk set holds the story Scan
        (2481915581), record one synthetic perk_unlock receipt per perk at journal index
        SCAN_UPGRADE_IDX_BASE + perk id (idempotent); the normal perk path delivers it."""
        if (self.slot is None or self.slot.scan_upgrades != "with_scan" or self.grant_cfg is None
                or self.grants == "off" or FAMILY_PERK_UNLOCK not in self.families or self._in_sim
                or self.__dict__.get("_scan_up_done")):
            return
        if not self._owned_perks or SCAN_STORY_PERK_ID not in self._owned_perks:
            return
        try:
            for perk in SCAN_UPGRADE_PERK_NAMES:
                new = self.journal.record_receipt(
                    scan_upgrade_receipt_index(perk), scan_upgrade_item_id(perk), 0, 0, 0)
                self.counters["scan_upgrade_new" if new else "scan_upgrade_dup"] += 1
                if new:
                    self.log("scan_upgrade_receipt", perk_id=perk, receipt_idx=scan_upgrade_receipt_index(perk))
            self._scan_up_done = True
        except Exception as exc:  # noqa: BLE001 - fail closed; retried on the next step
            self.counters["scan_upgrade_error"] += 1
            self.log("scan_upgrade_error", error=str(exc)[:200])

    def _track_unlocked_weapons(self, snap: ObserverSnapshot) -> None:
        """Track unlocked weapons (PurchaseWeaponInfo._Unlock) from a fresh known weapon_levels block.

        A stale block keeps the last fresh set of this boot; another boot resets it to unknown (None). A reload
        to an older save shows up as a fresh block without the unlock, so the weapon is blocked again."""
        boot = getattr(snap, "boot_id", None)
        if boot != getattr(self, "_unlocked_weapons_boot", None):
            self._unlocked_weapons, self._unlocked_weapons_boot = None, boot
        blk = weapon_level_block(snap) if weapon_level_is_fresh(snap) else None
        if blk is not None and blk.known:
            self._unlocked_weapons = frozenset(w.weapon_id for w in blk.weapons if w.unlocked)

    def _observe_reward_suppress(self, raw: dict, snap: ObserverSnapshot, in_sim: bool = False) -> None:
        """Detection fallback for suppressed rewards.

        A reward_suppress event with skipped=true, log_only=false and an AP code of this slot whose location has
        no check yet sends that location once. The first read of a boot settles whatever the ring holds and never
        replays it."""
        blk = raw.get("reward_suppress") if isinstance(raw, dict) else None
        if not isinstance(blk, dict):
            return
        evs = blk.get("events")
        if blk.get("schema") != "pragmata.reward_suppress/1" or not isinstance(evs, list) or self.slot is None:
            self.counters["rs_block_invalid"] += 1
            return
        seqs = [e["seq"] for e in evs if isinstance(e, dict) and type(e.get("seq")) is int and e["seq"] >= 0]
        boot = snap.boot_id
        if boot not in self._rs_floor:
            self._rs_floor[boot] = (max(seqs) + 1) if seqs else 0
            self.counters["rs_baseline_settled"] += len(seqs)
            self.log("reward_suppress_baseline", settled=len(seqs), next_seq=self._rs_floor[boot])
            return
        floor = self._rs_floor[boot]
        for e in sorted((e for e in evs if isinstance(e, dict) and type(e.get("seq")) is int and e["seq"] >= floor),
                        key=lambda e: e["seq"]):
            seq, ap = e["seq"], e.get("ap")
            floor = max(floor, seq + 1)
            self.counters["rs_events"] += 1
            node = {k: e[k] for k in ("perk_id", "replaced_with_perk", "replace_candidate", "replace_error",
                                      "adopted", "type", "pos")
                    if e.get(k) is not None}   # type and pos identify an unkeyed container
            self.log("reward_suppress", seq=seq, kind=e.get("kind"), key=e.get("key"), ap=ap, match=e.get("match"),
                     skipped=e.get("skipped"), log_only=e.get("log_only"), reason=e.get("reason"),
                     item_id=e.get("item_id"), qty=e.get("qty"), sequence=snap.sequence, **node)
            if e.get("skipped") is not True or e.get("log_only") is not False or e.get("kind") == "candidate":
                continue
            if in_sim:                                   # sim events are logged and settled, never sent
                self.counters["rs_sim_ignored"] += 1
                continue
            if type(ap) is not int and e.get("kind") == "container" and e.get("item_id") in REM_ITEM_IDS:
                ap = self._rem_pickup_ap(e.get("item_id"))   # a suppressed world REM pickup resolves by REM id
            if type(ap) is not int or ap not in self.slot.location_ids:
                self.counters["rs_not_slot"] += 1
                continue
            # A skip or replace of a real container, box, REM or node pickup is world evidence for ap.
            self._echo_world_release([ap], f"reward_suppress_{e.get('kind')}", seq=seq)
            if e.get("kind") == "container" and type(e.get("perk_id")) is int:
                rp = e.get("replaced_with_perk")
                if type(rp) is int and rp > 0:
                    # Armed node rewrite: the pickup granted the owned node rp natively instead of perk_id, so
                    # there is no placeholder; the per-type check below is still sent once.
                    self.counters["rs_node_replaced"] += 1
                else:
                    # Skipped unowned node pickup: a Lunafilament placeholder, journalled once per location.
                    self._rack_placeholder(ap, snap.sequence, suppressed=True)
            key = json.dumps({"domain": "pragmata.reward_suppress/1", "scope": self.scope, "boot_id": boot,
                              "seq": seq}, sort_keys=True, separators=(",", ":"))
            if self.journal.is_event_accepted(key) or self.journal.check_state(ap) is not None:
                self.counters["rs_already_checked"] += 1
                _acn = getattr(self, "_already_checked_notice", None)
                if _acn is not None:
                    _acn(ap, boot, "node" if type(e.get("perk_id")) is int else e.get("kind"))
                continue
            detail = json.dumps({"reason": "reward_suppress_" + str(e.get("kind")), "location_id": ap,
                                 "boot_id": boot, "seq": seq, "key": e.get("key"), "match": e.get("match")},
                                sort_keys=True)
            if self.journal.accept_event_and_mark_pending(key, ap, detail=detail):
                self.counters["rs_accept_new"] += 1
                self.__dict__.setdefault("_rs_new_t", {})[ap] = time.monotonic()
        self._rs_floor[boot] = floor

    ALREADY_NOTICE_GRACE_S = 15.0      # a repeat skip this soon after the real first check is not a re-collect
    ALREADY_NOTICE_MIN_GAP_S = 2.0     # minimum gap between feed notices
    # Racks respawn, and node pickups map to one location per perk type, so a revisit hits an already sent location.
    ALREADY_NOTICE_SILENT_KINDS = frozenset({"rack_get", "rack_inspect", "node"})

    def _already_checked_notice(self, ap: int, boot: Any, kind: Any) -> None:
        """Show a feed line when a suppressed pickup's check was already sent earlier (such as after a reload).

        Once per location per boot, rate limited, never for the first real check. Best effort."""
        try:
            if getattr(self, "grant_cfg", None) is None:
                return
            if kind in self.ALREADY_NOTICE_SILENT_KINDS:
                return        # respawning sources: a revisit is never a re-collect
            if self.journal.check_state(ap) is None:
                return        # no sent check: nothing to report
            seen = self.__dict__.setdefault("_rs_notice_seen", set())
            if (boot, ap) in seen:
                return
            now = time.monotonic()
            t_new = self.__dict__.setdefault("_rs_new_t", {}).get(ap)
            if t_new is not None and now - t_new < self.ALREADY_NOTICE_GRACE_S:
                return                                    # this run just sent it, so that was the real check
            if now - self.__dict__.get("_rs_notice_last", -1e9) < self.ALREADY_NOTICE_MIN_GAP_S:
                return                                    # not marked as seen: a later skip may still notify
            seen.add((boot, ap))
            lv = self.catalog.location_by_ap_id(ap)
            loc = (getattr(lv, "ap_name", None) or lv.name) if lv is not None else "location %d" % ap
            given = None
            for r in self.journal.iter_receipts():
                if r.location_id == ap:
                    it = self._item_for_journal_id(r.item_id)
                    given = (getattr(it, "ap_name", None) or it.name) if it is not None else None
                    break
            from bridge.ap_notify import display_name
            loc, given = display_name(loc), (display_name(given) if given else given)
            text = ("Already checked: %s (%s, sent earlier)" % (loc, given) if given
                    else "Already checked: %s (sent earlier)" % loc)
            self.__dict__["_rs_notice_last"] = now
            self._toast(text)
            self.counters["already_checked_notice"] += 1
            self.log("already_checked_notice", location_id=ap, kind=kind, item=given)
        except Exception as exc:  # noqa: BLE001 - notify must never affect checks or grants
            self.counters["notify_failed"] += 1
            self.log("notify_failed", error=type(exc).__name__)
