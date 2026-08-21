"""Deterministic tests for the AutoHunt recovery integration.

Every scenario runs against synthetic client-visible views, the existing
fixture layer, and a scripted recovery executor stub, so no live client,
static knowledge artifact, or wall clock participates.  The real
``RecoveryExecutor`` is exercised separately for the default fail-closed
wiring; consumable selection semantics are owned by ``test_recovery.py``.
"""

import copy
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import navigation
import semantic_actions as semantic
import autohunt
from recovery import SUCCESS_REASONS


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class FakeDriver:
    """Fixture driver mirroring test_semantic_actions.FakeDriver with
    recovery-specific extensions: a one-shot mid-attack resource drain."""

    def __init__(self, *, target_distance=100, pickup_mode="both", attack_mode="dead", drop_on_attack=False):
        self.calls = []
        self.pickup_mode = pickup_mode
        self.attack_mode = attack_mode
        self.drop_on_attack = drop_on_attack
        self.midattack_drain = False
        self.drain_armed = False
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
        return {"ok": True, "attack_crc": {"status": "ready"}}

    def send_action(self, command, arguments):
        self.calls.append((command, list(arguments)))
        self.view["sequence"] += 1
        if command == "move_state":
            self.view["player"]["x"], self.view["player"]["y"] = arguments[2:4]
            for entity in self.view["entities"]:
                if entity.get("kind") == "monster":
                    entity["x"] = arguments[2] + 60
                    entity["y"] = arguments[3]
        elif command == "combo_state":
            self.view["combo_index"] = arguments[0]
        elif command == "attack_victims":
            target = next((entity for entity in self.view["entities"] if entity.get("vid") == arguments[0]), None)
            if target is not None:
                self._apply_hit(target)
        elif command == "sync_victims":
            for index in range(0, len(arguments), 3):
                vid, x, y = arguments[index:index + 3]
                target = next((entity for entity in self.view["entities"] if entity.get("vid") == vid), None)
                if target is not None:
                    target["x"] = x
                    target["y"] = y
        elif command == "revive":
            self.view["player"]["dead"] = False
            self.view["player"]["hp"] = 1
        elif command == "pickup":
            picked = next((item for item in self.view["ground_items"] if item["vid"] == arguments[0]), None)
            if self.pickup_mode in {"both", "disappear_only"}:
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
                        {"slot": max(item["slot"] for item in self.view["inventory"]) + 1, "vnum": picked["vnum"], "count": picked["count"]}
                    )
                else:
                    inventory_item["count"] += picked["count"]
        elif command == "use_item":
            self.view["inventory"][0]["count"] -= 1
            self.view["player"]["hp"] = self.view["player"]["max_hp"]
        return {"ok": True, "action": {"name": command, "sent": True}}

    def _apply_hit(self, entity):
        entity["hp_percent"] = 94
        if self.midattack_drain and self.drain_armed:
            self.drain_armed = False
            self.view["player"]["hp"] = int(self.view["player"]["max_hp"] * 0.3)
            return
        if self.attack_mode == "dead":
            entity["dead"] = True
            entity["hp_percent"] = 0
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


def make_layer(driver, clock, **kwargs):
    return semantic.SemanticActionLayer(
        driver,
        navigation=TEST_NAVIGATION,
        poll_interval=0.01,
        clock=clock,
        sleeper=clock.sleep,
        **kwargs,
    )


def recovery_result(reason, **overrides):
    """One bounded executor result shaped exactly like RecoveryExecutor output."""
    result = {
        "schema_version": 1,
        "ok": reason in SUCCESS_REASONS,
        "terminal_reason": reason,
        "owner": "autohunt-test",
        "uses": 0,
        "revive_attempts": 0,
        "observations": 1,
        "no_progress_streak": 0,
        "elapsed_seconds": 0.01,
        "session_generation": 0,
        "map_generation": 7,
        "view_revision_first": 1,
        "view_revision_last": 4,
        "resources_targeted": [],
        "transitions": [{"event": "run_started"}],
        "transitions_truncated": False,
        "evidence": [],
        "evidence_truncated": False,
        "detail": {"last_action_reason": None, "knowledge_error": None, "malformed_knowledge_records": 0},
    }
    result.update(overrides)
    return result


