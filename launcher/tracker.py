"""Tracker data for the launcher's Tracker tab (it mirrors the game's tram screen).

sector -> area -> checks of one seed + slot, from:
  - worlds/pragmata/catalog.json            (location rows: region, scene, AP name, type)
  - data/scene_areas.json                   (scene -> tram-screen area name, sector names)
  - <session dir>/slot_info.json            (the seed's location ids + options; written at every connect)
  - <session dir>/journal.sqlite            (checks confirmed by the server; items received)
"In logic" comes from tools/tracker_logic.py (the AP world's own rules). Everything here is read-only.

The journal stores the bridge's delivery ids, not network ids; they are mapped back over the catalog with
bridge.stage_item_check_source.family_receipt_mapper. Synthetic runner receipts (rack placeholders >= 1 << 40,
scan upgrades >= 1 << 41) are not items from the server and are skipped.
"""
from __future__ import annotations

import collections
import json
import sqlite3
import sys
import threading
from pathlib import Path

from launcher import paths as _paths

SYNTHETIC_IDX_BASE = 1 << 40
SESSION_ROOT = ("runtime", "v3-sessions")
SLOT_INFO = "slot_info.json"
LOGIC_PLAIN = "Logic tracking is unavailable right now; done checks are still shown."
_PLAIN_ERRORS = ("logic_failed", "child_failed", "write_blocked", "unavailable_in_release")

# region -> sector key (the tram screen's sectors; Shelter is the hub)
REGION_SECTOR = {"cabin_or_story": "shelter", "Menu": "shelter", "st12": "st12", "st13": "st12", "st14": "st14",
                 "st20": "st20", "st20_block05": "st20", "st20_post_creator": "st20", "st30": "st30", "st40": "st40",
                 "st50": "st50", "st60": "st60", "story_final": "final", "st72": "st72", "st80": "st80"}
SECTOR_ORDER = ("shelter", "st12", "st14", "st20", "st30", "st40", "st50", "st60", "final", "st72", "st80", "other")
SECTOR_FALLBACK = {"shelter": "Shelter", "st12": "Data Center", "final": "Final chapter", "other": "Other"}
# checks that are done in the Shelter (hub) whatever sector unlocks them
SHELTER_TYPES = {"stamp_cell": "Stamp Club", "stamp_bingo": "Stamp Club", "training_sim": "Training Simulator",
                 "shelter_event": "REM Gift Hand-ins", "license_level": "Licenses"}
# scene-less checks inside a sector
TYPE_AREA = {"escape_hatch": "Escape Hatches", "weapon": "Weapons", "archive_entry": "Archive Entries",
             "story_progress": "Story", "story_ability": "Story", "chapter_clear": "Story", "boss_defeat": "Story",
             "key_item_acquire": "Story", "hacking_node_acquire": "Hacking Nodes"}

_STATIC_LOCK = threading.Lock()
_STATIC: dict = {}
_LOGIC_CACHE: dict = {}


def session_dir(repo, profile_id: str, home=None) -> Path:
    return _paths.sessions_root(repo, home) / profile_id


def _scene_id(loc: dict):
    for part in ((loc.get("source") or {}).get("scene") or "").split("/"):
        if len(part) >= 8 and part[:2] == "st" and part[2:4].isdigit() and part[4] == "_" and part[5:8].isdigit():
            return part[:8]
    return None


def _static(repo) -> dict:
    repo = Path(repo)
    key = str(repo.resolve())
    with _STATIC_LOCK:
        if key in _STATIC:
            return _STATIC[key]
        cat_path = repo / "worlds" / "pragmata" / "catalog.json"
        catalog = json.loads(cat_path.read_text(encoding="utf-8"))
        areas = json.loads((repo / "data" / "scene_areas.json").read_text(encoding="utf-8"))
        if str(repo) not in sys.path:
            sys.path.insert(0, str(repo))
        from bridge import catalog as C  # noqa: E402 - repo package
        from bridge import grant_mapping as G  # noqa: E402
        from bridge import stage_item_check_source as S  # noqa: E402
        cat = C.load_catalog(str(cat_path))
        st = {"catalog": catalog, "areas": areas, "cat": cat, "G": G, "S": S, "C": C,
              "loc_by_id": {int(l["ap_code"]): l for l in catalog["locations"]},
              "item_by_id": {int(i["ap_code"]): i for i in catalog["items"]}}
        _STATIC[key] = st
        return st


