"""Pure matcher: acquisition event -> catalog location (spawn id, then position + scene).

build_location_table joins the catalog rows the acquisition hook can signal (``acquisition_hook`` rows, and boxes
that also have a StageItem flip) to their draft positions, failing closed on any inconsistency. match_event then
decides one event: spawn id first, then position within a radius and scene, then the drift and burst fallbacks
for filament props, then box-drop and enemy-drop classification. A MATCH attributes identity and position only;
it does not prove a save write or a delivery.
"""

from __future__ import annotations

import dataclasses
import hashlib
import itertools
import json
import math
import os
import re
from typing import AbstractSet, Any, Iterable, Mapping, Optional

from .acquisition_events import KIND_CONTAINER_ACQUIRE, KIND_TREASURE_DROP, AcquisitionEvent

__all__ = [
    "ACQUISITION_METHOD",
    "STAGE_ITEM_METHOD",
    "BOX_TYPE",
    "GAMEPLAY_PHASE",
    "DEFAULT_RADIUS",
    "MAX_RADIUS",
    "MATCH",
    "UNMATCHED",
    "AMBIGUOUS",
    "NOT_PLAYABLE",
    "BOX_DROP",
    "ENEMY_DROP",
    "OUTCOMES",
    "BOX_DROP_TYPES",
    "ENEMY_DROP_TYPES",
    "BOX_DROP_MAX_DXZ",
    "BOX_DROP_MAX_DY",
    "BOX_DROP_WINDOW_MS",
    "NEAR_HOOK_DISTANCE",
    "SPAWN_ID_MAX_DISTANCE",
    "BURST_WINDOW_MS",
    "BURST_MAX_DISTANCE",
    "EXACT_POSITION_M",
    "DRIFT_MAX_DISTANCE",
    "DRIFT_ROW_RADIUS",
    "PROP_BURST_WINDOW_MS",
    "PROP_BURST_SPREAD_M",
    "PROP_BURST_LEG_MAX",
    "LocationTableError",
    "AcqLocation",
    "AcqLocationTable",
    "BoxOpen",
    "MatchDecision",
    "build_location_table",
    "load_location_table",
    "check_radius",
    "box_open_of",
    "match_event",
    "match_events",
]

ACQUISITION_METHOD = "acquisition_hook"
STAGE_ITEM_METHOD = "stage_item_got_state"
BOX_TYPE = "box"
GAMEPLAY_PHASE = 20
DEFAULT_RADIUS = 0.05
MAX_RADIUS = 0.1

MATCH = "MATCH"
UNMATCHED = "UNMATCHED"
AMBIGUOUS = "AMBIGUOUS"
NOT_PLAYABLE = "NOT_PLAYABLE"
BOX_DROP = "BOX_DROP"
ENEMY_DROP = "ENEMY_DROP"
OUTCOMES = (MATCH, UNMATCHED, AMBIGUOUS, NOT_PLAYABLE, BOX_DROP, ENEMY_DROP)

# Boxes of some sectors drop a DropItemContainerObject, filament boxes a DropFilamentContainerObject.
BOX_DROP_TYPES = frozenset({"app.DropItemContainerObject", "app.DropFilamentContainerObject"})
ENEMY_DROP_TYPES = frozenset({"app.DropFilamentContainerObject"})
BOX_DROP_MAX_DXZ = 2.0
BOX_DROP_MAX_DY = 1.6
BOX_DROP_WINDOW_MS = 5000
# Above the game's _StartAdsorpDistance of 3.0: auto-adsorbing props drift up to about 2.9 m.
NEAR_HOOK_DISTANCE = 3.5
SPAWN_ID_MAX_DISTANCE = NEAR_HOOK_DISTANCE
# Enemy filament orbs burst: pairs a few ms and under 0.3 m apart.
BURST_WINDOW_MS = 1000
BURST_MAX_DISTANCE = 1.5
# Rule 3c: a row this close is the row whatever the scene list says; no two table rows are within 0.2 m.
EXACT_POSITION_M = 0.01
# Drift fallback (rule 4b) for PropFilament pickups when the spawn id is unreadable.
PROP_FILAMENT_TYPE = "app.PropFilamentContainerObject"
PICKUP_TYPE = "pickup"
DRIFT_MAX_DISTANCE = 3.0
DRIFT_ROW_RADIUS = 5.0              # pickup rows considered for the neighbour-scene / burst rules
PROP_BURST_WINDOW_MS = 6000
PROP_BURST_SPREAD_M = 8.0
PROP_BURST_LEG_MAX = 4.5  # one orb of a 3-orb burst can drift 4.4 m; k events + k rows bound it
PROP_BURST_SAME_ORB_M = 0.5  # two events this close are one orb stack
MAX_BURST = 6
DRIFT_RUNNER_UP_GAP = 1.0           # next eligible row at least d + this ...
DRIFT_RUNNER_UP_RATIO = 1.5         # ... and at least d * this
DRIFT_ENEMY_WINDOW_MS = 5000
DRIFT_ENEMY_DISTANCE = NEAR_HOOK_DISTANCE

