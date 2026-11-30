import unittest
import ed_flightvector_hud as module


class TasklistParserTests(unittest.TestCase):
    def test_parses_windows_csv(self):
        data = '\"EliteDangerous64.exe\",\"15636\",\"Console\",\"1\",\"3 146 436 K\"\r\n'
        self.assertEqual(module.WindowsMemorySource.parse_tasklist_csv(data), [15636])

    def test_ignores_no_process_message(self):
        data = '\"INFO: No tasks are running which match the specified criteria.\"\r\n'
        self.assertEqual(module.WindowsMemorySource.parse_tasklist_csv(data), [])

    def test_ignores_other_processes(self):
        data = '\"EDLaunch.exe\",\"17392\",\"Console\",\"1\",\"100 K\"\r\n'
        self.assertEqual(module.WindowsMemorySource.parse_tasklist_csv(data), [])

    def test_parses_multiple_matching_rows(self):
        data = ('\"EliteDangerous64.exe\",\"15636\",\"Console\",\"1\",\"100 K\"\r\n'
                '\"EliteDangerous64.exe\",\"15640\",\"Console\",\"1\",\"100 K\"\r\n')
        self.assertEqual(module.WindowsMemorySource.parse_tasklist_csv(data), [15636, 15640])


if __name__ == "__main__":
    unittest.main()
