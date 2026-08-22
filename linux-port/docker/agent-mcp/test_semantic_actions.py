import copy
import importlib.util
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

MODULE_PATH = Path(__file__).with_name("semantic_actions.py")
SPEC = importlib.util.spec_from_file_location("semantic_actions", MODULE_PATH)
semantic = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
sys.modules["semantic_actions"] = semantic
SPEC.loader.exec_module(semantic)
import navigation

AUTOHUNT_PATH = Path(__file__).with_name("autohunt.py")
AUTOHUNT_SPEC = importlib.util.spec_from_file_location("autohunt", AUTOHUNT_PATH)
autohunt = importlib.util.module_from_spec(AUTOHUNT_SPEC)
assert AUTOHUNT_SPEC.loader is not None
sys.modules["autohunt"] = autohunt
AUTOHUNT_SPEC.loader.exec_module(autohunt)


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class FakeDriver:
    def __init__(self, *, target_distance=100, crc_status="ready", pickup_mode="both", map_change_on_move=False, attack_mode="dead", player_dies_on_attack=False, drop_on_attack=False):
        self.calls = []
        self.crc_status = crc_status
        self.pickup_mode = pickup_mode
        self.map_change_on_move = map_change_on_move
        self.attack_mode = attack_mode
        self.player_dies_on_attack = player_dies_on_attack
        self.drop_on_attack = drop_on_attack
        self.view = {
            "ok": True,
            "phase": 5,
            "sequence": 1,
            "map_generation": 7,
            "map_identity": {"source": "client_map_resolver", "map_index": 1, "map_name": "test-map"},
            "player": {
                "name": "M2B1234ABCD",
                "vid": 9001,
                "race": 0,
                "x": 1000,
                "y": 1000,
                "z": 0,
                "hp": 770,
                "max_hp": 770,
                "sp": 300,
                "max_sp": 300,
                "gold": 100,
                "dead": False,
                "mount_vnum": 0,
            },
            "entities": [
                {
                    "vid": 77,
                    "race": 101,
                    "name": "wild_dog",
                    "kind": "monster",
                    "level": 1,
                    "x": 1000 + target_distance,
                    "y": 1000,
                    "z": 0,
                    "hp_percent": 100,
                    "dead": False,
                    "owner_vid": 9001,
                }
            ],
            "ground_items": [
                {"vid": 88, "vnum": 27001, "count": 1, "x": 1000, "y": 1000, "z": 0, "owner": "M2B1234ABCD"}
            ],
            "inventory": [
                {"slot": 0, "vnum": 27001, "count": 1},
                {"slot": 1, "vnum": 50053, "count": 1},
            ],
        }

    def observe(self):
        return copy.deepcopy(self.view)

    def attack_status(self):
        return {"ok": True, "attack_crc": {"status": self.crc_status}}

    def send_action(self, command, arguments):
        self.calls.append((command, list(arguments)))
        self.view["sequence"] += 1
        if command == "move_state":
            self.view["player"]["x"], self.view["player"]["y"] = arguments[2:4]
            if self.map_change_on_move:
                self.view["map_generation"] += 1
            # The fake keeps combat tests deterministic by letting an engaged
            # monster close to the modeled client position.
            for entity in self.view["entities"]:
                if entity.get("kind") == "monster":
                    entity["x"] = arguments[2] + 60
                    entity["y"] = arguments[3]
        elif command == "attack":
            # Legacy low-level packet encoder; only reachable by explicit tests.
            self._apply_hit(self.view["entities"][0])
        elif command == "combo_state":
            self.view["combo_index"] = arguments[0]
        elif command == "attack_victims":
            first_vid = arguments[0]
            target = next((entity for entity in self.view["entities"] if entity.get("vid") == first_vid), None)
            if target is not None:
                self._apply_hit(target)
        elif command == "sync_victims":
            self.view["sync_victims"] = list(arguments)
            for index in range(0, len(arguments), 3):
                vid, x, y = arguments[index:index + 3]
                target = next(
                    (entity for entity in self.view["entities"] if entity.get("vid") == vid),
                    None,
                )
                if target is not None:
                    target["x"] = x
                    target["y"] = y
        elif command == "revive":
            self.view["player"]["dead"] = False
            self.view["player"]["hp"] = 1
        elif command == "ride":
            current = self.view["player"]["mount_vnum"]
            self.view["player"]["mount_vnum"] = 0 if current else 20107
        elif command == "pickup":
            picked = next(
                (item for item in self.view["ground_items"] if item["vid"] == arguments[0]),
                None,
            )
            if self.pickup_mode in {"both", "disappear_only", "yang"}:
                self.view["ground_items"] = [
                    item for item in self.view["ground_items"] if item["vid"] != arguments[0]
                ]
            if self.pickup_mode in {"both", "inventory_only"} and picked is not None:
                inventory_item = next(
                    (item for item in self.view["inventory"] if item["vnum"] == picked["vnum"]),
                    None,
                )
                if inventory_item is None:
                    self.view["inventory"].append(
                        {
                            "slot": max(item["slot"] for item in self.view["inventory"]) + 1,
                            "vnum": picked["vnum"],
                            "count": picked["count"],
                        }
                    )
                else:
                    inventory_item["count"] += picked["count"]
            if self.pickup_mode == "yang":
                self.view["player"]["gold"] += 25
        elif command == "use_item":
            if arguments[0] == 1:
                self.view["entities"].append(
                    {
                        "vid": 78,
                        "race": 20107,
                        "name": "M2B1234ABCD's Horse",
                        "kind": "horse",
                        "level": 30,
                        "x": 1010,
                        "y": 1000,
                        "z": 0,
                        "distance": 10,
                        "dead": False,
                    }
                )
            else:
                self.view["inventory"][0]["count"] -= 1
                self.view["player"]["hp"] = 770
        return {"ok": True, "action": {"name": command, "sent": True}}

    def _apply_hit(self, entity):
        entity["hp_percent"] = 94
        if self.attack_mode == "dead":
            entity["dead"] = True
            entity["hp_percent"] = 0
        if self.player_dies_on_attack:
            self.view["player"]["dead"] = True
            self.view["player"]["hp"] = 0
        if self.drop_on_attack:
            self.view["ground_items"].append(
                {"vid": 89, "vnum": 27002, "count": 1, "x": 1000, "y": 1000, "z": 0, "owner": "M2B1234ABCD"}
            )