REASON_SPAWN_ID = "unique_spawn_id_match"
REASON_MATCH = "unique_position_scene_match"
REASON_NONE_IN_RADIUS = "no_location_within_radius"
REASON_SCENE_MISMATCH = "scene_hash_mismatch"
REASON_MULTIPLE = "multiple_locations_within_radius"
REASON_NEAR_HOOK = "near_hook_row"
REASON_SPAWN_INELIGIBLE = "spawn_id_ineligible"
REASON_SPAWN_CONFLICT = "spawn_id_position_conflict"
REASON_SPAWN_SCENE = "spawn_id_scene_mismatch"
REASON_SPAWN_FAR = "spawn_id_too_far"
REASON_NOT_PLAYABLE = "is_playable_not_true"
REASON_PHASE = "phase_not_gameplay"
REASON_BOX_DROP = "drop_container_after_treasure_drop"
REASON_ENEMY_DROP = "drop_filament_without_location"
REASON_ENEMY_BURST = "drop_filament_burst"
REASON_RECENT_SCENE = "recent_scene_match"
REASON_EXACT_OTHER_SCENE = "exact_position_scene_boundary"
REASON_DRIFT = "unique_nearest_pickup_drift"
REASON_BURST = "burst_min_total_distance"

MAX_FILE_BYTES = 16 * 1024 * 1024
MAX_LOCATIONS = 20_000
AP_ID_MAX = 2**53 - 1
UINT32_MAX = 0xFFFFFFFF
_GUID_RE = re.compile(r"\A[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z")
_ZERO_GUID = "00000000-0000-0000-0000-000000000000"


class LocationTableError(ValueError):
    """The catalog/draft join for hook-detectable locations failed validation."""


@dataclasses.dataclass(frozen=True)
class AcqLocation:
    ap_id: int
    guid: str
    scene_hash: int
    position: tuple[float, float, float]
    type: str = "container"
    detection_method: str = ACQUISITION_METHOD
    spawn_id: Optional[str] = None

    @property
    def also_stage_item(self) -> bool:
        """True for a box whose StageItem flip is (also) its check."""
        return self.detection_method == STAGE_ITEM_METHOD

    def eligible_for(self, kind: str) -> bool:
        if kind == KIND_TREASURE_DROP:
            return self.type == BOX_TYPE
        return self.detection_method == ACQUISITION_METHOD


@dataclasses.dataclass(frozen=True)
class AcqLocationTable:
    catalog_sha256: str
    locations: tuple[AcqLocation, ...]
    skipped: int = 0                      # StageItem boxes without guid/draft row
    # Spawn ids of catalog rows outside the table: an event naming one is never matched (``spawn_id_ineligible``).
    foreign_spawn_ids: frozenset[str] = frozenset()

    @property
    def ap_ids(self) -> frozenset[int]:
        return frozenset(l.ap_id for l in self.locations)

    def by_ap_id(self, ap_id: int) -> Optional[AcqLocation]:
        for loc in self.locations:
            if loc.ap_id == ap_id:
                return loc
        return None

    def by_spawn_id(self, spawn_id: str) -> Optional[AcqLocation]:
        for loc in self.locations:
            if loc.spawn_id is not None and loc.spawn_id == spawn_id:
                return loc
        return None


