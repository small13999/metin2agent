"""Adversarial tests for the bounded recovery policy and executor.

Source-independent: every scenario runs against synthetic canonical snapshots
and fake narrow protocols, mirroring the existing agent-mcp fixture style.
"""

import copy
import sys
import unittest
from pathlib import Path
from typing import Any, Mapping

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from knowledge import KnowledgeStore, compute_catalog_digest
from observatory import MAX_EVIDENCE_DELTAS, MAX_EVIDENCE_TRANSITIONS, Observatory
from recovery import (
    DEFAULT_HP_PREFERENCE,
    DEFAULT_SP_PREFERENCE,
    HP_RECOVERY_POINT_ID,
    SP_RECOVERY_POINT_ID,
    RecoveryConfig,
    RecoveryError,
    RecoveryExecutor,
    RecoveryPolicy,
    evaluate_triggers,
    resource_level,
)


def item_record(cell, vnum=27001, count=5, generation=1):
    return {
        "handle": {
            "window": "inventory",
            "cell": cell,
            "generation": generation,
            "first_seen_revision": 1,
            "view_revision": 1,
            "session_generation": 1,
            "signature": f"sig{cell}",
        },
        "vnum": vnum,
        "count": count,
        "sockets": [0, 0, 0],
        "attributes": [],
        "flags": {"item": 0, "anti": 0, "highlight": False},
        "equipped": False,
        "provenance": "client_packets",
    }


class FakeObservation:
    """Supplies a scripted sequence of canonical snapshots."""

    def __init__(self, snapshots):
        self.snapshots = list(snapshots)
        self.calls = 0

    def observe(self):
        self.calls += 1
        if self.calls > len(self.snapshots):
            # Hold the last state forever (revision keeps rising).
            last = copy.deepcopy(self.snapshots[-1])
            last["view_revision"] += self.calls - len(self.snapshots)
            return last
        return self.snapshots[self.calls - 1]


class FakeConsumables:
    def __init__(self, results=None, error=None):
        self.calls = []
        self.results = list(results or [])
        self.error = error

    def use_item(self, slot, *, owner, timeout):
        self.calls.append({"slot": slot, "owner": owner, "timeout": timeout})
        if self.error is not None:
            raise self.error
        if self.results:
            result = self.results.pop(0)
            if isinstance(result, Exception):
                raise result
            return result
        return {"ok": True, "reason": "completed", "completed": True}


class FakeRevive:
    def __init__(self, results=None):
        self.calls = []
        self.results = list(results or [])

    def revive(self, *, owner, timeout):
        self.calls.append({"owner": owner, "timeout": timeout})
        if self.results:
            result = self.results.pop(0)
            if isinstance(result, Exception):
                raise result
            return result
        return {"ok": True, "reason": "completed", "completed": True}


class FakeKnowledge:
    def __init__(self, classes=None, error=None, malformed=()):
        self.classes = dict(classes or {})
        self.error = error
        self.malformed = list(malformed)
        self.queries = []

    def search_items(self, usage_class=None, query=None, limit=20):
        self.queries.append({"usage_class": usage_class, "limit": limit})
        if self.error is not None:
            raise self.error
        rows = [{"vnum": vnum, "usage_class": usage_class} for vnum in self.classes.get(usage_class, [])]
        return rows + list(self.malformed)


class ManualClock:
    def __init__(self):
        self.value = 1000.0

    def __call__(self):
        return self.value

    def advance(self, seconds):
        self.value += seconds


def snapshot(player=None, inventory=(), equipment=(), session_generation=1, map_generation=1, revision=1):
    base_player = {
        "name": "Fixture",
        "x": 1,
        "y": 2,
        "z": 0,
        "hp": 100,
        "max_hp": 100,
        "sp": 50,
        "max_sp": 50,
        "dead": False,
    }
    base_player.update(player or {})
    return {
        "schema_version": 1,
        "client_instance_id": "client-a",
        "session_generation": session_generation,
        "map_generation": map_generation,
        "view_revision": revision,
        "source": "client_packets",
        "player": base_player,
        "inventory": list(inventory),
        "equipment": [],
        "ground_items": [],
        "entities": [],
        "domain_provenance": {},
    }


def hp_config(**overrides):
    fields = {"hp_trigger_percent": 50, "max_uses": 4, "no_progress_limit": 2}
    fields.update(overrides)
    return RecoveryConfig(**fields)


def run_executor(snapshots, config=None, consumables=None, revive=None, knowledge="default",
                 clock=None, cancel=None, deadline=None, owner="job-1"):
    if knowledge == "default":
        knowledge = FakeKnowledge(
            classes={
                "hp_recovery_delayed": (27001,),
                "hp_instant": (27004,),
                "sp_recovery_delayed": (27004,),
                "sp_instant": (27001,),
            }
        )
    observation = FakeObservation(snapshots)
    executor = RecoveryExecutor(
        observation,
        consumables or FakeConsumables(),
        revive=revive,
        knowledge=knowledge,
        clock=clock or ManualClock(),
    )
    return executor.run(config or hp_config(), owner, cancel=cancel, deadline=deadline)


