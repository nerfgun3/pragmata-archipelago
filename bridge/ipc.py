"""Safe IPC between the Python bridge and the Lua observer.

The Lua side publishes an ``observer.json`` snapshot under ``reframework/data/pragmata_ap/``. The bridge
re-reads and validates it on every poll (schema, mode, per-boot sequence, boot identity, record shape) and keeps
its previous state on malformed or regressed input. The file can be partial while Lua writes it, so a parse
failure means "no new data", not an error.

This module only reads; delivery goes through ``bridge.native_grant_transport``. The JSON is untrusted: unknown
keys are ignored, known keys are strictly typed.

Observer schema = 1::

    {
      "schema": 1,
      "mode": "observer",
      "boot_id": "<string, stable per game boot>",
      "sequence": <int, monotonic within a boot_id, resets on reboot>,
      "timestamp": <number or string>,
      "readiness": {"world_loaded": bool, "in_gameplay": bool,
                     "transitioning": bool, "save_busy": bool},
      "inventory": {"resources": [{"id": int, "quantity": int|null,
                                    "known": bool}], "known": bool},
      "scene": {"current_hashes": [...], "current_id": int|null,
                 "dest_hashes": [...], "transitioning": bool},
      "collectibles": [{"guid": str, "stage_id": int, "item_id": int,
                        "got": bool|null}],
      "errors": [str, ...]
    }
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import Any, Optional

from . import SCHEMA_VERSION
from .snapshot_checks import is_strict_int

__all__ = [
    "IPCError",
    "ObserverValidationError",
    "Readiness",
    "InventoryResource",
    "Collectible",
    "ObserverSnapshot",
    "ObserverReader",
    "OBSERVER_FILENAME",
    "IPC_SUBDIR",
    "OBSERVER_SCHEMA",
    "OBSERVER_MODE",
]

IPC_SUBDIR = os.path.join("reframework", "data", "pragmata_ap")
OBSERVER_FILENAME = "observer.json"

# The observer's own "schema" integer, validated separately from the bridge SCHEMA_VERSION so the two can diverge.
OBSERVER_SCHEMA = 1
OBSERVER_MODE = "observer"


class IPCError(RuntimeError):
    """Base class for IPC errors."""


class ObserverValidationError(IPCError):
    """An observer snapshot failed strict validation.

    :meth:`ObserverReader.poll` swallows it and returns ``None``; :meth:`ObserverReader.validate_blob` raises it.
    """


@dataclass(frozen=True)
class Readiness:
    """Readiness hints from the observer; every field is ``bool | None`` (``None`` = unknown).

    ``save_busy_ambiguous`` is named so: "busy" does not mean "saved", so it is never a save confirmation.
    """

    world_loaded: Optional[bool]
    in_gameplay: Optional[bool]
    transitioning: Optional[bool]
    save_busy_ambiguous: Optional[bool]


@dataclass(frozen=True)
class InventoryResource:
    """One inventory resource line; ``quantity`` is ``None`` when ``known`` is false."""

    id: int
    quantity: Optional[int]
    known: bool


@dataclass(frozen=True)
class Collectible:
    """One collectible observation, an identity candidate and not a check.

    All fields are nullable (unknown). ``guid`` is a canonical lowercase 8-4-4-4-12 string, never an address.
    ``got`` is ``True`` (acquired), ``False`` or ``None`` (unknown); the caller decides which transitions count.
    """

    guid: Optional[str]
    stage_id: Optional[int]
    item_id: Optional[int]
    got: Optional[bool]


@dataclass(frozen=True)
class ObserverSnapshot:
    """A validated schema=1 observer snapshot."""

    schema: int
    mode: str
    boot_id: str
    sequence: int
    timestamp: Any  # number or string, kept verbatim
    readiness: Readiness
    inventory_known: bool
    resources: tuple[InventoryResource, ...]
    scene_current_id: Optional[int]
    scene_transitioning: Optional[bool]
    scene_current_hashes: tuple[Any, ...]
    scene_dest_hashes: tuple[Any, ...]
    collectibles_known: bool
    collectibles_truncated: bool
    collectibles: tuple[Collectible, ...]
    # tag -> count; the observer sends ``[]`` for no errors (Lua cannot tell an empty table from an array).
    errors: dict[str, int]
    raw: dict[str, Any] = field(default_factory=dict, compare=False)

    def known_quantities(self) -> dict[int, int]:
        return {
            r.id: r.quantity
            for r in self.resources
            if r.known and r.quantity is not None
        }


def _opt_bool(obj: dict[str, Any], key: str, where: str) -> Optional[bool]:
    """Read a tri-state bool: absent or null is ``None`` (unknown); any other non-bool value is an error."""
    if key not in obj:
        return None
    value = obj[key]
    if value is None:
        return None
    if not isinstance(value, bool):
        raise ObserverValidationError(f"{where}: {key!r} must be a bool or null")
    return value


def _validate_readiness(data: Any) -> Readiness:
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise ObserverValidationError("readiness must be an object or null")
    return Readiness(
        world_loaded=_opt_bool(data, "world_loaded", "readiness"),
        in_gameplay=_opt_bool(data, "in_gameplay", "readiness"),
        transitioning=_opt_bool(data, "transitioning", "readiness"),
        save_busy_ambiguous=_opt_bool(data, "save_busy_ambiguous", "readiness"),
    )


def _validate_inventory(data: Any) -> tuple[Optional[bool], tuple[InventoryResource, ...]]:
    if data is None:
        return None, ()
    if not isinstance(data, dict):
        raise ObserverValidationError("inventory must be an object or null")
    known = _opt_bool(data, "known", "inventory")
    raw_resources = data.get("resources") or []
    if not isinstance(raw_resources, list):
        raise ObserverValidationError("inventory.resources must be a list")
    resources: list[InventoryResource] = []
    seen_ids: set[int] = set()
    for idx, raw in enumerate(raw_resources):
        where = f"inventory.resources[{idx}]"
        if not isinstance(raw, dict):
            raise ObserverValidationError(f"{where}: must be an object")
        if not is_strict_int(raw.get("id")):
            raise ObserverValidationError(f"{where}: 'id' must be an int")
        rid = raw["id"]
        res_known = _opt_bool(raw, "known", where)
        quantity = raw.get("quantity")
        if quantity is not None and (not is_strict_int(quantity) or quantity < 0):
            raise ObserverValidationError(
                f"{where}: 'quantity' must be a non-negative int or null"
            )
        # Quantity is null exactly when known is false; "known true with null quantity" is a contradiction.
        if res_known is True and quantity is None:
            raise ObserverValidationError(
                f"{where}: 'known' is true but 'quantity' is null"
            )
        if rid in seen_ids:
            raise ObserverValidationError(f"{where}: duplicate resource id {rid}")
        seen_ids.add(rid)
        resources.append(
            InventoryResource(id=rid, quantity=quantity, known=bool(res_known))
        )
    return known, tuple(resources)


def _validate_scene(data: Any) -> tuple[Optional[int], Optional[bool], tuple, tuple]:
    if data is None:
        return None, None, (), ()
    if not isinstance(data, dict):
        raise ObserverValidationError("scene must be an object or null")
    current_id = data.get("current_id")
    if current_id is not None and not is_strict_int(current_id):
        raise ObserverValidationError("scene.current_id must be an int or null")
    transitioning = _opt_bool(data, "transitioning", "scene")
    current_hashes = data.get("current_hashes") or []
    dest_hashes = data.get("dest_hashes") or []
    if not isinstance(current_hashes, list):
        raise ObserverValidationError("scene.current_hashes must be a list or null")
    if not isinstance(dest_hashes, list):
        raise ObserverValidationError("scene.dest_hashes must be a list or null")
    # Hash elements (uint32) are kept verbatim; the observer owns that representation.
    return current_id, transitioning, tuple(current_hashes), tuple(dest_hashes)


def _validate_collectibles(data: Any) -> tuple[bool, bool, tuple[Collectible, ...]]:
    """Validate the collectibles object {known, truncated, items:[...]}; a missing block means unknown, no items."""
    if data is None:
        return False, False, ()
    if not isinstance(data, dict):
        raise ObserverValidationError("collectibles must be an object or null")
    known = bool(_opt_bool(data, "known", "collectibles"))
    truncated = bool(_opt_bool(data, "truncated", "collectibles"))
    raw_items = data.get("items") or []
    if not isinstance(raw_items, list):
        raise ObserverValidationError("collectibles.items must be a list")
    out: list[Collectible] = []
    for idx, raw in enumerate(raw_items):
        where = f"collectibles.items[{idx}]"
        if not isinstance(raw, dict):
            raise ObserverValidationError(f"{where}: must be an object")
        guid = raw.get("guid")
        if guid is not None and (not isinstance(guid, str) or not guid):
            raise ObserverValidationError(f"{where}: 'guid' must be a non-empty string or null")
        stage_id = raw.get("stage_id")
        if stage_id is not None and not is_strict_int(stage_id):
            raise ObserverValidationError(f"{where}: 'stage_id' must be an int or null")
        item_id = raw.get("item_id")
        if item_id is not None and not is_strict_int(item_id):
            raise ObserverValidationError(f"{where}: 'item_id' must be an int or null")
        got = raw.get("got")
        if got is not None and not isinstance(got, bool):
            raise ObserverValidationError(f"{where}: 'got' must be a bool or null")
        out.append(Collectible(guid=guid, stage_id=stage_id, item_id=item_id, got=got))
    return known, truncated, tuple(out)


def _validate_errors(data: Any) -> dict[str, int]:
    """Normalise ``errors`` (``[]``, a list of tag strings, or ``{tag: count}``) to a {tag: count} mapping."""
    if data is None:
        return {}
    if isinstance(data, list):
        # Only ``[]`` is canonical; a list of strings is tolerated by counting occurrences.
        if not data:
            return {}
        if all(isinstance(e, str) for e in data):
            counts: dict[str, int] = {}
            for tag in data:
                counts[tag] = counts.get(tag, 0) + 1
            return counts
        raise ObserverValidationError("errors array must contain only strings")
    if isinstance(data, dict):
        out: dict[str, int] = {}
        for tag, count in data.items():
            if not isinstance(tag, str):
                raise ObserverValidationError("errors object keys must be strings")
            if not is_strict_int(count) or count < 0:
                raise ObserverValidationError(
                    f"errors[{tag!r}] must be a non-negative int"
                )
            out[tag] = count
        return out
    raise ObserverValidationError("errors must be an array or an object")


def validate_observer_blob(data: Any) -> ObserverSnapshot:
    """Strictly validate a decoded observer blob into an :class:`ObserverSnapshot`.

    Raises :class:`ObserverValidationError` on any problem.
    """
    if not isinstance(data, dict):
        raise ObserverValidationError("observer root must be a JSON object")

    schema = data.get("schema")
    if schema != OBSERVER_SCHEMA:
        raise ObserverValidationError(
            f"observer schema must be {OBSERVER_SCHEMA!r}, got {schema!r}"
        )

    mode = data.get("mode")
    if mode != OBSERVER_MODE:
        raise ObserverValidationError(
            f"observer mode must be {OBSERVER_MODE!r}, got {mode!r}"
        )

    boot_id = data.get("boot_id")
    if not isinstance(boot_id, str) or not boot_id:
        raise ObserverValidationError("observer boot_id must be a non-empty string")

    sequence = data.get("sequence")
    if not is_strict_int(sequence) or sequence < 1:
        raise ObserverValidationError(
            f"observer sequence must be an int >= 1, got {sequence!r}"
        )

    # The timestamp is advisory.
    timestamp = data.get("timestamp")
    if timestamp is not None and not isinstance(timestamp, (int, float, str)):
        raise ObserverValidationError("observer timestamp must be a number, string or null")

    readiness = _validate_readiness(data.get("readiness"))
    inventory_known, resources = _validate_inventory(data.get("inventory"))
    scene_id, scene_trans, cur_hashes, dest_hashes = _validate_scene(data.get("scene"))
    coll_known, coll_truncated, collectibles = _validate_collectibles(
        data.get("collectibles")
    )
    errors = _validate_errors(data.get("errors"))

    return ObserverSnapshot(
        schema=schema,
        mode=mode,
        boot_id=boot_id,
        sequence=sequence,
        timestamp=timestamp,
        readiness=readiness,
        inventory_known=inventory_known,
        resources=resources,
        scene_current_id=scene_id,
        scene_transitioning=scene_trans,
        scene_current_hashes=cur_hashes,
        scene_dest_hashes=dest_hashes,
        collectibles_known=coll_known,
        collectibles_truncated=coll_truncated,
        collectibles=collectibles,
        errors=errors,
        raw=data,
    )


class ObserverReader:
    """Reads and validates the Lua observer snapshot and never advances on junk.

    :meth:`poll` accepts a snapshot only if it validates, matches the expected boot (if given) and has a
    sequence above the last accepted one for the same boot_id. A new boot_id (game restart) resets the baseline.
    """

    def __init__(
        self,
        path: str,
        *,
        expected_boot_id: Optional[str] = None,
    ) -> None:
        self._path = path
        self._expected_boot_id = expected_boot_id
        self._last: Optional[ObserverSnapshot] = None

    @property
    def last(self) -> Optional[ObserverSnapshot]:
        return self._last

    @property
    def path(self) -> str:
        return self._path

    def poll(self) -> Optional[ObserverSnapshot]:
        """Return a newly accepted snapshot, or ``None`` to keep prior state; never raises for routine problems."""
        try:
            with open(self._path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except FileNotFoundError:
            return None
        except (OSError, json.JSONDecodeError):
            # partial write or transient read error
            return None

        try:
            snap = validate_observer_blob(data)
        except ObserverValidationError:
            return None

        if self._expected_boot_id is not None and snap.boot_id != self._expected_boot_id:
            return None

        if self._last is not None and snap.boot_id == self._last.boot_id:
            if snap.sequence <= self._last.sequence:
                return None

        self._last = snap
        return snap

    def validate_blob(self, data: Any) -> ObserverSnapshot:
        """Strictly validate an already decoded blob, including the expected boot_id; raises on problems."""
        snap = validate_observer_blob(data)
        if self._expected_boot_id is not None and snap.boot_id != self._expected_boot_id:
            raise ObserverValidationError(
                f"observer boot_id {snap.boot_id!r} != expected {self._expected_boot_id!r}"
            )
        return snap