class ScriptedRecoveryExecutor:
    """Stub executor popping scripted terminal reasons per call.

    ``effect(index, call)`` mutates the fixture driver to emulate the
    client-visible consequence of a successful recovery run.
    """

    def __init__(self, script, effect=None):
        self.script = list(script)
        self.effect = effect or (lambda index, call: None)
        self.calls = []

    def run(self, config, owner, *, cancel=None, deadline=None):
        call = {"config": config, "owner": owner, "cancel": cancel, "deadline": deadline}
        index = len(self.calls)
        self.calls.append(call)
        self.effect(index, call)
        entry = self.script[index] if index < len(self.script) else self.script[-1]
        if isinstance(entry, str):
            return recovery_result(entry)
        return dict(entry)


def config_value(**overrides):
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
    return value


def make_job(driver, overrides=None, executor=None, clock=None):
    clock = clock or FakeClock()
    layer = make_layer(driver, clock)
    parsed = autohunt.AutoHuntConfig.from_mapping(config_value(**(overrides or {})))
    job = autohunt.AutoHuntJob(layer, parsed, clock=clock, sleeper=clock.sleep, recovery_executor=executor)
    return job, clock


class RecoveryConfigTests(unittest.TestCase):
    def test_recovery_block_parses_validated_config(self):
        parsed = autohunt.AutoHuntConfig.from_mapping(config_value(recovery={"hp_trigger_percent": 50}))
        self.assertIsInstance(parsed.recovery, autohunt.RecoveryConfig)
        self.assertEqual(parsed.recovery.hp_trigger_percent, 50)
        self.assertEqual(parsed.as_dict()["recovery"]["hp_trigger_percent"], 50)

    def test_legacy_config_has_none_recovery_and_roundtrips(self):
        parsed = autohunt.AutoHuntConfig.from_mapping(config_value())
        self.assertIsNone(parsed.recovery)
        self.assertIsNone(parsed.as_dict()["recovery"])
        self.assertNotIn("cooldown_seconds", parsed.as_dict()["recovery"] or {})

    def test_invalid_recovery_block_is_rejected_as_invalid_config(self):
        with self.assertRaises(semantic.ActionError) as caught:
            autohunt.AutoHuntConfig.from_mapping(config_value(recovery={"hp_trigger_percent": 101}))
        self.assertEqual(caught.exception.code, "invalid_config")
        with self.assertRaises(semantic.ActionError):
            autohunt.AutoHuntConfig.from_mapping(config_value(recovery="potions"))
        with self.assertRaises(semantic.ActionError):
            autohunt.AutoHuntConfig.from_mapping(config_value(recovery={"hp_trigger_percent": 50, "unknown": 1}))

    def test_job_builds_default_executor_from_config(self):
        driver = FakeDriver()
        job, _ = make_job(driver, {"recovery": {"hp_trigger_percent": 50}})
        self.assertIsNotNone(job.recovery_executor)
        self.assertIsNone(job.recovery_executor._revive)
        self.assertIsNone(job.recovery_executor._knowledge)

    def test_allow_revive_builds_revive_protocol(self):
        driver = FakeDriver()
        job, _ = make_job(driver, {"recovery": {"hp_trigger_percent": 50, "allow_revive": True}})
        self.assertIsNotNone(job.recovery_executor._revive)

    def test_disabled_recovery_overrides_injected_executor(self):
        driver = FakeDriver()
        job, _ = make_job(driver, {}, executor=ScriptedRecoveryExecutor(["not_triggered"]))
        self.assertIsNone(job.recovery_executor)

    def test_controller_start_injects_executor_into_job(self):
        clock = FakeClock()
        driver = FakeDriver()
        layer = make_layer(driver, clock)
        controller = autohunt.AutoHuntController(layer)
        stub = ScriptedRecoveryExecutor(["not_triggered"])
        started = controller.start(config_value(recovery={"hp_trigger_percent": 50}), recovery_executor=stub)
        controller.wait(started["job_id"], timeout=5.0)
        self.assertIs(controller._jobs[started["job_id"]].recovery_executor, stub)
        legacy = controller.start(config_value())
        controller.wait(legacy["job_id"], timeout=5.0)
        self.assertIsNone(controller._jobs[legacy["job_id"]].recovery_executor)