class ConfigValidationTests(unittest.TestCase):
    def test_defaults_are_valid_and_immutable(self):
        config = hp_config()
        self.assertEqual(config.hp_preference, ("hp_recovery_delayed", "hp_instant"))
        with self.assertRaises(Exception):
            config.hp_trigger_percent = 10

    def test_requires_at_least_one_trigger(self):
        with self.assertRaises(RecoveryError):
            RecoveryConfig()

    def test_rejects_out_of_range_percentages(self):
        for value in (0, 101, True, "50", 50.5):
            with self.assertRaises(RecoveryError):
                RecoveryConfig(hp_trigger_percent=value)

    def test_accepts_boundary_percentages(self):
        RecoveryConfig(hp_trigger_percent=1)
        RecoveryConfig(hp_trigger_percent=100)

    def test_rejects_unknown_fields(self):
        with self.assertRaises(RecoveryError):
            RecoveryConfig.from_mapping({"hp_trigger_percent": 50, "cooldown_seconds": 3})

    def test_from_mapping_roundtrip_preserves_fields(self):
        config = RecoveryConfig.from_mapping(
            {
                "hp_trigger_percent": 40,
                "sp_trigger_percent": 30,
                "hp_preference": ["hp_instant"],
                "hp_reserve_count": 2,
                "allow_revive": True,
            }
        )
        self.assertEqual(config.hp_trigger_percent, 40)
        self.assertEqual(config.sp_trigger_percent, 30)
        self.assertEqual(config.hp_preference, ("hp_instant",))
        self.assertEqual(config.hp_reserve_count, 2)
        self.assertTrue(config.allow_revive)
        restored = RecoveryConfig.from_mapping(config.as_dict())
        self.assertEqual(restored, config)

    def test_preference_validation(self):
        with self.assertRaises(RecoveryError):
            hp_config(hp_preference="hp_recovery_delayed")
        with self.assertRaises(RecoveryError):
            hp_config(hp_preference=["a", "a"])
        with self.assertRaises(RecoveryError):
            hp_config(hp_preference=[("x" * 65)])
        with self.assertRaises(RecoveryError):
            hp_config(hp_preference=[])

    def test_bound_validation(self):
        for kwargs in (
            {"max_uses": 0},
            {"max_uses": 65},
            {"no_progress_limit": 0},
            {"no_progress_limit": 17},
            {"max_revive_attempts": 0},
            {"max_revive_attempts": 5},
            {"hp_reserve_count": -1},
            {"sp_reserve_count": 201},
            {"max_elapsed_seconds": 0},
            {"max_elapsed_seconds": 601},
            {"per_action_timeout_seconds": -1},
            {"per_action_timeout_seconds": 61},
            {"allow_revive": "yes"},
        ):
            with self.assertRaises(RecoveryError):
                hp_config(**kwargs)


class TriggerBoundaryTests(unittest.TestCase):
    def test_exact_equality_triggers_by_integer_cross_multiplication(self):
        config = hp_config()
        # 50/200 == 25% <= 50%: equality at any representable percentage.
        self.assertEqual(evaluate_triggers(config, {"hp": 50, "max_hp": 200}), ("hp",))
        # 1/3 == 33.333%: exact equality holds because 1*100 <= 3*34 but not 3*33.
        self.assertEqual(evaluate_triggers(hp_config(hp_trigger_percent=34), {"hp": 1, "max_hp": 3}), ("hp",))
        self.assertEqual(evaluate_triggers(hp_config(hp_trigger_percent=33), {"hp": 1, "max_hp": 3}), ())

    def test_one_point_above_threshold_does_not_trigger(self):
        config = hp_config()
        self.assertEqual(evaluate_triggers(config, {"hp": 51, "max_hp": 100}), ())
        self.assertEqual(evaluate_triggers(config, {"hp": 50, "max_hp": 100}), ("hp",))

    def test_sp_trigger_and_ordering(self):
        config = hp_config(sp_trigger_percent=20)
        self.assertEqual(
            evaluate_triggers(config, {"hp": 90, "max_hp": 100, "sp": 10, "max_sp": 50}),
            ("sp",),
        )
        self.assertEqual(
            evaluate_triggers(config, {"hp": 10, "max_hp": 100, "sp": 10, "max_sp": 50}),
            ("hp", "sp"),
        )

    def test_missing_or_invalid_maxima_fail_closed(self):
        for player in ({}, {"hp": 10}, {"hp": 10, "max_hp": 0}, {"hp": 10, "max_hp": "100"}, {"hp": None, "max_hp": 100}):
            with self.assertRaises(RecoveryError):
                evaluate_triggers(hp_config(), player)

    def test_unconfigured_resource_is_ignored_even_when_absent(self):
        config = hp_config()  # only hp configured
        self.assertEqual(evaluate_triggers(config, {"hp": 100, "max_hp": 100}), ())

    def test_resource_level_helper(self):
        self.assertEqual(resource_level({"hp": 7, "max_hp": 9}, "hp"), (7, 9))
        self.assertIsNone(resource_level({"hp": 7}, "hp"))
        self.assertIsNone(resource_level({"hp": True, "max_hp": 9}, "hp"))