class StaticNavigation:
    def __init__(self):
        self.map = navigation.NavigationMap(
            map_index=1,
            name="test-map",
            origin_x=0,
            origin_y=0,
            cell_size=100,
            width=64,
            height=64,
            block_mask=1,
            cells=bytes(64 * 64),
            fingerprint="a" * 64,
            generation="b" * 64,
        )

    @property
    def available(self):
        return True

    @property
    def unavailable_reason(self):
        return ""

    def resolve_map(self, view):
        return self.map


TEST_NAVIGATION = StaticNavigation()


def make_layer(driver, **kwargs):
    return semantic.SemanticActionLayer(driver, navigation=TEST_NAVIGATION, **kwargs)


class SemanticActionTests(unittest.TestCase):
    def setUp(self):
        self.driver = FakeDriver()
        self.clock = FakeClock()
        self.layer = make_layer(self.driver, poll_interval=0.01, clock=self.clock, sleeper=self.clock.sleep)

    def test_move_waits_for_client_visible_position(self):
        result = self.layer.move_to({"x": 1150, "y": 1000}, tolerance=10, timeout=1)
        self.assertTrue(result["ok"])
        self.assertEqual(result["evidence"], "client_visible_collision_safe_position")
        commands = [call[0] for call in self.driver.calls]
        self.assertEqual(commands[0], "move_state")
        self.assertEqual(commands[-1], "stop")
        self.assertEqual(self.driver.calls[0][1][0:4], [1150, 1000, 1135, 1000])
        self.assertEqual(result["position"], {"x": 1150, "y": 1000, "z": 0})

    def test_move_rejects_client_visible_map_change(self):
        driver = FakeDriver(map_change_on_move=True)
        clock = FakeClock()
        layer = make_layer(driver, poll_interval=0.01, clock=clock, sleeper=clock.sleep)
        result = layer.move_to({"x": 1150, "y": 1000}, tolerance=10, timeout=1)
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "map_changed")

    def test_set_riding_waits_for_client_visible_mount(self):
        result = self.layer.set_riding(True, timeout=1)
        self.assertTrue(result["ok"])
        self.assertEqual(result["evidence"], "client_visible_mount")
        self.assertEqual(result["mount_vnum"], 20107)
        self.assertEqual(self.driver.calls, [("use_item", [1]), ("ride", [])])

    def test_set_riding_accepts_mount_packet_arriving_after_initial_view(self):
        class DelayedMountDriver(FakeDriver):
            def __init__(self):
                super().__init__()
                self.observations = 0

            def observe(self):
                self.observations += 1
                if self.observations == 2:
                    self.view["player"]["mount_vnum"] = 20107
                return super().observe()

        driver = DelayedMountDriver()
        clock = FakeClock()
        layer = make_layer(driver, poll_interval=0.01, clock=clock, sleeper=clock.sleep)
        result = layer.set_riding(True, timeout=1)
        self.assertTrue(result["ok"])
        self.assertEqual(result["evidence"], "client_visible_mount")
        self.assertEqual(result["mount_vnum"], 20107)
        self.assertEqual(driver.calls, [])

    def test_set_riding_is_idempotent(self):
        self.driver.view["player"]["mount_vnum"] = 20107
        result = self.layer.set_riding(True, timeout=1)
        self.assertTrue(result["ok"])
        self.assertEqual(result["reason"], "already_in_state")
        self.assertEqual(self.driver.calls, [])

    def test_attack_is_blocked_without_runtime_crc_and_emits_no_packet(self):
        self.driver.crc_status = "blocked"
        target = self.layer.visible_targets()[0].as_dict()
        result = self.layer.attack_once(target, timeout=1)
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "crc_unavailable")
        self.assertEqual(self.driver.calls, [])

    def test_attack_accepts_first_client_visible_hp_observation(self):
        driver = FakeDriver(attack_mode="damage")
        driver.view["entities"][0]["hp_percent"] = None
        clock = FakeClock()
        layer = make_layer(driver, poll_interval=0.01, clock=clock, sleeper=clock.sleep)
        target = layer.visible_targets()[0].as_dict()
        result = layer.attack_once(target, timeout=1)
        self.assertTrue(result["ok"])
        self.assertEqual(result["evidence"], "target_hp_changed")
        self.assertEqual(result["hp_percent"], 94)
        self.assertEqual(driver.calls, [("combo_state", [14, 18]), ("attack_victims", [77]), ("sync_victims", [77, 1203, 1000])])

    def test_revive_waits_for_client_visible_alive_state(self):
        self.driver.view["player"]["dead"] = True
        self.driver.view["player"]["hp"] = 0
        result = self.layer.revive(timeout=1)
        self.assertTrue(result["ok"])
        self.assertEqual(result["evidence"], "client_visible_alive")
        self.assertEqual(self.driver.calls, [("revive", [])])

    def test_stale_vid_is_rejected_after_actor_generation_changes(self):
        target = self.layer.visible_targets()[0].as_dict()
        self.driver.view["entities"] = []
        self.layer.observe()
        self.driver.view["entities"] = [
            {
                "vid": 77,
                "race": 101,
                "name": "wild_dog",
                "kind": "monster",
                "x": 1010,
                "y": 1000,
                "dead": False,
            }
        ]
        result = self.layer.attack_once(target, timeout=1)
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "target_replaced")
        self.assertEqual(self.driver.calls, [])

    def test_map_generation_invalidates_actor_and_item_handles(self):
        target = self.layer.visible_targets()[0]
        item = self.layer.visible_ground_items()[0]
        self.driver.view["map_generation"] += 1
        self.layer.observe()
        with self.assertRaises(semantic.ActionError):
            self.layer.targets.resolve(target, self.driver.view)
        with self.assertRaises(semantic.ActionError):
            self.layer.ground_items.resolve(item, self.driver.view)

    def test_attack_until_distinguishes_target_lost_from_target_dead(self):
        target = self.layer.visible_targets()[0].as_dict()
        self.driver.view["entities"] = []
        result = self.layer.attack_until(target, timeout=1)
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "target_lost")
        self.assertEqual(self.driver.calls, [])

    def test_target_lock_completes_full_combo_before_following_push(self):
        class FourHitDriver(FakeDriver):
            def __init__(self):
                super().__init__(target_distance=40, attack_mode="damage")
                self.hits = 0

            def _apply_hit(self, entity):
                self.hits += 1
                entity["hp_percent"] = max(0, 100 - self.hits * 25)
                if self.hits == 4:
                    entity["dead"] = True

        driver = FourHitDriver()
        clock = FakeClock()
        layer = make_layer(driver,
        poll_interval=0.01,
        clock=clock,
        sleeper=clock.sleep,)
        target = layer.visible_targets()[0].as_dict()
        result = layer.attack_until(target, {"max_attempts": 4}, timeout=10)
        self.assertTrue(result["ok"])
        motions = [
            arguments[0]
            for command, arguments in driver.calls
            if command == "combo_state"
        ]
        self.assertEqual(motions, [14, 15, 16, 17])
        self.assertEqual(result["combo_chains"], 1)
        self.assertEqual(result["follow_steps"], 0)

    def test_target_lock_repositions_after_full_chain_without_damage(self):
        class DelayedDamageDriver(FakeDriver):
            def __init__(self):
                super().__init__(target_distance=60, attack_mode="damage")
                self.view["entities"][0]["owner_vid"] = 0
                self.hits = 0

            def _apply_hit(self, entity):
                self.hits += 1
                if self.hits >= 5:
                    entity["hp_percent"] = 0
                    entity["dead"] = True

        driver = DelayedDamageDriver()
        clock = FakeClock()
        layer = make_layer(driver,
        poll_interval=0.01,
        clock=clock,
        sleeper=clock.sleep,)
        target = layer.visible_targets()[0].as_dict()
        result = layer.attack_until(target, {"max_attempts": 5}, timeout=10)
        self.assertTrue(result["ok"])
        motions = [
            arguments[0]
            for command, arguments in driver.calls
            if command == "combo_state"
        ]
        self.assertEqual(motions, [14, 15, 16, 17, 14])
        self.assertEqual(result["follow_steps"], 1)
        self.assertIn("move_state", [command for command, _ in driver.calls])

    def test_pickup_requires_ground_item_and_inventory_evidence(self):
        item = self.layer.visible_ground_items()[0].as_dict()
        result = self.layer.pickup(item, timeout=1)
        self.assertTrue(result["ok"])
        self.assertEqual(result["evidence"], "ground_item_and_inventory")
        self.assertEqual(self.driver.calls, [("pickup", [88])])

    def test_pickup_allows_ownerless_yang(self):
        driver = FakeDriver(pickup_mode="yang")
        driver.view["ground_items"][0]["vnum"] = 1
        driver.view["ground_items"][0]["owner"] = ""
        layer = make_layer(driver)
        item = layer.visible_ground_items()[0].as_dict()

        result = layer.pickup(item, timeout=1)

        self.assertTrue(result["ok"])
        self.assertEqual(result["evidence"], "ground_item_and_yang")

    def test_pickup_rejects_ownerless_normal_item(self):
        driver = FakeDriver()
        driver.view["ground_items"][0]["owner"] = ""
        layer = make_layer(driver)
        item = layer.visible_ground_items()[0].as_dict()

        result = layer.pickup(item, timeout=1)

        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "ownership_blocked")
        self.assertEqual(driver.calls, [])

    def test_pickup_approaches_distant_visible_item_before_packet(self):
        self.driver.view["ground_items"][0]["x"] = 1300
        item = self.layer.visible_ground_items()[0].as_dict()
        result = self.layer.pickup(item, timeout=1, max_detour_distance=400)
        self.assertTrue(result["ok"])
        self.assertEqual(result["evidence"], "ground_item_and_inventory")
        self.assertEqual(self.driver.calls[-1], ("pickup", [88]))
        self.assertEqual(self.driver.calls[0][0], "move_state")
        self.assertIn(("stop", []), self.driver.calls)

    def test_pickup_rejects_inventory_change_without_disappearance(self):
        driver = FakeDriver(pickup_mode="inventory_only")
        clock = FakeClock()
        layer = make_layer(driver, poll_interval=0.01, clock=clock, sleeper=clock.sleep)
        item = layer.visible_ground_items()[0].as_dict()
        result = layer.pickup(item, timeout=0.05)
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "inventory_update_timeout")

    def test_pickup_rejects_disappearance_without_inventory_or_yang(self):
        driver = FakeDriver(pickup_mode="disappear_only")
        clock = FakeClock()
        layer = make_layer(driver, poll_interval=0.01, clock=clock, sleeper=clock.sleep)
        item = layer.visible_ground_items()[0].as_dict()
        result = layer.pickup(item, timeout=0.05)
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "inventory_update_timeout")

    def test_pickup_accepts_disappearance_and_yang_increase(self):
        driver = FakeDriver(pickup_mode="yang")
        clock = FakeClock()
        layer = make_layer(driver, poll_interval=0.01, clock=clock, sleeper=clock.sleep)
        item = layer.visible_ground_items()[0].as_dict()
        result = layer.pickup(item, timeout=1)
        self.assertTrue(result["ok"])
        self.assertEqual(result["evidence"], "ground_item_and_yang")

    def test_pickup_reports_inventory_update_timeout(self):
        driver = FakeDriver(pickup_mode="none")
        clock = FakeClock()
        layer = make_layer(driver, poll_interval=0.01, clock=clock, sleeper=clock.sleep)
        item = layer.visible_ground_items()[0].as_dict()
        result = layer.pickup(item, timeout=0.05)
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "inventory_update_timeout")

    def test_use_item_waits_for_inventory_or_points_change(self):
        result = self.layer.use_item(0, timeout=1)
        self.assertTrue(result["ok"])
        self.assertEqual(result["evidence"], "client_inventory_or_points")
        self.assertEqual(self.driver.calls, [("use_item", [0])])

    def test_use_item_resolves_cell_keyed_client_view_without_slot(self):
        # Raw headless client rows carry window/cell (emit_item_record), not
        # "slot"; resolution must fall back to the cell column.
        self.driver.view["inventory"] = [
            {"window": "inventory", "cell": 0, "vnum": 27001, "count": 1},
            {"window": "inventory", "cell": 6, "vnum": 50053, "count": 1},
        ]
        result = self.layer.use_item(6, timeout=1)
        self.assertTrue(result["ok"])
        self.assertEqual(result["evidence"], "client_inventory_or_points")
        self.assertEqual(result["slot"], 6)
        self.assertEqual(self.driver.calls, [("use_item", [6])])

    def test_use_item_fails_closed_when_no_cell_matches(self):
        self.driver.view["inventory"] = [
            {"window": "inventory", "cell": 0, "vnum": 27001, "count": 1},
        ]
        result = self.layer.use_item(6, timeout=1)
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "item_unavailable")
        self.assertEqual(self.driver.calls, [])

    def test_use_item_rejects_ambiguous_cell_keyed_matches(self):
        self.driver.view["inventory"] = [
            {"window": "inventory", "cell": 6, "vnum": 27001, "count": 1},
            {"window": "inventory", "cell": 7, "vnum": 27001, "count": 1},
        ]
        result = self.layer.use_item(27001, timeout=1)
        self.assertEqual(self.driver.calls, [])

    def test_mutating_action_reports_session_busy(self):
        with self.layer.lease.hold("autohunt-job"):
            result = self.layer.move_to({"x": 1100, "y": 1000}, timeout=1)
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "session_busy")