class RecoveryBoundaryTests(unittest.TestCase):
    def test_no_trigger_skips_recovery_and_matches_legacy_outcome(self):
        stub = ScriptedRecoveryExecutor(["not_triggered"])
        job, _ = make_job(FakeDriver(), {"recovery": {"hp_trigger_percent": 50}}, executor=stub)
        result = job.run()
        self.assertEqual(result["final_state"], "completed")
        self.assertEqual(result["kills"], 1)
        self.assertEqual(stub.calls, [])
        self.assertEqual(result["recovery"]["attempts"], 0)

    def test_legacy_job_has_no_recovery_key_anywhere(self):
        job, _ = make_job(FakeDriver())
        result = job.run()
        self.assertEqual(result["final_state"], "completed")
        self.assertNotIn("recovery", result)
        self.assertNotIn("recovery", job.status())

    def test_pre_attack_recovery_restores_resource_and_rescans(self):
        driver = FakeDriver()
        driver.view["player"]["hp"] = 300

        def restore(index, call):
            if index == 0:
                driver.view["player"]["hp"] = 770

        stub = ScriptedRecoveryExecutor([recovery_result("resources_restored", uses=1, resources_targeted=["hp"])], restore)
        job, clock = make_job(driver, {"recovery": {"hp_trigger_percent": 50}}, executor=stub)
        result = job.run()
        self.assertEqual(result["final_state"], "completed")
        self.assertEqual(result["kills"], 1)
        self.assertEqual(len(stub.calls), 1)
        self.assertTrue(stub.calls[0]["owner"].startswith("autohunt-"))
        self.assertEqual(stub.calls[0]["owner"], result["job_id"])
        self.assertAlmostEqual(stub.calls[0]["deadline"], 5.0)
        self.assertTrue(callable(stub.calls[0]["cancel"]))
        summary = result["recovery"]
        self.assertEqual(summary["attempts"], 1)
        self.assertEqual(summary["successes"], 1)
        self.assertEqual(summary["item_uses"], 1)
        self.assertEqual(summary["last_terminal_reason"], "resources_restored")
        self.assertEqual(summary["history"][0]["trigger"], "pre_attack")

    def test_sp_trigger_targets_sp_resources(self):
        driver = FakeDriver()
        driver.view["player"]["sp"] = 100

        def restore(index, call):
            if index == 0:
                driver.view["player"]["sp"] = 300

        stub = ScriptedRecoveryExecutor([recovery_result("resources_restored", uses=1, resources_targeted=["sp"])], restore)
        job, _ = make_job(driver, {"recovery": {"sp_trigger_percent": 50}}, executor=stub)
        result = job.run()
        self.assertEqual(result["final_state"], "completed")
        self.assertEqual(result["recovery"]["history"][0]["resources_targeted"], ["sp"])

    def test_threshold_crossed_during_swing_recovers_then_resumes_kill(self):
        driver = FakeDriver(target_distance=60)
        driver.midattack_drain = True
        driver.drain_armed = True

        def restore(index, call):
            driver.view["player"]["hp"] = 770

        stub = ScriptedRecoveryExecutor([recovery_result("resources_restored", uses=1)], restore)
        job, _ = make_job(
            driver,
            {
                "stop_conditions": {"no_target_seconds": 1, "poll_seconds": 0.05, "hp_below_percent": 50},
                "recovery": {"hp_trigger_percent": 50},
            },
            executor=stub,
        )
        result = job.run()
        self.assertEqual(result["final_state"], "completed")
        self.assertEqual(result["kills"], 1)
        self.assertEqual(len(stub.calls), 1)
        self.assertEqual(result["recovery"]["history"][0]["trigger"], "attack_hp_threshold")

    def test_post_combat_threshold_keeps_verified_kill_and_loots(self):
        driver = FakeDriver(drop_on_attack=True)
        driver.view["ground_items"] = []
        driver.midattack_drain = True
        driver.drain_armed = True

        def restore(index, call):
            driver.view["player"]["hp"] = 770

        stub = ScriptedRecoveryExecutor([recovery_result("resources_restored", uses=1)], restore)
        job, _ = make_job(
            driver,
            {"loot": {"enabled": True, "ownership_only": True}, "recovery": {"hp_trigger_percent": 50}},
            executor=stub,
        )
        result = job.run()
        self.assertEqual(result["final_state"], "completed")
        self.assertEqual(result["kills"], 1)
        self.assertEqual(result["pickups"], 1)
        self.assertEqual(len(stub.calls), 1)
        self.assertEqual(result["recovery"]["history"][0]["trigger"], "post_combat")

    def test_boundary_equality_triggers_and_above_does_not(self):
        stub = ScriptedRecoveryExecutor(["not_triggered"])
        job, _ = make_job(FakeDriver(), {"recovery": {"hp_trigger_percent": 50}}, executor=stub)
        self.assertTrue(job._recovery_decision({"player": {"hp": 50, "max_hp": 100}}, 999.0, "probe"))
        self.assertEqual(len(stub.calls), 1)
        self.assertFalse(job._recovery_decision({"player": {"hp": 51, "max_hp": 100}}, 999.0, "probe"))
        self.assertEqual(len(stub.calls), 1)
        self.assertTrue(job._recovery_decision({"player": {"dead": True, "hp": 0, "max_hp": 100}}, 999.0, "probe"))
        self.assertEqual(len(stub.calls), 2)


