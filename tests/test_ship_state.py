import json
import tempfile
import unittest
from pathlib import Path

from ship_state import EliteFilesReader, ShipProfileManager


class ShipStateTests(unittest.TestCase):
    def make_files(self, root: Path):
        root.mkdir(parents=True, exist_ok=True)
        journal = root / "Journal.2026-12-01T120000.01.log"
        journal.write_text("\n".join([
            json.dumps({"event": "Commander", "FID": "F1234567", "Name": "TestCMDR"}),
            json.dumps({
                "event": "Loadout", "Ship": "lakonminer", "ShipID": 26,
                "ShipName": "MeritMiner", "ShipIdent": "AN-23L", "UnladenMass": 571.0,
                "Modules": [
                    {"Slot": "MainEngines", "Item": "int_engine_size5_class5", "On": True,
                     "Engineering": {"BlueprintName": "Engine_Dirty", "Level": 5,
                         "Modifiers": [
                             {"Label": "EngineOptimalMass", "Value": 735.0},
                             {"Label": "EngineOptPerformance", "Value": 140.0},
                         ]}},
                    {"Slot": "PowerDistributor", "Item": "int_powerdistributor_size7_class5", "On": True},
                ],
            }),
        ]), encoding="utf-8")
        (root / "Status.json").write_text(json.dumps({
            "event": "Status", "timestamp": "2026-12-01T12:00:02Z",
            "Pips": [4, 5, 3], "Fuel": {"FuelMain": 30.8, "FuelReservoir": 0.57},
            "Cargo": 131.0, "Heading": 277,
        }), encoding="utf-8")

    def test_reads_journal_status_and_ship_stats(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            self.make_files(root)
            state = EliteFilesReader(root).read(force=True)
            self.assertEqual(state["fid"], "F1234567")
            self.assertEqual(state["profile_key"], "F1234567:26")
            self.assertEqual(state["ship_name"], "MeritMiner")
            self.assertAlmostEqual(state["sys_pips"], 2.0)
            self.assertAlmostEqual(state["eng_pips"], 2.5)
            self.assertAlmostEqual(state["wep_pips"], 1.5)
            self.assertAlmostEqual(state["current_mass_t"], 732.8, places=3)
            self.assertAlmostEqual(state["fuel_reservoir_t"], 0.57)
            self.assertEqual(state["heading_deg"], 277)
            self.assertEqual(state["engine"]["blueprint"], "Engine_Dirty")
            self.assertEqual(state["engine"]["level"], 5)
            self.assertAlmostEqual(state["engine"]["optimal_mass_t"], 735.0)
            self.assertAlmostEqual(state["engine"]["performance_pct"], 140.0)

    def test_mobility_profile_changes_when_engine_fit_changes(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            self.make_files(root)
            reader = EliteFilesReader(root)
            first = reader.read(force=True)
            profile_manager = ShipProfileManager(root / "appdata")
            first_path = profile_manager.path_for(first)
            # Modify only the MainEngines engineering, which changes the mobility fit.
            journal = root / "Journal.2026-12-01T120000.01.log"
            events = [json.loads(line) for line in journal.read_text(encoding="utf-8").splitlines()]
            events[-1]["Modules"][0]["Engineering"]["Level"] = 4
            journal.write_text("\n".join(json.dumps(x) for x in events), encoding="utf-8")
            second = reader.read(force=True)
            second_path = profile_manager.path_for(second)
            self.assertEqual(first["profile_key"], second["profile_key"])
            self.assertNotEqual(first_path, second_path)

    def test_profile_save_and_load_are_isolated_by_ship_and_fit(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            self.make_files(root)
            context = EliteFilesReader(root).read(force=True)
            manager = ShipProfileManager(root / "data")
            profile = {
                "schema_version": 2,
                "gains_mps2_per_raw": {
                    "surge_forward": 45.0, "surge_reverse": 30.0,
                    "sway_symmetric": 30.0, "heave_symmetric": 30.0,
                },
            }
            path = manager.save(context, profile)
            loaded, loaded_path, error = manager.load(context)
            self.assertEqual(path, Path(loaded_path))
            self.assertEqual(loaded["ship_profile"]["profile_key"], "F1234567:26")
            self.assertEqual(error, "")


if __name__ == "__main__":
    unittest.main(verbosity=2)
