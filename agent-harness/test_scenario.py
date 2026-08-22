import json
import sys
import tempfile
import unittest
from pathlib import Path

# Guarded bootstrap so both `python3 -m unittest agent-harness/test_*.py`
# (repo root) and discovery from inside agent-harness can import siblings.
TEST_DIR = Path(__file__).resolve().parent
if str(TEST_DIR) not in sys.path:
    sys.path.insert(0, str(TEST_DIR))

from evidence import EvidenceError, new_bundle  # noqa: E402
from scenario import (  # noqa: E402
    ASSERTION_KINDS,
    LAB_FAILURE_KINDS,
    OBSERVATORY_CONDITION_KINDS,
    SNAPSHOT_DOMAINS,
    Scenario,
    ScenarioError,
    evaluate_assertion,
    run_assertions,
)


def make_snapshot(revision=100, session=1, map_generation=2, **overrides):
    snapshot = {
        "schema_version": 1,
        "client_instance_id": "m2c-opaque",
        "session_generation": session,
        "view_revision": revision,
        "map_generation": map_generation,
        "captured_at_utc": "2026-08-21T12:00:00.000Z",
        "monotonic_ms": 123456,
        "source": "client_packets",
        "map_identity": {},
        "player": {"gold": 0},
        "inventory": [],
        "equipment": [],
        "ground_items": [],
        "entities": [],
        "domain_provenance": {domain: "client_packets" for domain in SNAPSHOT_DOMAINS},
    }
    snapshot.update(overrides)
    return snapshot


def item_record(window, cell, vnum=1234, count=1, equipped=False):
    return {
        "handle": {
            "window": window,
            "cell": cell,
            "generation": 1,
            "first_seen_revision": 1,
            "view_revision": 1,
            "session_generation": 1,
            "signature": "sig-123",
        },
        "vnum": vnum,
        "count": count,
        "sockets": [0, 0, 0],
        "attributes": [],
        "flags": {"item": 0, "anti": 0, "highlight": False},
        "equipped": equipped,
        "provenance": "client_packets",
    }


def verifier_snapshot(gold=100):
    return {
        "schema_version": 1,
        "provenance": "verifier_only",
        "captured_at_utc": "2026-08-21T12:00:01.000Z",
        "state": {"gold": gold},
    }


class ScenarioMachineTestCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.bundle = new_bundle(Path(self.temp.name) / "run")

    def tearDown(self):
        self.temp.cleanup()

    def new_scenario(self):
        return Scenario(
            self.bundle,
            {"login": "m2labcdef1234", "character": "M2LABCDEF1234"},
        )

    def walk_to_player_actions(self, scenario):
        """From administrative_setup, seal setup and enter player_actions."""
        return self.seal_setup(scenario)

    def seal_setup(self, scenario):
        """Enter the two phases leading into the sealed player_actions phase."""
        scenario.enter_phase("player_session_start")
        return scenario.enter_phase("player_actions")

    def walk_to_cleanup(self, scenario):
        self.seal_setup(scenario)
        scenario.enter_phase("player_session_close")
        scenario.enter_phase("verifier_checks")
        return scenario.enter_phase("cleanup")

    def test_begin_enters_first_phase_exactly_once(self):
        scenario = self.new_scenario()
        entered = scenario.begin()
        self.assertEqual(entered["phase"], "administrative_setup")
        self.assertEqual(scenario.phase, "administrative_setup")
        with self.assertRaises(ScenarioError) as caught:
            scenario.begin()
        self.assertEqual(caught.exception.code, "phase_order")

    def test_unknown_phase_rejected(self):
        scenario = self.new_scenario()
        scenario.begin()
        with self.assertRaises(ScenarioError) as caught:
            scenario.enter_phase("gm_setup")
        self.assertEqual(caught.exception.code, "unknown_phase")

    def test_phases_follow_strict_order(self):
        scenario = self.new_scenario()
        scenario.begin()
        with self.assertRaises(ScenarioError) as caught:
            scenario.enter_phase("player_actions")
        self.assertEqual(caught.exception.code, "phase_order")
        self.assertIn("player_session_start", str(caught.exception))
        scenario.enter_phase("player_session_start")
        scenario.enter_phase("player_actions")
        with self.assertRaises(ScenarioError) as caught:
            scenario.enter_phase("verifier_checks")
        self.assertEqual(caught.exception.code, "phase_order")

    def test_entering_player_actions_seals_and_writes_setup(self):
        scenario = self.new_scenario()
        scenario.begin()
        entered = self.walk_to_player_actions(scenario)
        self.assertTrue(entered["sealed"])
        self.assertTrue(scenario.sealed)
        self.assertTrue(self.bundle.exists("setup.json"))
        setup = self.bundle.load("setup.json")
        self.assertEqual(setup["schema_version"], 1)
        self.assertEqual(setup["setup_generation"], 1)
        self.assertEqual(setup["namespace"]["login"], "m2labcdef1234")
        self.assertEqual(
            [entry["phase"] for entry in setup["phases_entered"]],
            ["administrative_setup", "player_session_start", "player_actions"],
        )

    def test_admin_operation_allowed_only_in_administrative_phases(self):
        scenario = self.new_scenario()
        scenario.begin()
        self.assertEqual(scenario.admin_operation("seed_items", lambda: "ok"), "ok")
        self.walk_to_player_actions(scenario)
        with self.assertRaises(ScenarioError) as caught:
            scenario.admin_operation("seed_items", lambda: "ok")
        self.assertEqual(caught.exception.code, "phase_sealed")
        scenario.enter_phase("player_session_close")
        scenario.enter_phase("verifier_checks")
        with self.assertRaises(ScenarioError) as caught:
            scenario.admin_operation("reset_yang", lambda: "ok")
        self.assertEqual(caught.exception.code, "phase_sealed")
        scenario.enter_phase("cleanup")
        self.assertEqual(scenario.admin_operation("remove_fixture", lambda: 7), 7)

    def test_verifier_operation_separated_from_player_phases(self):
        scenario = self.new_scenario()
        scenario.begin()
        self.assertEqual(
            scenario.verifier_operation("verifier_snapshot", lambda: "snap"), "snap"
        )
        self.walk_to_player_actions(scenario)
        with self.assertRaises(ScenarioError) as caught:
            scenario.verifier_operation("verifier_snapshot", lambda: "snap")
        self.assertEqual(caught.exception.code, "operation_forbidden")
        scenario.enter_phase("player_session_close")
        scenario.enter_phase("verifier_checks")
        self.assertEqual(
            scenario.verifier_operation("verifier_snapshot", lambda: "snap"), "snap"
        )
        labels = {
            entry["operation"]: entry["provenance"]
            for entry in scenario.provenance.entries
        }
        self.assertEqual(labels["verifier_snapshot"], "verifier_only")

    def test_reopen_setup_requires_a_sealed_setup(self):
        scenario = self.new_scenario()
        scenario.begin()
        with self.assertRaises(ScenarioError) as caught:
            scenario.reopen_setup("premature")
        self.assertEqual(caught.exception.code, "phase_order")

    def test_reopen_after_seal_invalidates_player_evidence(self):
        scenario = self.new_scenario()
        scenario.begin()
        self.walk_to_player_actions(scenario)
        reopened = scenario.reopen_setup("adjust drop rate")
        self.assertTrue(reopened["player_evidence_invalidated"])
        self.assertEqual(reopened["setup_generation"], 2)
        self.assertFalse(scenario.sealed)
        self.assertEqual(scenario.phase, "administrative_setup")
        self.assertFalse(scenario.player_evidence_valid)
        self.assertEqual(scenario.invalidations[0]["reason"], "adjust drop rate")
        self.walk_to_cleanup(scenario)
        result = scenario.finish(success=True)
        self.assertFalse(result["success"])
        self.assertFalse(result["player_evidence_valid"])
        self.assertEqual(result["failure"]["kind"], "policy_failure")
        self.assertEqual(len(result["reseals"]), 1)
        # setup.json stays the original single write across the reseal.
        self.assertEqual(self.bundle.load("setup.json")["setup_generation"], 1)

    def test_reopen_from_cleanup_invalidates_and_forces_failure(self):
        scenario = self.new_scenario()
        scenario.begin()
        self.walk_to_cleanup(scenario)
        reopened = scenario.reopen_setup("verifier found drift")
        self.assertTrue(reopened["player_evidence_invalidated"])
        self.assertFalse(scenario.player_evidence_valid)
        self.assertEqual(scenario.invalidations[0]["reason"], "verifier found drift")
        self.walk_to_cleanup(scenario)
        result = scenario.finish(success=True)
        self.assertFalse(result["success"])
        self.assertFalse(result["player_evidence_valid"])
        self.assertEqual(result["failure"]["kind"], "policy_failure")
        stored = self.bundle.load("result.json")
        self.assertEqual(stored["failure"]["kind"], "policy_failure")

    def test_finish_requires_cleanup_and_valid_failure_kind(self):
        scenario = self.new_scenario()
        scenario.begin()
        with self.assertRaises(ScenarioError) as caught:
            scenario.finish(success=True)
        self.assertEqual(caught.exception.code, "phase_order")
        self.walk_to_cleanup(scenario)
        with self.assertRaises(ScenarioError) as caught:
            scenario.finish(success=False)
        self.assertEqual(caught.exception.code, "value_invalid")
        with self.assertRaises(ScenarioError) as caught:
            scenario.finish(success=True, failure_kind="fixture_defect")
        self.assertEqual(caught.exception.code, "value_invalid")
        with self.assertRaises(ScenarioError) as caught:
            scenario.finish(success=False, failure_kind="gm_abuse")
        self.assertEqual(caught.exception.code, "value_invalid")

    def test_result_written_once_and_immutable(self):
        scenario = self.new_scenario()
        scenario.begin()
        self.walk_to_cleanup(scenario)
        result = scenario.finish(success=True)
        self.assertEqual(result["schema_version"], 1)
        self.assertTrue(self.bundle.load("result.json")["success"])
        mode = (self.bundle.run_dir / "result.json").stat().st_mode & 0o777
        self.assertEqual(mode, 0o444)
        with self.assertRaises(EvidenceError) as caught:
            scenario.finish(success=False, failure_kind="fixture_defect")
        self.assertEqual(caught.exception.code, "result_immutable")


