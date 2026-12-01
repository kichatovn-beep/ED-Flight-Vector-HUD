import unittest
from unittest.mock import patch
import ed_flightvector_hud as module


class TasklistParserTests(unittest.TestCase):
    def test_parses_windows_csv(self):
        data = '"EliteDangerous64.exe","15636","Console","1","3 146 436 K"\r\n'
        self.assertEqual(module.WindowsMemorySource.parse_tasklist_csv(data), [15636])

    def test_ignores_no_process_message(self):
        data = '"INFO: No tasks are running which match the specified criteria."\r\n'
        self.assertEqual(module.WindowsMemorySource.parse_tasklist_csv(data), [])

    def test_ignores_other_processes(self):
        data = '"EDLaunch.exe","17392","Console","1","100 K"\r\n'
        self.assertEqual(module.WindowsMemorySource.parse_tasklist_csv(data), [])

    def test_parses_multiple_matching_rows(self):
        data = ('"EliteDangerous64.exe","15636","Console","1","100 K"\r\n'
                '"EliteDangerous64.exe","15640","Console","1","100 K"\r\n')
        self.assertEqual(module.WindowsMemorySource.parse_tasklist_csv(data), [15636, 15640])


class FrozenStartupRegressionTests(unittest.TestCase):
    def test_frozen_onefile_startup_does_not_scan_same_exe_name(self):
        """PyInstaller one-file parent/child share an image name; mutex is authoritative."""
        keeper = (object(), 1234)

        class FakeApp:
            def __init__(self, demo=False):
                self.demo = demo
            def run(self):
                pass

        with patch.object(module.os, "name", "nt"), \
             patch.object(module, "acquire_single_instance_mutex", return_value=(True, keeper)), \
             patch.object(module, "release_single_instance_mutex") as release_mutex, \
             patch.object(module, "FlightVectorHUD", FakeApp), \
             patch.object(module.subprocess, "run") as tasklist_run:
            result = module.main()

        self.assertEqual(result, 0)
        tasklist_run.assert_not_called()
        release_mutex.assert_called_once_with(keeper)


if __name__ == "__main__":
    unittest.main()
