import unittest

import ed_flightvector_hud as hud


PROFILE = {
    "schema_version": 2,
    "gains_mps2_per_raw": {
        "surge_forward": 45.0,
        "surge_reverse": 30.0,
        "sway_symmetric": 30.0,
        "heave_symmetric": 30.0,
    },
}


class ZeroBiasEstimatorTests(unittest.TestCase):
    def make_sample(self, t, *, speed=0.0, sway=0.0, heave=0.0, surge=0.0,
                    pitch=0.0, roll=0.0, yaw=0.0):
        return hud.TelemetrySample(speed, sway, heave, surge, pitch, roll, yaw, t)

    def capture_stationary_baseline(self, estimator, *, heave=0.1):
        results = []
        for index in range(22):
            results.append(estimator.update(self.make_sample(index * 0.05, heave=heave)))
        return results

    def test_stationary_g_force_offset_is_removed_before_velocity_integration(self):
        estimator = hud.VectorEstimator(PROFILE)
        captured = self.capture_stationary_baseline(estimator, heave=0.1)

        self.assertTrue(estimator.zero_bias_ready)
        self.assertEqual(estimator.zero_bias_state, "READY")
        self.assertAlmostEqual(estimator.zero_bias_body_mps2[1], 3.0, places=6)
        self.assertTrue(all(not result["valid"] for result in captured[:21]))
        self.assertTrue(captured[-1]["valid"])

        # A forward acceleration begins after the quiet baseline. Heave retains
        # its constant raw offset, but that baseline must not create vertical
        # velocity. Only forward acceleration contributes to the cone direction.
        moving = estimator.update(self.make_sample(
            1.10, speed=2.25, heave=0.1, surge=1.0
        ))
        self.assertTrue(moving["valid"])
        self.assertAlmostEqual(moving["velocity_body_mps"][0], 0.0, places=6)
        self.assertAlmostEqual(moving["velocity_body_mps"][1], 0.0, places=6)
        self.assertAlmostEqual(moving["velocity_body_mps"][2], 2.25, places=6)
        self.assertAlmostEqual(estimator.last_diagnostics["world_acceleration"][1], 0.0, places=6)
        self.assertAlmostEqual(estimator.last_diagnostics["world_acceleration_raw"][1], 3.0, places=6)

    def test_starting_to_move_before_baseline_finishes_rejects_direction(self):
        estimator = hud.VectorEstimator(PROFILE)
        first = estimator.update(self.make_sample(0.0))
        self.assertFalse(first["valid"])
        self.assertEqual(estimator.zero_bias_state, "CAPTURING")

        moving = estimator.update(self.make_sample(0.05, speed=1.0, surge=1.0))
        self.assertFalse(moving["valid"])
        self.assertFalse(estimator.zero_bias_ready)
        self.assertIsNone(estimator.v_world)
        self.assertIn("НУЖНА НУЛЕВАЯ БАЗА", estimator.direction_state)

    def test_attitude_motion_restarts_stationary_capture(self):
        estimator = hud.VectorEstimator(PROFILE)
        estimator.update(self.make_sample(0.0))
        estimator.update(self.make_sample(0.05))
        estimator.update(self.make_sample(0.10, yaw=0.10))
        self.assertFalse(estimator.zero_bias_ready)
        self.assertEqual(len(estimator.zero_bias_samples), 1)
        self.assertAlmostEqual(estimator.zero_bias_samples[0][0], 0.10, places=6)

    def test_long_telemetry_gap_restarts_stationary_capture(self):
        estimator = hud.VectorEstimator(PROFILE)
        estimator.update(self.make_sample(0.0))
        estimator.update(self.make_sample(0.05))
        estimator.update(self.make_sample(0.40))
        self.assertFalse(estimator.zero_bias_ready)
        self.assertEqual(len(estimator.zero_bias_samples), 1)
        self.assertAlmostEqual(estimator.zero_bias_samples[0][0], 0.40, places=6)

    def test_explicit_moving_seed_is_test_only_and_skips_baseline(self):
        estimator = hud.VectorEstimator(PROFILE)
        seeded = self.make_sample(0.0, speed=80.0)
        self.assertTrue(estimator.align_to_ship(seeded, allow_moving=True))
        self.assertTrue(estimator.zero_bias_ready)
        self.assertEqual(estimator.zero_bias_state, "EXPLICIT_MOVING_TEST_SEED")
        output = estimator.update(self.make_sample(0.05, speed=80.0))
        self.assertTrue(output["valid"])


if __name__ == "__main__":
    unittest.main()