class ProvenanceRecordingTests(ScenarioMachineTestCase):
    def test_setup_document_carries_provenance_counts_and_namespace(self):
        scenario = self.new_scenario()
        scenario.begin()
        scenario.admin_operation("seed_items", lambda: None)
        scenario.verifier_operation("verifier_snapshot", lambda: None)
        self.walk_to_player_actions(scenario)
        setup = self.bundle.load("setup.json")
        self.assertEqual(
            setup["provenance_counts"],
            {"administrative_setup": 1, "verifier_only": 1},
        )
        self.assertEqual(setup["provenance_entries"][0]["operation"], "seed_items")
        self.assertEqual(
            setup["provenance_entries"][0]["namespace"]["login"], "m2labcdef1234"
        )
        self.assertNotIn("password", json.dumps(setup))


class AssertionVocabularyTests(unittest.TestCase):
    def test_condition_kinds_mirror_observatory_vocabulary(self):
        self.assertEqual(
            set(OBSERVATORY_CONDITION_KINDS),
            {
                "item_exists",
                "item_count_changed",
                "item_moved",
                "equipment_slot_changed",
                "ground_item_disappeared",
                "yang_changed",
                "actor_disappeared_or_dead",
                "player_point_threshold",
                "map_generation_changed",
                "player_position_displaced",
                "no_relevant_state_changed",
            },
        )
        self.assertEqual(
            set(ASSERTION_KINDS),
            set(OBSERVATORY_CONDITION_KINDS)
            | {
                "snapshot_complete",
                "item_absent",
                "verifier_field_equal",
                "verifier_conserved",
            },
        )
        self.assertEqual(
            set(LAB_FAILURE_KINDS),
            {
                "implementation_defect",
                "fixture_defect",
                "environment_defect",
                "trace_defect",
                "expectation_defect",
                "policy_failure",
            },
        )


