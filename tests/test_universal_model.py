import math
import unittest
import json
import tempfile
from pathlib import Path

import ed_flightvector_hud as hud


TRUE_GAINS = {
    "surge_forward": 49.41,
    "surge_reverse": 42.82,
    "sway_symmetric": 32.94,
    "heave_symmetric": 28.75,
}


def make_synthetic_calibration_run():
    """Build an exact six-axis test sequence with known gains and no rotation."""
    raw = {"surge": 0.0, "sway": 0.0, "heave": 0.0}
    velocity = [0.0, 0.0, 0.0]
    samples = []
    timestamp = 0.0
    dt = 0.05

    def acceleration(values):
        surge_gain = TRUE_GAINS["surge_forward"] if values["surge"] >= 0 else TRUE_GAINS["surge_reverse"]
        return [
            values["sway"] * TRUE_GAINS["sway_symmetric"],
            values["heave"] * TRUE_GAINS["heave_symmetric"],
            values["surge"] * surge_gain,
        ]

    def append_sample():
        samples.append(hud.TelemetrySample(
            speed=hud._norm3(velocity),
            sway=raw["sway"],
            heave=raw["heave"],
            surge=raw["surge"],
            pitch=0.0,
            roll=0.0,
            yaw=0.0,
            timestamp=timestamp,
        ))

    previous_accel = acceleration(raw)
    append_sample()
    sequence = [
        ("surge", 1), ("surge", -1),
        ("sway", 1), ("sway", -1),
        ("heave", 1), ("heave", -1),
    ]
    for axis, sign in sequence:
        raw[axis] = sign * 0.8
        for _ in range(20):  # 1 second on each direction
            timestamp += dt
            current_accel = acceleration(raw)
            for i in range(3):
                velocity[i] += (previous_accel[i] + current_accel[i]) * 0.5 * dt
            previous_accel = current_accel
            append_sample()
        raw[axis] = 0.0
        for _ in range(4):  # 0.2 second release interval
            timestamp += dt
            current_accel = acceleration(raw)
            for i in range(3):
                velocity[i] += (previous_accel[i] + current_accel[i]) * 0.5 * dt
            previous_accel = current_accel
            append_sample()
    return samples