@dataclasses.dataclass(frozen=True)
class BoxOpen:
    """A ``treasure_drop`` seen earlier in the same boot (context for BOX_DROP)."""

    aseq: int
    game_timestamp: int
    position: tuple[float, float, float]
    location_id: Optional[int]           # the box row it MATCHed, if any


@dataclasses.dataclass(frozen=True)
class MatchDecision:
    """One event's outcome. ``location_id``/``guid``/``distance`` are set only for MATCH."""

    aseq: int
    outcome: str
    reason: str
    location_id: Optional[int]
    guid: Optional[str]
    distance: Optional[float]
    candidates: tuple[int, ...]          # ap ids (eligible spawn-id hit + in radius and scene), ascending
    other_scene_in_radius: int           # eligible, in radius, scene hash not in the event's
    # MATCH only: "spawn_id", "position", "recent_scene", "exact_position", "position_drift" or "position_burst".
    match_basis: Optional[str] = None
    also_stage_item: bool = False        # MATCH only: the row is a StageItem box
    box_aseq: Optional[int] = None       # BOX_DROP only: the treasure_drop's aseq
    box_location_id: Optional[int] = None  # BOX_DROP only: that box's row, if it matched


# --------------------------------------------------------------------------
# Location table
# --------------------------------------------------------------------------
def _fail(msg: str) -> None:
    raise LocationTableError(msg)


def _finite_coord(v: object) -> bool:
    if type(v) is int:
        return abs(v) <= 1e6  # type: ignore[arg-type]
    return type(v) is float and math.isfinite(v) and abs(v) <= 1e6  # type: ignore[arg-type]


def _canon_guid(v: object) -> bool:
    return isinstance(v, str) and bool(_GUID_RE.match(v)) and v != _ZERO_GUID