def _receipt_map(st: dict, families) -> dict:
    """{journal item id: catalog item ap id} for the session's grant families (see module doc)."""
    fams = frozenset(families or ())
    mapper = st["S"].family_receipt_mapper(st["cat"], fams - {"weapon"})
    weapon_fams = fams | {"weapon"}
    out: dict = {}
    for ap_id in st["item_by_id"]:
        out.setdefault(mapper(ap_id), ap_id)
        d = st["G"].family_descriptor_for_catalog_item(st["cat"], ap_id, weapon_fams)
        if d is not None:
            out.setdefault(int(d.ap_item_id), ap_id)
    return out


def read_journal(sdir: Path) -> tuple:
    """(confirmed location ids, [(idx, journal item id)] of server receipts). Missing journal -> empty."""
    p = Path(sdir) / "journal.sqlite"
    if not p.is_file():
        return set(), []
    con = sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True, timeout=2.0)
    try:
        done = {int(r[0]) for r in con.execute("SELECT location_id FROM checks WHERE state = 'confirmed'")}
        rec = [(int(i), int(t)) for i, t in con.execute("SELECT idx, item_id FROM receipts ORDER BY idx")
               if int(i) < SYNTHETIC_IDX_BASE]
    finally:
        con.close()
    return done, rec


def _area_of(st: dict, loc: dict) -> tuple:
    """(sector key, area name) for a catalog location row."""
    region = loc.get("region") or ""
    if loc.get("type") in SHELTER_TYPES or region in ("cabin_or_story", "Menu"):
        return "shelter", SHELTER_TYPES.get(loc.get("type"), "Shelter")
    sector = REGION_SECTOR.get(region, "other")
    scene = _scene_id(loc)
    scenes = st["areas"].get("scenes", {})
    if scene and scene in scenes:
        return sector, scenes[scene]["area"]
    if scene:  # same sector, same hundreds block (st30_6xx) -> that block's area name
        block = scene[:6]
        for s in sorted(scenes):
            if s.startswith(block):
                return sector, scenes[s]["area"]
    return sector, TYPE_AREA.get(loc.get("type"), "Other")


def _sector_name(st: dict, key: str) -> str:
    sec = st["areas"].get("sectors", {}).get(key)
    name = (sec or {}).get("name") or SECTOR_FALLBACK.get(key) or key
    return "Data Center" if key == "st12" else name


def _short(name: str, area: str) -> str:
    for pre in (area, "Shelter"):  # "<Area>: x" and the hub's own "Shelter: x" lose the redundant prefix
        if name.startswith(pre + ": "):
            return name[len(pre) + 2:]
    return name


def _ap_env_present(repo) -> bool:
    r = Path(repo)
    return (r / ".venv-ap" / "Scripts" / "python.exe").is_file() and (r / "runtime" / "ap-source").is_dir()