class AutoHuntTests(unittest.TestCase):
    def config(self, **overrides):
        value = {
            "area": {"type": "circle", "map_index": 1, "center": {"x": 1000, "y": 1000}, "radius": 1000},
            "target": {"allowed_races": [101], "max_shape_distance": 900, "max_target_distance": 1200},
            "loot": {"enabled": False},
            "duration_seconds": 5,
            "max_kills": 1,
            "stop_conditions": {"no_target_seconds": 1, "poll_seconds": 0.05},
            "finish": {"send_stop": True, "return_to_anchor": False},
        }
        value.update(overrides)
        return autohunt.AutoHuntConfig.from_mapping(value)

    def test_autohunt_uses_injected_clock_for_no_target_bound(self):
        clock = FakeClock()
        driver = FakeDriver()
        driver.view["entities"] = []
        layer = make_layer(driver, clock=clock, sleeper=clock.sleep, poll_interval=0.25)
        config = self.config(max_kills=None, duration_seconds=10, stop_conditions={"no_target_seconds": 1, "poll_seconds": 0.25})
        result = autohunt.AutoHuntJob(layer, config, clock=clock, sleeper=clock.sleep).run()
        self.assertEqual(result["final_state"], "failed")
        self.assertEqual(result["stop_reason"], "no_target_timeout")
        self.assertGreaterEqual(clock.now, 1.0)
        self.assertLess(clock.now, 2.0)

    def test_autohunt_rejects_non_client_map_identity(self):
        clock = FakeClock()
        driver = FakeDriver()
        driver.view["map_identity"] = {"source": "database", "map_index": 1}
        layer = make_layer(driver, clock=clock, sleeper=clock.sleep)
        result = autohunt.AutoHuntJob(
            layer,
            self.config(),
            clock=clock,
            sleeper=clock.sleep,
        ).run()
        self.assertEqual(result["final_state"], "failed")
        self.assertEqual(result["stop_reason"], "map_identity_unavailable")

    def test_job_uses_target_locked_attack_and_stop_state_machine(self):
        driver = FakeDriver(target_distance=300)
        clock = FakeClock()
        layer = make_layer(driver, poll_interval=0.01, clock=clock, sleeper=clock.sleep)
        job = autohunt.AutoHuntJob(layer, self.config())
        result = job.run()
        self.assertEqual(result["final_state"], "completed")
        self.assertEqual(result["kills"], 1)
        command_names = [call[0] for call in driver.calls]
        self.assertEqual(command_names[0], "move_state")
        self.assertIn("select_target", command_names)
        self.assertIn("combo_state", command_names)
        self.assertIn("attack_victims", command_names)
        self.assertIn("sync_victims", command_names)
        self.assertEqual(command_names[-1], "stop")
        states = [transition["state"] for transition in result["transitions"]]
        self.assertIn("attacking", states)
        self.assertIn("stopping", states)
        self.assertEqual(
            [entry["action"] for entry in result["action_trace"]],
            ["attack_until", "stop"],
        )

    def test_finish_returns_to_distant_anchor_in_normal_movement_segments(self):
        driver = FakeDriver()
        driver.view["player"]["x"] = 5000
        clock = FakeClock()
        layer = make_layer(driver,
        max_move_distance=2500,
        poll_interval=0.01,
        clock=clock,
        sleeper=clock.sleep,)
        job = autohunt.AutoHuntJob(
            layer,
            self.config(finish={"send_stop": True, "return_to_anchor": True}),
            clock=clock,
            sleeper=clock.sleep,
        )
        job.anchor = semantic.Position(1000, 1000, 0)
        job._finish_actions(30)

        anchor_moves = [
            entry["result"]
            for entry in job.action_trace
            if entry["action"] == "move_to_anchor"
        ]
        self.assertGreaterEqual(len(anchor_moves), 2)
        self.assertTrue(all(result["ok"] for result in anchor_moves))
        self.assertEqual(job.action_errors, 0)
        self.assertLessEqual(
            semantic.Position.from_value(driver.view["player"]).distance_to(job.anchor),
            120,
        )

    def test_autohunt_finishes_spatial_pack_before_nearer_outsider(self):
        driver = FakeDriver()
        driver.view["entities"] = [
            {**driver.view["entities"][0], "vid": 77, "x": 1100},
            {**driver.view["entities"][0], "vid": 78, "x": 1850},
            {**driver.view["entities"][0], "vid": 79, "x": 200},
        ]
        layer = make_layer(driver)
        job = autohunt.AutoHuntJob(
            layer,
            self.config(
                area={
                    "type": "circle",
                    "map_index": 1,
                    "center": {"x": 1000, "y": 1000},
                    "radius": 2000,
                },
                target={
                    "allowed_races": [101],
                    "max_target_distance": 2000,
                },
            ),
        )
        first_view = layer.observe()
        self.assertEqual(job._select_candidate(first_view).vid, 77)
        driver.view["entities"][0]["dead"] = True
        driver.view["entities"][0]["hp_percent"] = 0
        second_view = layer.observe()
        self.assertEqual(job._select_candidate(second_view).vid, 78)

    def test_autohunt_soft_kill_limit_finishes_selected_pack(self):
        driver = FakeDriver()
        base = driver.view["entities"][0]
        pack_seed = {**base, "vid": 77, "x": 1100}
        pack_member = {**base, "vid": 78, "x": 1300}
        outsider = {**base, "vid": 79, "x": 200}
        driver.view["entities"] = [pack_seed, pack_member, outsider]
        clock = FakeClock()
        layer = make_layer(driver, clock=clock, sleeper=clock.sleep)
        result = autohunt.AutoHuntJob(
            layer,
            self.config(
                max_kills=1,
                area={
                    "type": "circle",
                    "map_index": 1,
                    "center": {"x": 1000, "y": 1000},
                    "radius": 2000,
                },
                target={
                    "allowed_races": [101],
                    "max_target_distance": 2000,
                },
            ),
            clock=clock,
            sleeper=clock.sleep,
        ).run()

        self.assertEqual(result["final_state"], "completed")
        self.assertEqual(result["kills"], 2)
        self.assertEqual(result["selected_targets"], 2)
        self.assertEqual(result["pack_targets_remaining"], 0)
        self.assertFalse(
            next(entity for entity in driver.view["entities"] if entity["vid"] == 79)["dead"]
        )

    def test_autohunt_waits_for_temporarily_missing_pack_member(self):
        driver = FakeDriver()
        base = driver.view["entities"][0]
        seed = {**base, "vid": 77, "x": 1100}
        member = {**base, "vid": 78, "x": 1800}
        outsider = {**base, "vid": 79, "x": 200}
        driver.view["entities"] = [seed, member, outsider]
        clock = FakeClock()
        layer = make_layer(driver, clock=clock, sleeper=clock.sleep)
        job = autohunt.AutoHuntJob(
            layer,
            self.config(
                area={
                    "type": "circle",
                    "map_index": 1,
                    "center": {"x": 1000, "y": 1000},
                    "radius": 2000,
                },
                target={
                    "allowed_races": [101],
                    "max_target_distance": 2000,
                },
            ),
            clock=clock,
            sleeper=clock.sleep,
        )
        self.assertEqual(job._select_candidate(layer.observe()).vid, 77)
        job._pack_vids.discard(77)
        driver.view["entities"] = [outsider]
        self.assertIsNone(job._select_candidate(layer.observe()))
        clock.sleep(2)
        self.assertIsNone(job._select_candidate(layer.observe()))
        driver.view["entities"] = [member, outsider]
        self.assertEqual(job._select_candidate(layer.observe()).vid, 78)

    def test_autohunt_approaches_distant_target_in_legal_move_segments(self):
        driver = FakeDriver(target_distance=3300)
        clock = FakeClock()
        layer = make_layer(driver,
        poll_interval=0.01,
        clock=clock,
        sleeper=clock.sleep,)
        config = self.config(
            area={
                "type": "circle",
                "map_index": 1,
                "center": {"x": 1000, "y": 1000},
                "radius": 5000,
            },
            target={
                "allowed_races": [101],
                "max_target_distance": 4000,
            },
            duration_seconds=20,
        )
        result = autohunt.AutoHuntJob(
            layer,
            config,
            clock=clock,
            sleeper=clock.sleep,
        ).run()
        self.assertEqual(result["final_state"], "completed")
        move_states = [call for call in driver.calls if call[0] == "move_state"]
        self.assertGreater(len(move_states), 1)
        self.assertTrue(
            all(
                abs(call[1][2] - 1000) <= layer.max_move_distance
                for call in move_states
            )
        )

    def test_combo_status_counts_every_swing_across_targets(self):
        driver = FakeDriver()
        layer = make_layer(driver)
        job = autohunt.AutoHuntJob(layer, self.config())
        result = {
            "combo": {"motion_index": 17, "victims_hit": [77, 78]},
            "combo_swings": 4,
            "combo_chains": 1,
            "multi_victim_swings": 2,
            "finisher_count": 1,
            "push_sync_count": 3,
        }
        job._merge_combo_result(result)
        job._merge_combo_result(result)
        self.assertEqual(job.combo_stages, 8)
        self.assertEqual(job.combo_chains, 2)
        self.assertEqual(job.multi_victim_swings, 4)
        self.assertEqual(job.finisher_count, 2)
        self.assertEqual(job.push_sync_count, 6)
        self.assertEqual(job.last_combo_motion_index, 17)
        self.assertEqual(job.last_victims_hit, [77, 78])

    def test_cancelled_job_stops_normally(self):
        driver = FakeDriver()
        driver.view["entities"] = []
        clock = FakeClock()
        layer = make_layer(driver, poll_interval=0.01, clock=clock, sleeper=clock.sleep)
        job = autohunt.AutoHuntJob(layer, self.config(max_kills=None))
        job.cancel()
        result = job.run()
        self.assertEqual(result["final_state"], "cancelled")
        self.assertIn(("stop", []), driver.calls)

    def test_autohunt_checks_player_death_after_target_death(self):
        driver = FakeDriver(player_dies_on_attack=True)
        clock = FakeClock()
        layer = make_layer(driver, poll_interval=0.01, clock=clock, sleeper=clock.sleep)
        result = autohunt.AutoHuntJob(layer, self.config()).run()
        self.assertEqual(result["final_state"], "failed")
        self.assertEqual(result["stop_reason"], "player_dead")
        self.assertEqual(result["kills"], 0)
        self.assertIn(("stop", []), driver.calls)

    def test_autohunt_loots_from_fresh_post_combat_view(self):
        driver = FakeDriver(drop_on_attack=True)
        driver.view["ground_items"] = []
        clock = FakeClock()
        layer = make_layer(driver, poll_interval=0.01, clock=clock, sleeper=clock.sleep)
        config = self.config(loot={"enabled": True, "ownership_only": True})
        result = autohunt.AutoHuntJob(layer, config).run()
        self.assertEqual(result["final_state"], "completed")
        self.assertEqual(result["kills"], 1)
        self.assertEqual(result["pickups"], 1)
        self.assertIn(("pickup", [89]), driver.calls)
        self.assertEqual(result["visible_eligible_drops"], 1)
        self.assertEqual(result["pickup_attempts"], 1)
        self.assertEqual(result["pickup_successes"], 1)
        self.assertEqual(result["skipped_unowned_items"], 0)
        self.assertEqual(result["skipped_unreachable_items"], 0)
        self.assertEqual(result["stale_disappeared_items"], 0)
        self.assertEqual(result["inventory_pressure_skips"], 0)

    def test_autohunt_waits_for_delayed_owned_drop_publication(self):
        driver = FakeDriver()
        driver.view["ground_items"] = [
            {
                "vid": 88,
                "vnum": 1,
                "count": 2,
                "x": 3000,
                "y": 1000,
                "z": 0,
                "owner": "",
            }
        ]
        clock = FakeClock()
        layer = make_layer(driver, poll_interval=0.01, clock=clock, sleeper=clock.sleep)
        original_observe = layer.observe
        published = False

        def delayed_observe():
            nonlocal published
            if clock.now >= 1.0 and not published:
                driver.view["ground_items"].append(
                    {
                        "vid": 89,
                        "vnum": 27002,
                        "count": 1,
                        "x": 1000,
                        "y": 1000,
                        "z": 0,
                        "owner": "M2B1234ABCD",
                    }
                )
                published = True
            return original_observe()

        layer.observe = delayed_observe
        job = autohunt.AutoHuntJob(
            layer,
            self.config(loot={"enabled": True, "ownership_only": True}),
            clock=clock,
            sleeper=clock.sleep,
        )
        view = layer.observe()
        target = job._select_candidate(view)
        self.assertIsNotNone(target)

        job._loot(view, target, 30)

        self.assertGreaterEqual(clock.now, autohunt.DROP_PUBLICATION_SECONDS)
        self.assertEqual(job.visible_eligible_drops, 1)
        self.assertEqual(job.pickup_successes, 1)
        self.assertNotIn(("pickup", [88]), driver.calls)
        self.assertIn(("pickup", [89]), driver.calls)

    def test_autohunt_does_not_claim_unowned_drop_with_empty_owner(self):
        driver = FakeDriver()
        driver.view["ground_items"][0]["owner"] = ""
        clock = FakeClock()
        layer = make_layer(driver)
        job = autohunt.AutoHuntJob(
            layer,
            self.config(loot={"enabled": True, "ownership_only": True}),
            clock=clock,
            sleeper=clock.sleep,
        )
        view = layer.observe()
        target = job._select_candidate(view)
        self.assertIsNotNone(target)

        job._loot(view, target, 30)

        self.assertEqual(job.skipped_unowned_items, 1)
        self.assertEqual(job.pickup_attempts, 0)

    def test_autohunt_picks_ownerless_yang(self):
        driver = FakeDriver(pickup_mode="yang")
        driver.view["ground_items"][0]["vnum"] = 1
        driver.view["ground_items"][0]["owner"] = ""
        clock = FakeClock()
        layer = make_layer(driver)
        job = autohunt.AutoHuntJob(
            layer,
            self.config(loot={"enabled": True, "ownership_only": True}),
            clock=clock,
            sleeper=clock.sleep,
        )
        view = layer.observe()
        target = job._select_candidate(view)
        self.assertIsNotNone(target)

        job._loot(view, target, 30)

        self.assertEqual(job.pickup_attempts, 1)
        self.assertEqual(job.pickup_successes, 1)
        self.assertIn(("pickup", [88]), driver.calls)

    def test_autohunt_counts_unowned_loot_without_dispatch(self):
        driver = FakeDriver()
        driver.view["ground_items"][0]["owner"] = "OtherPlayer"
        clock = FakeClock()
        layer = make_layer(driver)
        job = autohunt.AutoHuntJob(
            layer,
            self.config(loot={"enabled": True, "ownership_only": True}),
            clock=clock,
            sleeper=clock.sleep,
        )
        view = layer.observe()
        target = job._select_candidate(view)
        self.assertIsNotNone(target)
        job._loot(view, target, 30)
        self.assertEqual(job.visible_eligible_drops, 1)
        self.assertEqual(job.skipped_unowned_items, 1)
        self.assertEqual(job.pickup_attempts, 0)

    def test_autohunt_protects_the_last_inventory_slot(self):
        driver = FakeDriver()
        driver.view["inventory"] = [
            {"slot": slot, "vnum": 10000 + slot, "count": 1}
            for slot in range(90)
        ]
        clock = FakeClock()
        layer = make_layer(driver)
        job = autohunt.AutoHuntJob(
            layer,
            self.config(loot={"enabled": True, "ownership_only": True}),
            clock=clock,
            sleeper=clock.sleep,
        )
        view = layer.observe()
        target = job._select_candidate(view)
        self.assertIsNotNone(target)
        job._loot(view, target, 30)
        self.assertEqual(job.inventory_pressure_skips, 1)
        self.assertEqual(job.pickup_attempts, 0)

    def test_autohunt_counts_collision_unreachable_loot(self):
        driver = FakeDriver()
        clock = FakeClock()
        layer = make_layer(driver)
        layer.pickup = lambda *args, **kwargs: {
            "ok": False,
            "action": "pickup",
            "reason": "destination_blocked",
        }
        job = autohunt.AutoHuntJob(
            layer,
            self.config(loot={"enabled": True, "ownership_only": True}),
            clock=clock,
            sleeper=clock.sleep,
        )
        view = layer.observe()
        target = job._select_candidate(view)
        self.assertIsNotNone(target)
        job._loot(view, target, 30)
        self.assertEqual(job.pickup_attempts, 1)
        self.assertEqual(job.pickup_successes, 0)
        self.assertEqual(job.skipped_unreachable_items, 1)

    def test_autohunt_fails_when_client_reports_map_change(self):
        driver = FakeDriver(target_distance=300, map_change_on_move=True)
        clock = FakeClock()
        layer = make_layer(driver, poll_interval=0.01, clock=clock, sleeper=clock.sleep)
        result = autohunt.AutoHuntJob(layer, self.config(max_kills=1)).run()
        self.assertEqual(result["final_state"], "failed")
        self.assertEqual(result["stop_reason"], "map_changed")

    def test_config_rejects_unbounded_duration_and_invalid_loot_overlap(self):
        with self.assertRaises(semantic.ActionError):
            self.config(duration_seconds=601)
        with self.assertRaises(semantic.ActionError):
            self.config(loot={"enabled": True, "allowed_item_vnums": [1], "excluded_item_vnums": [1]})
        with self.assertRaises(semantic.ActionError):
            self.config(unsupported=True)
        with self.assertRaises(semantic.ActionError):
            self.config(loot={"enabled": 1})
        with self.assertRaises(semantic.ActionError):
            self.config(target={"allowed_races": [101], "allowed_race_vnums": [101]})

    def test_autohunt_cannot_reach_the_legacy_direct_attack_packet(self):
        """Regression: AutoHunt combat must flow through the combo controller.

        The old one-packet ``attack`` primitive must never appear in the
        semantic layer or AutoHunt call sequence; every hit travels as a
        combo-state packet plus per-victim attack packets.
        """
        driver = FakeDriver()
        clock = FakeClock()
        layer = make_layer(driver, poll_interval=0.01, clock=clock, sleeper=clock.sleep)
        # Give the job a cluster so a swing emits packets for several victims.
        driver.view["entities"] = [
            {"vid": 77, "race": 101, "name": "wild_dog", "kind": "monster", "level": 1,
             "x": 1100, "y": 1000, "z": 0, "hp_percent": 100, "dead": False, "owner_vid": 9001},
            {"vid": 78, "race": 101, "name": "wild_dog", "kind": "monster", "level": 1,
             "x": 1150, "y": 1030, "z": 0, "hp_percent": 100, "dead": False, "owner_vid": 9001},
        ]
        config = self.config(target={"allowed_races": [101], "max_shape_distance": 900, "max_target_distance": 1200},
                             loot={"enabled": False})
        job = autohunt.AutoHuntJob(layer, config, clock=clock, sleeper=clock.sleep)
        result = job.run()
        self.assertEqual(result["final_state"], "completed")
        command_names = [call[0] for call in driver.calls]
        self.assertNotIn("attack", command_names)
        self.assertIn("combo_state", command_names)
        self.assertIn("attack_victims", command_names)
        attack_batches = [call for call in driver.calls if call[0] == "attack_victims"]
        self.assertGreaterEqual(len(attack_batches), 1)


