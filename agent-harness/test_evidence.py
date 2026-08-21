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

import evidence  # noqa: E402
from evidence import (  # noqa: E402
    EvidenceBundle,
    EvidenceError,
    new_bundle,
    redact,
    scan_violations,
)


def write_full_bundle(bundle: EvidenceBundle) -> None:
    bundle.write("manifest.json", {
        "run_id": "lab-20260821T000000Z-1234abcd",
        "fixture": {"login": "m2labcdef1234", "character": "M2LABCDEF1234"},
    })
    bundle.write("setup.json", {
        "namespace": {"login": "m2labcdef1234", "character": "M2LABCDEF1234"},
        "setup_generation": 1,
        "phases_entered": [{"phase": "administrative_setup", "at": "t0"}],
        "provenance_counts": {"administrative_setup": 1},
    })
    bundle.write("player-before.json", {"view_revision": 10})
    bundle.write("player-after.json", {"view_revision": 12})
    bundle.write("assertions.json", {"passed": 2, "failed": 0, "total": 2, "assertions": []})
    bundle.write("client-trace-summary.json", {"events": 5})
    bundle.write("server-trace-summary.json", {"events": 7})
    bundle.write("verifier-before.json", {"provenance": "verifier_only"})
    bundle.write("verifier-after.json", {"provenance": "verifier_only"})
    bundle.ensure_log("deltas.jsonl")
    bundle.append("deltas.jsonl", {"schema_version": 1, "event_id": "e1", "type": "yang_changed"})
    bundle.ensure_log("actions.jsonl")
    bundle.append("actions.jsonl", {"schema_version": 1, "action_id": "a1"})
    bundle.write_result({
        "success": True,
        "failure": None,
        "player_evidence_valid": True,
    })


class RedactionTests(unittest.TestCase):
    def test_secret_keys_are_replaced(self):
        password_value = "".join(("hunter", str(2)))
        api_key_value = "-".join(("k", str(123)))
        auth_token_value = "-".join(("t", str(123)))
        payload = {
            "password": password_value,
            "api_key": api_key_value,
            "auth_token": auth_token_value,
            "db_password_hash": "x",
            "nested": {"salt": "s", "cipher": "c"},
        }
        redacted = redact(payload)
        serialized = json.dumps(redacted)
        self.assertNotIn(password_value, serialized)
        self.assertNotIn(api_key_value, serialized)
        self.assertEqual(redacted["password"], evidence.REDACTED_SECRET)
        self.assertEqual(redacted["nested"]["salt"], evidence.REDACTED_SECRET)
        for key, value in payload.items():
            if isinstance(value, str):
                self.assertNotIn(value, json.dumps(redacted))

    def test_database_ids_replaced_but_opaque_ids_kept(self):
        payload = {
            "player_id": 42,
            "owner_id": 7,
            "account_id": 9,
            "id": 3,
            "run_id": "lab-20260821T000000Z-1234abcd",
            "event_id": "evt-1",
            "action_id": "act-1",
        }
        redacted = redact(payload)
        self.assertEqual(redacted["player_id"], evidence.REDACTED_DATABASE_ID)
        self.assertEqual(redacted["owner_id"], evidence.REDACTED_DATABASE_ID)
        self.assertEqual(redacted["account_id"], evidence.REDACTED_DATABASE_ID)
        self.assertEqual(redacted["id"], evidence.REDACTED_DATABASE_ID)
        self.assertEqual(redacted["run_id"], payload["run_id"])
        self.assertEqual(redacted["event_id"], "evt-1")
        self.assertEqual(redacted["action_id"], "act-1")

    def test_raw_payload_and_personal_keys(self):
        payload = {
            "raw_packet": "aa bb cc",
            "payload_hex": "deadbeef",
            "raw_view": {"x": 1},
            "contact": {"email": "person@example.com"},
            "ip": "10.1.2.3",
        }
        redacted = redact(payload)
        self.assertEqual(redacted["raw_packet"], evidence.REDACTED_RAW_PAYLOAD)
        self.assertEqual(redacted["payload_hex"], evidence.REDACTED_RAW_PAYLOAD)
        self.assertEqual(redacted["raw_view"], evidence.REDACTED_RAW_PAYLOAD)
        self.assertEqual(redacted["contact"]["email"], evidence.REDACTED_PERSONAL_DATA)
        self.assertEqual(redacted["ip"], evidence.REDACTED_PERSONAL_DATA)

    def test_secret_looking_values_under_neutral_keys(self):
        mysql_hash = "*" + "A1F2" * 10  # 40 hex chars, MySQL PASSWORD format
        blob = "QmFzZTY0IHNlY3JldCBibG9iIHRleHQhIQ=="[:40] + "extra+/"
        payload = {"hash": mysql_hash, "blob": blob, "note": "plain text"}
        redacted = redact(payload)
        self.assertEqual(redacted["hash"], evidence.REDACTED_SECRET)
        self.assertEqual(redacted["blob"], evidence.REDACTED_SECRET)
        self.assertEqual(redacted["note"], "plain text")

    def test_digests_and_fingerprints_survive(self):
        digest = "a" * 64
        payload = {"configuration_sha256": digest, "digests": [digest, "b" * 32]}
        redacted = redact(payload)
        self.assertEqual(redacted["configuration_sha256"], digest)
        self.assertEqual(redacted["digests"], [digest, "b" * 32])

    def test_strict_mode_raises_instead_of_replacing(self):
        payload = {"password": "".join(("hunter", str(2))), "player_id": 5}
        with self.assertRaises(EvidenceError) as caught:
            redact(payload, strict=True)
        self.assertEqual(caught.exception.code, "redaction_required")
        self.assertIn("secret", str(caught.exception))
        self.assertIn("database_id", str(caught.exception))

    def test_recursion_lists_tuples_and_deep_copy(self):
        mysql_hash = "*" + "A1F2" * 10
        payload = {"items": [{"password": "x"}, (mysql_hash,)], "keep": ("plain",)}
        original = json.dumps(payload, sort_keys=True)
        redacted = redact(payload)
        self.assertEqual(json.dumps(payload, sort_keys=True), original)
        self.assertEqual(redacted["items"][0]["password"], evidence.REDACTED_SECRET)
        self.assertEqual(redacted["items"][1], [evidence.REDACTED_SECRET])
        self.assertEqual(redacted["keep"], ["plain"])

    def test_scan_violations_reports_paths(self):
        violations = scan_violations({"a": [{"password": "x"}]})
        self.assertEqual(violations, ["$.a[0].password: secret"])


class BundleTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.run_dir = Path(self.temp.name) / "lab-20260821T000000Z-1234abcd"
        self.bundle = new_bundle(self.run_dir)

    def tearDown(self):
        self.temp.cleanup()

    def test_unknown_artifact_rejected(self):
        with self.assertRaises(EvidenceError) as caught:
            self.bundle.write("notes.txt", {})
        self.assertEqual(caught.exception.code, "unknown_artifact")

    def test_jsonl_artifacts_reject_write_and_accept_append(self):
        with self.assertRaises(EvidenceError):
            self.bundle.write("deltas.jsonl", {})
        with self.assertRaises(EvidenceError):
            self.bundle.append("manifest.json", {})
        self.bundle.append("deltas.jsonl", {"schema_version": 1, "event_id": "e1"})
        self.bundle.append("deltas.jsonl", {"schema_version": 1, "event_id": "e2"})
        self.assertEqual([e["event_id"] for e in self.bundle.load("deltas.jsonl")], ["e1", "e2"])
        with self.assertRaises(EvidenceError):
            self.bundle.append("deltas.jsonl", {"schema_version": 9})

    def test_overwrite_refused_and_schema_version_enforced(self):
        self.bundle.write("manifest.json", {"run_id": "r1"})
        with self.assertRaises(EvidenceError) as caught:
            self.bundle.write("manifest.json", {"run_id": "r2"})
        self.assertEqual(caught.exception.code, "artifact_immutable")
        with self.assertRaises(EvidenceError) as caught:
            self.bundle.write("setup.json", {"schema_version": 2})
        self.assertEqual(caught.exception.code, "value_invalid")
        stored = json.loads((self.run_dir / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(stored["schema_version"], evidence.SCHEMA_VERSION)

    def test_write_rejects_secret_material_before_touching_disk(self):
        secret_value = "".join(("hunter", str(2)))
        with self.assertRaises(EvidenceError) as caught:
            self.bundle.write(
                "player-before.json", {"password": secret_value, "player_id": 5}
            )
        self.assertEqual(caught.exception.code, "redaction_required")
        self.assertFalse((self.run_dir / "player-before.json").exists())

    def test_append_rejects_secret_material(self):
        with self.assertRaises(EvidenceError) as caught:
            self.bundle.append(
                "deltas.jsonl", {"schema_version": 1, "event_id": "e1", "token": "t"}
            )
        self.assertEqual(caught.exception.code, "redaction_required")
        self.assertFalse((self.run_dir / "deltas.jsonl").exists())

    def test_result_written_once_and_read_only(self):
        self.bundle.write_result({"success": True, "failure": None})
        with self.assertRaises(EvidenceError) as caught:
            self.bundle.write_result({"success": False, "failure": {"kind": "fixture_defect"}})
        self.assertEqual(caught.exception.code, "result_immutable")
        mode = (self.run_dir / "result.json").stat().st_mode & 0o777
        self.assertEqual(mode, 0o444)
        stored = self.bundle.load("result.json")
        self.assertTrue(stored["success"])

    def test_missing_files_and_completion(self):
        self.assertEqual(len(self.bundle.missing_files()), len(evidence.REQUIRED_FILES))
        self.assertEqual(len(evidence.REQUIRED_FILES), 12)
        with self.assertRaises(EvidenceError) as caught:
            self.bundle.summary()
        self.assertEqual(caught.exception.code, "bundle_incomplete")
        write_full_bundle(self.bundle)
        self.assertTrue(self.bundle.is_complete())
        self.assertEqual(self.bundle.missing_files(), [])
        counts = self.bundle.line_counts()
        self.assertEqual(counts["deltas.jsonl"], 1)
        self.assertEqual(counts["actions.jsonl"], 1)


class SummaryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.run_dir = Path(self.temp.name) / "run"
        self.bundle = new_bundle(self.run_dir)

    def tearDown(self):
        self.temp.cleanup()

    def test_summary_from_finalized_bundle(self):
        write_full_bundle(self.bundle)
        text = self.bundle.summary()
        self.assertIn("lab-20260821T000000Z-1234abcd", text)
        self.assertIn("m2labcdef1234", text)
        self.assertIn("administrative_setup", text)
        self.assertIn("2/2", text)
        self.assertIn("success", text)
        self.assertIn("player_evidence_valid: True", text)

    def test_summary_rejects_tampered_artifact_with_secret(self):
        write_full_bundle(self.bundle)
        manifest = json.loads((self.run_dir / "manifest.json").read_text(encoding="utf-8"))
        manifest["password"] = "hunter2"
        (self.run_dir / "manifest.json").write_text(
            json.dumps(manifest, indent=2), encoding="utf-8"
        )
        with self.assertRaises(EvidenceError) as caught:
            self.bundle.summary()
        self.assertEqual(caught.exception.code, "redaction_required")


if __name__ == "__main__":
    unittest.main()
