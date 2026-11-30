import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ship_state import JournalStatusReader


def write_json_line(stream, value):
    stream.write(json.dumps(value, separators=(",", ":")) + "\n")


class JournalStatusReaderTests(unittest.TestCase):
    def make_reader(self, root: Path) -> JournalStatusReader:
        return JournalStatusReader(root, poll_interval_s=0.1)

    def test_exposes_only_thruster_module_and_engineering_for_diagnostics(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            journal = root / "Journal.20261130-220000.01.log"
            with journal.open("w", encoding="utf-8") as stream:
                write_json_line(stream, {"event": "LoadGame", "FID": "F123456"})
                write_json_line(stream, {
                    "event": "Loadout",
                    "Ship": "lakonminer",
                    "ShipID": 42,
                    "UnladenMass": 571.0,
                    "Modules": [
                        {"Slot": "Engine", "Item": "int_engine_size8_class5",
                         "Engineering": {"BlueprintName": "Clean", "Level": 5},
                         "EngineeringModifiers": [{"Label": "OptimalMultiplier", "Value": 1.15}]},
                        {"Slot": "PowerPlant", "Item": "int_powerplant_size8_class5"},
                    ],
                })
            snapshot = self.make_reader(root).read_snapshot(force=True)
            self.assertIsNotNone(snapshot.thruster_modules_json)
            records = json.loads(snapshot.thruster_modules_json)
            self.assertEqual(len(records), 1)
            self.assertEqual(records[0]["Slot"], "Engine")
            self.assertEqual(records[0]["Engineering"]["BlueprintName"], "Clean")
            self.assertEqual(records[0]["EngineeringModifiers"][0]["Value"], 1.15)

    def test_reads_commander_loadout_mass_and_eng_pips(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            journal = root / "Journal.20261130-220000.01.log"
            with journal.open("w", encoding="utf-8") as stream:
                write_json_line(stream, {"event": "LoadGame", "FID": "F123456"})
                write_json_line(stream, {
                    "event": "Loadout",
                    "timestamp": "2026-11-30T22:00:01Z",
                    "Ship": "type9",
                    "ShipID": 42,
                    "ShipName": "Cargo One",
                    "ShipIdent": "T9-001",
                    "UnladenMass": 220.5,
                    "Modules": [{"Slot": "TinyHardpoint1", "Item": "hpt_pulse_laser"}, {"Slot": "Engine", "Item": "int_engine_size8_class5"}],
                })
            (root / "Status.json").write_text(json.dumps({
                "event": "Status",
                "timestamp": "2026-11-30T22:00:02Z",
                "Fuel": {"FuelMain": 32.4, "FuelReservoir": 0.3},
                "Cargo": 12.0,
                "Pips": [4, 6, 2],
                "Heading": 109.0,
            }), encoding="utf-8")

            snapshot = self.make_reader(root).read_snapshot(force=True)
            self.assertEqual(snapshot.commander_fid, "F123456")
            self.assertEqual(snapshot.ship, "type9")
            self.assertEqual(snapshot.ship_id, 42)
            self.assertEqual(snapshot.profile_key, "F123456:42")
            self.assertAlmostEqual(snapshot.current_mass_t, 264.9)
            self.assertAlmostEqual(snapshot.eng_pips, 3.0)
            self.assertAlmostEqual(snapshot.heading_deg, 109.0)
            self.assertEqual(snapshot.status_timestamp, "2026-11-30T22:00:02Z")
            self.assertEqual(snapshot.modules_count, 2)
            self.assertIsNotNone(snapshot.modules_fingerprint)

    def test_incremental_journal_detects_new_loadout_and_new_ship_id(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            journal = root / "Journal.20261130-220000.01.log"
            with journal.open("w", encoding="utf-8") as stream:
                write_json_line(stream, {"event": "LoadGame", "FID": "F123456"})
                write_json_line(stream, {"event": "Loadout", "Ship": "type9", "ShipID": 42, "UnladenMass": 220.5, "Modules": []})
            reader = self.make_reader(root)
            first = reader.read_snapshot(force=True)
            self.assertEqual(first.ship_id, 42)

            with journal.open("a", encoding="utf-8") as stream:
                write_json_line(stream, {"event": "Loadout", "Ship": "python", "ShipID": 43, "UnladenMass": 180.0, "Modules": []})
            second = reader.read_snapshot(force=True)
            self.assertEqual(second.ship, "python")
            self.assertEqual(second.ship_id, 43)
            self.assertEqual(second.profile_key, "F123456:43")

    def test_shipyard_swap_invalidates_old_loadout_until_new_loadout_arrives(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            journal = root / "Journal.20261130-220000.01.log"
            with journal.open("w", encoding="utf-8") as stream:
                write_json_line(stream, {"event": "LoadGame", "FID": "F123456"})
                write_json_line(stream, {"event": "Loadout", "Ship": "type9", "ShipID": 42, "UnladenMass": 220.5, "Modules": []})
            reader = self.make_reader(root)
            self.assertEqual(reader.read_snapshot(force=True).ship, "type9")
            with journal.open("a", encoding="utf-8") as stream:
                write_json_line(stream, {"event": "ShipyardSwap", "ShipType": "python", "ShipID": 43})
            snapshot = reader.read_snapshot(force=True)
            self.assertIsNone(snapshot.ship)
            self.assertIsNone(snapshot.ship_id)
            self.assertEqual(snapshot.commander_fid, "F123456")

    def test_waits_for_a_complete_json_line(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            journal = root / "Journal.20261130-220000.01.log"
            journal.write_text('{"event":"LoadGame","FID":"F123456"}', encoding="utf-8")
            reader = self.make_reader(root)
            self.assertIsNone(reader.read_snapshot(force=True).commander_fid)
            with journal.open("a", encoding="utf-8") as stream:
                stream.write("\n")
            self.assertEqual(reader.read_snapshot(force=True).commander_fid, "F123456")

    def test_invalid_or_missing_status_does_not_invent_mass_or_pips(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            journal = root / "Journal.20261130-220000.01.log"
            with journal.open("w", encoding="utf-8") as stream:
                write_json_line(stream, {"event": "LoadGame", "FID": "F123456"})
                write_json_line(stream, {"event": "Loadout", "Ship": "type9", "ShipID": 42, "UnladenMass": 220.5, "Modules": []})
            (root / "Status.json").write_text("{broken", encoding="utf-8")
            snapshot = self.make_reader(root).read_snapshot(force=True)
            self.assertIsNone(snapshot.current_mass_t)
            self.assertIsNone(snapshot.eng_pips)

    def test_missing_journal_directory_returns_empty_snapshot(self):
        reader = JournalStatusReader(Path("/path/that/does/not/exist"))
        snapshot = reader.read_snapshot(force=True)
        self.assertIsNone(snapshot.ship)
        self.assertIsNone(snapshot.current_mass_t)
        self.assertIsNone(snapshot.profile_key)

    def test_default_discovery_retries_when_journal_folder_appears(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            journal_dir = root / "Saved Games" / "Frontier Developments" / "Elite Dangerous"
            journal_dir.mkdir(parents=True)
            journal = journal_dir / "Journal.20261130-220000.01.log"
            with journal.open("w", encoding="utf-8") as stream:
                write_json_line(stream, {"event": "LoadGame", "FID": "F123456"})
                write_json_line(stream, {"event": "Loadout", "Ship": "type9", "ShipID": 42, "UnladenMass": 220.5, "Modules": []})
            reader = JournalStatusReader()
            with mock.patch("ship_state.default_journal_directory", return_value=None):
                self.assertIsNone(reader.read_snapshot(force=True).ship)
            with mock.patch("ship_state.default_journal_directory", return_value=journal_dir):
                snapshot = reader.read_snapshot(force=True)
            self.assertEqual(snapshot.ship, "type9")
            self.assertEqual(snapshot.profile_key, "F123456:42")


if __name__ == "__main__":
    unittest.main(verbosity=2)
