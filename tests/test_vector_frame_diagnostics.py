import csv
import math
import tempfile
import unittest
from pathlib import Path

import ed_flightvector_hud as hud


PROFILE = {
    "schema_version": 2,
    "gains_mps2_per_raw": {
        "surge_forward": 45.0,
        "surge_reverse": 45.0,
        "sway_symmetric": 45.0,
        "heave_symmetric": 45.0,
    },
}


class VectorFrameDiagnosticsTests(unittest.TestCase):
    def test_yaw_changes_inertial_forward_vector_to_body_left(self):
        matrix = hud.rotation_matrix(math.pi / 2, 0.0, 0.0)
        world_velocity = [0.0, 0.0, 100.0]
        local = hud.mat_vec(hud.mat_transpose(matrix), world_velocity)
        self.assertAlmostEqual(local[0], -100.0, places=6)
        self.assertAlmostEqual(local[1], 0.0, places=6)
        self.assertAlmostEqual(local[2], 0.0, places=6)

    def test_pitch_changes_inertial_forward_vector_to_body_down(self):
        matrix = hud.rotation_matrix(0.0, math.pi / 2, 0.0)
        local = hud.mat_vec(hud.mat_transpose(matrix), [0.0, 0.0, 100.0])
        self.assertAlmostEqual(local[0], 0.0, places=6)
        self.assertAlmostEqual(local[1], -100.0, places=6)
        self.assertAlmostEqual(local[2], 0.0, places=6)

    def test_roll_about_forward_axis_does_not_change_forward_velocity_components(self):
        matrix = hud.rotation_matrix(0.0, 0.0, math.radians(67.7))
        local = hud.mat_vec(hud.mat_transpose(matrix), [0.0, 0.0, 122.5966])
        self.assertAlmostEqual(local[0], 0.0, places=6)
        self.assertAlmostEqual(local[1], 0.0, places=6)
        self.assertAlmostEqual(local[2], 122.5966, places=6)

    def test_rotation_matrix_is_proper_orthonormal_rotation(self):
        for angles in ((0.0, 0.0, 0.0), (1.016, 0.566, -1.18), (-0.999, -1.003, 1.182)):
            matrix = hud.rotation_matrix(*angles)
            error, determinant = hud.rotation_matrix_quality(matrix)
            self.assertLess(error, 1e-10)
            self.assertAlmostEqual(determinant, 1.0, places=9)

    def test_world_velocity_remains_constant_while_body_projection_changes(self):
        estimator = hud.VectorEstimator(PROFILE)
        first = hud.TelemetrySample(100.0, 0, 0, 0, 0, 0, 0, 0.0)
        estimator.align_to_ship(first, allow_moving=True)
        original_world = list(estimator.v_world)

        yawed = hud.TelemetrySample(100.0, 0, 0, 0, 0, 0, 1.016, 0.05)
        result_yaw = estimator.update(yawed)
        self.assertTrue(result_yaw["valid"])
        for actual, expected in zip(estimator.v_world, original_world):
            self.assertAlmostEqual(actual, expected, places=6)
        self.assertLess(result_yaw["sway"], -80.0)
        self.assertGreater(result_yaw["surge"], 50.0)

        pitched = hud.TelemetrySample(100.0, 0, 0, 0, 0.566, 0, 0.065, 0.10)
        result_pitch = estimator.update(pitched)
        self.assertTrue(result_pitch["valid"])
        self.assertAlmostEqual(hud._norm3(estimator.v_world), 100.0, places=6)
        self.assertLess(result_pitch["heave"], -40.0)
        self.assertAlmostEqual(estimator.last_diagnostics["matrix_determinant"], 1.0, places=9)
        self.assertLess(estimator.last_diagnostics["matrix_orthogonality_error"], 1e-10)

    def test_diagnostics_capture_all_intermediate_coordinate_frames(self):
        estimator = hud.VectorEstimator(PROFILE)
        sample = hud.TelemetrySample(122.5966, 0, 0, 0, 0.566, -1.18, 1.016, 12.0)
        estimator.align_to_ship(sample, allow_moving=True)
        estimator.update(sample)
        diag = estimator.last_diagnostics
        self.assertIn("rotation_matrix", diag)
        self.assertEqual(len(diag["rotation_matrix"]), 3)
        self.assertEqual(len(diag["world_velocity"]), 3)
        self.assertEqual(len(diag["body_velocity"]), 3)
        self.assertAlmostEqual(diag["body_velocity_speed"], sample.speed, places=6)
        self.assertEqual(diag["rotation_unit"], "radians")

    def test_diagnostics_csv_writes_raw_matrix_world_and_body_values(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            logger = hud.VectorDiagnosticsCsvLogger(temp_dir)
            estimator = hud.VectorEstimator(PROFILE)
            initial = hud.TelemetrySample(100.0, 0, 0, 0, 0, 0, 0.0, 3.0)
            estimator.align_to_ship(initial, allow_moving=True)
            sample = hud.TelemetrySample(100.0, 0, 0, 0, 0, 0, math.pi / 2, 3.05)
            result = estimator.update(sample)
            logger.write("SAMPLE", sample, result, estimator.last_diagnostics, estimator)
            logger.close()
            with logger.path.open("r", encoding="utf-8-sig", newline="") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual(len(rows), 1)
            row = rows[0]
            self.assertAlmostEqual(float(row["yaw_deg"]), 90.0, places=5)
            self.assertAlmostEqual(float(row["body_vx_mps"]), -100.0, places=5)
            self.assertAlmostEqual(float(row["body_vz_mps"]), 0.0, places=5)
            self.assertAlmostEqual(float(row["matrix_determinant"]), 1.0, places=8)

    def test_orientation_delta_and_euler_rate_are_logged_as_diagnostics(self):
        estimator = hud.VectorEstimator(PROFILE)
        initial = hud.TelemetrySample(100.0, 0, 0, 0, 0, 0, 0.0, 1.0)
        estimator.align_to_ship(initial, allow_moving=True)

        turned = hud.TelemetrySample(100.0, 0, 0, 0, 0, 0, math.pi / 2, 1.25)
        estimator.update(turned)
        diag = estimator.last_diagnostics
        self.assertAlmostEqual(diag["orientation_delta_yaw_deg"], 90.0, places=5)
        self.assertAlmostEqual(diag["euler_coordinate_rate_yaw_deg_s"], 360.0, places=4)

        held = hud.TelemetrySample(100.0, 0, 0, 0, 0, 0, math.pi / 2, 1.50)
        estimator.update(held)
        diag = estimator.last_diagnostics
        self.assertAlmostEqual(diag["yaw_deg"], 90.0, places=5)
        self.assertAlmostEqual(diag["orientation_delta_yaw_deg"], 0.0, places=5)
        self.assertAlmostEqual(diag["euler_coordinate_rate_yaw_deg_s"], 0.0, places=5)
        self.assertEqual(diag["rotation_model"], hud.ROTATION_MODEL_ID)

    def test_orientation_delta_wraps_cleanly_across_180_degrees(self):
        estimator = hud.VectorEstimator(PROFILE)
        initial = hud.TelemetrySample(100.0, 0, 0, 0, 0, 0, math.radians(179.0), 1.0)
        estimator.align_to_ship(initial, allow_moving=True)
        wrapped = hud.TelemetrySample(100.0, 0, 0, 0, 0, 0, math.radians(-179.0), 1.1)
        estimator.update(wrapped)
        self.assertAlmostEqual(estimator.last_diagnostics["orientation_delta_yaw_deg"], 2.0, places=5)

    def test_diagnostics_csv_contains_rotation_convention_and_angle_deltas(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            logger = hud.VectorDiagnosticsCsvLogger(temp_dir)
            estimator = hud.VectorEstimator(PROFILE)
            initial = hud.TelemetrySample(100.0, 0, 0, 0, 0, 0, 0.0, 1.0)
            estimator.align_to_ship(initial, allow_moving=True)
            sample = hud.TelemetrySample(100.0, 0, 0, 0, 0, 0, math.pi / 4, 1.5)
            result = estimator.update(sample)
            logger.write("SAMPLE", sample, result, estimator.last_diagnostics, estimator)
            logger.close()
            with logger.path.open("r", encoding="utf-8-sig", newline="") as handle:
                row = next(csv.DictReader(handle))
            self.assertIn("R_yaw_Y", row["rotation_model"])
            self.assertEqual(row["body_frame_convention"], "X=right;Y=up;Z=forward")
            self.assertAlmostEqual(float(row["orientation_delta_yaw_deg"]), 45.0, places=5)
            self.assertAlmostEqual(float(row["euler_coordinate_rate_yaw_deg_s"]), 90.0, places=5)

    def test_worker_queue_preserves_sequence_until_capacity_is_reached(self):
        worker = hud.TelemetryWorker({}, poll_hz=30, demo=True)
        worker.queue = __import__("queue").Queue(maxsize=3)
        for value in (1, 2, 3, 4):
            worker._put_latest(value)
        self.assertEqual(worker.queue_drop_count, 1)
        self.assertEqual([worker.queue.get_nowait() for _ in range(3)], [2, 3, 4])

    def test_braking_acceleration_does_not_immediately_reverse_velocity_cone(self):
        estimator = hud.VectorEstimator(PROFILE)
        # Seed a known +Z inertial velocity for this controlled observer test.
        first = hud.TelemetrySample(100.0, 0, 0, -1.0, 0, 0, 0, 0.0)
        self.assertTrue(estimator.align_to_ship(first, allow_moving=True))

        # Reverse thrust is now a -Z acceleration while actual velocity remains +Z.
        sample = hud.TelemetrySample(95.5, 0, 0, -1.0, 0, 0, 0, 0.1)
        result = estimator.update(sample)
        self.assertLess(result["acceleration_body_mps2"][2], 0.0)
        self.assertGreater(result["velocity_body_mps"][2], 0.0)
        self.assertGreater(hud.velocity_cone_input(result)[2], 0.0)
        self.assertAlmostEqual(result["velocity_body_mps"][2], 95.5, places=5)

    def test_velocity_reverses_only_after_integrated_braking_reaches_zero(self):
        estimator = hud.VectorEstimator(PROFILE)
        first = hud.TelemetrySample(100.0, 0, 0, -1.0, 0, 0, 0, 0.0)
        estimator.align_to_ship(first, allow_moving=True)
        result = None
        # Decelerate in 0.1-second samples at 45 m/s². Until Speed reaches zero,
        # the velocity cone must stay forward even though acceleration is -Z.
        for step in range(1, 23):
            speed = max(0.0, 100.0 - 4.5 * step)
            sample = hud.TelemetrySample(speed, 0, 0, -1.0, 0, 0, 0, step * 0.1)
            result = estimator.update(sample)
            if speed > 0.5:
                self.assertGreater(result["velocity_body_mps"][2], 0.0)
        stopped = hud.TelemetrySample(0.0, 0, 0, -1.0, 0, 0, 0, 2.3)
        estimator.update(stopped)
        reverse = hud.TelemetrySample(4.5, 0, 0, -1.0, 0, 0, 0, 2.4)
        result = estimator.update(reverse)
        self.assertLess(result["velocity_body_mps"][2], 0.0)
        self.assertEqual(hud.velocity_cone_input(result)[2] < 0.0, True)

    def test_reverse_launch_from_rest_uses_integrated_velocity_not_raw_acceleration(self):
        estimator = hud.VectorEstimator(PROFILE)
        # First capture a quiet baseline with no thrust. The first moving sample
        # is deliberately reverse thrust; it must not be absorbed as zero bias.
        result0 = None
        for index in range(21):
            stationary = hud.TelemetrySample(0.0, 0, 0, 0.0, 0, 0, 0, index * 0.05)
            result0 = estimator.update(stationary)
        self.assertTrue(estimator.zero_bias_ready)
        self.assertFalse(result0["valid"])  # baseline capture itself is not a velocity vector
        self.assertIsNone(hud.velocity_cone_input(result0))

        moving = hud.TelemetrySample(4.5, 0, 0, -1.0, 0, 0, 0, 1.05)
        result = estimator.update(moving)
        self.assertTrue(result["valid"])
        self.assertLess(result["velocity_body_mps"][2], 0.0)
        self.assertEqual(result["acceleration_body_mps2"][2], -45.0)
        self.assertLess(hud.velocity_cone_input(result)[2], 0.0)

    def test_cone_input_requires_explicit_body_velocity_and_never_falls_back_to_acceleration(self):
        result = {
            "valid": True,
            "velocity_body_mps": [12.0, -4.0, 40.0],
            "acceleration_body_mps2": [0.0, 0.0, -45.0],
            "sway": 0.0, "heave": 0.0, "surge": -45.0,
        }
        self.assertEqual(hud.velocity_cone_input(result), (12.0, -4.0, 40.0))
        legacy_only = {"valid": True, "sway": 0.0, "heave": 0.0, "surge": -45.0,
                       "acceleration_body_mps2": [0.0, 0.0, -45.0]}
        self.assertIsNone(hud.velocity_cone_input(legacy_only))

    def test_acceleration_direction_and_velocity_direction_are_logged_separately(self):
        estimator = hud.VectorEstimator(PROFILE)
        first = hud.TelemetrySample(100.0, 0, 0, -1.0, 0, 0, 0, 0.0)
        estimator.align_to_ship(first, allow_moving=True)
        estimator.update(hud.TelemetrySample(95.5, 0, 0, -1.0, 0, 0, 0, 0.1))
        diag = estimator.last_diagnostics
        self.assertEqual(diag["velocity_vector_kind"], "INERTIAL_VELOCITY_ESTIMATE")
        self.assertEqual(diag["cone_input_kind"], "BODY_FRAME_VELOCITY_ONLY")
        self.assertLess(diag["acceleration_parallel_to_velocity_mps2"], 0.0)
        self.assertAlmostEqual(diag["velocity_direction_delta_deg"], 0.0, places=5)



if __name__ == "__main__":
    unittest.main()