class PolicySelectionTests(unittest.TestCase):
    def setUp(self):
        self.config = hp_config()
        self.classes = {"hp_recovery_delayed": (27001,), "hp_instant": (27004,)}

    def test_prefers_first_class_then_lowest_cell(self):
        snap = snapshot(inventory=[item_record(9), item_record(3)])
        chosen = RecoveryPolicy.select_candidate(self.config, "hp", snap, self.classes)
        self.assertEqual(chosen.cell, 3)

    def test_second_class_used_when_first_missing(self):
        snap = snapshot(inventory=[item_record(5, vnum=27004)])
        chosen = RecoveryPolicy.select_candidate(self.config, "hp", snap, self.classes)
        self.assertEqual(chosen.vnum, 27004)

    def test_equipment_window_never_selected(self):
        equip = item_record(2)
        equip["handle"] = dict(equip["handle"], window="equipment")
        snap = snapshot(inventory=[], equipment=[equip])
        self.assertIsNone(RecoveryPolicy.select_candidate(self.config, "hp", snap, self.classes))

    def test_foreign_vnum_never_selected(self):
        snap = snapshot(inventory=[item_record(1, vnum=99999)])
        self.assertIsNone(RecoveryPolicy.select_candidate(self.config, "hp", snap, self.classes))

    def test_malformed_records_are_skipped_not_fatal(self):
        bad = {"vnum": 27001, "count": 3}  # no handle
        snap = snapshot(inventory=[bad, item_record(4)])
        chosen = RecoveryPolicy.select_candidate(self.config, "hp", snap, self.classes)
        self.assertEqual(chosen.cell, 4)

    def test_selection_is_deterministic_across_duplicate_calls(self):
        snap = snapshot(inventory=[item_record(8), item_record(2), item_record(5)])
        first = RecoveryPolicy.select_candidate(self.config, "hp", snap, self.classes)
        second = RecoveryPolicy.select_candidate(self.config, "hp", snap, self.classes)
        self.assertEqual(first, second)
        self.assertEqual(first.cell, 2)

    def test_protected_count_sums_all_candidate_stacks_once_per_vnum(self):
        shared = {"hp_recovery_delayed": (27001,), "hp_instant": (27001,)}
        snap = snapshot(inventory=[item_record(1, vnum=27001, count=3), item_record(2, vnum=27001, count=4),
                                  item_record(3, vnum=27004, count=10)])
        total = RecoveryPolicy.protected_count(self.config, "hp", snap, shared)
        self.assertEqual(total, 7)


class ExecutorSuccessTests(unittest.TestCase):
    def test_no_trigger_reports_not_triggered_without_actions(self):
        consumables = FakeConsumables()
        result = run_executor([snapshot()], consumables=consumables)
        self.assertTrue(result["ok"])
        self.assertEqual(result["terminal_reason"], "not_triggered")
        self.assertEqual(consumables.calls, [])
        self.assertEqual(result["uses"], 0)

    def test_single_use_restores_resource(self):
        consumables = FakeConsumables()
        first = snapshot(player={"hp": 40, "max_hp": 100}, inventory=[item_record(1)])
        second = snapshot(player={"hp": 95, "max_hp": 100}, inventory=[item_record(1, count=4)], revision=2)
        result = run_executor([first, second], consumables=consumables)
        self.assertTrue(result["ok"])
        self.assertEqual(result["terminal_reason"], "resources_restored")
        self.assertEqual(result["uses"], 1)
        self.assertEqual(len(consumables.calls), 1)
        self.assertEqual(consumables.calls[0]["slot"], 1)
        self.assertEqual(consumables.calls[0]["owner"], "job-1")
        self.assertEqual(result["evidence"][0]["cell"], 1)
        self.assertEqual(result["evidence"][0]["count_before"], 5)

    def test_progress_via_recovery_accumulator_counts_for_delayed_potions(self):
        clock = ManualClock()
        consumables = FakeConsumables()
        low = snapshot(player={"hp": 40, "max_hp": 100}, inventory=[item_record(1)])
        queued = snapshot(player={"hp": 40, "max_hp": 100, "hp_recovery": 300}, inventory=[item_record(1, count=4)], revision=2)
        settled = snapshot(player={"hp": 80, "max_hp": 100, "hp_recovery": 0}, inventory=[item_record(1, count=4)], revision=3)
        result = run_executor([low, queued, settled], consumables=consumables, clock=clock)
        self.assertEqual(result["terminal_reason"], "resources_restored")
        self.assertEqual(result["uses"], 1)
        self.assertEqual(result["no_progress_streak"], 0)

    def test_drained_accumulator_into_direct_point_counts_as_progress(self):
        low = snapshot(player={"hp": 40, "max_hp": 100, "hp_recovery": 300}, inventory=[item_record(1)])
        drained = snapshot(player={"hp": 70, "max_hp": 100, "hp_recovery": 0}, inventory=[item_record(1, count=4)], revision=2)
        result = run_executor([low, drained])
        self.assertEqual(result["terminal_reason"], "resources_restored")

    def test_sp_path_targets_sp_class(self):
        knowledge = FakeKnowledge(classes={"sp_recovery_delayed": (27004,)})
        consumables = FakeConsumables()
        low = snapshot(player={"sp": 5, "max_sp": 50}, inventory=[item_record(6, vnum=27004)])
        high = snapshot(player={"sp": 45, "max_sp": 50}, inventory=[item_record(6, vnum=27004, count=4)], revision=2)
        result = run_executor(
            [low, high],
            config=RecoveryConfig(sp_trigger_percent=20),
            consumables=consumables,
            knowledge=knowledge,
        )
        self.assertEqual(result["terminal_reason"], "resources_restored")
        self.assertEqual(consumables.calls[0]["slot"], 6)
        self.assertEqual(knowledge.queries[0]["usage_class"], "sp_recovery_delayed")

    def test_multiple_uses_until_restored(self):
        consumables = FakeConsumables()
        states = [snapshot(player={"hp": 10, "max_hp": 100}, inventory=[item_record(1, count=9)])]
        for index in range(1, 5):
            # Rise by 12 HP per use: the resource stays at or below the exact
            # 50 percent trigger through the fourth use and clears it after.
            states.append(snapshot(player={"hp": 10 + index * 12, "max_hp": 100},
                                   inventory=[item_record(1, count=9 - index)], revision=index + 1))
        result = run_executor(states, consumables=consumables)
        self.assertEqual(result["terminal_reason"], "resources_restored")
        self.assertEqual(result["uses"], 4)


