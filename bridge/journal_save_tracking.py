"""Optional save-aware delivery tracking and per-slot snapshots for the Journal.

Part of the Journal; see bridge/journal.py.
"""

from __future__ import annotations

import json
import time
from typing import Callable

from .journal_records import DeliveryError, DeliveryState, JournalError
from .journal_schema import _SAVE_TRACKING_TABLES, _SLOT_SNAPSHOT_SCHEMA


# --- optional save-aware delivery extension (added only by init_save_tracking) ---
SAVE_UNSAVED, SAVE_SAVED, SAVE_UNTRACKED = "unsaved", "saved", "untracked"
SAVE_REDELIVER, SAVE_REDELIVERED = "redeliver", "redelivered"
SAVE_BLOCKED_WEAPON, SAVE_EXHAUSTED = "redeliver_blocked_weapon", "redeliver_exhausted"
SAVE_MARGIN_SECONDS = 2.0


class SaveTrackingMixin:
    """Save-aware delivery tracking methods of the Journal."""

    # -- optional save-aware delivery extension (init_save_tracking) --------
    #
    # Present only after init_save_tracking(); on a plain journal every method below refuses.
    # save_tracking.save_state machine (one row per DELIVERED deliveries row):
    #   unsaved   -- delivered in boot_id while the save observer was healthy
    #   untracked -- delivered with no healthy save observer (or before init): never re-delivered
    #   saved     -- a save completion in the same boot strictly after resolved_at + margin
    #   redeliver -- unsaved, and the game was loaded in a new boot: eligible for one new intent
    #   redelivered -- that one new intent was recorded (the new row is tracked on its own)
    #   redeliver_blocked_weapon -- weapon family: stays pending (unless redeliver_weapons is passed)
    #   redeliver_exhausted -- an unsaved re-delivery was lost again: no further attempt
    # Every transition is appended to save_transitions (old, new, reason, at).

    def _detect_save_tracking(self) -> bool:
        names = {str(r["name"]) for r in self._conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'")}
        return all(t in names for t in _SAVE_TRACKING_TABLES)

    @property
    def save_tracking_enabled(self) -> bool:
        return self._has_save_tracking

    def _require_save_tracking(self) -> None:
        if not self._has_save_tracking:
            raise JournalError("save tracking is not initialized (init_save_tracking)")

    def _save_transition_locked(self, delivery_id: int, receipt_idx: int, old: "str | None",
                                new: str, reason: "str | None", now: float) -> None:
        self._conn.execute(
            "INSERT INTO save_transitions (delivery_id, receipt_idx, old_state, new_state, reason, at)"
            " VALUES (?, ?, ?, ?, ?, ?)", (delivery_id, receipt_idx, old, new, reason, now))

    def _set_save_state_locked(self, delivery_id: int, receipt_idx: int, old: str, new: str,
                               reason: "str | None", now: float, **cols: object) -> bool:
        sets = ", ".join(["save_state = ?", "reason = ?", "updated_at = ?"] + [f"{k} = ?" for k in cols])
        cur = self._conn.execute(
            f"UPDATE save_tracking SET {sets} WHERE delivery_id = ? AND save_state = ?",
            (new, reason, now, *cols.values(), delivery_id, old))
        if cur.rowcount != 1:
            return False
        self._save_transition_locked(delivery_id, receipt_idx, old, new, reason, now)
        return True

    def _redelivery_claim_locked(self, receipt_idx: int) -> "int | None":
        """delivery_id of the one prior DELIVERED row of ``receipt_idx`` in 'redeliver', else None."""
        if not self._has_save_tracking:
            return None
        rows = self._conn.execute(
            "SELECT delivery_id, state FROM deliveries WHERE receipt_idx = ? ORDER BY delivery_id",
            (receipt_idx,)).fetchall()
        if not rows or rows[-1]["state"] != DeliveryState.DELIVERED.value:
            return None
        # Earlier re-deliveries (same-boot reload rollbacks) are fine: every older row must be 'redelivered'.
        for older in rows[:-1]:
            o = self._conn.execute("SELECT save_state FROM save_tracking WHERE delivery_id = ?",
                                   (older["delivery_id"],)).fetchone()
            if older["state"] != DeliveryState.DELIVERED.value or o is None or o["save_state"] != SAVE_REDELIVERED:
                return None
        st = self._conn.execute("SELECT save_state FROM save_tracking WHERE delivery_id = ?",
                                (rows[-1]["delivery_id"],)).fetchone()
        return int(rows[-1]["delivery_id"]) if st is not None and st["save_state"] == SAVE_REDELIVER else None

    def _finish_intent_locked(self, new_id: int, redeliver_of: "int | None", now: float) -> int:
        if redeliver_of is not None:
            rec = self._conn.execute("SELECT receipt_idx FROM deliveries WHERE delivery_id = ?",
                                     (redeliver_of,)).fetchone()
            if not self._set_save_state_locked(redeliver_of, int(rec["receipt_idx"]), SAVE_REDELIVER,
                                               SAVE_REDELIVERED, f"redelivery_intent:{new_id}", now):
                raise DeliveryError("redelivery claim lost its 'redeliver' state; refusing")
        return new_id

    def stamp_delivered_rows(self, boot_id: "str | None", *, tracked: bool) -> int:
        """Give every DELIVERED row without a tracking row one: 'unsaved' in ``boot_id`` if the save observer is
        healthy there, else 'untracked'. Idempotent; returns rows added."""
        self._require_save_tracking()
        state = SAVE_UNSAVED if tracked and isinstance(boot_id, str) and boot_id else SAVE_UNTRACKED
        now = time.time()
        q = ("SELECT d.delivery_id, d.receipt_idx FROM deliveries d LEFT JOIN save_tracking s"
             " ON s.delivery_id = d.delivery_id WHERE d.state = ? AND s.delivery_id IS NULL")
        if not self._conn.execute(q, (DeliveryState.DELIVERED.value,)).fetchone():
            return 0  # called every poll: avoid the write lock when there is nothing to stamp
        with self._transaction():
            rows = self._conn.execute(q, (DeliveryState.DELIVERED.value,)).fetchall()
            for r in rows:
                self._conn.execute(
                    "INSERT INTO save_tracking (delivery_id, receipt_idx, boot_id, save_state, reason,"
                    " stamped_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (r["delivery_id"], r["receipt_idx"], boot_id if state == SAVE_UNSAVED else None,
                     state, None if state == SAVE_UNSAVED else "save_observer_not_healthy", now, now))
                self._save_transition_locked(int(r["delivery_id"]), int(r["receipt_idx"]), None, state, None, now)
        return len(rows)

    def record_save_event(self, boot_id: str, kind: str, seq: int, slot: "int | None",
                          game_time: float, *, margin: "float | None" = None,
                          mark: bool = True) -> "int | None":
        """Journal one observed save or load completion (idempotent on (boot_id, kind, seq)).

        Returns None if already recorded, else the number of rows a save moved unsaved -> saved (same boot,
        ``resolved_at < game_time - margin``). ``game_time`` is whole-second Lua os.time(), so the comparison can
        only under-mark. ``mark=False`` records the event without marking."""
        self._require_save_tracking()
        margin = SAVE_MARGIN_SECONDS if margin is None else float(margin)
        if kind not in ("save", "load") or not isinstance(boot_id, str) or not boot_id:
            raise JournalError(f"bad save event {kind!r}/{boot_id!r}")
        now = time.time()
        self._ensure_slot_tables()
        with self._transaction():
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO save_events (boot_id, kind, seq, slot, game_time, observed_at)"
                " VALUES (?, ?, ?, ?, ?, ?)", (boot_id, kind, int(seq), slot, float(game_time), now))
            if cur.rowcount != 1:
                return None
            if type(slot) is int and slot >= 0:  # per-slot snapshot model (any slot, including 0 = Auto)
                if kind == "save":
                    self._snapshot_slot_locked(boot_id, int(seq), slot, float(game_time), margin, now)
                else:
                    self._load_slot_locked(boot_id, int(seq), slot, float(game_time))
            if kind != "save" or not mark:
                return 0
            rows = self._conn.execute(
                "SELECT s.delivery_id, s.receipt_idx FROM save_tracking s JOIN deliveries d"
                " ON d.delivery_id = s.delivery_id WHERE s.save_state = ? AND s.boot_id = ?"
                " AND d.resolved_at IS NOT NULL AND d.resolved_at < ?",
                (SAVE_UNSAVED, boot_id, float(game_time) - margin)).fetchall()
            n = 0
            for r in rows:
                n += self._set_save_state_locked(int(r["delivery_id"]), int(r["receipt_idx"]), SAVE_UNSAVED,
                                                 SAVE_SAVED, f"save:{boot_id}:{int(seq)}", now,
                                                 save_seq=int(seq), save_slot=slot, saved_at=float(game_time))
        return n

    # -- per-slot snapshot model ------------------------------------------------
    # Slot 0 is the game's Auto save; manual slots are Shelter saves. saved[S] = receipts in the game state at
    # the last observed save to S. A load of S rolls the game state back to saved[S]: every delivered receipt not
    # in it is 'lost' until re-delivered. An S never observed saved falls back to mark_unsaved_for_redelivery.
    def _ensure_slot_tables(self) -> None:
        if not getattr(self, "_slot_tables_ok", False):
            self._conn.executescript(_SLOT_SNAPSHOT_SCHEMA)
            self._slot_tables_ok = True

    def _in_state_locked(self, t: float, lost_t: "float | None" = None) -> "dict[int, float]":
        """{receipt_idx: resolved_at of its latest DELIVERED row} for receipts in the game state at ``t``.

        A row counts if it resolved before ``t`` and no load (save_lost) at or before ``t`` rolled it back."""
        latest: dict[int, float] = {}
        for r in self._conn.execute(
                "SELECT receipt_idx, resolved_at FROM deliveries WHERE state = ? AND resolved_at IS NOT NULL"
                " AND resolved_at < ? ORDER BY delivery_id", (DeliveryState.DELIVERED.value, float(t))):
            latest[int(r["receipt_idx"])] = float(r["resolved_at"])
        lt = float(t if lost_t is None else lost_t)  # an autosave right after a load still sees the rollback
        lost = {int(r["receipt_idx"]): float(r["lost_since"]) for r in self._conn.execute(
            "SELECT receipt_idx, lost_since FROM save_lost")}
        return {i: ra for i, ra in latest.items() if not (i in lost and lost[i] <= lt and ra < lost[i])}

    def _snapshot_slot_locked(self, boot_id: str, seq: int, slot: int, game_time: float, margin: float,
                              now: float) -> None:
        recs = sorted(self._in_state_locked(game_time - margin, lost_t=game_time))
        self._conn.execute(
            "INSERT OR REPLACE INTO save_slot_snapshots (slot, boot_id, seq, game_time, receipts, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?)", (slot, boot_id, seq, game_time, json.dumps(recs), now))

    def _load_slot_locked(self, boot_id: str, seq: int, slot: int, game_time: float) -> None:
        snap = self._conn.execute("SELECT receipts FROM save_slot_snapshots WHERE slot = ?", (slot,)).fetchone()
        self._conn.execute("INSERT OR REPLACE INTO save_load_modes (boot_id, seq, known) VALUES (?, ?, ?)",
                           (boot_id, seq, 0 if snap is None else 1))
        if snap is None:
            return  # unknown history: legacy behaviour
        have = set(json.loads(snap["receipts"]))
        for idx in self._in_state_locked(game_time):
            if idx in have:
                self._conn.execute("DELETE FROM save_lost WHERE receipt_idx = ?", (idx,))
            else:
                self._conn.execute("INSERT OR REPLACE INTO save_lost (receipt_idx, lost_since, slot, boot_id)"
                                   " VALUES (?, ?, ?, ?)", (idx, game_time, slot, boot_id))
        # Receipts lost earlier keep their older entry unless this snapshot holds them.
        for r in self._conn.execute("SELECT receipt_idx FROM save_lost").fetchall():
            if int(r["receipt_idx"]) in have:
                self._conn.execute("DELETE FROM save_lost WHERE receipt_idx = ?", (int(r["receipt_idx"]),))

    def slot_snapshot(self, slot: "int | None") -> "set[int] | None":
        """Receipts in the game state at the last observed save of ``slot``; None = never observed."""
        if not self._has_save_tracking or type(slot) is not int:
            return None
        self._ensure_slot_tables()
        row = self._conn.execute("SELECT receipts FROM save_slot_snapshots WHERE slot = ?", (slot,)).fetchone()
        return None if row is None else set(json.loads(row["receipts"]))

    def load_snapshot_known(self, boot_id: str, seq: int) -> bool:
        if not self._has_save_tracking:
            return False
        self._ensure_slot_tables()
        row = self._conn.execute("SELECT known FROM save_load_modes WHERE boot_id = ? AND seq = ?",
                                 (boot_id, int(seq))).fetchone()
        return row is not None and bool(row["known"])

    def apply_slot_rollback(self, *, is_weapon: "Callable[[int, int], bool]",
                            redeliver_weapons: bool = False) -> "dict[str, list[int]]":
        """After a load with a known slot snapshot, move lost receipts to 'redeliver' (or
        'redeliver_blocked_weapon').

        Applies to receipts in save_lost whose latest tracked DELIVERED row predates the load. Pending rows whose
        receipt is no longer lost go back to 'unsaved'. No exhaustion: the snapshot makes the loss exact."""
        self._require_save_tracking()
        self._ensure_slot_tables()
        out: dict[str, list[int]] = {SAVE_REDELIVER: [], SAVE_BLOCKED_WEAPON: [], SAVE_EXHAUSTED: []}
        now = time.time()
        with self._transaction():
            lost = {int(r["receipt_idx"]): float(r["lost_since"]) for r in self._conn.execute(
                "SELECT receipt_idx, lost_since FROM save_lost")}
            latest: dict[int, tuple] = {}
            for r in self._conn.execute(
                    "SELECT d.delivery_id, d.receipt_idx, d.item_id, d.resolved_at, s.save_state FROM deliveries d"
                    " JOIN save_tracking s ON s.delivery_id = d.delivery_id WHERE d.state = ?"
                    " ORDER BY d.delivery_id", (DeliveryState.DELIVERED.value,)):
                latest[int(r["receipt_idx"])] = (int(r["delivery_id"]), int(r["item_id"]),
                                                 r["resolved_at"], str(r["save_state"]))
            for idx, (did, item_id, resolved, st) in sorted(latest.items()):
                if (idx in lost and resolved is not None and float(resolved) < lost[idx]
                        and st in (SAVE_UNSAVED, SAVE_SAVED)):
                    if not redeliver_weapons and is_weapon(idx, item_id):
                        new, why = SAVE_BLOCKED_WEAPON, "weapon_crash_class_unsolved"
                    else:
                        new, why = SAVE_REDELIVER, "slot_rollback_lost"
                    if self._set_save_state_locked(did, idx, st, new, why, now):
                        out[new].append(idx)
                elif idx not in lost and st in (SAVE_REDELIVER, SAVE_BLOCKED_WEAPON):
                    self._set_save_state_locked(did, idx, st, SAVE_UNSAVED, "back_in_loaded_snapshot", now)
        return out

    def set_boot_complete(self, boot_id: str, complete: bool, reason: str) -> None:
        self._require_save_tracking()
        with self._transaction():
            self._conn.execute(
                "INSERT OR REPLACE INTO save_boots (boot_id, complete, reason, updated_at) VALUES (?, ?, ?, ?)",
                (boot_id, 1 if complete else 0, reason, time.time()))

    def mark_unsaved_for_redelivery(self, current_boot: str, *,
                                    is_weapon: "Callable[[int, int], bool]",
                                    redeliver_weapons: bool = False,
                                    same_boot_load_time: "float | None" = None) -> "dict[str, list[int]]":
        """At a game load in ``current_boot``, move 'unsaved' DELIVERED rows of earlier complete boots to 'redeliver'.

        Weapon rows (``is_weapon(receipt_idx, item_id)``) go to 'redeliver_blocked_weapon' unless
        ``redeliver_weapons``; a row that is itself a re-delivery goes to 'redeliver_exhausted'. Idempotent.

        ``same_boot_load_time`` (the load completion time) also rolls back rows unsaved in ``current_boot`` that
        resolved before that load (title -> reload without a save). Those may be re-delivered on every reload;
        the crash-loop guard is the cross-boot path."""
        self._require_save_tracking()
        out: dict[str, list[int]] = {SAVE_REDELIVER: [], SAVE_BLOCKED_WEAPON: [], SAVE_EXHAUSTED: []}
        now = time.time()
        with self._transaction():
            rows = [dict(r, same=False) for r in self._conn.execute(
                "SELECT s.delivery_id, s.receipt_idx, d.item_id FROM save_tracking s JOIN deliveries d"
                " ON d.delivery_id = s.delivery_id WHERE s.save_state = ? AND s.boot_id IS NOT NULL"
                " AND s.boot_id != ? AND d.state = ? AND s.boot_id IN"
                " (SELECT boot_id FROM save_boots WHERE complete = 1) ORDER BY s.delivery_id",
                (SAVE_UNSAVED, current_boot, DeliveryState.DELIVERED.value)).fetchall()]
            if same_boot_load_time is not None:
                rows += [dict(r, same=True) for r in self._conn.execute(
                    "SELECT s.delivery_id, s.receipt_idx, d.item_id FROM save_tracking s JOIN deliveries d"
                    " ON d.delivery_id = s.delivery_id WHERE s.save_state = ? AND s.boot_id = ?"
                    " AND d.state = ? AND d.resolved_at IS NOT NULL AND d.resolved_at < ?"
                    " ORDER BY s.delivery_id",
                    (SAVE_UNSAVED, current_boot, DeliveryState.DELIVERED.value,
                     float(same_boot_load_time))).fetchall()]
            for r in rows:
                did, idx = int(r["delivery_id"]), int(r["receipt_idx"])
                n = self._conn.execute("SELECT COUNT(*) FROM deliveries WHERE receipt_idx = ?",
                                       (idx,)).fetchone()[0]
                if n > 1 and not r["same"]:
                    new, why = SAVE_EXHAUSTED, "lost_again_after_redelivery"
                elif not redeliver_weapons and is_weapon(idx, int(r["item_id"])):
                    new, why = SAVE_BLOCKED_WEAPON, "weapon_crash_class_unsolved"
                else:
                    new, why = SAVE_REDELIVER, f"unsaved_lost_load:{current_boot}"
                if self._set_save_state_locked(did, idx, SAVE_UNSAVED, new, why, now):
                    out[new].append(idx)
        return out

    def redeliverable_receipts(self) -> "set[int]":
        if not self._has_save_tracking:
            return set()
        return {int(r[0]) for r in self._conn.execute(
            "SELECT receipt_idx FROM save_tracking WHERE save_state = ?", (SAVE_REDELIVER,))}

    def save_tracking_rows(self) -> "list[dict[str, object]]":
        self._require_save_tracking()
        return [dict(r) for r in self._conn.execute("SELECT * FROM save_tracking ORDER BY delivery_id")]

    def save_transitions(self) -> "list[dict[str, object]]":
        self._require_save_tracking()
        return [dict(r) for r in self._conn.execute("SELECT * FROM save_transitions ORDER BY id")]

    def save_fingerprint(self) -> "dict | None":
        self._require_save_tracking()
        row = self._conn.execute("SELECT fingerprint FROM save_fingerprint WHERE id = 1").fetchone()
        return None if row is None else json.loads(row["fingerprint"])

    def set_save_fingerprint(self, fingerprint: dict, *, boot_id: "str | None", replace: bool = False,
                             quarantine: bool = True) -> bool:
        """Record the seed's save fingerprint once (first load) as canonical JSON; return True if written.

        ``replace`` is the operator's --accept-save-change; a replacement is quarantined."""
        self._require_save_tracking()
        text = json.dumps(fingerprint, sort_keys=True, separators=(",", ":"))
        now = time.time()
        with self._transaction():
            old = self._conn.execute("SELECT fingerprint FROM save_fingerprint WHERE id = 1").fetchone()
            if old is not None and not replace:
                return False
            self._conn.execute(
                "INSERT OR REPLACE INTO save_fingerprint (id, fingerprint, boot_id, recorded_at)"
                " VALUES (1, ?, ?, ?)", (text, boot_id, now))
            if old is not None and quarantine:
                self._conn.execute(
                    "INSERT INTO quarantine (kind, detail, logged_at) VALUES (?, ?, ?)",
                    ("save_change_accepted", f"old={old['fingerprint']} new={text}", now))
        return True
