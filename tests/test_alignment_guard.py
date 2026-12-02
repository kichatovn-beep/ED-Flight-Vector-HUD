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

    def test_alignment_initializes_velocity_from_rest(self):
        sample = module.TelemetrySample(
            speed=0.1, sway=0.0, heave=0.0, surge=0.0,
            pitch=0.0, roll=0.0, yaw=0.0,
            timestamp=time.monotonic(),
        )
        app = self.make_app(sample)
        self.assertTrue(app.reset_vector())
        self.assertEqual(app.last_alignment_status, "CAPTURING_ZERO_BIAS")
        self.assertFalse(app.latest_vector["valid"])
        self.assertEqual(app.estimator.zero_bias_state, "CAPTURING")
        self.assertEqual(app.vector_state, "CAPTURING_ZERO_BIAS")
        self.assertEqual(app.toasts[-1][0], "СБОР НУЛЕВОГО СМЕЩЕНИЯ")

        # A full quiet one-second window is required before velocity tracking
        # is reported as active. Do not label the first sample as SUCCESS.
        result = None
        for index in range(1, 22):
            settled = module.TelemetrySample(
                speed=0.1, sway=0.0, heave=0.0, surge=0.0,
                pitch=0.0, roll=0.0, yaw=0.0,
                timestamp=sample.timestamp + index * 0.05,
            )
            result = app.estimator.update(settled)
        self.assertTrue(app.estimator.zero_bias_ready)
        self.assertEqual(app.estimator.zero_bias_state, "READY")
        self.assertIsNotNone(result)
        self.assertTrue(result["valid"])
        self.assertAlmostEqual(result["vector_speed"], 0.0, places=6)
        self.assertEqual(result["velocity_body_mps"], [0.0, 0.0, 0.0])

    def test_alignment_rejects_moving_ship_when_direction_is_unknown(self):
        sample = module.TelemetrySample(
            speed=42.0, sway=0.0, heave=0.0, surge=0.0,
            pitch=0.0, roll=0.0, yaw=0.0,
            timestamp=time.monotonic(),
        )
        app = self.make_app(sample)
        self.assertFalse(app.reset_vector())
        self.assertIn("НАЧАТЬ ИЗ ПОКОЯ", app.last_alignment_detail)
        self.assertIsNone(app.estimator.v_world)
        self.assertEqual(app.toasts[-1][0], "НУЖНО НАЧАТЬ ИЗ ПОКОЯ")

    def test_f10_preserves_active_inertial_vector_while_moving(self):
        sample = module.TelemetrySample(
            speed=42.0, sway=0.0, heave=0.0, surge=0.0,
            pitch=0.0, roll=0.0, yaw=0.0,
            timestamp=time.monotonic(),
        )
        app = self.make_app(sample)
        app.estimator.v_world = [12.0, -4.0, 40.0]
        app.estimator.last_time = sample.timestamp
        app.estimator.last_sample = sample
        app.estimator.last_speed = sample.speed
        app.latest_vector = {
            "valid": True, "vector_speed": 42.0,
            "velocity_body_mps": [12.0, -4.0, 40.0],
        }
        self.assertTrue(app.reset_vector())
        self.assertEqual(app.last_alignment_status, "PRESERVED")
        self.assertEqual(app.estimator.v_world, [12.0, -4.0, 40.0])
        self.assertEqual(app.latest_vector["velocity_body_mps"], [12.0, -4.0, 40.0])
        self.assertEqual(app.toasts[-1][0], "ВЕКТОР СКОРОСТИ СОХРАНЁН")
        self.assertTrue(any(event == "MANUAL_ALIGNMENT_PRESERVED" for event, _ in app.state_log.events))

    def test_low_level_moving_seed_requires_explicit_assumption(self):
        sample = module.TelemetrySample(
            speed=42.0, sway=0.0, heave=0.0, surge=0.0,
            pitch=0.0, roll=0.0, yaw=0.0, timestamp=1.0,
        )
        estimator = module.VectorEstimator(PROFILE)
        self.assertFalse(estimator.align_to_ship(sample))
        self.assertIsNone(estimator.v_world)
        self.assertTrue(estimator.align_to_ship(sample, allow_moving=True))
        self.assertAlmostEqual(estimator.v_world[2], 42.0, places=6)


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



if __name__ == "__main__":
    unittest.main()
