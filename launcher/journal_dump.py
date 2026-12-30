"""Read-only text dump of a session journal (journal.sqlite).

Used by the bug report (launcher/bugreport.py) and by the developer's journal inspector.
Stdlib only. The database is opened read-only.
"""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

MAX_LINE = 300

INV_NAMES = {2227368435: "Lunafilament", 187746965: "Upgrade Components", 701076331: "Cabin Coin",
             2107318115: "Pure Lunum", 2429803748: "Red Gate Key", 1802091743: "Shelter License Key"}

# AP item ids above 2^45 are synthetic: each band holds a kind plus the game's own id.
_FAMILY_AP_BASE = 1 << 45   # inventory family: base + resource * 4096 + quantity
_KEY_ITEM_AP_BASE = 1 << 46  # base + inventory id
_PERK_AP_BASE = 1 << 47      # base + perk id
_WEAPON_AP_BASE = 1 << 48    # base + weapon id


def inv_name(resource_id):
    return INV_NAMES.get(resource_id, str(resource_id))


def _ts(t):
    try:
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(float(t)))
    except Exception:
        return str(t)


def _journal_item_label(item, cat_item):
    """Catalog name, legacy proven descriptor, or decoded synthetic family id (2^45 + res*4096 + qty)."""
    if item in cat_item:
        return cat_item[item]
    if item == 9900001:
        return "proven Lunafilament x100"
    if item == 9900002:
        return "proven Upgrade Components x1"
    if isinstance(item, int) and not isinstance(item, bool):
        for base, kind in ((_WEAPON_AP_BASE, "weapon"), (_PERK_AP_BASE, "perk"), (_KEY_ITEM_AP_BASE, "key item")):
            if base <= item < base << 1:
                rid = item - base
                return "%s %d%s" % (kind, rid, (" " + inv_name(rid)) if kind == "key item" and rid in INV_NAMES else "")
    if isinstance(item, int) and _FAMILY_AP_BASE <= item < _KEY_ITEM_AP_BASE:
        res, qty = divmod(item - _FAMILY_AP_BASE, 4096)
        return "family %s x%d" % (inv_name(res), qty)
    return "?"


def journal_lines(path, catalog_path=None, limit=50):
    """Summary lines of the journal at `path`; names come from the catalog JSON when one is given."""
    lines = []

    def emit(text):
        text = str(text)
        lines.append(text if len(text) <= MAX_LINE else text[:MAX_LINE - 3] + "...")

    cat_loc, cat_item = {}, {}
    if catalog_path:
        catalog = json.loads(Path(catalog_path).read_bytes().decode("utf-8-sig"))
        cat_loc = {x["ap_code"]: (x.get("name", ""), x.get("type", ""))
                   for x in catalog.get("locations", []) if "ap_code" in x}
        cat_item = {x["ap_code"]: x.get("name", "") for x in catalog.get("items", []) if "ap_code" in x}
    con = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
    try:
        con.execute("PRAGMA query_only=ON")

        def rows(sql):
            try:
                return con.execute(sql).fetchall()
            except sqlite3.Error as e:
                emit("  (query error: %s)" % e)
                return []

        accepted = rows("SELECT accepted_at, location_id, item_id, event_key FROM accepted_events ORDER BY accepted_at")
        emit("accepted_events: %d" % len(accepted))
        for t, loc, item, _key in accepted[:limit]:
            nm = cat_loc.get(loc)
            emit("  %s loc=%s %s item=%s" % (_ts(t), loc, ("%s [%s]" % (nm[0][:60], nm[1])) if nm else "", item))
        receipts = rows("SELECT idx, item_id, location_id, received_at FROM receipts ORDER BY idx")
        emit("receipts: %d" % len(receipts))
        for idx, item, loc, t in receipts[:limit]:
            emit("  #%s %s item=%s(%s) loc=%s" % (idx, _ts(t), item, _journal_item_label(item, cat_item), loc))
        deliveries = rows("SELECT delivery_id, receipt_idx, item_id, state, intent_at, resolved_at "
                          "FROM deliveries ORDER BY delivery_id")
        counts = {}
        for row in deliveries:
            counts[row[3]] = counts.get(row[3], 0) + 1
        emit("deliveries: %d states=%s" % (len(deliveries), json.dumps(counts, sort_keys=True)))
        for did, ridx, item, state, intent_at, resolved_at in deliveries[:limit]:
            emit("  d%s receipt=%s item=%s(%s) %s intent=%s resolved=%s" % (
                did, ridx, item, _journal_item_label(item, cat_item), state, _ts(intent_at),
                _ts(resolved_at) if resolved_at else "-"))
        quarantine = rows("SELECT kind, COUNT(*) FROM quarantine GROUP BY kind ORDER BY kind")
        emit("quarantine: " + (", ".join("%s=%d" % (k, n) for k, n in quarantine) or "none"))
    finally:
        con.close()
    return lines


def journal_text(path, catalog_path=None, limit=50):
    return "\n".join(journal_lines(path, catalog_path, limit)) + "\n"