class ExecutorFailureTests(unittest.TestCase):
    def test_no_suitable_item_when_knowledge_has_no_vnums(self):
        result = run_executor(
            [snapshot(player={"hp": 10, "max_hp": 100})],
            knowledge=FakeKnowledge(classes={}),
        )
        self.assertFalse(result["ok"])
        self.assertEqual(result["terminal_reason"], "no_suitable_item")

    def test_no_suitable_item_when_inventory_lacks_candidates(self):
        result = run_executor(
            [snapshot(player={"hp": 10, "max_hp": 100}, inventory=[item_record(1, vnum=12345)])],
            knowledge=FakeKnowledge(classes={"hp_recovery_delayed": (27001,)}),
        )
        self.assertEqual(result["terminal_reason"], "no_suitable_item")

    def test_knowledge_store_unavailable_fails_closed(self):
        result = run_executor([snapshot(player={"hp": 10, "max_hp": 100})], knowledge=None)
        self.assertEqual(result["terminal_reason"], "knowledge_unavailable")
        self.assertEqual(result["detail"]["knowledge_error"], "knowledge_store_unavailable")

    def test_knowledge_error_fails_closed_with_detail(self):
        result = run_executor(
            [snapshot(player={"hp": 10, "max_hp": 100})],
            knowledge=FakeKnowledge(error=RuntimeError("artifact digest mismatch")),
        )
        self.assertEqual(result["terminal_reason"], "knowledge_unavailable")
        self.assertIn("digest mismatch", result["detail"]["knowledge_error"])

    def test_malformed_knowledge_records_are_counted_not_used(self):
        knowledge = FakeKnowledge(
            classes={"hp_recovery_delayed": (27001,)},
            malformed=[{"usage_class": "hp_recovery_delayed"}, {"vnum": "x", "usage_class": "hp_recovery_delayed"}],
        )
        low = snapshot(player={"hp": 10, "max_hp": 100}, inventory=[item_record(2)])
        high = snapshot(player={"hp": 90, "max_hp": 100}, inventory=[item_record(2, count=4)], revision=2)
        result = run_executor([low, high], knowledge=knowledge)
        self.assertEqual(result["terminal_reason"], "resources_restored")
        self.assertEqual(result["detail"]["malformed_knowledge_records"], 4)

    def test_reserve_floor_blocks_final_protected_count(self):
        knowledge = FakeKnowledge(classes={"hp_recovery_delayed": (27001,)})
        result = run_executor(
            [snapshot(player={"hp": 10, "max_hp": 100}, inventory=[item_record(1, count=2)])],
            config=hp_config(hp_reserve_count=2),
            knowledge=knowledge,
        )
        self.assertEqual(result["terminal_reason"], "reserve_floor")
        self.assertFalse(result["ok"])

    def test_reserve_floor_checked_against_total_not_single_stack(self):
        knowledge = FakeKnowledge(classes={"hp_recovery_delayed": (27001,)})

        class ReserveProbe(FakeConsumables):
            pass

        # Two stacks of one each: total 2 equals reserve floor -> blocked.
        result = run_executor(
            [snapshot(player={"hp": 10, "max_hp": 100},
                      inventory=[item_record(1, count=1), item_record(2, count=1)])],
            config=hp_config(hp_reserve_count=2),
            knowledge=knowledge,
        )
        self.assertEqual(result["terminal_reason"], "reserve_floor")

    def test_reserve_floor_permits_use_above_floor(self):
        knowledge = FakeKnowledge(classes={"hp_recovery_delayed": (27001,)})
        consumables = FakeConsumables()
        low = snapshot(player={"hp": 10, "max_hp": 100}, inventory=[item_record(1, count=3)])
        high = snapshot(player={"hp": 90, "max_hp": 100}, inventory=[item_record(1, count=2)], revision=2)
        result = run_executor(
            [low, high],
            config=hp_config(hp_reserve_count=2),
            consumables=consumables,
            knowledge=knowledge,
        )
        self.assertEqual(result["terminal_reason"], "resources_restored")
        self.assertEqual(len(consumables.calls), 1)

    def test_resource_full_action_failure_maps_to_success_terminal(self):
        consumables = FakeConsumables(results=[{"ok": False, "reason": "resource_full"}])
        result = run_executor(
            [snapshot(player={"hp": 45, "max_hp": 100}, inventory=[item_record(1)])],
            consumables=consumables,
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["terminal_reason"], "resource_full")
        self.assertEqual(result["detail"]["last_action_reason"], "resource_full")

    def test_generic_action_failure_maps_to_action_failed(self):
        consumables = FakeConsumables(results=[{"ok": False, "reason": "action_rejected"}])
        result = run_executor(
            [snapshot(player={"hp": 45, "max_hp": 100}, inventory=[item_record(1)])],
            consumables=consumables,
        )
        self.assertFalse(result["ok"])
        self.assertEqual(result["terminal_reason"], "action_failed")

    def test_stale_item_maps_to_no_suitable_item(self):
        consumables = FakeConsumables(results=[{"ok": False, "reason": "stale_item"}])
        result = run_executor(
            [snapshot(player={"hp": 45, "max_hp": 100}, inventory=[item_record(1)])],
            consumables=consumables,
        )
        self.assertEqual(result["terminal_reason"], "no_suitable_item")

    def test_consumable_exception_is_contained(self):
        consumables = FakeConsumables(error=RuntimeError("transport down"))
        result = run_executor(
            [snapshot(player={"hp": 45, "max_hp": 100}, inventory=[item_record(1)])],
            consumables=consumables,
        )
        self.assertEqual(result["terminal_reason"], "action_failed")

    def test_death_without_permission_terminates_player_dead(self):
        consumables = FakeConsumables()
        result = run_executor(
            [snapshot(player={"hp": 10, "max_hp": 100, "dead": True}, inventory=[item_record(1)])],
            consumables=consumables,
        )
        self.assertEqual(result["terminal_reason"], "player_dead")
        self.assertEqual(consumables.calls, [])

    def test_revive_success_returns_revived(self):
        revive = FakeRevive()
        dead = snapshot(player={"hp": 0, "max_hp": 100, "dead": True})
        alive = snapshot(player={"hp": 60, "max_hp": 100, "dead": False}, revision=2)
        result = run_executor(
            [dead, alive],
            config=hp_config(allow_revive=True),
            revive=revive,
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["terminal_reason"], "revived")
        self.assertEqual(result["revive_attempts"], 1)
        self.assertEqual(revive.calls[0]["owner"], "job-1")

    def test_revive_exhaustion_returns_revive_failed(self):
        revive = FakeRevive(results=[{"ok": True, "reason": "completed"}])
        dead = snapshot(player={"hp": 0, "max_hp": 100, "dead": True})
        still_dead = snapshot(player={"hp": 0, "max_hp": 100, "dead": True}, revision=2)
        result = run_executor(
            [dead, still_dead],
            config=hp_config(allow_revive=True, max_revive_attempts=1),
            revive=revive,
        )
        self.assertEqual(result["terminal_reason"], "revive_failed")
        self.assertEqual(result["revive_attempts"], 1)

    def test_revive_disabled_but_configured_requires_protocol(self):
        with self.assertRaises(RecoveryError):
            run_executor(
                [snapshot(player={"dead": True})],
                config=hp_config(allow_revive=True),
                revive=None,
            )

    def test_session_change_fails_closed(self):
        first = snapshot(player={"hp": 10, "max_hp": 100}, inventory=[item_record(1)])
        shifted = snapshot(player={"hp": 10, "max_hp": 100}, session_generation=2, revision=5)
        result = run_executor([first, shifted])
        self.assertEqual(result["terminal_reason"], "session_changed")

    def test_map_change_fails_closed(self):
        first = snapshot(player={"hp": 10, "max_hp": 100}, inventory=[item_record(1)])
        warped = snapshot(player={"hp": 10, "max_hp": 100}, map_generation=9, revision=5)
        result = run_executor([first, warped])
        self.assertEqual(result["terminal_reason"], "map_changed")

    def test_observation_error_maps_to_observation_failed(self):
        class BrokenObservation:
            def observe(self):
                raise RuntimeError("native view unavailable")

        executor = RecoveryExecutor(BrokenObservation(), FakeConsumables(), clock=ManualClock())
        result = executor.run(hp_config(), "job-1")
        self.assertEqual(result["terminal_reason"], "observation_failed")

    def test_malformed_snapshot_fails_closed_as_observation_invalid(self):
        broken = {"session_generation": 1, "map_generation": 1, "player": {}, "inventory": []}
        result = run_executor([broken])
        self.assertEqual(result["terminal_reason"], "observation_invalid")


