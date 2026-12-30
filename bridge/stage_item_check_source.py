"""Check source: observer snapshots -> StageItem detector -> Journal -> LocationChecks.

Glue only. Each validated :class:`bridge.ipc.ObserverSnapshot` goes through
:func:`bridge.stage_item_detector.decide_step` and :func:`~bridge.stage_item_detector.apply_step` into the Journal
under the scope ``slot:<seed>:<slot>``. Bindings are the catalog's ``detection.stage_item_key`` rows in the slot's
``location_ids``. AUTO_SEND becomes an accepted event with a pending check; PARK becomes a quarantine entry that
is never sent until an operator releases it.

:meth:`StageItemCheckSource.sendable_checks` is the LocationChecks payload and :func:`make_check_connection` builds
the ``APConnection``. A pending check is not proof of a live pickup or a delivery.
"""

from __future__ import annotations

import dataclasses
from typing import AbstractSet, Any, Callable, Optional

from .catalog import ROOM_GAME, Catalog, SlotAgreement, validate_slot_data
from .grant_mapping import family_descriptor_for_catalog_item, receipt_item_id_mapper
from .ipc import ObserverSnapshot
from .journal import Journal
from .protocol import APConnection
from .stage_guid_binding import EXPERIMENT_SCOPE_MAX_LEN
from .stage_guid_match import StageItemKey
from .stage_item_detector import StepResult, apply_step, decide_step, known_sets, validate_bindings

__all__ = ["SCOPE_PREFIX", "slot_scope", "SourceStep", "StageItemCheckSource", "make_check_connection"]

SCOPE_PREFIX = "slot:"


def slot_scope(seed: str, slot: str) -> str:
    """``slot:<seed>:<slot>``. ``seed`` may not contain ":" so the scope parses uniquely."""
    if not isinstance(seed, str) or not seed.strip() or ":" in seed:
        raise ValueError("seed must be a nonblank string without ':'")
    if not isinstance(slot, str) or not slot.strip():
        raise ValueError("slot must be a nonblank string")
    scope = f"{SCOPE_PREFIX}{seed}:{slot}"
    if len(scope) > EXPERIMENT_SCOPE_MAX_LEN:
        raise ValueError("slot scope exceeds the experiment scope length limit")
    return scope


@dataclasses.dataclass(frozen=True)
class SourceStep:
    """One observed snapshot. ``stale``: same boot, sequence not newer (no step run)."""

    boot_id: str
    sequence: int
    stale: bool
    result: Optional[StepResult]
    counts: dict