class RecoveryTerminalMappingTests(unittest.TestCase):
    def _crossing_job(self, script, effect=None):
        driver = FakeDriver(target_distance=60)
        driver.midattack_drain = True
        driver.drain_armed = True
        return make_job(driver, {"recovery": {"hp_trigger_percent": 50}}, executor=ScriptedRecoveryExecutor(script, effect))

    def test_failed_terminals_map_to_stable_stop_codes(self):
        cases = [
            ("no_suitable_item", "recovery_item_unavailable"),
            ("reserve_floor", "recovery_item_unavailable"),
            ("knowledge_unavailable", "recovery_item_unavailable"),
            ("no_progress", "recovery_no_progress"),
            ("max_uses_reached", "recovery_exhausted"),
            ("action_failed", "recovery_exhausted"),
            ("time_budget_exhausted", "recovery_timeout"),
            ("session_changed", "recovery_session_changed"),
            ("map_changed", "map_changed"),
            ("observation_invalid", "session_invalid"),
            ("observation_failed", "session_invalid"),
            ("revive_failed", "revive_failed"),
        ]
        for terminal, expected_code in cases:
            with self.subTest(terminal=terminal):
                job, _ = self._crossing_job([terminal])
                result = job.run()
                self.assertEqual(result["final_state"], "failed")
                self.assertEqual(result["stop_reason"], expected_code)
                self.assertEqual(result["kills"], 0)
                self.assertEqual(result["recovery"]["failures"], 1)

    def test_cancellation_inside_recovery_yields_cancelled_state(self):
        driver = FakeDriver(target_distance=60)
        driver.midattack_drain = True
        driver.drain_armed = True
        holder = {}

        def set_token(index, call):
            holder["job"]._cancel_event.set()

        stub = ScriptedRecoveryExecutor(["cancelled"], set_token)
        job, _ = make_job(driver, {"recovery": {"hp_trigger_percent": 50}}, executor=stub)
        holder["job"] = job
        result = job.run()
        self.assertEqual(result["final_state"], "cancelled")
        self.assertEqual(result["stop_reason"], "cancelled")

    def test_loot_phase_death_is_recovered_by_revive(self):
        driver = FakeDriver(drop_on_attack=True)
        driver.view["ground_items"] = []
        flipped = {"done": False}

        def revive_effect(index, call):
            driver.view["player"]["dead"] = False
            driver.view["player"]["hp"] = 400

        stub = ScriptedRecoveryExecutor([recovery_result("revived", revive_attempts=1, uses=0)], revive_effect)
        job, _ = make_job(
            driver,
            {"loot": {"enabled": True, "ownership_only": True}, "recovery": {"hp_trigger_percent": 50}},
            executor=stub,
        )
        original_observe = job.layer.observe
        state = {"seen": 0}

        def observing():
            view = original_observe()
            if any(item.get("vid") == 89 for item in view.get("ground_items", [])):
                state["seen"] += 1
                if state["seen"] >= 2 and not flipped["done"]:
                    flipped["done"] = True
                    driver.view["player"]["dead"] = True
                    driver.view["player"]["hp"] = 0
            return view

        job.layer.observe = observing
        result = job.run()
        self.assertEqual(result["final_state"], "completed")
        self.assertEqual(result["kills"], 1)
        self.assertEqual(result["pickups"], 1)
        self.assertEqual(result["recovery"]["attempts"], 1)
        self.assertEqual(result["recovery"]["successes"], 1)
        self.assertEqual(result["recovery"]["last_terminal_reason"], "revived")
        self.assertEqual(result["recovery"]["history"][0]["trigger"], "loot_observation")

    def test_loot_phase_death_without_revive_permission_stops_player_dead(self):
        driver = FakeDriver(drop_on_attack=True)
        flipped = {"done": False}
        stub = ScriptedRecoveryExecutor(["player_dead"])
        job, _ = make_job(
            driver,
            {"loot": {"enabled": True, "ownership_only": True}, "recovery": {"hp_trigger_percent": 50}},
            executor=stub,
        )
        original_observe = job.layer.observe
        state = {"seen": 0}

        def observing():
            view = original_observe()
            if any(item.get("vid") == 89 for item in view.get("ground_items", [])):
                state["seen"] += 1
                if state["seen"] >= 2 and not flipped["done"]:
                    flipped["done"] = True
                    driver.view["player"]["dead"] = True
                    driver.view["player"]["hp"] = 0
            return view

        job.layer.observe = observing
        result = job.run()
        self.assertEqual(result["final_state"], "failed")
        self.assertEqual(result["stop_reason"], "player_dead")
        self.assertEqual(result["pickups"], 0)
        self.assertEqual(result["recovery"]["failures"], 1)

    def test_default_executor_fails_closed_without_knowledge_and_emits_no_packets(self):
        driver = FakeDriver()
        driver.view["player"]["hp"] = 300
        job, _ = make_job(driver, {"recovery": {"hp_trigger_percent": 50}})
        result = job.run()
        self.assertEqual(result["final_state"], "failed")
        self.assertEqual(result["stop_reason"], "recovery_item_unavailable")
        self.assertEqual(result["recovery"]["failures"], 1)
        self.assertNotIn("use_item", [command for command, _ in driver.calls])