class ExecutorBoundTests(unittest.TestCase):
    def test_max_uses_bound_terminates(self):
        consumables = FakeConsumables()
        states = [snapshot(player={"hp": 10, "max_hp": 100}, inventory=[item_record(1, count=99)])]
        for index in range(1, 12):
            # Steady small gains keep the resource below the trigger so the
            # run only stops at the configured maximum number of uses.
            states.append(snapshot(player={"hp": min(49, 10 + index * 5), "max_hp": 100},
                                   inventory=[item_record(1, count=99 - index)], revision=index + 1))
        result = run_executor(states, config=hp_config(max_uses=4), consumables=consumables)
        self.assertEqual(result["terminal_reason"], "max_uses_reached")
        self.assertEqual(result["uses"], 4)
        self.assertEqual(len(consumables.calls), 4)

    def test_time_budget_exhausted_before_any_action(self):
        clock = ManualClock()

        class SlowObservation(FakeObservation):
            def observe(self):
                clock.advance(40)
                return super().observe()

        observation = SlowObservation([snapshot(player={"hp": 10, "max_hp": 100}, inventory=[item_record(1)])])
        executor = RecoveryExecutor(
            observation,
            FakeConsumables(),
            knowledge=FakeKnowledge(classes={"hp_recovery_delayed": (27001,)}),
            clock=clock,
        )
        result = executor.run(hp_config(max_elapsed_seconds=30), "job-1")
        self.assertEqual(result["terminal_reason"], "time_budget_exhausted")
        self.assertEqual(result["elapsed_seconds"], 40.0)
        self.assertEqual(result["uses"], 0)

    def test_external_deadline_clamps_budget(self):
        clock = ManualClock()

        class DeadlineObservation(FakeObservation):
            def observe(self):
                clock.advance(10)
                return super().observe()

        observation = DeadlineObservation([snapshot(player={"hp": 10, "max_hp": 100}, inventory=[item_record(1)])])
        executor = RecoveryExecutor(
            observation,
            FakeConsumables(),
            knowledge=FakeKnowledge(classes={"hp_recovery_delayed": (27001,)}),
            clock=clock,
        )
        result = executor.run(hp_config(max_elapsed_seconds=600, no_progress_limit=16), "job-1", deadline=clock() + 25)
        self.assertEqual(result["terminal_reason"], "time_budget_exhausted")
        self.assertEqual(result["elapsed_seconds"], 30.0)
        self.assertEqual(result["uses"], 2)

    def test_no_progress_limit_terminates_after_repeated_failed_uses(self):
        consumables = FakeConsumables()
        states = [snapshot(player={"hp": 10, "max_hp": 100}, inventory=[item_record(1, count=99)])]
        for index in range(1, 8):
            states.append(snapshot(player={"hp": 10, "max_hp": 100},
                                   inventory=[item_record(1, count=99 - index)], revision=index + 1))
        result = run_executor(states, config=hp_config(no_progress_limit=2), consumables=consumables)
        self.assertEqual(result["terminal_reason"], "no_progress")
        self.assertEqual(result["uses"], 2)
        self.assertEqual(result["no_progress_streak"], 2)

    def test_progress_resets_no_progress_streak(self):
        consumables = FakeConsumables()
        states = [
            snapshot(player={"hp": 10, "max_hp": 100}, inventory=[item_record(1, count=99)]),
            snapshot(player={"hp": 35, "max_hp": 100}, inventory=[item_record(1, count=98)], revision=2),
            snapshot(player={"hp": 35, "max_hp": 100}, inventory=[item_record(1, count=97)], revision=3),
            snapshot(player={"hp": 60, "max_hp": 100}, inventory=[item_record(1, count=96)], revision=4),
        ]
        result = run_executor(states, config=hp_config(no_progress_limit=2), consumables=consumables)
        self.assertEqual(result["terminal_reason"], "resources_restored")
        self.assertEqual(result["uses"], 3)
        self.assertEqual(result["no_progress_streak"], 0)

    def test_cancellation_before_loop_terminates_immediately(self):
        consumables = FakeConsumables()
        result = run_executor(
            [snapshot(player={"hp": 10, "max_hp": 100})],
            consumables=consumables,
            cancel=lambda: True,
        )
        self.assertEqual(result["terminal_reason"], "cancelled")
        self.assertEqual(consumables.calls, [])

    def test_cancellation_during_revive_propagates(self):
        revive = FakeRevive(results=[{"ok": False, "reason": "cancelled"}])
        dead = snapshot(player={"hp": 0, "max_hp": 100, "dead": True})
        result = run_executor([dead], config=hp_config(allow_revive=True), revive=revive)
        self.assertEqual(result["terminal_reason"], "cancelled")

    def test_transitions_and_evidence_are_bounded_with_truncation_flags(self):
        consumables = FakeConsumables()
        states = [snapshot(player={"hp": 10, "max_hp": 100}, inventory=[item_record(1, count=200)])]
        for index in range(1, 80):
            states.append(snapshot(player={"hp": min(99, 10 + index), "max_hp": 100},
                                   inventory=[item_record(1, count=200 - index)], revision=index + 1))
        result = run_executor(states, config=hp_config(max_uses=64, no_progress_limit=16), consumables=consumables)
        self.assertLessEqual(len(result["transitions"]), MAX_EVIDENCE_TRANSITIONS)
        self.assertLessEqual(len(result["evidence"]), MAX_EVIDENCE_DELTAS)
        self.assertTrue(result["transitions_truncated"])
        self.assertTrue(result["evidence_truncated"])

    def test_run_validates_arguments(self):
        executor = RecoveryExecutor(FakeObservation([snapshot()]), FakeConsumables(), clock=ManualClock())
        with self.assertRaises(RecoveryError):
            executor.run({"hp_trigger_percent": 50}, "job-1")
        with self.assertRaises(RecoveryError):
            executor.run(hp_config(), "")
        with self.assertRaises(RecoveryError):
            executor.run(hp_config(), "job-1", cancel="nope")
        with self.assertRaises(RecoveryError):
            executor.run(hp_config(), "job-1", deadline=float("inf"))

    def test_constructor_validates_protocols(self):
        with self.assertRaises(RecoveryError):
            RecoveryExecutor(object(), FakeConsumables())
        with self.assertRaises(RecoveryError):
            RecoveryExecutor(FakeObservation([]), object())
        with self.assertRaises(RecoveryError):
            RecoveryExecutor(FakeObservation([]), FakeConsumables(), revive=object())
        with self.assertRaises(RecoveryError):
            RecoveryExecutor(FakeObservation([]), FakeConsumables(), knowledge=object())