class UniversalVectorModelTests(unittest.TestCase):
    def test_rotation_matrix_preserves_norm_and_round_trips(self):
        vector = [12.3, -4.5, 67.8]
        for yaw, pitch, roll in ((0, 0, 0), (20, 10, 5), (135, -25, 33)):
            matrix = hud.rotation_matrix(yaw, pitch, roll, degrees=True)
            world = hud.mat_vec(matrix, vector)
            restored = hud.mat_vec(hud.mat_transpose(matrix), world)
            self.assertAlmostEqual(hud._norm3(world), hud._norm3(vector), places=9)
            for actual, expected in zip(restored, vector):
                self.assertAlmostEqual(actual, expected, places=9)

    def test_pointer_attitude_radians_are_converted_to_degrees_for_display(self):
        sample = hud.TelemetrySample(0.0, 0, 0, 0, math.pi / 4, -math.pi / 6, math.pi / 2, 0.0)
        pitch, roll, yaw = hud.attitude_degrees(sample, angles_degrees=False)
        self.assertAlmostEqual(pitch, 45.0, places=6)
        self.assertAlmostEqual(roll, -30.0, places=6)
        self.assertAlmostEqual(yaw, 90.0, places=6)

    def test_raw_attitude_readout_keeps_source_values_visible(self):
        sample = hud.TelemetrySample(0.0, 0, 0, 0, -0.1742, -0.0549, 1.0019, 0.0)
        readout = hud.attitude_readout(sample, angles_degrees=False)
        self.assertIn("P -0.174", readout)
        self.assertIn("R -0.055", readout)
        self.assertIn("Y +1.002", readout)
        self.assertIn("DEG*", readout)

    def test_legacy_rotation_settings_default_to_radians_but_explicit_choice_is_kept(self):
        self.assertEqual(hud.rotation_unit_from_settings({"angles_degrees": True}), "radians")
        self.assertEqual(hud.rotation_unit_from_settings({"rotation_unit": "degrees"}), "degrees")
        self.assertEqual(hud.rotation_unit_from_settings({"rotation_unit": "radians"}), "radians")

    def test_radian_rotation_matrix_transforms_inertial_velocity(self):
        vector = [0.0, 0.0, 100.0]
        matrix = hud.rotation_matrix(math.pi / 2, 0.0, 0.0, degrees=False)
        world = hud.mat_vec(matrix, vector)
        local = hud.mat_vec(hud.mat_transpose(matrix), world)
        self.assertAlmostEqual(local[2], 100.0, places=6)
        self.assertAlmostEqual(local[0], 0.0, places=6)

    def test_calibration_recovers_four_independent_scales(self):
        samples = make_synthetic_calibration_run()
        profile, final_vector = hud.fit_universal_calibration(samples)
        gains = profile["gains_mps2_per_raw"]
        self.assertAlmostEqual(gains["surge_forward"], TRUE_GAINS["surge_forward"], delta=0.02)
        self.assertAlmostEqual(gains["surge_reverse"], TRUE_GAINS["surge_reverse"], delta=0.02)
        self.assertAlmostEqual(gains["sway_symmetric"], TRUE_GAINS["sway_symmetric"], delta=0.02)
        self.assertAlmostEqual(gains["heave_symmetric"], TRUE_GAINS["heave_symmetric"], delta=0.02)
        self.assertLess(profile["metrics"]["rmse_mps"], 0.01)
        self.assertAlmostEqual(hud._norm3(final_vector), samples[-1].speed, delta=1e-6)

    def test_estimator_preserves_inertial_vector_when_ship_yaws(self):
        profile = {
            "schema_version": 2,
            "gains_mps2_per_raw": TRUE_GAINS,
        }
        estimator = hud.VectorEstimator(profile)
        estimator.align_to_ship(hud.TelemetrySample(10.0, 0, 0, 0, 0, 0, 0, 0.0), allow_moving=True)
        output = None
        # A gradual 90-degree yaw with no acceleration: world velocity remains fixed,
        # while its local ship-axis projection moves from Surge to Sway.
        for index in range(1, 19):
            output = estimator.update(hud.TelemetrySample(
                10.0, 0.0, 0.0, 0.0, 0.0, 0.0, math.radians(index * 5.0), index * 0.05
            ))
        self.assertTrue(output["valid"])
        self.assertAlmostEqual(output["sway"], -10.0, delta=0.05)
        self.assertAlmostEqual(output["surge"], 0.0, delta=0.05)
        self.assertAlmostEqual(math.sqrt(output["sway"] ** 2 + output["heave"] ** 2 + output["surge"] ** 2), 10.0, delta=1e-6)


    def test_calibration_progress_follows_telemetry_axes_not_keyboard_labels(self):
        worker = hud.TelemetryWorker({}, poll_hz=30, demo=True)
        timestamp = 0.0
        sequence = [
            ("surge", 0.8), ("surge", -0.8),
            ("sway", 0.8), ("sway", -0.8),
            ("heave", 0.8), ("heave", -0.8),
        ]
        first = hud.TelemetrySample(0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, timestamp)
        worker.begin_calibration_capture(first)
        for axis, value in sequence:
            for _ in range(10):
                timestamp += 0.05
                values = {"surge": 0.0, "sway": 0.0, "heave": 0.0}
                values[axis] = value
                sample = hud.TelemetrySample(
                    0.0, values["sway"], values["heave"], values["surge"],
                    0.0, 0.0, 0.0, timestamp
                )
                worker._capture_calibration_sample(sample)
        coverage = worker.calibration_axis_coverage()
        self.assertGreaterEqual(coverage["Surge+"], 0.3)
        self.assertGreaterEqual(coverage["Surge−"], 0.3)
        self.assertGreaterEqual(coverage["Sway+"], 0.3)
        self.assertGreaterEqual(coverage["Sway−"], 0.3)
        self.assertGreaterEqual(coverage["Heave+"], 0.3)
        self.assertGreaterEqual(coverage["Heave−"], 0.3)


    def test_estimator_returns_separate_game_and_vector_speed(self):
        profile = {"schema_version": 2, "gains_mps2_per_raw": TRUE_GAINS}
        estimator = hud.VectorEstimator(profile)
        sample = hud.TelemetrySample(50.0, 0, 0, 0, 0, 0, 0, 0.0)
        estimator.align_to_ship(sample, allow_moving=True)
        output = estimator.update(sample)
        self.assertTrue(output["valid"])
        self.assertAlmostEqual(output["speed"], 50.0, places=6)
        self.assertAlmostEqual(output["vector_speed"], 50.0, places=6)

    def test_local_velocity_flips_to_reverse_after_180_degree_yaw(self):
        profile = {"schema_version": 2, "gains_mps2_per_raw": TRUE_GAINS}
        estimator = hud.VectorEstimator(profile)
        first = hud.TelemetrySample(100.0, 0, 0, 0, 0, 0, 0, 0.0)
        estimator.align_to_ship(first, allow_moving=True)
        turned = hud.TelemetrySample(100.0, 0, 0, 0, 0, 0, math.pi, 0.05)
        output = estimator.update(turned)
        self.assertTrue(output["valid"])
        self.assertAlmostEqual(output["surge"], -100.0, places=5)
        self.assertAlmostEqual(output["vector_speed"], 100.0, places=5)

    def test_local_vertical_velocity_reverses_after_180_degree_roll(self):
        profile = {"schema_version": 2, "gains_mps2_per_raw": TRUE_GAINS}
        estimator = hud.VectorEstimator(profile)
        first = hud.TelemetrySample(20.0, 0, 0, 0, 0, 0, 0, 0.0)
        self.assertTrue(estimator.set_calibration(profile, [0.0, 20.0, 0.0], first))
        rolled = hud.TelemetrySample(20.0, 0, 0, 0, 0, math.pi, 0, 0.05)
        output = estimator.update(rolled)
        self.assertTrue(output["valid"])
        self.assertAlmostEqual(output["heave"], -20.0, places=5)
        self.assertAlmostEqual(output["vector_speed"], 20.0, places=5)

    def test_set_calibration_confirms_activation_and_rejects_invalid_vector(self):
        profile = {"schema_version": 2, "gains_mps2_per_raw": TRUE_GAINS}
        estimator = hud.VectorEstimator()
        self.assertFalse(estimator.set_calibration(profile, [1.0, float("nan"), 2.0]))
        self.assertFalse(estimator.calibrated)
        self.assertTrue(estimator.set_calibration(profile, [0.0, 0.0, 10.0]))
        self.assertTrue(estimator.calibrated)
        self.assertEqual(estimator.v_world, [0.0, 0.0, 10.0])

    def test_atomic_profile_save_reads_back_and_validates(self):
        profile = {"schema_version": 2, "gains_mps2_per_raw": TRUE_GAINS}
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "calibration.json"
            loaded = hud.save_json_atomic_verified(
                path, profile,
                validator=lambda value: hud.VectorEstimator._valid_profile(value) is not None,
            )
            self.assertEqual(loaded, profile)
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), profile)
            self.assertFalse(path.with_name(path.name + ".tmp").exists())

    def test_calibration_profiles_are_scoped_to_exact_ship_and_fit(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            manager = hud.ShipProfileManager(Path(temp_dir))
            context = {
                "profile_key": "FID123:26",
                "mobility_fingerprint": "fit-hash-001",
            }
            loaded, source, error = manager.load(context)
            self.assertIsNone(loaded)
            self.assertEqual(Path(source), manager.path_for(context))
            self.assertEqual(error, "")

            profile = {"schema_version": 2, "gains_mps2_per_raw": TRUE_GAINS}
            saved_path = manager.save(context, profile)
            loaded, source, error = manager.load(context)
            self.assertEqual(loaded["gains_mps2_per_raw"], profile["gains_mps2_per_raw"])
            self.assertEqual(loaded["ship_profile"]["profile_key"], context["profile_key"])
            self.assertEqual(Path(source), saved_path)
            self.assertEqual(error, "")

            other_ship = dict(context, profile_key="FID123:27")
            loaded_other, source_other, error_other = manager.load(other_ship)
            self.assertIsNone(loaded_other)
            self.assertEqual(Path(source_other), manager.path_for(other_ship))
            self.assertEqual(error_other, "")

    def test_unscoped_calibration_file_is_ignored(self):
        profile = {"schema_version": 2, "gains_mps2_per_raw": TRUE_GAINS}
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            # Simulate an old global calibration beside the application. 0.7.1 must not read it.
            (root / "calibration.json").write_text(json.dumps(profile), encoding="utf-8")
            app = hud.FlightVectorHUD.__new__(hud.FlightVectorHUD)
            app.demo = False
            app.ship_context = {}
            app.profile_manager = hud.ShipProfileManager(root / "user-data")
            loaded, source, error = app._load_calibration_profile()
            self.assertIsNone(loaded)
            self.assertIsNone(source)
            self.assertEqual(error, "")

    def test_csv_logger_records_sys_eng_and_wep_pips(self):
        import csv
        import os
        from unittest.mock import patch

        profile = {"schema_version": 2, "gains_mps2_per_raw": TRUE_GAINS}
        sample = hud.TelemetrySample(22.4, 0.1, -0.2, 0.3, 0.0, 0.0, 0.0, 1.0)
        state = {"sys_pips": 1.0, "eng_pips": 3.0, "wep_pips": 0.0}
        with tempfile.TemporaryDirectory() as temp_dir:
            with patch.dict(os.environ, {"LOCALAPPDATA": temp_dir}):
                logger = hud.TelemetryCsvLogger()
                logger.sample(sample, 1234, state)
                log_path = logger.path
                logger.close()
            with log_path.open(encoding="utf-8-sig", newline="") as stream:
                rows = list(csv.DictReader(stream))
            self.assertEqual(len(rows), 1)
            self.assertEqual(float(rows[0]["sys_pips"]), 1.0)
            self.assertEqual(float(rows[0]["eng_pips"]), 3.0)
            self.assertEqual(float(rows[0]["wep_pips"]), 0.0)

    def test_lifecycle_state_log_records_transitions_as_jsonl(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "state_transitions.jsonl"
            logger = hud.LifecycleStateLog(path)
            logger.write("STATE_TRANSITION", calibration_state="SAVED", vector_state="NEEDS_ALIGNMENT",
                         detail="profile loaded")
            logger.write("STATE_TRANSITION", calibration_state="SAVED", vector_state="ACTIVE",
                         detail="F10 accepted")
            rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0]["vector_state"], "NEEDS_ALIGNMENT")
            self.assertEqual(rows[1]["vector_state"], "ACTIVE")

    def test_telemetry_gap_invalidates_direction_until_realigned(self):
        profile = {"schema_version": 2, "gains_mps2_per_raw": TRUE_GAINS}
        estimator = hud.VectorEstimator(profile)
        estimator.align_to_ship(hud.TelemetrySample(10.0, 0, 0, 0, 0, 0, 0, 0.0), allow_moving=True)
        output = estimator.update(hud.TelemetrySample(10.0, 0, 0, 0, 0, 0, 0, 0.5))
        self.assertFalse(output["valid"])
        self.assertIsNone(estimator.v_world)


if __name__ == "__main__":
    unittest.main(verbosity=2)
