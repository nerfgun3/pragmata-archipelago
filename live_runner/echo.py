"""Delivery echo of the runner session: what a grant is expected to change in the game's own state."""

from __future__ import annotations

import collections
import json
from pathlib import Path
from typing import Any, Optional

from bridge import stage_item_detector as sid
from bridge.delivery_echo import PERK_UNLOCK_MASK, shared_state_locations, UNIT_FIRST_ACQUIRE_MASK
from bridge.grant_descriptors import FAMILY_INVENTORY_RESOURCE, FAMILY_RESOURCE_TABLE
from bridge.native_grant_transport import NATIVE_DISPOSITION_NONE
from bridge.native_session_grant import (
    FAMILY_KEY_ITEM, FAMILY_MOD, FAMILY_PERK_UNLOCK, FAMILY_WEAPON, grant_kind_of, is_extended_item,
    KEY_ITEM_ALLOWLIST, KIND_KEY_ITEM, KIND_PERK_UNLOCK, MOD_ALLOWLIST, PERK_ALLOWLIST, REM_ITEM_IDS,
    WEAPON_ALLOWLIST,
)
from live_runner.session_store import delivery_states


# Cabin Coin / Pure Lunum (inventory_resource family): a delivery sets the unit's own first-get state, so it gets the
# same echo expectation as key_item, perk and weapon deliveries.
INVENTORY_RESOURCE_ECHO_IDS = frozenset(
    r for r, (f, _) in FAMILY_RESOURCE_TABLE.items() if f == FAMILY_INVENTORY_RESOURCE)