class BoundaryCompatibilityTests(unittest.TestCase):
    def test_recovery_matches_observatory_threshold_semantics(self):
        obs = Observatory("client-a", 1)
        condition = {"kind": "player_point_threshold", "point": "hp", "threshold_percent": 50}
        normalized = obs._normalize_condition(condition)
        player = {"hp": 50, "max_hp": 100}
        met, _ = obs._evaluate_condition(normalized, {"player": player}, [], {})
        policy_met = bool(evaluate_triggers(hp_config(), player))
        self.assertEqual(met, policy_met)

    def test_recovery_point_ids_match_contract(self):
        self.assertEqual(HP_RECOVERY_POINT_ID, 35)
        self.assertEqual(SP_RECOVERY_POINT_ID, 36)

    def test_results_never_leak_verifier_fields(self):
        result = run_executor(
            [snapshot(player={"hp": 10, "max_hp": 100}, inventory=[item_record(1)])],
            knowledge=FakeKnowledge(classes={"hp_recovery_delayed": (27001,)}),
        )
        text = repr(result)
        for forbidden in ("verifier", "password", "secret", "database_id", "pid"):
            self.assertNotIn(forbidden, text.lower())

    def test_default_preferences_match_generated_vocabulary(self):
        self.assertEqual(DEFAULT_HP_PREFERENCE, ("hp_recovery_delayed", "hp_instant"))
        self.assertEqual(DEFAULT_SP_PREFERENCE, ("sp_recovery_delayed", "sp_instant"))

    def test_real_knowledge_store_drives_candidate_selection(self):
        """Cross-module: a verified in-memory KnowledgeStore artifact supplies
        the semantic usage classes and the executor consumes them end to end."""
        store = knowledge_store_fixture()
        consumables = FakeConsumables()
        low = snapshot(player={"hp": 10, "max_hp": 100}, inventory=[item_record(3)])
        high = snapshot(player={"hp": 90, "max_hp": 100}, inventory=[item_record(3, count=4)], revision=2)
        result = run_executor([low, high], consumables=consumables, knowledge=store)
        self.assertEqual(result["terminal_reason"], "resources_restored")
        self.assertEqual(consumables.calls[0]["slot"], 3)
        # The delayed class is preferred; its vnum came from the store.
        self.assertEqual(result["evidence"][0]["usage_class"], "hp_recovery_delayed")
        self.assertEqual(result["evidence"][0]["vnum"], 27001)

    def test_real_knowledge_store_falls_back_to_instant_class(self):
        store = knowledge_store_fixture(with_delayed=False)
        consumables = FakeConsumables()
        low = snapshot(player={"sp": 5, "max_sp": 50}, inventory=[item_record(7, vnum=27004)])
        high = snapshot(player={"sp": 45, "max_sp": 50}, inventory=[item_record(7, vnum=27004, count=4)], revision=2)
        result = run_executor(
            [low, high],
            config=RecoveryConfig(sp_trigger_percent=20),
            consumables=consumables,
            knowledge=store,
        )
        self.assertEqual(result["terminal_reason"], "resources_restored")
        self.assertEqual(result["evidence"][0]["usage_class"], "sp_instant")

    def test_real_knowledge_store_without_class_yields_no_suitable_item(self):
        store = knowledge_store_fixture(with_delayed=False, with_instant=False)
        result = run_executor(
            [snapshot(player={"hp": 10, "max_hp": 100})],
            knowledge=store,
        )
        self.assertEqual(result["terminal_reason"], "no_suitable_item")
        self.assertEqual(result["detail"]["knowledge_error"], None)

    def test_snapshots_are_not_mutated_by_policy(self):
        snap = snapshot(player={"hp": 10, "max_hp": 100}, inventory=[item_record(1)])
        original = copy.deepcopy(snap)
        classes = {"hp_recovery_delayed": (27001,)}
        RecoveryPolicy.select_candidate(hp_config(), "hp", snap, classes)
        RecoveryPolicy.protected_count(hp_config(), "hp", snap, classes)
        evaluate_triggers(hp_config(), snap["player"])
        self.assertEqual(snap, original)


