import copy
import json
import unittest
from pathlib import Path

import validate_capabilities


class CapabilityLedgerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.path = Path(__file__).with_name("capabilities.json")
        cls.ledger = json.loads(cls.path.read_text(encoding="utf-8"))

    def test_public_ledger_is_valid(self):
        self.assertEqual(validate_capabilities.validate(self.ledger), [])

    def test_schema_document_is_directly_parseable(self):
        schema_path = Path(__file__).with_name("capabilities.schema.json")
        schema = json.loads(schema_path.read_text(encoding="utf-8"))
        self.assertEqual(schema["$schema"], "https://json-schema.org/draft/2020-12/schema")
        self.assertEqual(schema["properties"]["schema_version"]["const"], 3)
        required = schema["$defs"]["evidence"]["required"]
        self.assertIn("scope", required)
        self.assertIn("outcome", required)

    def test_every_entry_is_an_independent_scenario(self):
        required_dimensions = set(validate_capabilities.DIMENSIONS)
        for key, scenario in self.ledger["domains"].items():
            self.assertEqual(scenario["scenario_id"], key)
            self.assertTrue(required_dimensions.issubset(scenario))
            self.assertFalse(scenario["strict_benchmark"]["eligible"])

    def test_required_combat_scenarios_replace_broad_claims(self):
        names = set(self.ledger["domains"])
        self.assertTrue(validate_capabilities.REQUIRED_SCENARIOS.issubset(names))
        self.assertTrue(validate_capabilities.RETIRED_BROAD_SCENARIOS.isdisjoint(names))

    def test_unarmed_evidence_does_not_imply_sword_combo(self):
        unarmed = self.ledger["domains"]["unarmed_normal_melee"]
        sword = self.ledger["domains"]["warrior_one_hand_sword_combo"]
        self.assertEqual(unarmed["graphical_observer"]["status"], "historical_observation")
        self.assertEqual(sword["graphical_observer"]["status"], "passed")
        self.assertNotEqual(unarmed["scenario_id"], sword["scenario_id"])

    def test_sword_evidence_does_not_imply_mounted_melee(self):
        sword = self.ledger["domains"]["warrior_one_hand_sword_combo"]
        mounted = self.ledger["domains"]["mounted_warrior_one_hand_melee"]
        self.assertEqual(sword["scenario_id"], "warrior_one_hand_sword_combo")
        self.assertEqual(mounted["scenario_id"], "mounted_warrior_one_hand_melee")
        self.assertNotEqual(sword["scenario_id"], mounted["scenario_id"])

    def test_primitive_melee_does_not_imply_autohunt(self):
        scenarios = self.ledger["domains"]
        self.assertNotEqual(
            scenarios["unarmed_normal_melee"]["scenario_id"],
            scenarios["foot_autohunt"]["scenario_id"],
        )
        self.assertNotEqual(
            scenarios["warrior_one_hand_sword_combo"]["scenario_id"],
            scenarios["mounted_autohunt"]["scenario_id"],
        )

    def test_current_pass_requires_current_passing_evidence(self):
        ledger = copy.deepcopy(self.ledger)
        scenario = ledger["domains"]["foot_autohunt"]
        current = next(
            item for item in scenario["evidence"]
            if item["scope"] == "current" and "live_server_dispatch" in item["dimensions"]
        )
        current["outcome"] = "failed"
        errors = validate_capabilities.validate(ledger)
        self.assertTrue(any("current pass without current passing evidence" in error for error in errors))

    def test_current_failure_requires_failed_evidence(self):
        ledger = copy.deepcopy(self.ledger)
        scenario = ledger["domains"]["revival"]
        failed = next(
            item for item in scenario["evidence"]
            if item["scope"] == "current" and "graphical_observer" in item["dimensions"]
        )
        failed["outcome"] = "passed"
        errors = validate_capabilities.validate(ledger)
        self.assertTrue(any("current failure without current failed evidence" in error for error in errors))

    def test_historical_scope_cannot_satisfy_current_gate(self):
        ledger = copy.deepcopy(self.ledger)
        scenario = ledger["domains"]["warrior_one_hand_sword_combo"]
        current = next(
            item for item in scenario["evidence"]
            if item["scope"] == "current" and "graphical_observer" in item["dimensions"]
        )
        current["scope"] = "historical"
        current["source_commit"] = "7438f34c98e17ddd57c72d819fb7a708988fe318"
        errors = validate_capabilities.validate(ledger)
        self.assertTrue(any("current pass without current passing evidence" in error for error in errors))

    def test_server_trace_cannot_imply_exact_reference_comparison(self):
        ledger = copy.deepcopy(self.ledger)
        scenario = ledger["domains"]["movement_stop"]
        scenario["exact_reference_client_comparison"]["status"] = "passed"
        errors = validate_capabilities.validate(ledger)
        self.assertTrue(any("without exact-reference evidence" in error for error in errors))

    def test_incomplete_scenario_cannot_be_strict_eligible(self):
        ledger = copy.deepcopy(self.ledger)
        scenario = ledger["domains"]["quests"]
        scenario["strict_benchmark"] = {"eligible": True, "blockers": []}
        errors = validate_capabilities.validate(ledger)
        self.assertTrue(any("cannot be strict-eligible" in error for error in errors))

    def test_historical_observation_cannot_satisfy_strict_gate(self):
        ledger = copy.deepcopy(self.ledger)
        scenario = ledger["domains"]["unarmed_normal_melee"]
        scenario["exact_reference_client_comparison"]["status"] = "passed"
        scenario["strict_benchmark"] = {"eligible": True, "blockers": []}
        scenario["evidence"].append({
            "path": "linux-port/LIVE-FINDINGS-20260819.md",
            "type": "exact_reference_comparison",
            "dimensions": ["exact_reference_client_comparison"],
            "date": "2026-08-20",
            "source_commit": ledger["source_commit"],
            "tracked": True,
            "scope": "current",
            "outcome": "passed",
        })
        errors = validate_capabilities.validate(ledger)
        self.assertTrue(any("cannot be strict-eligible" in error for error in errors))

    def test_exact_reference_comparison_remains_not_run_everywhere(self):
        for scenario in self.ledger["domains"].values():
            self.assertEqual(scenario["exact_reference_client_comparison"]["status"], "not_run")

    def test_pickup_prerequisite_attempt_is_not_a_pickup_failure(self):
        pickup = self.ledger["domains"]["pickup"]
        self.assertEqual(pickup["live_server_dispatch"]["status"], "passed")
        self.assertEqual(pickup["graphical_observer"]["status"], "not_exercised")
        prior = [
            item for item in pickup["evidence"]
            if item["scope"] == "historical" and item["outcome"] == "not_exercised"
        ]
        self.assertTrue(prior)

    def test_collision_and_packet_movement_are_separate(self):
        scenarios = self.ledger["domains"]
        self.assertEqual(scenarios["movement_stop"]["scenario_id"], "movement_stop")
        self.assertEqual(
            scenarios["collision_safe_movement"]["scenario_id"],
            "collision_safe_movement",
        )

    def test_primitive_and_autohunt_pickup_are_separate(self):
        scenarios = self.ledger["domains"]
        self.assertEqual(scenarios["pickup"]["scenario_id"], "pickup")
        self.assertEqual(
            scenarios["autohunt_looting"]["scenario_id"],
            "autohunt_looting",
        )

    def test_missed_observer_action_is_not_a_failure(self):
        ledger = copy.deepcopy(self.ledger)
        scenario = ledger["domains"]["pickup"]
        scenario["evidence"].append({
            "path": "linux-port/LIVE-FINDINGS-20260819.md",
            "type": "graphical_observation",
            "dimensions": ["graphical_observer"],
            "date": "2026-08-20",
            "source_commit": ledger["source_commit"],
            "tracked": True,
            "scope": "current",
            "outcome": "failed",
        })
        errors = validate_capabilities.validate(ledger)
        self.assertTrue(any("not_exercised but has a current pass or failure" in error for error in errors))


class ScenarioIdContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.path = Path(__file__).with_name("capabilities.json")
        cls.ledger = json.loads(cls.path.read_text(encoding="utf-8"))

    def test_required_scenario_ids_are_pinned(self):
        self.assertEqual(
            validate_capabilities.REQUIRED_SCENARIOS,
            {
                "unarmed_normal_melee",
                "warrior_one_hand_sword_combo",
                "mounted_warrior_one_hand_melee",
                "multi_victim_resolution",
                "push_synchronization",
                "foot_autohunt",
                "mounted_autohunt",
                "pickup",
                "revival",
                "session_soak",
                "collision_safe_movement",
                "autohunt_looting",
                "inventory_snapshot_completeness",
                "inventory_move",
                "inventory_equip",
                "inventory_unequip",
                "inventory_split_stack",
                "inventory_merge_stack",
                "inventory_reject_incompatible_merge",
                "inventory_full",
                "inventory_stale_handle",
                "inventory_identical_ambiguity",
                "inventory_session_persistence",
            },
        )

    def test_retired_broad_scenario_ids_are_pinned(self):
        self.assertEqual(
            validate_capabilities.RETIRED_BROAD_SCENARIOS,
            {
                "unmounted_normal_melee",
                "mounted_normal_melee",
                "autohunt",
                "inventory_equipment",
            },
        )

    def test_every_required_scenario_has_a_matching_ledger_entry(self):
        for name in validate_capabilities.REQUIRED_SCENARIOS:
            self.assertIn(name, self.ledger["domains"])
            self.assertEqual(self.ledger["domains"][name]["scenario_id"], name)

    def test_retired_scenarios_are_rejected_when_reintroduced(self):
        ledger = copy.deepcopy(self.ledger)
        self.assertEqual(validate_capabilities.validate(ledger), [])
        ledger["domains"]["autohunt"] = self._minimal_domain("autohunt")
        errors = validate_capabilities.validate(ledger)
        self.assertTrue(any("retired broad scenarios remain" in error for error in errors))

    @staticmethod
    def _minimal_domain(scenario_id):
        return {
            "scenario_id": scenario_id,
            "implementation": {"status": "implemented"},
            "unit_tests": {"status": "passed"},
            "live_server_dispatch": {"status": "not_run"},
            "graphical_observer": {"status": "not_run"},
            "exact_reference_client_comparison": {"status": "not_run"},
            "strict_benchmark": {"eligible": False, "blockers": ["not attempted"]},
            "evidence": [
                {
                    "path": "agent-harness/evidence.py",
                    "tracked": True,
                    "source_commit": "a" * 40,
                    "date": "2026-08-21",
                    "type": "implementation",
                    "dimensions": ["implementation"],
                    "scope": "current",
                    "outcome": "passed",
                }
            ],
        }

if __name__ == "__main__":
    unittest.main()