class AutoHuntBoundTests(unittest.TestCase):
    def config(self, **overrides):
        value = {
            "area": {"type": "circle", "map_index": 1, "center": {"x": 1000, "y": 1000}, "radius": 1000},
            "target": {"allowed_races": [101], "max_shape_distance": 900, "max_target_distance": 1200},
            "loot": {"enabled": False},
            "duration_seconds": 5,
            "max_kills": 1,
            "stop_conditions": {"no_target_seconds": 1, "poll_seconds": 0.05},
            "finish": {"send_stop": True, "return_to_anchor": False},
        }
        value.update(overrides)
        return autohunt.AutoHuntConfig.from_mapping(value)

    def test_action_trace_is_bounded_with_fifo_eviction(self):
        driver = FakeDriver()
        clock = FakeClock()
        layer = make_layer(driver, clock=clock, sleeper=clock.sleep)
        job = autohunt.AutoHuntJob(layer, self.config())
        self.assertEqual(job.action_trace.maxlen, autohunt.MAX_JOB_ACTION_TRACE)
        for index in range(700):
            job._record_action_result(f"act-{index}", {"ok": True})

    def test_run_result_histories_stay_within_declared_bounds(self):
        driver = FakeDriver(target_distance=300)
        clock = FakeClock()
        layer = make_layer(driver, poll_interval=0.01, clock=clock, sleeper=clock.sleep)
        job = autohunt.AutoHuntJob(layer, self.config(), clock=clock, sleeper=clock.sleep)
        result = job.run()
        self.assertEqual(result["final_state"], "completed")
        self.assertEqual(job.transitions.maxlen, autohunt.MAX_JOB_TRANSITIONS)
        self.assertEqual(job.action_trace.maxlen, autohunt.MAX_JOB_ACTION_TRACE)
        self.assertLessEqual(len(result["transitions"]), autohunt.MAX_JOB_TRANSITIONS)
        self.assertLessEqual(len(result["action_trace"]), autohunt.MAX_JOB_ACTION_TRACE)

    def test_controller_runs_one_job_and_reports_session_busy(self):
        release = threading.Event()

        class HeldJob:
            def __init__(self, layer, config):
                self.job_id = "job-held"
                self.state = autohunt.AutoHuntState.SEEKING
                self.release = release

            def cancel(self):
                self.state = autohunt.AutoHuntState.CANCELLED
                release.set()
                return True

            def status(self):
                return {"state": self.state.value, "kills": 0}

            def run(self):
                self.release.wait(5)

        driver = FakeDriver()
        clock = FakeClock()
        layer = make_layer(driver, clock=clock, sleeper=clock.sleep)
        controller = autohunt.AutoHuntController(layer)
        with mock.patch.object(autohunt, "AutoHuntJob", HeldJob):
            first = controller.start(self.config())
            self.assertTrue(first["ok"])
            with self.assertRaises(semantic.ActionError) as caught:
                controller.start(self.config())
            self.assertEqual(caught.exception.code, "session_busy")
            cancelled = controller.cancel(first["job_id"])
            self.assertTrue(cancelled["cancelled"])
            controller.wait(first["job_id"], timeout=2)
            second = controller.start(self.config())
            self.assertNotEqual(second["job_id"], first["job_id"])
            controller.cancel(second["job_id"])
            controller.wait(second["job_id"], timeout=2)

    def test_retained_job_history_evicts_oldest_terminal_job(self):
        class DoneJob:
            serial = 0

            def __init__(self, layer, config):
                DoneJob.serial += 1
                self.job_id = f"job-{DoneJob.serial}"
                self.state = autohunt.AutoHuntState.SEEKING

            def cancel(self):
                self.state = autohunt.AutoHuntState.CANCELLED
                return True

            def status(self):
                return {"state": self.state.value, "kills": 0}

            def run(self):
                self.state = autohunt.AutoHuntState.COMPLETED

        driver = FakeDriver()
        clock = FakeClock()
        layer = make_layer(driver, clock=clock, sleeper=clock.sleep)
        controller = autohunt.AutoHuntController(layer)
        with mock.patch.object(autohunt, "AutoHuntJob", DoneJob):
            started = []
            for _ in range(autohunt.MAX_RETAINED_JOBS + 1):
                started.append(controller.start(self.config())["job_id"])
                controller.wait(started[-1], timeout=2)
            self.assertLessEqual(len(controller._jobs), autohunt.MAX_RETAINED_JOBS)
            self.assertNotIn(started[0], controller._jobs)
            self.assertIn(started[-1], controller._jobs)

    def test_cancel_without_any_job_reports_no_active_job(self):
        controller = autohunt.AutoHuntController(make_layer(FakeDriver()))
        result = controller.cancel()
        self.assertEqual(result, {"ok": True, "cancelled": False, "reason": "no_active_job"})
        with self.assertRaises(semantic.ActionError) as caught:
            controller.status("job-missing")
        self.assertEqual(caught.exception.code, "job_not_found")


if __name__ == "__main__":
    unittest.main()