def _synthetic_item(vnum: int, usage_class: str) -> dict[str, Any]:
    """One schema-valid normalized item record with generated usage class."""
    return {
        "vnum": vnum,
        "vnum_range": None,
        "source_name": f"item+vnum:{vnum}",
        "locale_name": f"Item {vnum}",
        "item_type": {"symbol": "ITEM_USE", "value": 14},
        "subtype": {"symbol": "USE_POTION", "value": 0},
        "size": 1,
        "anti_flags": {"raw_tokens": [], "decoded_bits": 0},
        "flags": {"raw_tokens": ["STACKABLE", "SLOW_QUERY"], "decoded_bits": 0},
        "wear_flags": {"raw_tokens": [], "decoded_bits": 0},
        "immune_flags": {"raw_tokens": [], "decoded_bits": 0},
        "gold": 50,
        "shop_buy_price": 100,
        "refined_vnum": 0,
        "refine_set": 0,
        "magic_pct": 0,
        "limits": [],
        "applies": [],
        "values": [300, 0, 0, 0, 0, 0],
        "sockets": [0, 0, 0],
        "specular": 0,
        "gain_socket_pct": 0,
        "addon_type": 0,
        "stackable": True,
        "stack_ceiling": 200,
        "usage_class": usage_class,
    }


