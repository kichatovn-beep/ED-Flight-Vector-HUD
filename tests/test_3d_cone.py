import math
import tempfile
import unittest
import csv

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


class VelocityConeGeometryTests(unittest.TestCase):
    def test_forward_velocity_shows_base(self):
        geometry = hud.velocity_cone_geometry([0.0, 0.0, 100.0], center=(120, 80))
        self.assertEqual(geometry["view_mode"], "BASE")
        self.assertTrue(geometry["base_visible"])
        self.assertFalse(geometry["apex_visible"])
        xs = [point[0] for point in geometry["base_points_2d"]]
        ys = [point[1] for point in geometry["base_points_2d"]]
        self.assertGreater(max(xs) - min(xs), 25.0)
        self.assertGreater(max(ys) - min(ys), 25.0)
        self.assertAlmostEqual(geometry["apex_2d"][0], 120.0, places=6)
        self.assertAlmostEqual(geometry["apex_2d"][1], 80.0, places=6)

    def test_lateral_velocity_shows_side_profile(self):
        geometry = hud.velocity_cone_geometry([100.0, 0.0, 0.0])
        self.assertEqual(geometry["view_mode"], "SIDE")
        self.assertFalse(geometry["base_visible"])
        self.assertTrue(geometry["apex_visible"])
        xs = [point[0] for point in geometry["base_points_2d"]]
        ys = [point[1] for point in geometry["base_points_2d"]]
        self.assertLess(max(xs) - min(xs), 1e-8)
        self.assertGreater(max(ys) - min(ys), 25.0)
        self.assertGreater(geometry["apex_2d"][0], 0.0)
        self.assertGreater(len(geometry["faces"]), 0)

    def test_reverse_velocity_shows_apex(self):
        geometry = hud.velocity_cone_geometry([0.0, 0.0, -100.0])
        self.assertEqual(geometry["view_mode"], "APEX")
        self.assertFalse(geometry["base_visible"])
        self.assertTrue(geometry["apex_visible"])
        self.assertGreater(len(geometry["faces"]), 20)
        self.assertAlmostEqual(geometry["apex_2d"][0], 0.0, places=6)
        self.assertAlmostEqual(geometry["apex_2d"][1], 0.0, places=6)

    def test_cockpit_turns_map_to_base_side_and_apex_views(self):
        world_forward = [0.0, 0.0, 100.0]
        expected = ((0.0, "BASE"), (math.pi / 2, "SIDE"), (math.pi, "APEX"))
        for yaw, view_mode in expected:
            body_velocity = hud.mat_vec(
                hud.mat_transpose(hud.rotation_matrix(yaw, 0.0, 0.0)),
                world_forward,
            )
            geometry = hud.velocity_cone_geometry(body_velocity)
            self.assertEqual(geometry["view_mode"], view_mode)

    def test_vertical_velocity_projects_upward(self):
        geometry = hud.velocity_cone_geometry([0.0, 100.0, 0.0], center=(100, 100))
        self.assertEqual(geometry["view_mode"], "SIDE")
        self.assertLess(geometry["apex_2d"][1], 100.0)

    def test_negative_lateral_velocity_projects_left(self):
        geometry = hud.velocity_cone_geometry([-100.0, 0.0, 0.0], center=(100, 100))
        self.assertEqual(geometry["view_mode"], "SIDE")
        self.assertLess(geometry["apex_2d"][0], 100.0)

    def test_oblique_velocity_is_classified_as_oblique(self):
        geometry = hud.velocity_cone_geometry([50.0, 25.0, 86.6025])
        self.assertEqual(geometry["view_mode"], "OBLIQUE")
        self.assertTrue(math.isclose(math.sqrt(sum(v*v for v in geometry["axis"])), 1.0, abs_tol=1e-9))

    def test_zero_and_invalid_vectors_do_not_create_cone(self):
        self.assertIsNone(hud.velocity_cone_geometry([0.0, 0.0, 0.0]))
        self.assertIsNone(hud.velocity_cone_geometry(None))
        self.assertIsNone(hud.velocity_cone_geometry([1.0, 2.0]))
        self.assertIsNone(hud.velocity_cone_geometry([float("nan"), 0.0, 10.0]))
        self.assertIsNone(hud.velocity_cone_geometry([float("inf"), 0.0, 10.0]))
        self.assertIsNone(hud.velocity_cone_geometry(10.0))

    def test_ship_display_name_has_safe_fallback_for_unknown_journal_ids(self):
        app = hud.FlightVectorHUD.__new__(hud.FlightVectorHUD)
        self.assertEqual(app._ship_display_name("imperialcourier"), "IMPERIAL COURIER")
        self.assertEqual(app._ship_display_name("custom_ship_id"), "CUSTOM SHIP ID")

    def test_base_ring_is_perpendicular_to_velocity(self):
        vector = [31.0, -47.0, 82.0]
        geometry = hud.velocity_cone_geometry(vector)
        axis = geometry["axis"]
        for point in geometry["base_points_3d"]:
            self.assertAlmostEqual(hud._dot3(point, axis), 0.0, places=8)
            self.assertAlmostEqual(hud._norm3(point), 18.0, places=8)

    def test_diagnostics_store_cone_axis_and_view_mode(self):
        estimator = hud.VectorEstimator(PROFILE)
        sample = hud.TelemetrySample(100.0, 0, 0, 0, 0, 0, 0.0, 1.0)
        estimator.align_to_ship(sample)
        estimator.update(hud.TelemetrySample(100.0, 0, 0, 0, 0, 0, math.pi, 1.05))
        diag = estimator.last_diagnostics
        self.assertEqual(diag["cone_view_mode"], "APEX")
        self.assertAlmostEqual(diag["cone_axis_body"][2], -1.0, places=6)

    def test_csv_logs_cone_mode_and_axis(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            logger = hud.VectorDiagnosticsCsvLogger(temp_dir)
            estimator = hud.VectorEstimator(PROFILE)
            first = hud.TelemetrySample(100.0, 0, 0, 0, 0, 0, 0.0, 1.0)
            estimator.align_to_ship(first)
            sample = hud.TelemetrySample(100.0, 0, 0, 0, 0, 0, math.pi, 1.05)
            result = estimator.update(sample)
            logger.write("SAMPLE", sample, result, estimator.last_diagnostics, estimator)
            logger.close()
            with logger.path.open("r", encoding="utf-8-sig", newline="") as handle:
                row = next(csv.DictReader(handle))
            self.assertEqual(row["cone_view_mode"], "APEX")
            self.assertAlmostEqual(float(row["cone_axis_z"]), -1.0, places=6)


if __name__ == "__main__":
    unittest.main()
