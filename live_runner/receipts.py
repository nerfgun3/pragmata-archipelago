"""Receipt handling of the runner session: descriptor lookup, receive toasts and the per-poll receipt loop."""

from __future__ import annotations

import collections
import concurrent.futures
import json
import re
import time
from typing import Any, Callable, Optional

from bridge.catalog import ROOM_GAME
from bridge.grant_descriptors import (
    FAMILY_AP_BASE, family_descriptor, family_for_descriptor, FAMILY_QTY_SPAN, GrantSchemaError,
    SUPPORTED_GRANT_ITEM_IDS,
)
from bridge.grant_mapping import (
    extended_descriptor_for_catalog_item, family_descriptor_for_catalog_item, GrantMappingRefused,
    rack_placeholder_descriptor, RACK_PLACEHOLDER_IDX_BASE, scan_upgrade_descriptor, SCAN_UPGRADE_IDX_BASE,
    SCAN_UPGRADE_PERK_NAMES, scan_upgrade_perk_of_receipt, weapon_journal_item_id,
)
from bridge.native_session_grant import (
    extended_descriptor_for_item, FAMILY_WEAPON, grant_kind_of, is_extended_item, KIND_CAPACITY, KIND_WEAPON,
    session_family_for_descriptor, WEAPON_AP_BASE, WEAPON_GADGET_IDS,
)
from live_runner.constants import ARRIVING_SUFFIX, MAX_GRANT_QUEUE, UNLOCK_ONLY_SCHEMA
from live_runner.session_store import delivery_states


