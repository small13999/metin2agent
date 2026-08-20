from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path

MODULE_PATH = Path(__file__).with_name("combo_controller.py")
SPEC = importlib.util.spec_from_file_location("combo_controller", MODULE_PATH)
controller = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
sys.modules["combo_controller"] = controller
SPEC.loader.exec_module(controller)

MOTION_PATH = Path(__file__).with_name("motion_data.py")
MOTION_SPEC = importlib.util.spec_from_file_location("motion_data", MOTION_PATH)
motion_data = importlib.util.module_from_spec(MOTION_SPEC)
assert MOTION_SPEC.loader is not None
sys.modules["motion_data"] = motion_data
MOTION_SPEC.loader.exec_module(motion_data)

REPO_SHARE = Path(__file__).parent.parent / "game" / "src" / "serverfiles" / "share"


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class FakeTransport:
    def __init__(self, view):
        self.view = view
        self.calls = []
        self.transitions = []
        self.cancelled_now = False

    def combo_state(self, motion_index, rotation):
        self.calls.append(("combo_state", [motion_index, rotation]))
        return {"ok": True}

    def attack_packets(self, victim_vids):
        self.calls.append(("attack_victims", list(victim_vids)))
        return {"ok": True}

    def sync_victims(self, elements):
        self.calls.append(("sync_victims", [value for element in elements for value in element]))
        return {"ok": True}

    def observe(self):
        return self.view

    def cancelled(self):
        return self.cancelled_now

    def record_transition(self, state, reason, details=None):
        self.transitions.append((state, reason, details))


def player_view(entities, player=(0, 0, 9001)):
    return {
        "ok": True,
        "phase": 5,
        "sequence": 1,
        "map_generation": 1,
        "player": {
            "vid": player[2],
            "race": 0,
            "x": player[0],
            "y": player[1],
            "z": 0,
            "hp": 8000,
            "max_hp": 8000,
            "dead": False,
        },
        "entities": entities,
    }


def monster(vid, x, y, *, owner_vid=0, dead=False, kind="monster", race=101):
    return {
        "vid": vid,
        "race": race,
        "name": "wild_dog",
        "kind": kind,
        "level": 1,
        "x": x,
        "y": y,
        "z": 0,
        "hp_percent": 0 if dead else 100,
        "dead": dead,
        "owner_vid": owner_vid,
    }


