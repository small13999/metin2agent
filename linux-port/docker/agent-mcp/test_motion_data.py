import importlib.util
import sys
import unittest
from pathlib import Path

MODULE_PATH = Path(__file__).with_name("motion_data.py")
SPEC = importlib.util.spec_from_file_location("motion_data", MODULE_PATH)
motion_data = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
sys.modules["motion_data"] = motion_data
SPEC.loader.exec_module(motion_data)

REPO_SHARE = Path(__file__).parent.parent / "game" / "src" / "serverfiles" / "share"


class MotionDataParseTests(unittest.TestCase):
    def test_warrior_sword_combo_vector_matches_server_table(self):
        motion_set = motion_data.load_motion_set(REPO_SHARE, race_index=0, weapon_subtype="sword")
        self.assertEqual(motion_set.motion_indices, (14, 15, 16, 17))

    def test_mounted_warrior_uses_three_server_validated_motions(self):
        motion_set = motion_data.load_motion_set(
            REPO_SHARE,
            race_index=0,
            weapon_subtype="sword",
            riding=True,
        )
        self.assertTrue(motion_set.riding)
        self.assertEqual(motion_set.motion_indices, (14, 15, 16))
        self.assertTrue(all("horse_onehand_sword" in stage.source_file for stage in motion_set.stages))

    def test_stage_one_exact_source_values(self):
        motion_set = motion_data.load_motion_set(REPO_SHARE, race_index=0, weapon_subtype="sword")
        stage = motion_set.stage(0)
        self.assertEqual(stage.motion_index, 14)
        self.assertAlmostEqual(stage.motion_duration, 1.0)
        self.assertAlmostEqual(stage.direct_input_time, 0.533333)
        self.assertAlmostEqual(stage.external_force, 8.0)
        self.assertAlmostEqual(stage.hit_window.start_time, 0.192308)
        self.assertAlmostEqual(stage.hit_window.end_time, 0.315385)
        self.assertGreaterEqual(len(stage.hit_window.samples), 10)
        sample = stage.hit_window.samples[0]
        self.assertEqual(len(sample.last), 3)
        self.assertEqual(len(sample.current), 3)

    def test_finisher_uses_motion_event_attack(self):
        motion_set = motion_data.load_motion_set(REPO_SHARE, race_index=0, weapon_subtype="sword")
        stage = motion_set.stage(3)
        self.assertEqual(stage.motion_index, 17)
        self.assertIsNone(stage.hit_window)
        self.assertEqual(len(stage.events), 1)
        event = stage.events[0]
        self.assertAlmostEqual(event.start_time, 0.659316)
        self.assertAlmostEqual(event.external_force, 17.0)
        self.assertAlmostEqual(event.radius, 100.0)
        self.assertEqual(event.offset, (0.0, -120.0, 0.0))

    def test_stage_two_and_three_hit_windows(self):
        motion_set = motion_data.load_motion_set(REPO_SHARE, race_index=0, weapon_subtype="sword")
        self.assertAlmostEqual(motion_set.stage(1).hit_window.start_time, 0.215385)
        self.assertAlmostEqual(motion_set.stage(2).hit_window.start_time, 0.180513)
        self.assertAlmostEqual(motion_set.stage(2).external_force, 5.0)

    def test_unsupported_weapon_fails_closed(self):
        with self.assertRaises(motion_data.MotionDataError):
            motion_data.load_motion_set(REPO_SHARE, race_index=0, weapon_subtype="arrow")

    def test_missing_script_fails_closed(self):
        with self.assertRaises(motion_data.MotionDataError):
            motion_data.load_motion_set(Path("/nonexistent"), race_index=0, weapon_subtype="sword")


if __name__ == "__main__":
    unittest.main()