class RecoveryMetricsTests(unittest.TestCase):
    def test_metrics_accumulate_across_multiple_recoveries(self):
        driver = FakeDriver()
        stub = ScriptedRecoveryExecutor(
            [
                recovery_result("resources_restored", uses=1, elapsed_seconds=0.01),
                recovery_result("resources_restored", uses=1, elapsed_seconds=0.02),
            ]
        )
        job, _ = make_job(driver, {"recovery": {"hp_trigger_percent": 50}}, executor=stub)
        low_view = {"player": {"hp": 10, "max_hp": 100}}
        self.assertTrue(job._recovery_decision(low_view, job.clock() + 999.0, "probe"))
        self.assertTrue(job._recovery_decision(low_view, job.clock() + 999.0, "probe"))
        summary = job.status()["recovery"]
        self.assertEqual(summary["attempts"], 2)
        self.assertEqual(summary["successes"], 2)
        self.assertEqual(summary["item_uses"], 2)
        self.assertAlmostEqual(summary["elapsed_seconds"], 0.03)
        self.assertEqual(len(summary["history"]), 2)
        self.assertFalse(summary["history_truncated"])

    def test_history_is_bounded_with_explicit_truncation_flag(self):
        stub = ScriptedRecoveryExecutor([recovery_result("resources_restored", uses=2, elapsed_seconds=0.1)])
        job, _ = make_job(FakeDriver(), {"recovery": {"hp_trigger_percent": 50}}, executor=stub)
        probe_view = {"player": {"hp": 10, "max_hp": 100}}
        for _ in range(35):
            job._recovery_decision(probe_view, job.clock() + 999.0, "probe")
        self.assertEqual(job.recovery_attempts, 35)
        self.assertEqual(job.recovery_successes, 35)
        self.assertEqual(job.recovery_item_uses, 70)
        self.assertEqual(len(job.recovery_history), autohunt.MAX_JOB_RECOVERY_HISTORY)
        self.assertTrue(job.recovery_history_truncated)
        self.assertTrue(job.status()["recovery"]["history_truncated"])

    def test_truncation_flags_surface_from_executor_result(self):
        stub = ScriptedRecoveryExecutor(
            [recovery_result("resources_restored", transitions_truncated=True, evidence_truncated=True)]
        )
        job, _ = make_job(FakeDriver(), {"recovery": {"hp_trigger_percent": 50}}, executor=stub)
        job._recovery_decision({"player": {"hp": 10, "max_hp": 100}}, 999.0, "probe")
        row = job.last_recovery
        self.assertTrue(row["transitions_truncated"])
        self.assertTrue(row["evidence_truncated"])

    def test_malformed_trigger_data_fails_closed_as_session_invalid(self):
        stub = ScriptedRecoveryExecutor(["not_triggered"])
        job, _ = make_job(FakeDriver(), {"recovery": {"hp_trigger_percent": 50}}, executor=stub)
        with self.assertRaises(semantic.ActionError) as caught:
            job._recovery_decision({"player": {"hp": 10}}, 999.0, "probe")
        self.assertEqual(caught.exception.code, "session_invalid")
        self.assertEqual(stub.calls, [])

    def test_projection_exposes_visible_inventory_handles_and_normalizes_generations(self):
        driver = FakeDriver()
        driver.view["session_generation"] = 4
        driver.view["inventory"] = [
            {"slot": 0, "vnum": 27001, "count": 2},
            {"slot": -1, "vnum": 27001, "count": 2},
            {"slot": 3, "vnum": 27004},
            "garbage",
        ]
        clock = FakeClock()
        layer = make_layer(driver, clock)
        projection = autohunt._SemanticRecoveryObservation(layer)
        snapshot = projection.observe()
        self.assertEqual(snapshot["session_generation"], 4)
        self.assertEqual(snapshot["view_revision"], driver.view["sequence"])
        self.assertEqual([record["handle"]["cell"] for record in snapshot["inventory"]], [0])
        record = snapshot["inventory"][0]
        self.assertEqual(record["handle"]["window"], "inventory")
        self.assertEqual(record["handle"]["generation"], 1)
        self.assertTrue(record["handle"]["signature"])
        self.assertEqual(record["vnum"], 27001)
        self.assertEqual(record["count"], 2)
        self.assertEqual(snapshot["equipment"], [])

    def test_adapters_delegate_exact_slot_owner_and_timeout(self):
        clock = FakeClock()
        driver = FakeDriver()
        layer = make_layer(driver, clock)
        captured = {}

        def fake_use_item(slot, timeout=5.0, *, owner=None):
            captured["use"] = (slot, timeout, owner)
            return {"ok": True, "reason": "completed"}

        def fake_revive(timeout=15.0, *, owner=None):
            captured["revive"] = (timeout, owner)
            return {"ok": True, "reason": "completed"}

        layer.use_item = fake_use_item
        layer.revive = fake_revive
        consumables = autohunt._SemanticRecoveryConsumables(layer)
        result = consumables.use_item(7, owner="job-1", timeout=2.5)
        self.assertTrue(result["ok"])
        self.assertEqual(captured["use"], (7, 2.5, "job-1"))
        revive = autohunt._SemanticRecoveryRevive(layer)
        result = revive.revive(owner="job-1", timeout=3.0)
        self.assertTrue(result["ok"])
        self.assertEqual(captured["revive"], (3.0, "job-1"))

    def test_build_recovery_executor_wires_layer_protocols(self):
        clock = FakeClock()
        layer = make_layer(FakeDriver(), clock)
        executor = autohunt.build_recovery_executor(layer, clock=clock)
        self.assertIsInstance(executor, autohunt.RecoveryExecutor)
        self.assertIs(executor._observation._layer, layer)
        self.assertIs(executor._consumables._layer, layer)
        self.assertIsNone(executor._revive)
        with_revive = autohunt.build_recovery_executor(layer, clock=clock, allow_revive=True)
        self.assertIsNotNone(with_revive._revive)


if __name__ == "__main__":
    unittest.main()