class StageItemCheckSource:
    """Feeds snapshots for one slot into one Journal (single writer for its scope)."""

    def __init__(
        self, journal: Journal, catalog: Catalog, slot: SlotAgreement, *,
        seed: str, slot_name: str, baseline: AbstractSet[StageItemKey] = frozenset(),
        max_auto_per_step: int = 2,
    ) -> None:
        if not isinstance(journal, Journal):
            raise ValueError("journal must be a bridge.journal.Journal")
        if not isinstance(catalog, Catalog) or not isinstance(slot, SlotAgreement):
            raise ValueError("a Catalog and a validated SlotAgreement are required")
        if slot.catalog_sha256 != catalog.sha256:
            raise ValueError("slot agreement was validated against a different catalog")
        identity = journal.get_identity()
        if identity is None or identity.seed != seed or identity.slot != slot_name:
            raise ValueError("journal identity does not match this seed/slot")
        self._journal = journal
        self._catalog = catalog
        self._slot = slot
        self._scope = slot_scope(seed, slot_name)
        self._bindings = validate_bindings({
            k: v for k, v in catalog.stage_item_bindings().items() if v in slot.location_ids})
        self._baseline = frozenset(baseline)
        self._max_auto = max_auto_per_step
        self._prev: Optional[ObserverSnapshot] = None
        self._refresh()

    @property
    def scope(self) -> str:
        return self._scope

    @property
    def bindings(self) -> dict[StageItemKey, int]:
        return dict(self._bindings)

    @property
    def parked(self) -> frozenset[StageItemKey]:
        return self._parked

    def _refresh(self) -> None:
        self._accepted, self._parked = known_sets(self._journal, self._scope, self._bindings)

    def observe(self, snapshot: ObserverSnapshot) -> SourceStep:
        """Decide and persist one snapshot (idempotent against the Journal)."""
        if not isinstance(snapshot, ObserverSnapshot):
            raise ValueError("snapshot must be an ObserverSnapshot")
        prev = self._prev
        if prev is not None and snapshot.boot_id == prev.boot_id and snapshot.sequence <= prev.sequence:
            return SourceStep(snapshot.boot_id, snapshot.sequence, True, None, {})
        result = decide_step(prev, snapshot, bindings=self._bindings, baseline=self._baseline,
                             accepted=self._accepted, parked=self._parked,
                             max_auto_per_step=self._max_auto)
        counts = apply_step(self._journal, self._scope, result, self._bindings,
                            boot_id=snapshot.boot_id, sequence=snapshot.sequence)
        if result.decisions:
            self._refresh()
        self._prev = snapshot
        return SourceStep(snapshot.boot_id, snapshot.sequence, False, result, counts)

    def sendable_checks(self) -> list[int]:
        """Pending checks in the v3 catalog and the slot's location_ids (sorted)."""
        return [loc for loc in self._journal.pending_checks()
                if self._catalog.is_known_location(loc) and loc in self._slot.location_ids]

    async def send_checks(self, conn: Any) -> list[int]:
        """Send :meth:`sendable_checks` as one LocationChecks (nothing if empty)."""
        ids = self.sendable_checks()
        if ids:
            await conn.send_location_checks(ids)
        return ids


def family_receipt_mapper(catalog: Catalog, families: frozenset) -> Callable[[int], int]:
    """Receipt-id mapper: the proven receipt mapping, else (families only) the family descriptor's synthetic
    ``ap_item_id``, else the id unchanged."""
    base = receipt_item_id_mapper(catalog)

    def mapper(item_id: int) -> int:
        mapped = base(item_id)
        if mapped != item_id or not families:
            return mapped
        d = family_descriptor_for_catalog_item(catalog, item_id, families)
        return d.ap_item_id if d is not None else item_id
    return mapper


def make_check_connection(transport: Any, journal: Journal, catalog: Catalog, *,
                       seed: str, slot: str, team: int = 0, journal_families: frozenset = frozenset(),
                       slot_check: Optional[Callable[[Any], None]] = None, **kwargs: Any) -> APConnection:
    """An ``APConnection`` that validates slot data against the catalog and maps receipt ids.

    ``journal_families`` is the session's persisted grant-family ceiling: receipts of items deliverable under it
    are journalled with the family descriptor's synthetic id. It must stay constant for a (seed, slot) Journal.
    ``slot_check`` is called with the validated agreement inside the same validator, so a raise fails closed before
    any receipt of the Connected frame.

    Connect/RoomInfo use :data:`ROOM_GAME`; the Journal identity game stays ``bridge.AP_GAME`` because the grant
    path checks it. The result of :func:`validate_slot_data` is ``conn.slot_agreement``.
    """
    if not isinstance(catalog, Catalog):
        raise ValueError("v3 mode requires a Catalog")
    game = kwargs.pop("game", ROOM_GAME)
    if game != ROOM_GAME:
        raise ValueError(f"v3 mode connects as {ROOM_GAME!r}, not {game!r}")

    def _validate(slot_data: Any) -> SlotAgreement:
        agreement = validate_slot_data(slot_data, catalog)
        if slot_check is not None:
            slot_check(agreement)
        return agreement
    return APConnection(transport, journal, catalog, seed=seed, slot=slot, team=team,  # type: ignore[arg-type]
                        game=ROOM_GAME, receipt_item_id=(family_receipt_mapper(catalog, frozenset(journal_families))
                                         if journal_families else receipt_item_id_mapper(catalog)),
                        slot_validator=_validate,
                        **kwargs)
