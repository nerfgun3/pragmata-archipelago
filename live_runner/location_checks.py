"""Sending location checks to the AP server (new and resent), plus a weapon receipt test and the in-game toast."""

from __future__ import annotations

from typing import Any

from bridge.chapter_check_source import send_goal
from bridge.native_session_grant import grant_kind_of, KIND_WEAPON


class LocationChecksMixin:
    def _receipt_is_weapon(self, index: int, item_id: int) -> bool:
        r = next((x for x in self.journal.iter_receipts() if x.index == index), None)
        d = self.descriptor_for_receipt(r) if r is not None else None
        return d is None or grant_kind_of(d) == KIND_WEAPON or item_id in self._weapon_items

    def _toast(self, text: str) -> None:
        """Show an in-game toast through the notify overlay; best effort, never affects grants."""
        if self.grant_cfg is None:
            return
        try:
            from bridge import ap_notify
            root = self.grant_cfg.data_root
            ap_notify.write_notification(root, ap_notify.highest_seq(root) + 1, text, "Archipelago", "trap",
                                       message=True)
            self.counters["notify_written"] += 1
        except Exception as exc:  # noqa: BLE001
            self.counters["notify_failed"] += 1
            self.log("notify_failed", error=type(exc).__name__)

    async def send_new(self, conn: Any) -> list[int]:
        if self._goal_sent and self._goal_enabled and not self._goal_on_wire:
            await send_goal(conn)
            self._goal_on_wire = True
            self.log("goal_status_update")
        ids = [loc for loc in self.sendable() if loc not in self._sent]
        if ids:
            await conn.send_location_checks(ids)
            self._sent.update(ids)
            self.counters["location_checks_frames"] += 1
            self.log("location_checks", count=len(ids))
        return ids

    async def resend_all(self, conn: Any) -> None:
        """On start, resume and reconnect: resend every pending check that passes ``sendable()``."""
        if self._goal_sent and self._goal_enabled:  # a recorded goal is (re)sent; the StatusUpdate is idempotent
            await send_goal(conn)
            self._goal_on_wire = True
            self.log("goal_status_update", resend=True)
        ids = self.sendable()
        if ids:
            await conn.send_location_checks(ids)
        self._sent.update(ids)
        filtered = len(self.journal.pending_checks()) - len(ids)
        self.counters["resent_checks"] += len(ids)
        self.counters["resend_filtered"] += filtered
        self.log("resent_pending", count=len(ids), filtered=filtered)