class ComboControllerTests(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.motion_set = motion_data.load_motion_set(REPO_SHARE, race_index=0, weapon_subtype="sword")

    def _controller(self, entities, player=(0, 0, 9001), *, cancelled=False):
        transport = FakeTransport(player_view(entities, player=player))
        transport.cancelled_now = cancelled
        ctrl = controller.ComboAttackController(
            transport, self.motion_set, clock=self.clock, sleeper=self.clock.sleep
        )
        return transport, ctrl

    def test_swing_packet_order_motion_then_attacks_then_sync(self):
        transport, ctrl = self._controller(
            [monster(1, 60, 0, owner_vid=9001), monster(2, 80, 0, owner_vid=9001)]
        )
        swing = ctrl.swing(transport.view, 1, 60, 0, timeout=5)
        self.assertTrue(swing.ok)
        self.assertEqual(swing.motion_index, 14)
        self.assertEqual(swing.victims, (1, 2))
        commands = [call[0] for call in transport.calls]
        self.assertEqual(commands, ["combo_state", "attack_victims", "sync_victims"])
        self.assertEqual(transport.calls[0][1], [14, 18])
        self.assertEqual(transport.calls[1][1], [1, 2])
        self.assertEqual(len(transport.calls[2][1]) // 3, 2)

    def test_non_finisher_advances_at_direct_input_time(self):
        transport, ctrl = self._controller([monster(1, 60, 0, owner_vid=9001)])
        started = self.clock.now
        swing = ctrl.swing(transport.view, 1, 60, 0, timeout=5)
        self.assertAlmostEqual(
            self.clock.now - started,
            self.motion_set.stage(0).direct_input_time,
            places=6,
        )
        self.assertAlmostEqual(
            swing.schedule["next_combo_s"] - swing.schedule["swing_started_s"],
            self.motion_set.stage(0).direct_input_time,
            places=6,
        )

    def test_client_visible_attack_speed_scales_combo_timing(self):
        transport, ctrl = self._controller([monster(1, 60, 0, owner_vid=9001)])
        transport.view["player"]["attack_speed"] = 200
        started = self.clock.now
        ctrl.swing(transport.view, 1, 60, 0, timeout=5)
        self.assertAlmostEqual(
            self.clock.now - started,
            self.motion_set.stage(0).direct_input_time / 2,
            places=6,
        )

    def test_single_victim_swing_emits_one_attack_packet(self):
        transport, ctrl = self._controller([monster(1, 60, 0, owner_vid=9001)])
        swing = ctrl.swing(transport.view, 1, 60, 0, timeout=5)
        self.assertTrue(swing.ok)
        self.assertEqual(swing.victims, (1,))
        attacks = [call for call in transport.calls if call[0] == "attack_victims"]
        self.assertEqual(attacks[0][1], [1])

    def test_three_victims_inside_arc_are_all_hit(self):
        entities = [monster(v, x, 0, owner_vid=9001) for v, x in ((1, 60), (2, 80), (3, 100))]
        transport, ctrl = self._controller(entities)
        swing = ctrl.swing(transport.view, 1, 60, 0, timeout=5)
        self.assertEqual(set(swing.victims), {1, 2, 3})

    def test_out_of_range_victim_is_excluded(self):
        entities = [monster(1, 60, 0, owner_vid=9001), monster(2, 350, 0, owner_vid=9001)]
        transport, ctrl = self._controller(entities)
        swing = ctrl.swing(transport.view, 1, 60, 0, timeout=5)
        self.assertEqual(swing.victims, (1,))

    def test_victim_behind_attacker_is_excluded(self):
        # The sword sweep circles the attacker with reach ~210 units; a victim
        # parked at the edge of the 300-unit melee gate, far outside the sweep,
        # must be excluded.
        transport, ctrl = self._controller([monster(1, -300, 0, owner_vid=9001)])
        swing = ctrl.swing(transport.view, 1, -300, 0, timeout=5)
        self.assertEqual(swing.victims, ())

    def test_dead_and_npc_victims_are_excluded(self):
        entities = [
            monster(1, 60, 0, owner_vid=9001),
            monster(2, 70, 0, dead=True),
            monster(3, 80, 0, kind="npc"),
            monster(4, 90, 0, kind="door"),
        ]
        transport, ctrl = self._controller(entities)
        swing = ctrl.swing(transport.view, 1, 60, 0, timeout=5)
        self.assertEqual(swing.victims, (1,))

    def test_combo_index_advances_and_resets_across_chain(self):
        transport, ctrl = self._controller([monster(1, 60, 0, owner_vid=9001)])
        indices = []
        for _ in range(5):
            swing = ctrl.swing(transport.view, 1, 60, 0, timeout=5)
            indices.append(swing.motion_index)
        self.assertEqual(indices, [14, 15, 16, 17, 14])
        self.assertEqual(ctrl.chains_completed, 1)
        self.assertEqual(ctrl.finisher_count, 1)
        states = [state for state, _, _ in transport.transitions]
        self.assertIn("combo_reset", [reason for _, reason, _ in transport.transitions])

    def test_mounted_combo_starts_once_then_alternates_without_finisher(self):
        mounted = motion_data.load_motion_set(
            REPO_SHARE,
            race_index=0,
            weapon_subtype="sword",
            riding=True,
        )
        transport = FakeTransport(player_view([monster(1, 60, 0, owner_vid=9001)]))
        ctrl = controller.ComboAttackController(
            transport,
            mounted,
            clock=self.clock,
            sleeper=self.clock.sleep,
        )
        started = self.clock.now
        indices = [
            ctrl.swing(transport.view, 1, 60, 0, timeout=5).motion_index
            for _ in range(5)
        ]
        self.assertEqual(indices, [14, 15, 16, 15, 16])
        self.assertEqual(ctrl.finisher_count, 0)
        self.assertEqual(ctrl.chains_completed, 2)
        expected = sum(mounted.stage(index).direct_input_time for index in (0, 1, 2, 1, 2))
        self.assertAlmostEqual(self.clock.now - started, expected, places=6)

    def test_full_chain_uses_direct_windows_then_finisher_recovery(self):
        transport, ctrl = self._controller([monster(1, 60, 0, owner_vid=9001)])
        started = self.clock.now
        for _ in range(4):
            ctrl.swing(transport.view, 1, 60, 0, timeout=5)
        expected = sum(
            stage.direct_input_time for stage in self.motion_set.stages[:3]
        ) + self.motion_set.stages[3].motion_duration
        self.assertAlmostEqual(self.clock.now - started, expected, places=6)

    def test_finisher_emits_push_sync_for_owned_victims(self):
        transport, ctrl = self._controller([monster(1, 60, 0, owner_vid=9001)])
        ctrl.combo_index = 3
        swing = ctrl.swing(transport.view, 1, 60, 0, timeout=5)
        self.assertEqual(swing.motion_index, 17)
        self.assertEqual(swing.victims, (1,))
        sync_calls = [call for call in transport.calls if call[0] == "sync_victims"]
        self.assertEqual(len(sync_calls), 1)
        self.assertEqual(len(sync_calls[0][1]) // 3, 1)
        vid, x, y = sync_calls[0][1][0], sync_calls[0][1][1], sync_calls[0][1][2]
        self.assertEqual(vid, 1)
        # Force 17 with the client's 0.3/frame friction yields 473.2 units.
        self.assertEqual(x, 533)
        self.assertEqual(y, 0)

    def test_unowned_victim_is_not_pushed(self):
        transport, ctrl = self._controller([monster(1, 60, 0, owner_vid=0)])
        swing = ctrl.swing(transport.view, 1, 60, 0, timeout=5)
        self.assertEqual(swing.victims, (1,))
        sync_calls = [call for call in transport.calls if call[0] == "sync_victims"]
        self.assertEqual(sync_calls, [])

    def test_cancellation_during_wait_is_bounded(self):
        transport, ctrl = self._controller([monster(1, 60, 0, owner_vid=9001)])

        def cancel_later():
            transport.cancelled_now = True

        ctrl = controller.ComboAttackController(
            transport, self.motion_set, clock=self.clock, sleeper=lambda seconds: cancel_later()
        )
        with self.assertRaises(controller.ComboError) as raised:
            ctrl.swing(transport.view, 1, 60, 0, timeout=5)
        self.assertEqual(raised.exception.code, "cancelled")
        self.assertLessEqual(self.clock.now - 1000.0, 1.0)

    def test_timeout_bounds_the_swing(self):
        transport, ctrl = self._controller([monster(1, 60, 0, owner_vid=9001)])
        with self.assertRaises(controller.ComboError) as raised:
            ctrl.swing(transport.view, 1, 60, 0, timeout=0.005)
        self.assertEqual(raised.exception.code, "timeout")

    def test_unsupported_weapon_profile_fails_closed(self):
        with self.assertRaises(motion_data.MotionDataError):
            motion_data.load_motion_set(REPO_SHARE, race_index=0, weapon_subtype="bow")


class GeometryTests(unittest.TestCase):
    def test_rotation_to_degrees(self):
        self.assertEqual(controller.rotation_to_degrees(0, 0, 100, 0), 90)
        self.assertEqual(controller.rotation_to_degrees(0, 0, 0, 100), 0)
        self.assertEqual(controller.rotation_to_degrees(0, 0, -100, 0), 270)
        self.assertEqual(controller.rotation_to_degrees(0, 0, 0, 0), 0)

    def test_rotation_degrees_convert_to_move_packet_units(self):
        self.assertEqual(controller.rotation_degrees_to_wire(0), 0)
        self.assertEqual(controller.rotation_degrees_to_wire(90), 18)
        self.assertEqual(controller.rotation_degrees_to_wire(270), 54)
        self.assertEqual(controller.rotation_degrees_to_wire(360), 0)

    def test_weapon_sphere_hits_along_swept_segment(self):
        stage = motion_data.StageMotion(
            motion_index=14,
            motion_duration=1.0,
            direct_input_time=0.5,
            pre_input_time=0.1,
            input_limit_time=0.8,
            external_force=0.0,
            hit_window=motion_data.HitWindow(
                0.0,
                1.0,
                [
                    motion_data.HitSample(
                        0.5,
                        (-100.0, 0.0, 0.0),
                        (100.0, 0.0, 0.0),
                    )
                ],
            ),
        )
        view = player_view([monster(1, 0, 60)])
        victims = controller.resolve_swing_victims(view, stage, facing=0)
        self.assertEqual([victim.vid for victim in victims], [1])

    def test_finisher_predicted_push_displacement(self):
        stage = motion_data.load_motion_set(REPO_SHARE, race_index=0, weapon_subtype="sword").stage(3)
        victims = [controller.VictimActor(vid=1, x=560, y=500, owner_vid=9001, kind="monster", race=101)]
        elements = controller.compute_push_elements(victims, stage, 500, 500, 9001)
        self.assertEqual(len(elements), 1)
        vid, x, y = elements[0]
        self.assertEqual(vid, 1)
        # Force 17 with client friction -> 473.2 units along +x.
        self.assertEqual(x, 1033)
        self.assertEqual(y, 500)

    def test_huge_race_is_never_pushed(self):
        stage = motion_data.load_motion_set(REPO_SHARE, race_index=0, weapon_subtype="sword").stage(0)
        victim = controller.VictimActor(vid=1, x=600, y=300, owner_vid=9001, kind="monster", race=2493)
        self.assertEqual(controller.compute_push_elements([victim], stage, 500, 500, 9001), [])


if __name__ == "__main__":
    unittest.main()