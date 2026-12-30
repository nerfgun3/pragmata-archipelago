"""Stamp Club shop file of the runner session: which shop cells to offer and their coin cost."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Optional

from bridge.catalog import ROOM_GAME
from live_runner.constants import (
    STAMP_COIN_ITEM_NAME, STAMP_SCOUT_FLAG_PROGRESSION, STAMP_SHOP_FILE, STAMP_SHOP_MIN_PERIOD, STAMP_SHOP_SCHEMA,
)


def stamp_bingo_cells(board_cells: list, rank: int, locks: list, tier: int) -> list:
    """Return the shop ids of the cells a Stamp Club bingo tier needs. Pure function.

    Tiers 1 and 2, and any tier without a matching line, need every cell of the board (the catalog's own
    conservative model). Tier 0 needs the cheapest line: a row, column or diagonal whose highest cell rank equals
    the tier's catalog rank. Ties go to the line whose seal set equals the tier's, then to the first.
    ``board_cells`` is a list of {shop_id, row, col, rank, locks}."""
    every = [c["shop_id"] for c in sorted(board_cells, key=lambda c: (c["row"], c["col"]))]
    if tier != 0 or not board_cells:
        return every
    n = 1 + max(c["row"] for c in board_cells)
    at = {(c["col"], c["row"]): c for c in board_cells}
    lines = [[(c, r) for c in range(n)] for r in range(n)] + [[(c, r) for r in range(n)] for c in range(n)]
    lines += [[(i, i) for i in range(n)], [(i, n - 1 - i) for i in range(n)]]
    best = None
    for line in lines:
        if any(t not in at for t in line) or max(at[t]["rank"] for t in line) != rank:
            continue
        seals = sorted({g for t in line for g in at[t]["locks"]})
        key = (seals != sorted(locks), 0)
        if best is None or key < best[0]:
            best = (key, line)
    return [at[t]["shop_id"] for t in best[1]] if best else every


class StampShopMixin:
    def _stamp_shop_static(self) -> tuple:
        """Return ([row, ...], coin item dict) for the slot's Stamp Club cell and bingo locations (catalog file).

        The rows are empty for a catalog without stamp ranks. Only slot locations are used: the server rejects
        foreign ids."""
        if self._stamp_static is not None:
            return self._stamp_static
        raw = json.loads(Path(self.catalog.source_path).read_bytes().decode("utf-8"))
        ids = self.slot.location_ids if self.slot is not None else frozenset()
        locs = [l for l in raw.get("locations", []) if l.get("type") in ("stamp_cell", "stamp_bingo")]
        board_cells: dict = {}
        for l in locs:
            src = l.get("source") or {}
            if (l["type"] == "stamp_cell" and type(src.get("coin_rank")) is int
                    and type(src.get("unit_hash")) is int and type(src.get("board_index")) is int
                    and type(src.get("row")) is int and type(src.get("col")) is int):
                board_cells.setdefault(src["board_index"], []).append(
                    {"shop_id": src["unit_hash"], "row": src["row"], "col": src["col"], "rank": src["coin_rank"],
                     "locks": list(src.get("stamp_locks") or [])})
        rows = []
        for l in locs:
            if l.get("ap_code") not in ids:
                continue
            src = l.get("source") or {}
            cell = l["type"] == "stamp_cell"
            rank = src.get("coin_rank" if cell else "bingo_coin_rank")
            if (type(rank) is not int or type(src.get("unit_hash")) is not int
                    or type(src.get("board_index")) is not int):
                continue
            locks = list(src.get("stamp_locks") or ([src["stamp_lock"]] if src.get("stamp_lock") else []))
            row = {"shop_id": src["unit_hash"], "ap": l["ap_code"], "kind": "cell" if cell else "bingo",
                   "board": src["board_index"], "rank": rank, "sealed": bool(locks),
                   "seal_gate": src.get("stamp_lock"), "seal_gates": locks}
            if cell:
                row["cell"] = src.get("cell_index")
            else:
                row["tier"] = src.get("bingo_tier")
                row["cells"] = stamp_bingo_cells(board_cells.get(src["board_index"], []), rank, locks,
                                                 src["bingo_tier"] if type(src.get("bingo_tier")) is int else 1)
                own_rank = {c["shop_id"]: c["rank"] for c in board_cells.get(src["board_index"], [])}
                row["cell_ranks"] = [own_rank.get(sid) for sid in row["cells"]]   # parallel to cells
            rows.append(row)
        rows.sort(key=lambda r: (r["board"], r["kind"] == "bingo", r["rank"], r["shop_id"]))
        coin = next((it for it in raw.get("items", []) if it.get("name") == STAMP_COIN_ITEM_NAME), None)
        self._stamp_static = (rows, coin)
        return self._stamp_static

    def stamp_shop_location_ids(self) -> list:
        """Return the slot-owned Stamp Club cell and bingo location ids to scout (empty without slot or stamp ranks)."""
        if self.stamp_shop_root is None or self.slot is None:
            return []
        try:
            return sorted(r["ap"] for r in self._stamp_shop_static()[0])
        except Exception as exc:  # noqa: BLE001
            self.log("stamp_shop_failed", error=type(exc).__name__)
            return []

    def stamp_shop_doc(self) -> Optional[dict]:
        """Return the shop file content, or None when there should be no file (no stamp rows or scout reply yet).

        Unknown scout data stays null per entry; the Lua side then treats the cell as progression."""
        rows, coin = self._stamp_shop_static()
        if not rows or not self.stamp_scout:
            return None
        fc = getattr(self, "feed_conn", None)
        names = getattr(self, "player_names", None) or {}
        own = getattr(self, "own_slot_id", None)
        dp = self.__dict__.get("datapackage", {})
        from bridge import ap_notify
        entries, unresolved = [], False
        for r in rows:
            e = dict(r)
            sc = self.stamp_scout.get(r["ap"])
            e.update(item=None, player=None, own=None, flags=None, progression=None)
            if sc is not None:
                game = None
                try:
                    game = fc.slot_game(sc["player"]) if fc is not None else None
                except Exception:  # noqa: BLE001
                    game = None
                if sc["player"] == own and own is not None:
                    game = ROOM_GAME
                if game == ROOM_GAME:
                    it = self.catalog.item_by_ap_id(sc["item"])
                    item = ap_notify.display_name(getattr(it, "ap_name", None) or it.name) if it is not None else None
                else:
                    item = (dp.get(game or "") or {}).get("items", {}).get(sc["item"])
                if item is None:
                    unresolved = True
                e.update(item=item, player=names.get(sc["player"]) or "Player %d" % sc["player"],
                         own=(sc["player"] == own) if own is not None else None, flags=sc["flags"],
                         progression=bool(sc["flags"] & STAMP_SCOUT_FLAG_PROGRESSION))
            entries.append(e)
        if unresolved and fc is not None and not fc.datapackage_settled:
            return None                                  # other games' names are still on the way
        got = 0
        try:
            if coin is not None:                 # journalled raw, or under its 2^45 family id
                cj = self._journal_ids_for(coin["ap_code"])
                got = sum(1 for rc in self.journal.iter_receipts() if rc.item_id in cj)
        except Exception:  # noqa: BLE001 - unreadable receipts: no file is better than a wrong count
            return None
        return {"schema": STAMP_SHOP_SCHEMA, "slot": self.slot_name, "seed": self.seed,
                "coin_item_id": ((coin or {}).get("native") or {}).get("item_hash"),
                "coin_ap_code": (coin or {}).get("ap_code"), "coins_found": got, "hint_mode": self.stamp_shop_hint,
                "scout_complete": all(e["progression"] is not None for e in entries), "entries": entries}

    def write_stamp_shop(self, *, neutral: bool = False, force: bool = False) -> None:
        """Atomically write <data-root>/pragmata_ap/stamp_shop.json when the content changed, or every 30 s.

        The refresh keeps written_at current (the Lua side treats a file older than 300 s as absent). With no
        document, or neutral=True at shutdown, the file is removed once. Best effort: never affects checks."""
        root = self.stamp_shop_root
        if not root or self.slot is None:
            return
        try:
            mono = time.monotonic()
            if not neutral and not force and mono - self._stamp_shop_check_t < STAMP_SHOP_MIN_PERIOD:
                return
            self._stamp_shop_check_t = mono
            d = Path(root) / "pragmata_ap"
            doc = None if neutral else self.stamp_shop_doc()
            if doc is None:
                if neutral or not self._stamp_shop_cleared:
                    (d / STAMP_SHOP_FILE).unlink(missing_ok=True)
                    self._stamp_shop_cleared, self._stamp_shop_last = True, None
                return
            now = time.time()
            if doc == self._stamp_shop_last and now - self._stamp_shop_t < 30.0:
                return
            d.mkdir(parents=True, exist_ok=True)
            tmp = d / (STAMP_SHOP_FILE + ".tmp")
            tmp.write_text(json.dumps(dict(doc, written_at=int(now)), sort_keys=True), encoding="utf-8")
            os.replace(tmp, d / STAMP_SHOP_FILE)
            self._stamp_shop_last, self._stamp_shop_t, self._stamp_shop_cleared = doc, now, True
            self.counters["stamp_shop_written"] += 1
        except Exception as exc:  # noqa: BLE001
            self.counters["stamp_shop_failed"] += 1
            self.log("stamp_shop_failed", error=type(exc).__name__)

    async def scout_stamp_shop(self, conn) -> None:
        """After connect and reconnect, send one LocationScouts for Stamp Club rows not scouted yet. Best effort."""
        ids = [i for i in self.stamp_shop_location_ids() if i not in self.stamp_scout]
        if not ids:
            return
        conn.scout_results = self.stamp_scout
        n = await conn.scout_locations(ids, self.stamp_shop_hint)
        self.counters["stamp_scout_sent"] += 1 if n else 0
        self.log("stamp_scout", locations=n, create_as_hint=self.stamp_shop_hint)