class MechanicalAssertionTests(unittest.TestCase):
    def evaluate(self, kind, assertion=None, **kwargs):
        return evaluate_assertion(kind, assertion or {}, **kwargs)

    def test_snapshot_complete_enforces_envelope_and_provenance(self):
        passed = self.evaluate("snapshot_complete", after=make_snapshot())
        self.assertTrue(passed["passed"])
        incomplete = make_snapshot()
        del incomplete["map_generation"]
        self.assertFalse(self.evaluate("snapshot_complete", after=incomplete)["passed"])
        self.assertFalse(
            self.evaluate(
                "snapshot_complete", after=make_snapshot(source="database")
            )["passed"]
        )
        bad_provenance = make_snapshot(domain_provenance={"player": "verifier_only"})
        result = self.evaluate("snapshot_complete", after=bad_provenance)
        self.assertFalse(result["passed"])

    def test_item_exists_with_optional_field_expectations(self):
        after = make_snapshot(inventory=[item_record("inventory", 12, vnum=1234)])
        self.assertTrue(
            self.evaluate(
                "item_exists",
                {"window": "inventory", "cell": 12, "vnum": 1234},
                after=after,
            )["passed"]
        )
        self.assertFalse(
            self.evaluate(
                "item_exists",
                {"window": "inventory", "cell": 12, "vnum": 999},
                after=after,
            )["passed"]
        )
        self.assertFalse(
            self.evaluate(
                "item_exists", {"window": "inventory", "cell": 13}, after=after
            )["passed"]
        )

    def test_item_absent(self):
        after = make_snapshot(inventory=[item_record("inventory", 12)])
        self.assertTrue(
            self.evaluate(
                "item_absent", {"window": "inventory", "cell": 13}, after=after
            )["passed"]
        )
        self.assertFalse(
            self.evaluate(
                "item_absent", {"window": "inventory", "cell": 12}, after=after
            )["passed"]
        )

    def test_item_count_changed_from_and_to(self):
        before = make_snapshot(inventory=[item_record("inventory", 0, count=20)])
        after = make_snapshot(inventory=[item_record("inventory", 0, count=15)])
        self.assertTrue(
            self.evaluate(
                "item_count_changed",
                {"window": "inventory", "cell": 0, "from": 20, "to": 15},
                before=before,
                after=after,
            )["passed"]
        )
        self.assertFalse(
            self.evaluate(
                "item_count_changed",
                {"window": "inventory", "cell": 0, "from": 10},
                before=before,
                after=after,
            )["passed"]
        )
        self.assertFalse(
            self.evaluate(
                "item_count_changed",
                {"window": "inventory", "cell": 0},
                before=before,
                after=before,
            )["passed"]
        )

    def test_item_moved_requires_identity_preserving_transition(self):
        moved = item_record("inventory", 0, vnum=1234, count=20)
        arrived = dict(moved, handle=dict(moved["handle"], cell=3))
        before = make_snapshot(inventory=[moved])
        after = make_snapshot(inventory=[arrived])
        self.assertTrue(
            self.evaluate(
                "item_moved",
                {"window": "inventory", "source_cell": 0, "destination_cell": 3},
                before=before,
                after=after,
            )["passed"]
        )
        self.assertFalse(
            self.evaluate(
                "item_moved",
                {"window": "inventory", "source_cell": 0, "destination_cell": 3},
                before=before,
                after=make_snapshot(inventory=[moved, arrived]),
            )["passed"]
        )
        self.assertFalse(
            self.evaluate(
                "item_moved",
                {"window": "inventory", "source_cell": 0, "destination_cell": 3},
                before=before,
                after=make_snapshot(inventory=[]),
            )["passed"]
        )
        changed = item_record("inventory", 3, vnum=999, count=20)
        self.assertFalse(
            self.evaluate(
                "item_moved",
                {"window": "inventory", "source_cell": 0, "destination_cell": 3},
                before=before,
                after=make_snapshot(inventory=[changed]),
            )["passed"]
        )

    def test_equipment_slot_changed(self):
        sword = item_record("equipment", 0, vnum=10, equipped=True)
        before = make_snapshot(equipment=[])
        after = make_snapshot(equipment=[sword])
        self.assertTrue(
            self.evaluate(
                "equipment_slot_changed", {"slot": 0}, before=before, after=after
            )["passed"]
        )
        self.assertFalse(
            self.evaluate(
                "equipment_slot_changed", {"slot": 0}, before=after, after=after
            )["passed"]
        )
        with self.assertRaises(ScenarioError) as caught:
            self.evaluate(
                "equipment_slot_changed", {"slot": 32}, before=before, after=after
            )
        self.assertEqual(caught.exception.code, "assertion_invalid")

    def test_ground_item_disappeared(self):
        drop = {"cell": 5, "vnum": 27001}
        before = make_snapshot(ground_items=[drop])
        self.assertTrue(
            self.evaluate(
                "ground_item_disappeared",
                {"cell": 5, "vnum": 27001},
                before=before,
                after=make_snapshot(ground_items=[]),
            )["passed"]
        )
        self.assertFalse(
            self.evaluate(
                "ground_item_disappeared",
                {"cell": 5, "vnum": 27001},
                before=make_snapshot(ground_items=[]),
                after=before,
            )["passed"]
        )

    def test_yang_changed(self):
        before = make_snapshot(player={"gold": 100})
        after = make_snapshot(player={"gold": 60})
        self.assertTrue(
            self.evaluate(
                "yang_changed", {"from": 100, "to": 60}, before=before, after=after
            )["passed"]
        )
        self.assertFalse(
            self.evaluate("yang_changed", {}, before=before, after=before)["passed"]
        )

    def test_actor_disappeared_or_dead(self):
        alive = {"key": "mob-1", "dead": False}
        dead = {"key": "mob-1", "dead": True}
        before = make_snapshot(entities=[alive])
        self.assertTrue(
            self.evaluate(
                "actor_disappeared_or_dead",
                {"key": "mob-1"},
                before=before,
                after=make_snapshot(entities=[]),
            )["passed"]
        )
        self.assertTrue(
            self.evaluate(
                "actor_disappeared_or_dead",
                {"key": "mob-1"},
                before=before,
                after=make_snapshot(entities=[dead]),
            )["passed"]
        )
        self.assertFalse(
            self.evaluate(
                "actor_disappeared_or_dead",
                {"key": "mob-1"},
                before=before,
                after=before,
            )["passed"]
        )

    def test_player_point_threshold(self):
        after = make_snapshot(player={"hp": 500})
        self.assertTrue(
            self.evaluate(
                "player_point_threshold", {"field": "hp", "minimum": 500}, after=after
            )["passed"]
        )
        self.assertFalse(
            self.evaluate(
                "player_point_threshold", {"field": "hp", "minimum": 501}, after=after
            )["passed"]
        )

    def test_map_generation_changed(self):
        self.assertTrue(
            self.evaluate(
                "map_generation_changed",
                before=make_snapshot(map_generation=2),
                after=make_snapshot(map_generation=3),
            )["passed"]
        )
        self.assertFalse(
            self.evaluate(
                "map_generation_changed",
                before=make_snapshot(map_generation=2),
                after=make_snapshot(map_generation=2),
            )["passed"]
        )

    def test_no_relevant_state_changed(self):
        quiet = make_snapshot(revision=7)
        self.assertTrue(
            self.evaluate(
                "no_relevant_state_changed",
                {},
                before=quiet,
                after=make_snapshot(revision=7),
            )["passed"]
        )
        changed = make_snapshot(revision=8)
        self.assertFalse(
            self.evaluate(
                "no_relevant_state_changed", {}, before=quiet, after=changed
            )["passed"]
        )
        touched = make_snapshot(revision=7, inventory=[item_record("inventory", 0)])
        self.assertFalse(
            self.evaluate(
                "no_relevant_state_changed", {}, before=quiet, after=touched
            )["passed"]
        )

    def test_verifier_field_equal_reads_only_verifier_plane(self):
        self.assertTrue(
            self.evaluate(
                "verifier_field_equal",
                {"field": "gold", "expected": 100},
                verifier_after=verifier_snapshot(gold=100),
            )["passed"]
        )
        self.assertFalse(
            self.evaluate(
                "verifier_field_equal",
                {"field": "gold", "expected": 100},
                verifier_after=verifier_snapshot(gold=90),
            )["passed"]
        )

    def test_verifier_conserved_detects_drift(self):
        self.assertTrue(
            self.evaluate(
                "verifier_conserved",
                {"fields": ["gold"]},
                verifier_before=verifier_snapshot(gold=100),
                verifier_after=verifier_snapshot(gold=100),
            )["passed"]
        )
        result = self.evaluate(
            "verifier_conserved",
            {"fields": ["gold"]},
            verifier_before=verifier_snapshot(gold=100),
            verifier_after=verifier_snapshot(gold=40),
        )
        self.assertFalse(result["passed"])
        self.assertIn("gold", result["detail"])
        with self.assertRaises(ScenarioError) as caught:
            self.evaluate("verifier_conserved", {"fields": "gold"})
        self.assertEqual(caught.exception.code, "assertion_invalid")

    def test_window_and_parameter_validation(self):
        for kind, assertion in (
            ("item_exists", {"window": "ground", "cell": 0}),
            ("item_exists", {"window": "inventory", "cell": 90}),
            ("item_exists", {"window": "equipment", "cell": 32}),
            ("item_exists", {"window": "inventory"}),
            ("item_moved", {"window": "inventory", "source_cell": 0}),
        ):
            with self.assertRaises(ScenarioError) as caught:
                self.evaluate(kind, assertion)
            self.assertEqual(caught.exception.code, "assertion_invalid", assertion)

    def test_unknown_kind_rejected(self):
        with self.assertRaises(ScenarioError) as caught:
            self.evaluate("sql_query", {})
        self.assertEqual(caught.exception.code, "assertion_unknown")

    def test_run_assertions_aggregates_results_in_order(self):
        after = make_snapshot(inventory=[item_record("inventory", 0)])
        results = run_assertions(
            [
                {"kind": "item_exists", "window": "inventory", "cell": 0},
                {"kind": "item_absent", "window": "inventory", "cell": 1},
            ],
            after=after,
        )
        self.assertEqual(
            [result["kind"] for result in results], ["item_exists", "item_absent"]
        )
        self.assertTrue(all(result["passed"] for result in results))
        with self.assertRaises(ScenarioError) as caught:
            run_assertions([{"window": "inventory"}])
        self.assertEqual(caught.exception.code, "assertion_invalid")


if __name__ == "__main__":
    unittest.main()
