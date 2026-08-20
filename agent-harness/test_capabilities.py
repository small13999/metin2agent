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
        self.assertEqual(schema["properties"]["schema_version"]["const"], 1)

    def test_every_domain_keeps_evidence_dimensions_separate(self):
        required = set(validate_capabilities.DIMENSIONS)
        for domain in self.ledger["domains"].values():
            self.assertTrue(required.issubset(domain))
            self.assertFalse(domain["strict_benchmark"]["eligible"])

    def test_server_trace_cannot_imply_exact_reference_comparison(self):
        ledger = copy.deepcopy(self.ledger)
        domain = ledger["domains"]["movement_stop"]
        domain["exact_reference_client_comparison"]["status"] = "passed"
        errors = validate_capabilities.validate(ledger)
        self.assertTrue(any("without exact-reference evidence" in error for error in errors))

    def test_incomplete_domain_cannot_be_strict_eligible(self):
        ledger = copy.deepcopy(self.ledger)
        domain = ledger["domains"]["quests"]
        domain["strict_benchmark"] = {"eligible": True, "blockers": []}
        errors = validate_capabilities.validate(ledger)
        self.assertTrue(any("cannot be strict-eligible" in error for error in errors))

    def test_historical_observation_cannot_satisfy_strict_gate(self):
        ledger = copy.deepcopy(self.ledger)
        domain = ledger["domains"]["movement_stop"]
        domain["graphical_observer"]["status"] = "historical_observation"
        domain["exact_reference_client_comparison"]["status"] = "passed"
        domain["strict_benchmark"] = {"eligible": True, "blockers": []}
        domain["evidence"].append({
            "path": "linux-port/LIVE-FINDINGS-20260819.md",
            "type": "exact_reference_comparison",
            "dimensions": ["exact_reference_client_comparison"],
            "date": "2026-08-19",
            "source_commit": ledger["source_commit"],
            "tracked": True,
        })
        errors = validate_capabilities.validate(ledger)
        self.assertTrue(any("cannot be strict-eligible" in error for error in errors))

    def test_exact_reference_comparison_remains_not_run_everywhere(self):
        for domain in self.ledger["domains"].values():
            self.assertEqual(domain["exact_reference_client_comparison"]["status"], "not_run")

    def test_unsupported_live_and_graphical_pickup_claims_are_not_run(self):
        pickup = self.ledger["domains"]["pickup"]
        self.assertEqual(pickup["live_server_dispatch"]["status"], "not_run")
        self.assertEqual(pickup["graphical_observer"]["status"], "not_run")


if __name__ == "__main__":
    unittest.main()
