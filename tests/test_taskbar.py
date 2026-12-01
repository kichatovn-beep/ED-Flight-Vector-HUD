import unittest
from types import SimpleNamespace
from unittest.mock import patch

import ed_flightvector_hud as module


class FakeUser32:
    def __init__(self):
        self.styles = {
            -16: 0x00C00000 | 0x00040000 | 0x00080000 | 0x00020000 | 0x00010000,
            -20: 0x00000080 | 0x00000008 | 0x00000020,
        }
        self.set_calls = []
        self.pos_calls = []

    def GetWindowLongPtrW(self, _hwnd, index):
        return self.styles[index]

    def SetWindowLongPtrW(self, _hwnd, index, value):
        old = self.styles[index]
        self.styles[index] = value
        self.set_calls.append((index, value))
        return old

    def SetWindowPos(self, *args):
        self.pos_calls.append(args)
        return 1


class TaskbarStyleTests(unittest.TestCase):
    def test_borderless_window_is_forced_into_taskbar(self):
        api = FakeUser32()
        self.assertTrue(module.apply_windows_taskbar_style(123, user32=api))
        style = api.styles[-16]
        ex_style = api.styles[-20]
        decoration_mask = 0x00C00000 | 0x00040000 | 0x00080000 | 0x00020000 | 0x00010000
        self.assertEqual(style & decoration_mask, 0)
        self.assertTrue(ex_style & 0x00040000)  # WS_EX_APPWINDOW
        self.assertTrue(ex_style & 0x00080000)  # WS_EX_LAYERED
        self.assertFalse(ex_style & 0x00000080)  # WS_EX_TOOLWINDOW
        self.assertTrue(ex_style & 0x00000008)  # preserve WS_EX_TOPMOST
        self.assertTrue(ex_style & 0x00000020)  # preserve click-through
        self.assertEqual(len(api.pos_calls), 1)

    def test_app_user_model_id_is_set(self):
        class FakeShell32:
            def __init__(self):
                self.value = None
            def SetCurrentProcessExplicitAppUserModelID(self, value):
                self.value = value
                return 0

        shell = FakeShell32()
        self.assertTrue(module.set_windows_app_user_model_id(shell))
        self.assertEqual(shell.value, module.WINDOWS_APP_USER_MODEL_ID)

    def test_non_windows_default_taskbar_style_is_noop(self):
        with patch.object(module.os, 'name', 'posix'):
            self.assertFalse(module.apply_windows_taskbar_style(123))

    def test_hotkey_minimizes_and_restores_instead_of_withdraw(self):
        class FakeRoot:
            def __init__(self):
                self.current_state = 'normal'
                self.calls = []
            def state(self):
                return self.current_state
            def iconify(self):
                self.calls.append('iconify')
                self.current_state = 'iconic'
            def deiconify(self):
                self.calls.append('deiconify')
                self.current_state = 'normal'
            def attributes(self, *args):
                self.calls.append(('attributes', args))
            def lift(self):
                self.calls.append('lift')

        app = module.FlightVectorHUD.__new__(module.FlightVectorHUD)
        app.root = FakeRoot()
        app.toggle_visible()
        self.assertEqual(app.root.current_state, 'iconic')
        self.assertEqual(app.root.calls, ['iconify'])
        app.toggle_visible()
        self.assertEqual(app.root.current_state, 'normal')
        self.assertIn('deiconify', app.root.calls)
        self.assertIn('lift', app.root.calls)


if __name__ == '__main__':
    unittest.main()
