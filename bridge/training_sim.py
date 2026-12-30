"""Training-simulation detector (pure; reads one observer ``raw`` blob).

Entering a Training Simulation swaps the whole inventory for a small sandbox inventory and starts a chapter
context that never clears; exiting restores the real inventory. Any one signal is enough, and the test fails
closed toward "in sim":

* the campaign sub-mode hash is :data:`SIM_SUB_MODE_HASH` (normally 1857826560);
* the inventory is known, holds at most :data:`SIM_MAX_RESOURCES` resources and contains
  :data:`SIM_SENTINEL_RESOURCE`. The real inventory also holds that id, so the small size is what makes this
  signal valid; it also covers the scene-less frames of the enter/exit transition;
* ``scene.current_hashes`` holds a sim stage scene from :data:`SIM_SCENES` (01 Lightning Speed, 02 Shimmering
  Drift & Discovery).
"""

from __future__ import annotations

from typing import Any

__all__ = ["SIM_SENTINEL_RESOURCE", "SIM_SCENES", "SIM_MAX_RESOURCES", "SIM_SUB_MODE_HASH", "in_training_sim"]

SIM_SENTINEL_RESOURCE = 2870192522
SIM_SCENES = frozenset({1130435072, 2900392339})
SIM_MAX_RESOURCES = 4
SIM_SUB_MODE_HASH = 350128738  # CurrentCampaignSubModeHash inside a sim


def _sub_mode_in_sim(raw: dict) -> bool:
    campaign = raw.get("campaign_state")
    if not isinstance(campaign, dict) or campaign.get("known") is not True:
        return False
    fields = campaign.get("fields")
    value = fields.get("sub_mode_hash") if isinstance(fields, dict) else None
    return type(value) is int and value == SIM_SUB_MODE_HASH


def in_training_sim(raw: Any) -> bool:
    if not isinstance(raw, dict):
        return False
    if _sub_mode_in_sim(raw):
        return True
    scene = raw.get("scene")
    hashes = scene.get("current_hashes") if isinstance(scene, dict) else None
    if isinstance(hashes, list) and any(isinstance(h, int) and h in SIM_SCENES for h in hashes):
        return True
    inv = raw.get("inventory")
    if isinstance(inv, dict) and inv.get("known") is True:
        res = inv.get("resources")
        if isinstance(res, list) and 0 < len(res) <= SIM_MAX_RESOURCES:
            return any(isinstance(r, dict) and r.get("id") == SIM_SENTINEL_RESOURCE for r in res)
    return False