def build_location_table(catalog_doc: Mapping[str, Any], draft_doc: Mapping[str, Any], *,
                         catalog_sha256: str) -> AcqLocationTable:
    """Join hook-detectable catalog rows to draft positions (see module docstring)."""
    if not isinstance(catalog_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", catalog_sha256):
        _fail("catalog_sha256 must be 64 lowercase hex chars")
    locs = catalog_doc.get("locations") if isinstance(catalog_doc, Mapping) else None
    draft = draft_doc.get("locations") if isinstance(draft_doc, Mapping) else None
    if not isinstance(locs, list) or len(locs) > MAX_LOCATIONS:
        _fail("catalog 'locations' must be a bounded list")
    if not isinstance(draft, dict) or len(draft) > MAX_LOCATIONS:
        _fail("draft 'locations' must be a bounded object keyed by guid")
    out: list[AcqLocation] = []
    seen_ids: set[int] = set()
    seen_guids: set[str] = set()
    seen_spawn: set[str] = set()
    foreign: set[str] = set()
    skipped = 0
    for idx, row in enumerate(locs):
        where = f"catalog.locations[{idx}]"
        if not isinstance(row, dict):
            _fail(f"{where}: must be an object")
        det = row.get("detection")
        method = det.get("method") if isinstance(det, dict) else None
        rtype = row.get("type")
        is_hook = method == ACQUISITION_METHOD
        src = row.get("source")
        foreign_sid = src.get("spawn_id") if isinstance(src, dict) else None
        if not is_hook and not (rtype == BOX_TYPE and isinstance(method, str)):
            if _canon_guid(foreign_sid):
                foreign.add(foreign_sid)  # type: ignore[arg-type]
            continue
        if not is_hook and (not isinstance(src, dict) or not isinstance(src.get("guid"), str)
                            or src.get("guid") not in draft):
            skipped += 1                  # StageItem box with no hook-joinable row
            if _canon_guid(foreign_sid):
                foreign.add(foreign_sid)  # type: ignore[arg-type]
            continue
        ap_id = row.get("ap_code")
        if type(ap_id) is not int or not 0 < ap_id <= AP_ID_MAX:
            _fail(f"{where}: ap_code must be an int in [1, 2**53-1]")
        if not isinstance(rtype, str) or not rtype:
            _fail(f"{where}: type must be a nonempty string")
        if not isinstance(src, dict):
            _fail(f"{where}: acquisition_hook row needs a 'source' object")
        guid = src.get("guid")
        if not _canon_guid(guid):
            _fail(f"{where}: source.guid must be a canonical nonzero lowercase guid")
        scene_hash = src.get("assign_scene_id_hash")
        if type(scene_hash) is not int or not 0 <= scene_hash <= UINT32_MAX:
            _fail(f"{where}: source.assign_scene_id_hash must be a uint32")
        spawn_id = src.get("spawn_id")
        if spawn_id is not None and not _canon_guid(spawn_id):
            _fail(f"{where}: source.spawn_id must be null or a canonical nonzero lowercase guid")
        drow = draft.get(guid)
        if not isinstance(drow, dict) or drow.get("guid", guid) != guid:
            _fail(f"{where}: no draft row for guid {guid}")
        if src.get("scene") is not None and drow.get("scene") != src.get("scene"):
            _fail(f"{where}: draft scene differs from catalog source.scene")
        if spawn_id is not None and drow.get("spawn_id") not in (None, spawn_id):
            _fail(f"{where}: draft spawn_id differs from catalog source.spawn_id")
        pos = drow.get("world_position")
        if not isinstance(pos, list) or len(pos) != 3 or not all(_finite_coord(v) for v in pos):
            _fail(f"{where}: draft world_position must be 3 finite numbers")
        if ap_id in seen_ids or guid in seen_guids or (spawn_id is not None and spawn_id in seen_spawn):
            _fail(f"{where}: duplicate ap_code, guid or spawn_id")
        seen_ids.add(ap_id)
        seen_guids.add(guid)
        if spawn_id is not None:
            seen_spawn.add(spawn_id)
        out.append(AcqLocation(ap_id=ap_id, guid=guid, scene_hash=scene_hash,
                               position=(float(pos[0]), float(pos[1]), float(pos[2])),
                               type=rtype, detection_method=method, spawn_id=spawn_id))
    if foreign & seen_spawn:
        _fail("a table spawn_id is also the spawn_id of a catalog row outside the table")
    return AcqLocationTable(catalog_sha256=catalog_sha256, locations=tuple(out), skipped=skipped,
                            foreign_spawn_ids=frozenset(foreign))


def _no_dup_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in pairs:
        if k in out:
            raise LocationTableError(f"duplicate JSON key {k!r}")
        out[k] = v
    return out


def _no_constants(name: str) -> Any:
    raise LocationTableError(f"non-finite JSON constant {name!r}")


def _read_json(path: str) -> tuple[bytes, Any]:
    try:
        if os.path.getsize(path) > MAX_FILE_BYTES:
            _fail(f"file too large: {os.path.basename(path)}")
        with open(path, "rb") as fh:
            data = fh.read(MAX_FILE_BYTES + 1)
    except OSError as exc:
        raise LocationTableError(f"unreadable: {os.path.basename(path)}: {type(exc).__name__}") from None
    if len(data) > MAX_FILE_BYTES:
        _fail(f"file too large: {os.path.basename(path)}")
    try:
        return data, json.loads(data.decode("utf-8"), object_pairs_hook=_no_dup_keys,
                                parse_constant=_no_constants)
    except (UnicodeDecodeError, ValueError) as exc:
        if isinstance(exc, LocationTableError):
            raise
        raise LocationTableError(f"not valid UTF-8 JSON: {os.path.basename(path)}") from None


def load_location_table(catalog_path: str, draft_path: str) -> AcqLocationTable:
    """Read the catalog and location-draft files and build the table."""
    cat_bytes, cat_doc = _read_json(catalog_path)
    _, draft_doc = _read_json(draft_path)
    if not isinstance(cat_doc, dict) or not isinstance(draft_doc, dict):
        _fail("catalog and draft must be JSON objects")
    return build_location_table(cat_doc, draft_doc,
                                catalog_sha256=hashlib.sha256(cat_bytes).hexdigest())


# --------------------------------------------------------------------------
# Pure decision
# --------------------------------------------------------------------------
def check_radius(radius: object) -> float:
    if (type(radius) not in (int, float) or not math.isfinite(radius)  # type: ignore[arg-type]
            or not 0 < radius <= MAX_RADIUS):
        raise ValueError(f"radius must be a finite number in (0, {MAX_RADIUS}]")
    return float(radius)  # type: ignore[arg-type]


def _distance(a: tuple[float, float, float], b: tuple[float, float, float]) -> float:
    return math.sqrt((a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2 + (a[2] - b[2]) ** 2)


def box_open_of(event: AcquisitionEvent, decision: MatchDecision) -> Optional[BoxOpen]:
    """The :class:`BoxOpen` context a ``treasure_drop`` contributes (None for other kinds)."""
    if event.kind != KIND_TREASURE_DROP:
        return None
    return BoxOpen(aseq=event.aseq, game_timestamp=event.game_timestamp, position=event.position,
                   location_id=decision.location_id if decision.outcome == MATCH else None)


def _box_drop_source(event: AcquisitionEvent, box_opens: Iterable[BoxOpen]) -> Optional[BoxOpen]:
    """Most recent qualifying box open for a drop container, or None."""
    best: Optional[BoxOpen] = None
    for bo in box_opens:
        if not isinstance(bo, BoxOpen):
            raise ValueError("box_opens must hold BoxOpen values")
        if bo.aseq >= event.aseq:
            continue
        dt = event.game_timestamp - bo.game_timestamp
        if not 0 <= dt <= BOX_DROP_WINDOW_MS:
            continue
        dy = event.position[1] - bo.position[1]
        dxz = math.hypot(event.position[0] - bo.position[0], event.position[2] - bo.position[2])
        if 0.0 <= dy <= BOX_DROP_MAX_DY and dxz <= BOX_DROP_MAX_DXZ:
            if best is None or bo.aseq > best.aseq:
                best = bo
    return best


def _is_enemy_drop_type(event: AcquisitionEvent) -> bool:
    return event.kind == KIND_CONTAINER_ACQUIRE and event.object_type in ENEMY_DROP_TYPES


def _in_drop_burst(event: AcquisitionEvent, peers: Iterable[AcquisitionEvent]) -> bool:
    """True if another DropFilament event of the boot is within the burst window and distance."""
    for p in peers:
        if not isinstance(p, AcquisitionEvent):
            raise ValueError("peers must hold AcquisitionEvent values")
        if (p.aseq != event.aseq and _is_enemy_drop_type(p)
                and abs(p.game_timestamp - event.game_timestamp) <= BURST_WINDOW_MS
                and _distance(p.position, event.position) <= BURST_MAX_DISTANCE):
            return True
    return False


def _near_enemy_drop(events: Iterable[AcquisitionEvent], peers: Iterable[AcquisitionEvent]) -> bool:
    for p in peers:
        if not isinstance(p, AcquisitionEvent):
            raise ValueError("peers must hold AcquisitionEvent values")
        if not _is_enemy_drop_type(p):
            continue
        for e in events:
            if (abs(p.game_timestamp - e.game_timestamp) <= DRIFT_ENEMY_WINDOW_MS
                    and _distance(p.position, e.position) <= DRIFT_ENEMY_DISTANCE):
                return True
    return False


def _drift_hit(event: AcquisitionEvent, pool: list[tuple[float, AcqLocation]],
               peers: Iterable[AcquisitionEvent]) -> Optional[tuple[int, AcqLocation, float]]:
    """Rule 4b: the unique nearest pickup row of a drifted PropFilament, or None.

    ``pool``: every candidate row (any type) with its distance; only pickups are ranked, but a
    non-pickup row nearer than the chosen pickup refuses the match."""
    ranked = sorted((t for t in pool if t[1].type == PICKUP_TYPE), key=lambda t: (t[0], t[1].ap_id))
    if not ranked:
        return None
    d, loc = ranked[0]
    if d > DRIFT_MAX_DISTANCE or any(t[1].type != PICKUP_TYPE and t[0] <= d for t in pool):
        return None
    if len(ranked) > 1:
        d2 = ranked[1][0]
        if d2 < d + DRIFT_RUNNER_UP_GAP or d2 < d * DRIFT_RUNNER_UP_RATIO:
            return None
    if _near_enemy_drop([event], peers):
        return None
    return (loc.ap_id, loc, d)


def _is_prop_candidate(e: AcquisitionEvent) -> bool:
    return (e.kind == KIND_CONTAINER_ACQUIRE and e.object_type == PROP_FILAMENT_TYPE
            and e.spawn_id is None)


def _prop_pool(event: AcquisitionEvent, eligible: Iterable[AcqLocation],
               recent: AbstractSet[int]) -> list[tuple[float, AcqLocation]]:
    """Candidate rows of a drifted PropFilament: the event's scenes; only when none has a pickup
    within :data:`DRIFT_ROW_RADIUS` the neighbour (recent) scenes, then any scene (lagging list)."""
    rows = [(_distance(event.position, l.position), l) for l in eligible]

    def has_pickup(sel: list[tuple[float, AcqLocation]]) -> bool:
        return any(l.type == PICKUP_TYPE and d <= DRIFT_ROW_RADIUS for d, l in sel)
    pool = [t for t in rows if t[1].scene_hash in event.scene_hashes]
    if not has_pickup(pool):
        pool = [t for t in rows if t[1].scene_hash in event.scene_hashes or t[1].scene_hash in recent]
    if not has_pickup(pool):
        pool = rows
    return pool


def _burst_group(event: AcquisitionEvent, peers: list[AcquisitionEvent]) -> list[AcquisitionEvent]:
    """``event`` plus the PropFilament events (no spawn id) within the burst window; [] when alone."""
    group = [event]
    for p in peers:
        if not isinstance(p, AcquisitionEvent):
            raise ValueError("peers must hold AcquisitionEvent values")
        if (p.aseq != event.aseq and _is_prop_candidate(p)
                and abs(p.game_timestamp - event.game_timestamp) <= PROP_BURST_WINDOW_MS):
            group.append(p)
    return group if len(group) > 1 else []


def _burst_hit(event: AcquisitionEvent, group: list[AcquisitionEvent],
               pool: list[tuple[float, AcqLocation]], peers: list[AcquisitionEvent],
               claimed: Mapping[int, int]) -> Optional[tuple[int, AcqLocation, float]]:
    """Rule 4c: the minimum-total-distance row of ``event`` within a k-event / k-row burst, or None."""
    k = len(group)
    if k < 2 or k > MAX_BURST or len({e.aseq for e in group}) != k:
        return None
    for i in range(k):
        for j in range(i + 1, k):
            if (abs(group[i].game_timestamp - group[j].game_timestamp) > PROP_BURST_WINDOW_MS
                    or _distance(group[i].position, group[j].position) > PROP_BURST_SPREAD_M):
                return None
    if _near_enemy_drop(group, peers):
        return None
    group.sort(key=lambda e: e.aseq)
    gids = {e.aseq for e in group}
    centre = tuple(sum(e.position[i] for e in group) / k for i in range(3))
    rows = sorted({t[1].ap_id: t[1] for t in pool
                   if t[1].type == PICKUP_TYPE and _distance(centre, t[1].position) <= DRIFT_ROW_RADIUS
                   and claimed.get(t[1].ap_id, event.aseq) in gids}.values(), key=lambda l: l.ap_id)
    if len(rows) != k:
        return None
    if any(l.type != PICKUP_TYPE or claimed.get(l.ap_id, event.aseq) not in gids for l in rows):
        return None
    # A non-pickup row inside the area could be the true source of one orb: refuse.
    if any(t[1].type != PICKUP_TYPE and _distance(centre, t[1].position) <= DRIFT_ROW_RADIUS for t in pool):
        return None
    totals: list[tuple[float, tuple[int, ...]]] = []
    for perm in itertools.permutations(range(k)):
        legs = [_distance(group[i].position, rows[perm[i]].position) for i in range(k)]
        if max(legs) > PROP_BURST_LEG_MAX:
            continue
        totals.append((sum(legs), perm))
    if not totals:
        return None
    totals.sort()
    idx = group.index(event)
    loc = rows[totals[0][1][idx]]
    return (loc.ap_id, loc, _distance(event.position, loc.position))


def match_event(event: AcquisitionEvent, table: AcqLocationTable, *,
                radius: float = DEFAULT_RADIUS,
                box_opens: Iterable[BoxOpen] = (),
                recent_scene_hashes: AbstractSet[int] = frozenset(),
                peers: Iterable[AcquisitionEvent] = (),
                claimed: Optional[Mapping[int, int]] = None) -> MatchDecision:
    """Decide one event (pure). ``box_opens``: earlier treasure drops of the same boot;
    ``recent_scene_hashes``: scenes loaded shortly before (scene-boundary lag, rule 3b);
    ``peers``: other events of the same boot (DropFilament burst test, rule 6; PropFilament
    burst rule 4c); ``claimed``: location id -> aseq of the event that matched it (rule 4c)."""
    if not isinstance(event, AcquisitionEvent):
        raise ValueError("event must be an AcquisitionEvent")
    if not isinstance(table, AcqLocationTable):
        raise ValueError("table must be an AcqLocationTable")
    r = check_radius(radius)
    recent = frozenset(recent_scene_hashes)
    peers = list(peers)
    claimed = dict(claimed) if claimed else {}
    eligible = [loc for loc in table.locations if loc.eligible_for(event.kind)]
    by_spawn: Optional[AcqLocation] = None
    spawn_ineligible = False
    if event.spawn_id is not None:
        named = table.by_spawn_id(event.spawn_id)
        if named is not None and named.eligible_for(event.kind):
            by_spawn = named
        else:
            spawn_ineligible = named is not None or event.spawn_id in table.foreign_spawn_ids
    hits: list[tuple[int, AcqLocation, float]] = []
    exact_other: list[tuple[int, AcqLocation, float]] = []
    in_scene: list[tuple[float, AcqLocation]] = []
    recent_rows: list[tuple[float, AcqLocation]] = []
    all_rows: list[tuple[float, AcqLocation]] = []
    recent_hits: list[tuple[int, AcqLocation, float]] = []
    other_scene = 0
    near_hook = 0
    for loc in eligible:
        d = _distance(event.position, loc.position)
        if d <= NEAR_HOOK_DISTANCE:
            near_hook += 1
        all_rows.append((d, loc))
        if loc.scene_hash in event.scene_hashes:
            in_scene.append((d, loc))
        elif loc.scene_hash in recent:
            recent_rows.append((d, loc))
        if d <= r:
            if loc.scene_hash in event.scene_hashes:
                hits.append((loc.ap_id, loc, d))
            elif loc.scene_hash in recent:
                recent_hits.append((loc.ap_id, loc, d))
            else:
                other_scene += 1
                if d <= EXACT_POSITION_M:
                    exact_other.append((loc.ap_id, loc, d))
    radius_ids = {h[0] for h in hits} | {h[0] for h in recent_hits}
    if by_spawn is not None:
        candidates: tuple[int, ...] = tuple(sorted({by_spawn.ap_id} | radius_ids))
    else:
        candidates = tuple(sorted(radius_ids))

    def decide(outcome: str, reason: str, hit: Optional[tuple[int, AcqLocation, float]] = None,
               basis: Optional[str] = None, box: Optional[BoxOpen] = None) -> MatchDecision:
        return MatchDecision(aseq=event.aseq, outcome=outcome, reason=reason,
                             location_id=hit[0] if hit else None,
                             guid=hit[1].guid if hit else None,
                             distance=hit[2] if hit else None,
                             candidates=candidates, other_scene_in_radius=other_scene,
                             match_basis=basis,
                             also_stage_item=bool(hit and hit[1].also_stage_item),
                             box_aseq=box.aseq if box else None,
                             box_location_id=box.location_id if box else None)

    # Rules in order: 1 gameplay phase; 2 spawn id; 3 position and scene (3b recent scenes, 3c exact position in
    # another scene); 4 scene mismatch; 4b/4c drift and burst for PropFilament; 5 box drop; 6 enemy drop; 7 none.
    if event.is_playable is not True:
        return decide(NOT_PLAYABLE, REASON_NOT_PLAYABLE)
    if event.phase != GAMEPLAY_PHASE:
        return decide(NOT_PLAYABLE, REASON_PHASE)
    if spawn_ineligible:
        return decide(UNMATCHED, REASON_SPAWN_INELIGIBLE)
    # The spawn id wins over position, but a different row at the position is a conflict. The distance cap is
    # above the game's adsorb distance because auto-adsorbing props drift 1.6-2.9 m.
    if by_spawn is not None:
        if any(i != by_spawn.ap_id for i in radius_ids):
            return decide(AMBIGUOUS, REASON_SPAWN_CONFLICT)
        if by_spawn.scene_hash not in event.scene_hashes:
            return decide(UNMATCHED, REASON_SPAWN_SCENE)
        dist = _distance(event.position, by_spawn.position)
        if dist > SPAWN_ID_MAX_DISTANCE:
            return decide(UNMATCHED, REASON_SPAWN_FAR)
        return decide(MATCH, REASON_SPAWN_ID, (by_spawn.ap_id, by_spawn, dist), basis="spawn_id")
    # More than one row in range is ambiguous; the nearest is never picked.
    if len(hits) > 1:
        return decide(AMBIGUOUS, REASON_MULTIPLE)
    if hits:
        return decide(MATCH, REASON_MATCH, hits[0], basis="position")
    if len(recent_hits) > 1:
        return decide(AMBIGUOUS, REASON_MULTIPLE)
    if recent_hits:
        return decide(MATCH, REASON_RECENT_SCENE, recent_hits[0], basis="recent_scene")
    if len(exact_other) == 1 and other_scene == 1:
        return decide(MATCH, REASON_EXACT_OTHER_SCENE, exact_other[0], basis="exact_position")
    if other_scene:
        return decide(UNMATCHED, REASON_SCENE_MISMATCH)
    if _is_prop_candidate(event):
        # 4b: unique nearest pickup within drift range; 4c: k orbs of a burst take the k nearest rows.
        pool = _prop_pool(event, eligible, recent)
        group = _burst_group(event, peers)
        hit = _drift_hit(event, pool, peers)
        if hit is not None and group:
            # Two orbs of a burst must not share a row: when a peer apart from this event would
            # pick the same row alone, neither is a unique nearest; the burst rule decides.
            for p in group:
                ph = _drift_hit(p, _prop_pool(p, eligible, recent), peers) if p is not event else None
                if (ph is not None and ph[0] == hit[0]
                        and _distance(p.position, event.position) > PROP_BURST_SAME_ORB_M):
                    hit = None
                    break
        if hit is not None:
            return decide(MATCH, REASON_DRIFT, hit, basis="position_drift")
        if group:
            hit = _burst_hit(event, group, pool, peers, claimed)
            if hit is not None:
                return decide(MATCH, REASON_BURST, hit, basis="position_burst")
    # 5: a drop container just above a recent treasure drop is that box's reward, never its own location.
    if event.kind == KIND_CONTAINER_ACQUIRE and event.object_type in BOX_DROP_TYPES:
        box = _box_drop_source(event, box_opens)
        if box is not None:
            return decide(BOX_DROP, REASON_BOX_DROP, box=box)
    # 6: enemy filament orbs are never locations; one near a hook row stays unmatched unless it is part of a burst.
    if _is_enemy_drop_type(event):
        if not near_hook:
            return decide(ENEMY_DROP, REASON_ENEMY_DROP)
        if _in_drop_burst(event, peers):
            return decide(ENEMY_DROP, REASON_ENEMY_BURST)
        return decide(UNMATCHED, REASON_NEAR_HOOK)
    return decide(UNMATCHED, REASON_NONE_IN_RADIUS)


def match_events(events: Iterable[AcquisitionEvent], table: AcqLocationTable, *,
                 radius: float = DEFAULT_RADIUS) -> tuple[MatchDecision, ...]:
    """:func:`match_event` for the events of ONE boot, in order, carrying treasure-drop
    context; every DropFilament event of the boot is a burst peer (no scene history)."""
    events = list(events)
    opens: list[BoxOpen] = []
    out: list[MatchDecision] = []
    claims: dict[int, int] = {}
    allev = [e for e in events if isinstance(e, AcquisitionEvent)]
    for e in events:
        d = match_event(e, table, radius=radius, box_opens=opens, peers=allev, claimed=claims)
        if d.outcome == MATCH and d.location_id is not None:
            claims.setdefault(d.location_id, e.aseq)
        bo = box_open_of(e, d)
        if bo is not None:
            opens.append(bo)
        out.append(d)
    return tuple(out)