def build(repo, profile_id: str, *, logic=None, home=None) -> dict:
    """The Tracker tab's data for one profile (= "<seed>-<slot>"). ``logic`` (tests) replaces the AP child call."""
    try:
        st = _static(repo)
    except (OSError, ValueError, ImportError, KeyError) as e:
        return {"ok": False, "error": "tracker_unavailable", "profile": profile_id,
                "text": "The tracker is not available in this install (" + type(e).__name__ + ")."}
    sdir = session_dir(repo, profile_id) if home is None else session_dir(repo, profile_id, home)
    info_p = sdir / SLOT_INFO
    if not info_p.is_file():
        return {"ok": False, "error": "no_slot_info", "profile": profile_id,
                "text": "Press Play once with this room: the tracker needs the seed's location list, which the "
                        "launcher saves when it connects."}
    info = json.loads(info_p.read_text(encoding="utf-8"))
    try:
        sess = json.loads((sdir / "session.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        sess = {}
    done, receipts = read_journal(sdir)
    rmap = _receipt_map(st, sess.get("grant_families") or ())
    received = [rmap[j] for _, j in receipts if j in rmap]
    unknown = sum(1 for _, j in receipts if j not in rmap)
    prog = collections.Counter(st["item_by_id"][i].get("ap_name") or st["item_by_id"][i]["name"] for i in received
                               if st["item_by_id"][i].get("classification") == "progression")
    want = [int(x) for x in info.get("location_ids") or []]
    lres = {"ok": False, "error": "skipped"}
    release_home = None
    if logic is None and _paths.is_release(repo) and not _ap_env_present(repo):
        # A release has no AP environment (no .venv-ap or Archipelago checkout): it runs its bundled core.
        try:
            if str(Path(repo) / "tools") not in sys.path:
                sys.path.insert(0, str(Path(repo) / "tools"))
            import tracker_logic as _tl  # noqa: E402 - tools/ module
            ready = _tl.release_ready(repo)
        except Exception:  # noqa: BLE001
            ready = False
        if ready:
            release_home = Path(home) if home is not None else _paths.default_home()
        else:
            logic = False
            lres = {"ok": False, "error": "unavailable_in_release"}
    key = (str(info_p), info.get("written_at"), tuple(sorted(received)))
    if logic is not False:
        lres = _LOGIC_CACHE.get(key) if logic is None else None
        if lres is None:
            try:
                if logic is None:
                    if str(Path(repo) / "tools") not in sys.path:
                        sys.path.insert(0, str(Path(repo) / "tools"))
                    import tracker_logic  # noqa: E402 - tools/ module
                    if release_home is not None:
                        lres = tracker_logic.compute(info, received, release_home=release_home, release_root=repo,
                                                     timeout=90.0)
                    else:
                        lres = tracker_logic.compute(info, received)
                else:
                    lres = logic(info, received)
            except Exception as e:  # noqa: BLE001 - the tracker still works without logic
                lres = {"ok": False, "error": "logic_failed", "text": str(e)[:300]}
            if logic is None and lres.get("ok"):  # failures are retried on the next call
                _LOGIC_CACHE.clear()
                _LOGIC_CACHE[key] = lres
    logic_out = {"ok": bool(lres.get("ok")), "error": lres.get("error"), "text": lres.get("text")}
    if not logic_out["ok"] and logic_out["error"] in _PLAIN_ERRORS:
        logic_out["detail"] = lres.get("text")   # raw reason for the log/bug report, never shown as the tab text
        logic_out["text"] = LOGIC_PLAIN
    reach = set(lres.get("reachable") or []) if lres.get("ok") else None
    needs = {int(k): v for k, v in (lres.get("needs") or {}).items()} if lres.get("ok") else {}
    sectors: dict = {}
    for lid in want:
        loc = st["loc_by_id"].get(lid)
        if loc is None:
            continue
        skey, area = _area_of(st, loc)
        name = loc.get("ap_name") or loc["name"]
        status = "done" if lid in done else ("unknown" if reach is None else "logic" if lid in reach else "locked")
        chk = {"id": lid, "name": _short(name, area), "full_name": name, "status": status, "type": loc.get("type")}
        if status == "locked" and needs.get(lid):
            chk["needs"] = needs[lid]
        # Suppress mode: the world places the row where its logic_suppress says (a REM hand-in sits in the Shelter
        # and needs only its Earth Memory item), not at the catalog's vanilla pickup region.
        over = loc.get("logic_suppress") if info.get("vanilla_rewards") == "suppress" else None
        eff_region = over["region"] if over else loc.get("region")
        if skey == "shelter" and eff_region not in ("cabin_or_story", "Menu"):
            chk["unlocks_in"] = _sector_name(st, REGION_SECTOR.get(eff_region, "other"))
        sectors.setdefault(skey, {}).setdefault(area, []).append(chk)

    def tally(checks):
        c = collections.Counter(x["status"] for x in checks)
        return {"total": len(checks), "done": c["done"], "logic": c["logic"], "locked": c["locked"]}
    out_sectors = []
    for skey in SECTOR_ORDER:
        if skey not in sectors:
            continue
        areas = []
        for aname in sorted(sectors[skey], key=lambda a: (a in TYPE_AREA.values() or a == "Other", a)):
            checks = sorted(sectors[skey][aname],
                            key=lambda x: ({"logic": 0, "locked": 1, "unknown": 1, "done": 2}[x["status"]], x["name"]))
            areas.append({"name": aname, **tally(checks), "checks": checks})
        all_checks = [x for a in areas for x in a["checks"]]
        out_sectors.append({"key": skey, "name": _sector_name(st, skey), **tally(all_checks), "areas": areas})
    every = [x for s in out_sectors for a in s["areas"] for x in a["checks"]]
    return {"ok": True, "profile": profile_id, "seed": info.get("seed"), "slot": info.get("slot"),
            "totals": tally(every), "received": {"count": len(received), "unmapped": unknown,
                                                  "progression": dict(sorted(prog.items()))},
            "logic": logic_out,
            "options": {k: info.get(k) for k in ("location_set", "item_pool_mode", "vanilla_rewards", "scan_upgrades")},
            "slot_info_written_at": info.get("written_at"), "sectors": out_sectors}
