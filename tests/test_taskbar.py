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
        self.alpha_calls = []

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

    def SetLayeredWindowAttributes(self, hwnd, color_key, alpha, flags):
        self.alpha_calls.append((hwnd, color_key, alpha, flags))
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
        self.assertEqual(api.pos_calls[0][-1] & 0x0020, 0x0020)  # SWP_FRAMECHANGED
        self.assertEqual(api.alpha_calls, [(123, 0, 240, 0x00000002)])

    def test_click_through_can_be_disabled(self):
        api = FakeUser32()
        self.assertTrue(module.apply_windows_taskbar_style(123, user32=api, click_through=False))
        self.assertFalse(api.styles[-20] & 0x00000020)

    def test_opacity_guard_prevents_invisible_window(self):
        self.assertEqual(module.normalize_window_opacity(0.06), 0.70)
        self.assertEqual(module.normalize_window_opacity(float("nan")), 0.94)
        self.assertEqual(module.normalize_window_opacity(1.0), 1.0)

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

    def test_style_targets_outer_top_level_hwnd_when_tk_returns_child(self):
        class RootAwareUser32(FakeUser32):
            def __init__(self):
                super().__init__()
                self.root_styles = dict(self.styles)
                self.root_styles[-16] = self.styles[-16]
                self.root_styles[-20] = self.styles[-20]
                self.targets = []
            def GetAncestor(self, hwnd, flag):
                self.targets.append((hwnd, flag))
                return 456
            def GetWindowLongPtrW(self, hwnd, index):
                self.targets.append(("get", hwnd, index))
                return self.root_styles[index]
            def SetWindowLongPtrW(self, hwnd, index, value):
                self.targets.append(("set", hwnd, index))
                old = self.root_styles[index]
                self.root_styles[index] = value
                return old
            def SetWindowPos(self, hwnd, *args):
                self.targets.append(("pos", hwnd))
                return 1
            def SetLayeredWindowAttributes(self, hwnd, color_key, alpha, flags):
                self.targets.append(("alpha", hwnd))
                return 1

        api = RootAwareUser32()
        self.assertTrue(module.apply_windows_taskbar_style(123, user32=api))
        self.assertIn((123, 2), api.targets)
        self.assertIn(("pos", 456), api.targets)
        self.assertIn(("alpha", 456), api.targets)
        self.assertTrue(api.root_styles[-20] & 0x08000000)  # WS_EX_NOACTIVATE

    def test_ship_panel_window_does_not_get_a_taskbar_button(self):
        api = FakeUser32()
        self.assertTrue(module.apply_windows_taskbar_style(123, user32=api, taskbar_window=False))
        ex_style = api.styles[-20]
        self.assertTrue(ex_style & 0x00000080)  # WS_EX_TOOLWINDOW
        self.assertFalse(ex_style & 0x00040000)  # WS_EX_APPWINDOW

    def test_settings_default_hides_ship_stats_module(self):
        self.assertFalse(module.DEFAULT_SETTINGS["show_ship_panel"])


if __name__ == '__main__':
    unittest.main()