def knowledge_store_fixture(*, with_delayed=True, with_instant=True):
    """Build a fully verified in-memory KnowledgeStore (schema_version 1).

    Both digests are recomputed exactly as the runtime verifier does, so this
    fixture exercises the same load path as a generated private artifact
    without touching any private file.  Item records carry only normalized
    facts plus the generated semantic usage class -- no vnum sets are encoded
    anywhere in recovery code itself.
    """
    from knowledge import compute_digest

    items: dict[str, dict[str, Any]] = {}
    if with_delayed:
        items["27001"] = _synthetic_item(27001, "hp_recovery_delayed")
    if with_instant:
        items["27004"] = _synthetic_item(27004, "sp_instant")
    points = [{"symbol": "POINT_HP_RECOVERY", "value": 35}]
    affect_types: list[dict[str, Any]] = []
    affect_bits: list[dict[str, Any]] = []
    extensions: dict[str, Any] = {}
    manifest = [("share/conf/item_proto.txt", 1234, "a" * 64)]
    features = {"LC_IsYMIR": False}
    document = {
        "schema_version": 1,
        "artifact": {
            "kind": "metin2_static_knowledge",
            "generator_version": "test",
            "created_at": "2026-01-01T00:00:00Z",
            "digest": compute_digest(manifest, features),
            "catalog_digest": compute_catalog_digest(
                {
                    "items": items,
                    "points": points,
                    "affect_types": affect_types,
                    "affect_bits": affect_bits,
                    "extensions": extensions,
                }
            ),
        },
        "provenance": {
            "input_manifest": [
                {"path": path, "size": size, "sha256": digest}
                for path, size, digest in manifest
            ],
            "features": features,
            "fingerprints": {"build_fingerprint": "f" * 64},
        },
        "items": items,
        "points": points,
        "affect_types": affect_types,
        "affect_bits": affect_bits,
        "extensions": extensions,
    }
    return KnowledgeStore(document, source="synthetic")


if __name__ == "__main__":
    unittest.main()