class EchoMixin:
    def _log_echo_shared(self) -> None:
        """Log the static echo list: locations whose detection shares a deliverable item's own state.

        A delivery may set that state, so a vanilla pickup afterwards is undetectable."""
        ids: set = set()
        if self.grants == "proven" and FAMILY_KEY_ITEM in self.families:
            ids |= KEY_ITEM_ALLOWLIST
        if self.grants == "proven" and FAMILY_PERK_UNLOCK in self.families:
            ids |= PERK_ALLOWLIST
        if self.grants == "proven" and FAMILY_WEAPON in self.families:
            ids |= WEAPON_ALLOWLIST                      # the weapon first-acquire location is unit bit 0x80
        if self.grants == "proven" and FAMILY_MOD in self.families:
            # Mod perk ids: a delivery can echo through a state_unit_bit 0x80 row on the perk id.
            ids |= MOD_ALLOWLIST
        if self.grants == "proven" and FAMILY_INVENTORY_RESOURCE in self.families:
            ids |= INVENTORY_RESOURCE_ECHO_IDS           # Cabin Coin / Pure Lunum (first-get state, unit bit 0x80)
        self._echo_shared = shared_state_locations(self._state_unit_all, ids)
        self.log("delivery_echo_shared",
                 families=sorted(self.families & {FAMILY_KEY_ITEM, FAMILY_PERK_UNLOCK, FAMILY_WEAPON, FAMILY_MOD,
                                                  FAMILY_INVENTORY_RESOURCE})
                 if self.grants == "proven" else [], count=len(self._echo_shared),
                 locations={str(k): list(v) for k, v in self._echo_shared.items()})
        held = self._echo.held_locations()
        if held:                                         # stays held until world evidence arrives
            self.log("delivery_echo_held", location_ids=held)

    def _expect_echo(self, index: int):
        """Open the expected echo of this receipt's item before the delivery (worker thread).

        It stays open for the whole native call; :meth:`_settle_echo` starts its window."""
        r = next((x for x in self._wj.iter_receipts() if x.index == index), None)
        d = self.descriptor_for_receipt(r) if r is not None else None
        if d is None or not (is_extended_item(d.ap_item_id)
                             or d.inventory_resource_id in INVENTORY_RESOURCE_ECHO_IDS):
            return None
        target = d.inventory_resource_id
        locs = self._echo_shared.get(target, ())
        mask = PERK_UNLOCK_MASK if grant_kind_of(d) == KIND_PERK_UNLOCK else UNIT_FIRST_ACQUIRE_MASK
        return self._echo.expect(target, kind=grant_kind_of(d), mask=mask, location_ids=locs,
                                 delivery_ref=f"receipt={index}")

    def _settle_echo(self, exp, index: int, res: Any, rows_before: int) -> None:
        """Settle the echo after deliver_receipt returned (``res``) or raised (``res`` is None). Worker thread.

        A confirmed outcome (clean, already owned, no-call refusal, or a raise before any new delivery row) starts
        the window now. Anything else holds it open until the operator releases it."""
        if exp is None:
            return
        if res is None:
            confirmed = len(delivery_states(self._wj, index)) == rows_before   # nothing new was recorded
        else:
            confirmed = bool(res.clean) or res.disposition == NATIVE_DISPOSITION_NONE
        self._echo.settle(exp, confirmed=confirmed)

    def _echo_world_release(self, location_ids: Any, reason: str, **extra: Any) -> list:
        """Release a delivery-echo quarantine or hold on the locations so their pending checks are sent.

        Called only on real world evidence (rack, acquisition hook, reward_gate, StageItem pickup), never on a
        plain state-unit bit flip."""
        released = self._echo.release([int(x) for x in location_ids])
        if released:
            self.counters["echo_world_released"] += len(released)
            self.log("delivery_echo_released", location_ids=released, reason=reason, **extra)
        return released

    def _rem_pickup_ap(self, rem_id: Any) -> Optional[int]:
        """Return the slot's world pickup location for this REM (the stage-item row of its item id), else None."""
        if rem_id not in REM_ITEM_IDS:
            return None
        hits = sorted((ap, k) for k, ap in self._si_bind.items() if k.item_id == rem_id)
        return hits[0][0] if hits else None

    def _rem_delivery_echo(self, index: int, d: collections.Counter, logs: list) -> None:
        """After a clean grant, send the REM's world pickup check once (worker thread).

        A delivered REM flips its own world StageItem got-state, which the stage guard discards, so the runner
        records the check itself under the detector's event key; a later flip dedupes."""
        try:
            r = next((x for x in self._wj.iter_receipts() if x.index == index), None)
            desc = self.descriptor_for_receipt(r) if r is not None else None
            rem = getattr(desc, "inventory_resource_id", None)
            if desc is None or grant_kind_of(desc) != KIND_KEY_ITEM or rem not in REM_ITEM_IDS:
                return
            hits = sorted((ap, k) for k, ap in self._si_bind.items() if k.item_id == rem)
            if not hits:
                d["rem_echo_no_pickup_in_slot"] += 1
                return
            ap, key = hits[0]
            if self._wj.check_state(ap) is not None:
                d["rem_echo_already_checked"] += 1
                return
            if not self.rem_echo_enabled:                # without --rem-echo the world pickup sends its own check
                d["rem_echo_suppressed"] += 1
                logs.append(("rem_delivery_echo_skipped", {"location_id": ap, "rem_id": rem, "receipt": index,
                                                           "reason": "no_rem_echo_flag"}))
                return
            ek = sid.event_key_for(self.scope, key)
            detail = json.dumps({"reason": "rem_delivery_echo", "location_id": ap, "rem_id": rem,
                                 "receipt": index}, sort_keys=True)
            if self._wj.accept_event_and_mark_pending(ek, ap, detail=detail):
                d["rem_echo_check_new"] += 1
                logs.append(("rem_delivery_echo", {"location_id": ap, "rem_id": rem, "receipt": index}))
        except Exception as exc:  # noqa: BLE001 - never affects the grant
            d["rem_echo_failed"] += 1
            logs.append(("rem_delivery_echo_failed", {"error": type(exc).__name__}))

    def _perk_row_for(self, perk: int) -> Optional[int]:
        """Return the slot's 'Ability Purchased' or 'Hacking Node Acquired' location for this perk (unit_hash)."""
        if self._perk_rows is None:
            raw = json.loads(Path(self.catalog.source_path).read_bytes().decode("utf-8"))
            rows: dict = {}
            for loc in raw.get("locations", []):
                if loc.get("type") in ("ability_purchase", "hacking_node_acquire") \
                        and type((loc.get("source") or {}).get("unit_hash")) is int \
                        and loc.get("ap_code") in self.slot.location_ids:
                    rows[loc["source"]["unit_hash"]] = loc["ap_code"]
            self._perk_rows = rows
        return self._perk_rows.get(perk)

    def _perk_delivery_echo(self, index: int, d: collections.Counter, logs: list) -> None:
        """After a clean perk_unlock delivery, send that perk's own purchase or acquire check once (worker thread).

        An owned perk is no longer sold, so its own row can never fire."""
        try:
            r = next((x for x in self._wj.iter_receipts() if x.index == index), None)
            desc = self.descriptor_for_receipt(r) if r is not None else None
            if desc is None or grant_kind_of(desc) != KIND_PERK_UNLOCK:
                return
            perk = desc.inventory_resource_id
            if type(perk) is int:
                self._ap_perks_pending[perk] = self._wg_clock()      # counts as owned now (_track_owned_perks)
            ap = self._perk_row_for(perk)
            if ap is None:
                d["perk_echo_no_row_in_slot"] += 1
                return
            if self._wj.check_state(ap) is not None:
                d["perk_echo_already_checked"] += 1
                return
            ek = json.dumps({"domain": "pragmata.perk_delivery_echo/1", "scope": self.scope, "perk_id": perk,
                             "location_id": ap}, sort_keys=True, separators=(",", ":"))
            detail = json.dumps({"reason": "perk_delivery_echo", "location_id": ap, "perk_id": perk,
                                 "receipt": index}, sort_keys=True)
            # Exempt before marking pending, or the main thread's filter_sendable could quarantine this send.
            self._echo.exempt([ap])
            if self._wj.accept_event_and_mark_pending(ek, ap, detail=detail):
                d["perk_echo_check_new"] += 1
                logs.append(("perk_delivery_echo", {"location_id": ap, "perk_id": perk, "receipt": index}))
        except Exception as exc:  # noqa: BLE001 - never affects the grant
            d["perk_echo_failed"] += 1
            logs.append(("perk_delivery_echo_failed", {"error": type(exc).__name__}))
