import time
import unittest
from types import SimpleNamespace

import ed_flightvector_hud as module


PROFILE = {
    "schema_version": 2,
    "gains_mps2_per_raw": {
        "surge_forward": 45.22,
        "surge_reverse": 30.15,
        "sway_symmetric": 30.15,
        "heave_symmetric": 30.15,
    },
}


class FakeStateLog:
    def __init__(self):
        self.events = []

    def write(self, event, **kwargs):
        self.events.append((event, kwargs))


class FakeWorker:
    def __init__(self, alive=True, sample_count=100, pid=17304):
        self.alive = alive
        self.sample_count = sample_count
        self.source = SimpleNamespace(pid=pid) if pid else None

    def is_alive(self):
        return self.alive


class AlignmentGuardTests(unittest.TestCase):
    def make_app(self, sample, *, alive=True, sample_count=100, speed=12.0):
        app = module.FlightVectorHUD.__new__(module.FlightVectorHUD)
        app.latest_sample = sample
        app.worker = FakeWorker(alive=alive, sample_count=sample_count)
        app.estimator = module.VectorEstimator(PROFILE)
        app.calibration_state = "SAVED"
        app.vector_state = "NEEDS_ALIGNMENT"
        app.latest_vector = {"valid": False, "vector_speed": None}
        app.status = ""
        app.ACCENT2 = "accent"
        app.WARN = "warn"
        app.state_log = FakeStateLog()
        app.last_alignment_status = "NOT_ATTEMPTED"
        app.last_alignment_time = 0.0
        app.last_alignment_sample_age = None
        app.last_alignment_speed = None
        app.last_alignment_detail = ""
        app.toasts = []
        app.draw_count = 0
        app._set_lifecycle = lambda **kwargs: setattr(app, "vector_state", kwargs.get("vector_state", app.vector_state))
        app._show_toast = lambda *args, **kwargs: app.toasts.append(args)
        app._draw = lambda: setattr(app, "draw_count", app.draw_count + 1)
        return app

    def test_alignment_requires_a_sample(self):
        app = self.make_app(None)
        self.assertFalse(app.reset_vector())
        self.assertEqual(app.last_alignment_status, "REJECTED")
        self.assertIsNone(app.estimator.v_world)
        self.assertEqual(app.toasts[-1][0], "ПРИВЯЗКА НЕ ВЫПОЛНЕНА")

    def test_alignment_rejects_stale_sample(self):
        sample = module.TelemetrySample(
            speed=40.0, sway=0.0, heave=0.0, surge=0.0,
            pitch=0.0, roll=0.0, yaw=0.0,
            timestamp=time.monotonic() - 2.0,
        )
        app = self.make_app(sample)
        self.assertFalse(app.reset_vector())
        self.assertIn("УСТАРЕЛА", app.last_alignment_detail)
        self.assertIsNone(app.estimator.v_world)

    def test_alignment_rejects_stopped_worker(self):
        sample = module.TelemetrySample(
            speed=40.0, sway=0.0, heave=0.0, surge=0.0,
            pitch=0.0, roll=0.0, yaw=0.0,
            timestamp=time.monotonic(),
        )
        app = self.make_app(sample, alive=False)
        self.assertFalse(app.reset_vector())
        self.assertIn("ОСТАНОВЛЕН", app.last_alignment_detail)
        self.assertIsNone(app.estimator.v_world)

    def test_alignment_rejects_zero_speed_instead_of_claiming_success(self):
        sample = module.TelemetrySample(
            speed=0.1, sway=0.0, heave=0.0, surge=0.0,
            pitch=0.0, roll=0.0, yaw=0.0,
            timestamp=time.monotonic(),
        )
        app = self.make_app(sample)
        self.assertFalse(app.reset_vector())
        self.assertIn("СКОРОСТЬ СЛИШКОМ МАЛА", app.last_alignment_detail)
        self.assertIsNone(app.estimator.v_world)

    def test_valid_alignment_immediately_materializes_vector(self):
        sample = module.TelemetrySample(
            speed=42.0, sway=0.0, heave=0.0, surge=0.0,
            pitch=0.0, roll=0.0, yaw=0.0,
            timestamp=time.monotonic(),
        )
        app = self.make_app(sample)
        self.assertTrue(app.reset_vector())
        self.assertEqual(app.last_alignment_status, "SUCCESS")
        self.assertTrue(app.latest_vector["valid"])
        self.assertAlmostEqual(app.latest_vector["surge"], 42.0, places=4)
        self.assertAlmostEqual(app.latest_vector["sway"], 0.0, places=4)
        self.assertAlmostEqual(app.latest_vector["heave"], 0.0, places=4)
        self.assertEqual(app.vector_state, "ACTIVE")
        self.assertEqual(app.toasts[-1][0], "НАЧАЛЬНЫЙ ВЕКТОР РАССЧИТАН")
        self.assertTrue(any(event == "MANUAL_ALIGNMENT_SUCCESS" for event, _ in app.state_log.events))


class FakeKernel32:
    def __init__(self):
        self.closed = []

    def CreateMutexW(self, _security, _initial_owner, _name):
        return 1234

    def CloseHandle(self, handle):
        self.closed.append(handle)
        return 1


class SingleInstanceTests(unittest.TestCase):
    def test_mutex_rejects_second_instance(self):
        api = FakeKernel32()
        acquired, keeper = module.acquire_single_instance_mutex(api, lambda: 183)
        self.assertFalse(acquired)
        self.assertIsNone(keeper)
        self.assertEqual(api.closed, [1234])

    def test_mutex_handle_is_kept_until_release(self):
        api = FakeKernel32()
        acquired, keeper = module.acquire_single_instance_mutex(api, lambda: 0)
        self.assertTrue(acquired)
        self.assertEqual(keeper, (api, 1234))
        self.assertEqual(api.closed, [])
        module.release_single_instance_mutex(keeper)
        self.assertEqual(api.closed, [1234])

    def test_old_exe_process_detection_ignores_current_pid(self):
        output = (
            '"ED_FlightVector_HUD.exe","1111","Console","1","12,000 K"\n'
            '"ED_FlightVector_HUD.exe","2222","Console","1","12,100 K"\n'
            '"notepad.exe","3333","Console","1","20,000 K"'
        )
        self.assertEqual(module.find_other_hud_exe_processes(output, 2222), [1111])


if __name__ == "__main__":
    unittest.main()
