"""Player-facing world options (stamp / training sim / data log toggles, early abilities, hidden dev options)."""
import ast
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "worlds"))
import importlib.util  # noqa: E402

_spec = importlib.util.spec_from_file_location("pragmata_data_under_test", REPO / "worlds" / "pragmata" / "data.py")
DATA = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = DATA
_spec.loader.exec_module(DATA)

MODE = DATA.BROAD_GRANT_MODE
CATALOG = DATA.load_bundle(str(REPO / "worlds" / "pragmata")).catalog


def _locs(**kw):
    return DATA.included_locations(CATALOG, "default_enabled", MODE, False, "suppress", **kw)


def _count(locs, types):
    return sum(1 for loc in locs if loc["type"] in types)


class Toggles(unittest.TestCase):
    # Golden hashes over this catalog (546 default locations); an intentional catalog / pool change must update them.
    GOLDEN_LOCATIONS = "10d4676596896bec46f711a3e9f465914a1a177df20004fdb19fa9cbf58daf7a"
    GOLDEN_POOL = "2a765014e460fec6f3f085a6e1dde0ab230f789a283d861df643195899f06b6f"

    def test_defaults_unchanged(self):
        import hashlib
        import json
        locs = [DATA.effective_location(l, "suppress") for l in _locs(excluded_types=())]
        pool = DATA.apply_scan_upgrades(CATALOG, DATA.suppress_pool_ids(CATALOG, locs, MODE, 2), "with_scan")
        self.assertEqual(len(locs), 546)
        h = lambda v: hashlib.sha256(json.dumps(v).encode()).hexdigest()  # noqa: E731
        self.assertEqual(h(sorted((l["ap_code"], l["name"]) for l in locs)), self.GOLDEN_LOCATIONS)
        self.assertEqual(h(sorted(pool)), self.GOLDEN_POOL)

    def test_stamp_club_off(self):
        self.assertEqual(_count(_locs(), DATA.STAMP_CLUB_TYPES), 69)
        off = _locs(excluded_types=DATA.STAMP_CLUB_TYPES)
        self.assertEqual((len(off), _count(off, DATA.STAMP_CLUB_TYPES)), (546 - 69, 0))

    def test_training_sims_off(self):
        self.assertEqual(_count(_locs(), DATA.TRAINING_SIM_TYPES), 30)
        off = _locs(excluded_types=DATA.TRAINING_SIM_TYPES)
        self.assertEqual((len(off), _count(off, DATA.TRAINING_SIM_TYPES)), (546 - 30, 0))

    def test_data_logs_off(self):
        self.assertEqual(_count(_locs(), DATA.DATA_LOG_TYPES), 52)
        off = _locs(excluded_types=DATA.DATA_LOG_TYPES)
        self.assertEqual((len(off), _count(off, DATA.DATA_LOG_TYPES)), (546 - 52, 0))

    def test_all_off_pool_matches_locations(self):
        locs = _locs(excluded_types=DATA.STAMP_CLUB_TYPES | DATA.TRAINING_SIM_TYPES | DATA.DATA_LOG_TYPES)
        pool = DATA.suppress_pool_ids(CATALOG, [DATA.effective_location(l, "suppress") for l in locs], MODE)
        self.assertEqual(len(pool), len(locs))

    def test_training_data_leaves_pool(self):
        td = set(DATA.suppress_spec(CATALOG, MODE)["training_data"])
        locs = [DATA.effective_location(l, "suppress") for l in _locs()]
        pool = DATA.suppress_pool_ids(CATALOG, locs, MODE)
        self.assertTrue(td & set(pool))
        dropped = DATA.drop_training_data(CATALOG, pool, MODE)
        self.assertEqual(len(dropped), len(pool))
        self.assertFalse(td & set(dropped))
        self.assertEqual(dropped.count(DATA.filler_item_id(CATALOG)),
                         pool.count(DATA.filler_item_id(CATALOG)) + sum(pool.count(c) for c in td))


class EarlyAbilities(unittest.TestCase):
    def test_names_are_catalog_items_in_pool(self):
        names = {DATA.ap_name(i): i for i in CATALOG["items"]}
        pool = DATA.suppress_pool_ids(CATALOG, [DATA.effective_location(l, "suppress") for l in _locs()], MODE)
        pool = DATA.apply_scan_upgrades(CATALOG, pool, "with_scan")
        for name in DATA.EARLY_ABILITY_NAMES:
            self.assertIn(name, names)
            self.assertIn(names[name]["ap_code"], pool, name)
        self.assertEqual(len(DATA.EARLY_ABILITY_NAMES), 4)
        self.assertFalse([n for n in DATA.EARLY_ABILITY_NAMES if "Scan" in n])


class OptionsSource(unittest.TestCase):
    def test_hidden_and_new_classes(self):
        src = (REPO / "worlds" / "pragmata" / "options.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        fields = {st.target.id for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "PragmataOptions"
                  for st in n.body if isinstance(st, ast.AnnAssign)}
        for key in ("stamp_club_checks", "training_sim_checks", "data_log_checks", "early_abilities"):
            self.assertIn(key, fields)
        self.assertIn("class EarlyAbilities(OptionSet)", src)
        self.assertIn("Individual sim objectives are not checks, so you never have to complete", src)
        self.assertIn("valid_keys = frozenset(data.EARLY_ABILITY_NAMES)", src)
        for cls in ("StampClubChecks", "TrainingSimChecks", "DataLogChecks"):
            body = src.split(f"class {cls}(")[1].split("\nclass ")[0]
            self.assertIn("default = 1", body)
            self.assertNotIn("Visibility.none", body)

    def test_world_wires_options(self):
        src = (REPO / "worlds" / "pragmata" / "world.py").read_text(encoding="utf-8")
        self.assertIn("self.multiworld.early_items[self.player][name] = 1", src)
        self.assertIn("data.drop_training_data(", src)
        self.assertIn("self._excluded_types()", src)


if __name__ == "__main__":
    unittest.main()
