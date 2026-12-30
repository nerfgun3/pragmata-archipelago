"""Minimal catalog stand-in for the AP protocol tests (APConnection needs only these lookups)."""
from __future__ import annotations

from dataclasses import dataclass

AP_ITEM = 9900001
AP_ITEM_2 = 9900002
AP_LOC = 9900101


@dataclass(frozen=True)
class StubCatalog:
    catalog_version: int = 2
    items: frozenset = frozenset({AP_ITEM, AP_ITEM_2})
    locations: frozenset = frozenset({AP_LOC})

    def is_known_item(self, ap_id: object) -> bool:
        return type(ap_id) is int and ap_id in self.items

    def is_known_location(self, ap_id: object) -> bool:
        return type(ap_id) is int and ap_id in self.locations