class ReceiptsMixin:
    _tutorial_logged = False

    def sendable(self) -> list[int]:
        """Return the pending Journal checks that are catalog locations in the slot (accepted events only)."""
        locs = [loc for loc in self.journal.pending_checks()
                if self.catalog.is_known_location(loc) and loc in self.slot.location_ids]
        out, fresh = self._echo.filter_sendable(locs)     # delivery echoes are quarantined and not sent
        for rec in fresh:
            self.counters["delivery_echo_quarantined"] += 1
            self.log("delivery_echo", location_id=rec["location_id"], target_id=rec["target_id"],
                     kind=rec["kind"], mask=rec["mask"], age_seconds=rec["age_seconds"],
                     delivery_ref=rec["delivery_ref"])
        return out

    def same_slot(self, agreement) -> bool:
        """True if ``agreement`` equals the whole validated slot agreement (catalog, version, options, pool)."""
        return agreement is not None and self.slot is not None and agreement == self.slot

    @property
    def journal_families(self) -> frozenset:
        """Families whose receipts are journalled under their own ids; empty without extra proven families."""
        if self.grants != "proven" or self._ceiling == frozenset(("proven",)):
            return frozenset()
        return self._ceiling

    def weapon_receipt_mapper(self, base: Optional[Callable[[int], int]]) -> Callable[[int], int]:
        """Build the receipt-id mapper for a ``weapon`` ceiling.

        A catalog weapon item maps to 2^48 + weapon id; anything else goes through ``base``."""
        weapons = dict(self._weapon_items)

        def mapper(item_id: int) -> int:
            if type(item_id) is int and item_id in weapons:
                return weapon_journal_item_id(weapons[item_id])     # 2^48 + id (refuses excluded ids)
            return base(item_id) if base is not None else item_id
        return mapper

    def _journal_ids_for(self, ap: int) -> frozenset:
        """Return every journal item id a receipt of catalog item ``ap`` can carry.

        That is the raw ap_code, its legacy proven code, and its synthetic descriptor id under each grant family
        (2^45 family, 2^46 key item, 2^47 perk, 2^48 weapon). The connection journals under its ceiling's mapping,
        so a raw-id comparison would miss ceiling-mapped receipts."""
        cache = self.__dict__.setdefault("_journal_ids_cache", {})
        hit = cache.get(ap)
        if hit is not None:
            return hit
        from bridge import grant_mapping
        ids = {ap}
        for fam in sorted((grant_mapping.GRANT_FAMILIES | grant_mapping.EXTENDED_GRANT_FAMILIES) - {FAMILY_WEAPON}):
            try:
                d = family_descriptor_for_catalog_item(self.catalog, ap, frozenset((fam,)))
            except GrantMappingRefused:
                d = None
            if d is not None and type(d.ap_item_id) is int:
                ids.add(d.ap_item_id)
        wid = (getattr(self, "_weapon_items", None) or {}).get(ap)
        if wid is not None:
            ids.add(WEAPON_AP_BASE + wid)
        hit = cache[ap] = frozenset(ids)
        return hit

    def _item_for_journal_id(self, item_id: int):
        """Return the catalog item a journalled receipt id stands for (toast name only), else None.

        Synthetic descriptor ids resolve through the slot pool's descriptors."""
        item = self.catalog.item_by_ap_id(item_id) or self.catalog.item_by_legacy_v2_code(item_id)
        if item is not None:
            return item
        for ap, wid in self._weapon_items.items():
            if WEAPON_AP_BASE + wid == item_id:
                return self.catalog.item_by_ap_id(ap)
        fams = frozenset(self.families) - {FAMILY_WEAPON}
        for ap in sorted(self.slot.item_ids_in_pool if self.slot is not None else ()):
            try:
                d = family_descriptor_for_catalog_item(self.catalog, ap, fams, slot=self.slot) if fams else None
            except GrantMappingRefused:
                d = None
            if d is not None and d.ap_item_id == item_id:
                return self.catalog.item_by_ap_id(ap)
        return None

    @property
    def families(self) -> frozenset:
        return frozenset(self.grant_cfg.families) if self.grant_cfg is not None else frozenset(("proven",))

    def descriptor_for_receipt(self, r: Any):
        """Return the grant descriptor if the receipt's item is deliverable under the authorized families."""
        item_id = r.item_id
        try:
            if type(r.index) is int and r.index >= SCAN_UPGRADE_IDX_BASE:
                if self.slot is None or self.slot.scan_upgrades != "with_scan":
                    return None
                d = scan_upgrade_descriptor(r.index, item_id, r.location_id)    # synthetic Scan-upgrade receipt
                if d is None or session_family_for_descriptor(d) not in self.families:
                    return None
                return d
            if self.rack_placeholder_qty > 0 and type(r.index) is int and r.index >= RACK_PLACEHOLDER_IDX_BASE:
                d = rack_placeholder_descriptor(r.index, item_id, r.location_id)     # synthetic rack placeholder
                if d is None or family_for_descriptor(d) not in self.families:
                    return None
                return d
            if item_id in SUPPORTED_GRANT_ITEM_IDS:      # a journalled legacy id of a proven item
                catalog_item = self.catalog.item_by_legacy_v2_code(item_id)
                if catalog_item is None or "proven" not in self.families:
                    return None
                return family_descriptor_for_catalog_item(self.catalog, catalog_item.ap_id,
                                                          frozenset(("proven",)), slot=self.slot)
            if type(item_id) is int and WEAPON_AP_BASE <= item_id < WEAPON_AP_BASE + (1 << 32):
                d = extended_descriptor_for_item(item_id)    # a journalled weapon id (2^48 + weapon id)
                if (FAMILY_WEAPON not in self.families
                        or self._weapon_pool_refusal(d.inventory_resource_id) is not None):
                    return None
                return d
            if is_extended_item(item_id):                # a journalled key-item or perk id
                d = extended_descriptor_for_item(item_id)
                fam = frozenset((session_family_for_descriptor(d),))
                # Never trust a synthetic id alone: a catalog item in this slot's pool must carry the same grant.
                if (not fam <= self.families
                        or not any(extended_descriptor_for_catalog_item(self.catalog, i.ap_id, fam,
                                                                        slot=self.slot) == d
                                   for i in self.catalog.items)):
                    return None
                return d
            if item_id >= FAMILY_AP_BASE:                # a journalled synthetic family id
                resource, qty = divmod(item_id - FAMILY_AP_BASE, FAMILY_QTY_SPAN)
                d = family_descriptor(resource, qty)
                if (d.ap_item_id != item_id or family_for_descriptor(d) not in self.families
                        or not any(i.inventory_resource == resource and i.quantity == qty
                                   and i.ap_id in self.slot.item_ids_in_pool for i in self.catalog.items)):
                    return None
                return d
        except (GrantMappingRefused, GrantSchemaError):
            return None
        return None

    def _weapon_pool_refusal(self, wid: int) -> Optional[str]:
        """Return None if weapon ``wid`` may be delivered in this slot, else the reason it may not.

        A catalog weapon in the slot pool is allowed. A primary (not in WEAPON_GADGET_IDS) is also allowed outside
        the pool: the acquire path cannot verify primaries, so the Lua runner delivers them unlock-only.
        Out-of-pool gadgets stay refused."""
        if self.slot is None:
            return "no slot agreement"
        aps = [ap for ap, w in self._weapon_items.items() if w == wid]
        if not aps:
            return "no catalog weapon_acquire item for this weapon"
        if any(ap in self.slot.item_ids_in_pool for ap in aps) or wid not in WEAPON_GADGET_IDS:
            return None
        return "gadget weapon not in this slot's item pool"

    def _unproven_reason(self, r: Any) -> str:
        """Return a readable reason why a receipt has no descriptor (run log only)."""
        item_id = r.item_id
        if type(item_id) is int and WEAPON_AP_BASE <= item_id < WEAPON_AP_BASE + (1 << 32):
            if FAMILY_WEAPON not in self.families:
                return "weapon family not authorized"
            try:
                return self._weapon_pool_refusal(
                    extended_descriptor_for_item(item_id).inventory_resource_id) or "refused"
            except (GrantMappingRefused, GrantSchemaError) as exc:
                return "weapon refused: " + str(exc)
        return "not deliverable under the authorized families or not in this slot's item pool"

    def _log_deferral(self, event: str, index: int, why: str) -> None:
        """Log one run-log line per receipt whenever its deferral reason changes.

        Digits are normalised so running seconds never re-log."""
        key = (event, re.sub(r"\d+", "#", why))
        if self._defer_logged.get(index) != key:
            self._defer_logged[index] = key
            self.log(event, reason=why, receipt=index)

    def process_receipts(self) -> None:
        self._grant_session_tick()
        if self._in_sim:                                 # every grant is deferred in a training sim (sandbox inventory)
            self.counters["grant_deferred_sim_polls"] += 1
            self.drain_grants()
            return
        with self._defer_lock:                           # atomic swap, so a worker add is never lost
            retry, self._sim_deferred = self._sim_deferred, set()
        self._handled -= retry
        redeliver = self.journal.redeliverable_receipts() if self._save_aware else set()
        held = 0
        for r in list(self.journal.iter_receipts()):
            if r.index in self._handled:
                continue
            twhy = self._tutorial_hold_reason()
            if twhy is not None:                         # the intro is not finished: every item stays queued
                self.counters["grant_tutorial_hold_deferred"] += 1
                self._tutorial_held.add(r.index)
                if not self._tutorial_logged:
                    self._tutorial_logged = True
                    self.log("grant_tutorial_hold", reason=twhy, receipt=r.index)
                continue
            if self._handle_red_gate_key_receipt(r):     # a state-only item is never a native grant
                continue
            if self.grants != "off" and self._goals_disable_delivery():
                held += 1                                # journalled only: no job, no toast, not marked handled
                continue
            if self._save_guard and self.grants != "off":
                gwhy = self._save_guard_reason()
                if gwhy is not None:                     # nothing published, no journal row; retried
                    self.counters["grant_save_guard_deferred"] += 1
                    if gwhy != self._save_guard_logged:
                        self.log("grant_save_guard_deferred", reason=gwhy, receipt=r.index)
                    self._save_guard_logged = gwhy
                    continue
                self._save_guard_logged = None
            if self.grants != "off" and (not delivery_states(self.journal, r.index) or r.index in redeliver):
                d1 = self.descriptor_for_receipt(r)
                if d1 is not None and grant_kind_of(d1) == KIND_WEAPON:
                    # In the Shelter the Lua runner only unlocks the weapon, so there is no Shelter hold.
                    why = self._weapon_gate_reason()
                    if why is not None:                  # not sent: no journal row, no stop; retried on the next poll
                        self.counters["grant_weapon_gate_deferred"] += 1
                        self._log_deferral("weapon_gate_deferred", r.index, why)
                        self._wg_reason = why
                        # A Shelter weapon is unlock-only and waits only for the scene to settle: plain line.
                        self._toast_arriving(r, "" if self._in_shelter else ARRIVING_SUFFIX)
                        continue
                    self._wg_reason = None
                    self._wg_last_pub = self._wg_clock()     # the next weapon waits _wg_spacing from here
                if d1 is not None and grant_kind_of(d1) == KIND_CAPACITY:
                    why = self._capacity_gate_reason()
                    if why is not None:                  # not sent: no journal row, no stop; retried next poll
                        self.counters["grant_capacity_gate_deferred"] += 1
                        self._log_deferral("capacity_gate_deferred", r.index, why)
                        self._toast_arriving(r, ARRIVING_SUFFIX)
                        continue
                    self._wg_last_pub = self._wg_clock()     # shares the weapon pacing
                if d1 is not None:
                    rwhy = self._ready_gate_reason()
                    if rwhy is not None:                 # not published yet: no journal row, no stop; retried
                        self.counters["grant_ready_gate_deferred"] += 1
                        self._log_deferral("grant_ready_gate_deferred", r.index, rwhy)
                        self._rg_reason = rwhy
                        self._toast_arriving(r, "" if (self._in_shelter and grant_kind_of(d1) == KIND_WEAPON)
                                             else ARRIVING_SUFFIX)
                        continue
                    self._rg_reason = None
            self._handled.add(r.index)
            self.counters["receipts"] += 1
            if self.grants == "off":
                continue
            if self.stamp_shop_root:                     # Cabin Coin: the shop file counts it before the grant job
                coin = self._stamp_shop_static()[1]
                if coin is not None and r.item_id == coin["ap_code"]:
                    self.write_stamp_shop(force=True)
            states = delivery_states(self.journal, r.index)
            if r.index in redeliver:                     # one re-delivery of a grant lost unsaved (save-aware only)
                if (r.index, self._gb_boot) not in self._redeliver_logged:   # once per receipt per boot
                    self._redeliver_logged.add((r.index, self._gb_boot))
                    self.counters["grant_redeliver"] += 1
                    self.log("grant_redeliver", receipt=r.index, prior=states)
                states = []
            if states:                                   # delivered, failed or ambiguous: never delivered again
                self.counters["grant_skip_" + states[-1]] += 1
                continue
            if self.descriptor_for_receipt(r) is None:       # not deliverable under the authorized families
                self._pending_unproven(r)
                continue
            if self._grants_stopped:
                self.counters["grant_deferred"] += 1
                continue
            if self.journal.has_blocking_ambiguous_delivery():
                self._grants_stopped = "ambiguous_delivery_needs_operator"
                self.log("grants_stopped", reason=self._grants_stopped)
                self.counters["grant_deferred"] += 1
                continue
            swhy = self._session_gate_reason()
            if swhy is not None:                         # no live Lua session of this boot: no job; retried
                self._handled.discard(r.index)
                self.counters["receipts"] -= 1
                self.counters["grant_deferred_no_session"] += 1
                self._log_no_session(swhy, r.index)
                self._toast_arriving(r, ARRIVING_SUFFIX)
                continue
            if len(self._futs) >= MAX_GRANT_QUEUE:      # bounded: retry on a later poll
                self._handled.discard(r.index)
                self.counters["receipts"] -= 1
                break
            if self._executor is None:
                self._executor = concurrent.futures.ThreadPoolExecutor(1, thread_name_prefix="v3-grant")
            self._toast_arriving(r, "")                  # the receive line is written at receipt time
            self._futs.append(self._executor.submit(self._deliver_job, r.index))
        if held:
            self._goal_summary_line(held)
        self.drain_grants()

    def _pending_unproven(self, r: Any) -> None:
        self.counters["pending_unproven"] += 1
        # Once per receipt per run: the receipt is marked handled.
        self.log("grant_pending_unproven", receipt=r.index, item_id=r.item_id, reason=self._unproven_reason(r))
        with open(self.run_dir / "pending_unproven.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"receipt_index": r.index, "item_id": r.item_id,
                                 "location_id": r.location_id}, sort_keys=True) + "\n")

    def _write_receive_toast(self, r, suffix: str = "") -> None:
        """Write the receive line for receipt ``r``: item name plus ``suffix``, sender, location. Raises on failure."""
        from bridge import ap_notify
        item = self._item_for_journal_id(r.item_id)
        ph = None
        scan_perk = scan_upgrade_perk_of_receipt(r.index, r.item_id, r.location_id)
        if scan_perk is not None:                            # a synthetic Scan-upgrade receipt: no sender
            root = self.grant_cfg.data_root
            ap_notify.write_notification(root, ap_notify.highest_seq(root) + 1,
                                         "Unlocked with Scan: " + SCAN_UPGRADE_PERK_NAMES[scan_perk] + suffix,
                                         "", 0, message=True)
            return
        if item is None and type(r.index) is int and r.index >= RACK_PLACEHOLDER_IDX_BASE:
            ph = rack_placeholder_descriptor(r.index, r.item_id, r.location_id)   # synthetic rack receipt
        if ph is not None:
            name = "Lunafilament x%d (rack placeholder)" % ph.quantity
        else:
            name = (ap_notify.display_name((getattr(item, "ap_name", None) or item.name)) if item is not None
                    else "Item " + str(r.item_id))
        root = self.grant_cfg.data_root
        sender, is_self, loc = "", None, None   # unknown here: omitted
        names = getattr(self, "player_names", None) or {}
        own = getattr(self, "own_slot_id", None)
        if ph is None and type(r.sender_player) is int and r.sender_player > 0 and r.sender_player in names:
            sender = names[r.sender_player]
            if own is not None:
                is_self = r.sender_player == own
            if is_self:   # own-world location: the catalog knows its name
                lv = self.catalog.location_by_ap_id(r.location_id)
                loc = ap_notify.display_name((getattr(lv, "ap_name", None) or lv.name)) if lv is not None else None
            else:         # another player's location: their game's datapackage names it; omitted when unknown
                fc = getattr(self, "feed_conn", None)
                try:
                    loc = fc.lookup_location_name(fc.slot_game(r.sender_player), r.location_id) if fc else None
                except Exception:  # noqa: BLE001 - display only
                    loc = None
        ap_notify.write_notification(root, ap_notify.highest_seq(root) + 1, name + suffix, sender,
                                     int(r.flags or 0), sender_is_self=is_self, location=loc)

    def process_item_sends(self, conn) -> None:
        """Write 'Sent <item> to <player> (<location>)' toasts for items this slot found for another slot.

        Own-slot items already get the receipt's line, so they are skipped. One line per (finder, location) per
        run. Events are held until the datapackage reply arrives or gives up. Best effort."""
        if self._notify != "on" or self.grant_cfg is None or self._grants_stopped:
            return
        try:
            if not conn.datapackage_settled:
                return
            from bridge import ap_notify
            own = conn.slot_id
            seen = self.__dict__.setdefault("_feed_sent", set())
            for ev in conn.drain_item_sends():
                if ev["finder"] != own or ev["receiver"] == own or (ev["finder"], ev["location"]) in seen:
                    continue
                seen.add((ev["finder"], ev["location"]))
                rgame = conn.slot_game(ev["receiver"])
                item = conn.lookup_item_name(rgame, ev["item"])
                item = ("an item" if item is None else ap_notify.display_name(item) if rgame == ROOM_GAME else item)
                who = conn.player_names.get(ev["receiver"]) or "Player %d" % ev["receiver"]
                lv = self.catalog.location_by_ap_id(ev["location"])
                loc = ap_notify.display_name((getattr(lv, "ap_name", None) or lv.name)) if lv is not None else None
                text = "Sent %s to %s" % (item, who)
                if loc and len(text) + len(loc) + 3 <= ap_notify.MAX_ITEM:
                    text += " (%s)" % loc
                root = self.grant_cfg.data_root
                ap_notify.write_notification(root, ap_notify.highest_seq(root) + 1, text, "Archipelago",
                                             int(ev["flags"] or 0), message=True)
                self.counters["notify_sent_written"] += 1
        except Exception as exc:  # noqa: BLE001 - notify must never affect grants
            self.counters["notify_failed"] += 1
            self.log("notify_failed", error=type(exc).__name__)

    def _toast_arriving(self, r, suffix: str = ARRIVING_SUFFIX) -> None:
        """Write the receive line the first time a deliverable receipt is seen (main thread).

        ARRIVING_SUFFIX is added when a gate defers the delivery. One line per item per run. Best effort."""
        if (self._notify != "on" or self.grant_cfg is None or self._grants_stopped
                or r.index in self._early_toasted):
            return
        self._early_toasted.add(r.index)
        try:
            self._write_receive_toast(r, suffix)
            self.counters["notify_arriving_written" if suffix else "notify_receipt_written"] += 1
        except Exception as exc:  # noqa: BLE001 - notify must never affect grants
            self.counters["notify_failed"] += 1
            self.log("notify_failed", error=type(exc).__name__)

    def _note_unlock_only(self, index) -> None:
        """Persist a receipt delivered unlock-only (found bit 0x80 never set) for the save-guard lineage."""
        if type(index) is not int or index in self._unlock_only:
            return
        self._unlock_only.add(index)
        try:
            with open(self._unlock_only_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps({"schema": UNLOCK_ONLY_SCHEMA, "receipt": index, "at": round(time.time(), 3)},
                                    sort_keys=True) + "\n")
        except OSError as exc:
            self.counters["unlock_only_record_failed"] += 1
            self.log("unlock_only_record_failed", error=type(exc).__name__)

    def _notify_clean_grant(self, index: int, d: collections.Counter, logs: list) -> None:
        """After a clean grant, count that no second toast is written (the line exists from receipt time)."""
        d["notify_skipped_arriving" if index in self._early_toasted else "notify_skipped_no_receipt_line"] += 1
