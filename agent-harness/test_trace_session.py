"""Deterministic tests for the run-scoped trace session manager.

Proves the frozen trace-session contract from
``agent-harness/DEVELOPMENT-TOOLKIT.md`` ("Trace sessions and evidence"):
unique cryptographic run/lane ids, the exclusive lane lease, stale lane
rejection, fresh client/server allocation, automatic exhausted-lane
repair before gameplay, sealed repair once the player phase begins,
reset/truncation/stale-prefix detection, bounded event and byte
enforcement, offset/digest summaries, and raw-payload exclusion.

Runs fully on an in-memory filesystem with a fixed clock, so the suite
is deterministic and touches no disk.
"""

import datetime as dt
import hashlib
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import trace_session as ts

FIXED_NOW = dt.datetime(2026, 8, 21, 12, 0, 0, tzinfo=dt.timezone.utc)
CLIENT_PATH = "traces/client.jsonl"
SERVER_PATH = "traces/server.jsonl"


def fixed_runtime(filesystem=None):
    return ts.TraceRuntime(
        utc_now=lambda: FIXED_NOW,
        filesystem=filesystem or ts.MemoryTraceFilesystem(),
    )


class TraceSessionTestCase(unittest.TestCase):
    def setUp(self):
        self.fs = ts.MemoryTraceFilesystem()
        self.leases = ts.LaneLeaseRegistry()
        self.session = ts.TraceSession(
            client_instance_id="m2c-test",
            character="Bot",
            runtime=fixed_runtime(self.fs),
            leases=self.leases,
        )

    def allocate_client(self, path=CLIENT_PATH, budget=None):
        return self.session.allocate_client_lane(path=path, budget=budget)

    def allocate_server(self, path=SERVER_PATH, budget=None, calls=None):
        calls = [] if calls is None else calls
        record = self.session.allocate_server_lane(
            stop_writer=lambda: calls.append("stop"),
            start_writer=lambda: calls.append("start"),
            path=path,
            budget=budget,
        )
        return record, calls

    def lane_entry(self, manifest, record):
        return manifest["lanes"][record["lane_id"]]


class IdentityTests(TraceSessionTestCase):
    def test_run_ids_are_cryptographically_unique_and_formatted(self):
        ids = {ts.generate_run_id(lambda: FIXED_NOW) for _ in range(500)}
        self.assertEqual(len(ids), 500)
        for run_id in ids:
            self.assertRegex(run_id, ts.RUN_ID_RE)
            self.assertIn("20260821T120000Z", run_id)

    def test_lane_ids_are_cryptographically_unique_and_formatted(self):
        ids = {ts.generate_lane_id() for _ in range(500)}
        self.assertEqual(len(ids), 500)
        for lane_id in ids:
            self.assertRegex(lane_id, ts.LANE_ID_RE)

    def test_sessions_get_distinct_run_ids_under_same_clock(self):
        runtime = fixed_runtime(self.fs)
        first = ts.TraceSession(
            client_instance_id="m2c-test",
            character="Bot",
            runtime=runtime,
            leases=ts.LaneLeaseRegistry(),
        )
        second = ts.TraceSession(
            client_instance_id="m2c-test",
            character="Bot",
            runtime=runtime,
            leases=ts.LaneLeaseRegistry(),
        )
        self.assertNotEqual(first.run_id, second.run_id)


class LeaseTests(TraceSessionTestCase):
    def test_lane_path_is_exclusively_leased_across_sessions(self):
        first = ts.TraceSession(
            client_instance_id="m2c-test",
            character="Bot",
            runtime=fixed_runtime(self.fs),
            leases=self.leases,
        )
        second = ts.TraceSession(
            client_instance_id="m2c-test",
            character="Bot",
            runtime=fixed_runtime(self.fs),
            leases=self.leases,
        )
        first.allocate_client_lane(path=CLIENT_PATH)
        with self.assertRaises(ts.TraceSessionError) as caught:
            second.allocate_client_lane(path=CLIENT_PATH)
        self.assertEqual(caught.exception.code, "lane_leased")
        first.release()
        self.assertIsNone(self.leases.holder(CLIENT_PATH))

    def test_second_lane_on_same_path_conflicts_within_one_session(self):
        self.allocate_client()
        with self.assertRaises(ts.TraceSessionError) as caught:
            self.session.allocate_client_lane(path=CLIENT_PATH)
        self.assertEqual(caught.exception.code, "lane_leased")

    def test_release_is_idempotent_and_frees_the_lease(self):
        record = self.allocate_client()
        self.session.release()
        self.session.release()
        self.assertIsNone(self.leases.holder(record["path"]))


class FreshAllocationTests(TraceSessionTestCase):
    def test_client_lane_rejects_preexisting_content(self):
        stale = b'{"older_run": true}\n'
        self.fs.write(CLIENT_PATH, stale)
        with self.assertRaises(ts.TraceSessionError) as caught:
            self.allocate_client()
        self.assertEqual(caught.exception.code, "lane_not_fresh")
        self.assertEqual(self.fs.read(CLIENT_PATH), stale)
        self.assertEqual(self.session.readiness()["lanes"], [])

    def test_client_lane_allocates_a_fresh_identity_header(self):
        record = self.allocate_client()
        blob = self.fs.read(CLIENT_PATH)
        first, separator, _rest = blob.partition(b"\n")
        self.assertTrue(separator)
        header = json.loads(first)
        self.assertEqual(header["kind"], ts.HEADER_KIND)
        self.assertEqual(header["run_id"], self.session.run_id)
        self.assertEqual(header["lane_id"], record["lane_id"])
        self.assertEqual(header["client_instance_id"], "m2c-test")
        self.assertEqual(record["start_offset"], len(first) + 1)
        report = self.session.readiness()
        self.assertTrue(report["ok"])
        self.assertEqual(report["lanes"][0]["events"], 0)

    def test_server_lane_stops_resets_then_starts_the_writer(self):
        self.fs.write(SERVER_PATH, b"stale writer output\n")
        record, calls = self.allocate_server()
        self.assertEqual(calls, ["stop", "start"])
        content = self.fs.read(SERVER_PATH)
        self.assertEqual(record["resets"], 1)
        self.assertEqual(record["start_offset"], len(content))
        header = json.loads(content.partition(b"\n")[0])
        self.assertEqual(header["run_id"], self.session.run_id)
        self.assertTrue(self.session.readiness()["ok"])

    def test_server_lane_requires_writer_callbacks(self):
        with self.assertRaises(ts.TraceSessionError) as caught:
            self.session.allocate_server_lane(path=SERVER_PATH)
        self.assertEqual(caught.exception.code, "invalid_configuration")
        self.assertEqual(self.session.readiness()["lanes"], [])

    def test_server_allocation_rolls_back_when_stop_fails(self):
        stale = b"stale writer output\n"
        self.fs.write(SERVER_PATH, stale)

        def stuck():
            raise RuntimeError("writer stuck")

        with self.assertRaises(ts.TraceSessionError) as caught:
            self.session.allocate_server_lane(
                stop_writer=stuck,
                start_writer=lambda: None,
                path=SERVER_PATH,
            )
        self.assertEqual(caught.exception.code, "writer_failed")
        self.assertEqual(caught.exception.details["stage"], "stop_writer")
        self.assertEqual(self.fs.read(SERVER_PATH), stale)
        self.assertEqual(self.session.readiness()["lanes"], [])


class ReadinessRepairTests(TraceSessionTestCase):
    def test_first_readiness_repairs_exhausted_server_lane(self):
        calls = []
        record, calls = self.allocate_server(
            budget=ts.TraceBudget(max_bytes=512, max_events=100),
            calls=calls,
        )
        self.fs.write(SERVER_PATH, b"x" * 300, append=True)
        report = self.session.readiness()
        self.assertFalse(report["ok"])
        self.assertEqual(report["failures"][0]["code"], "budget_exhausted")
        ready = self.session.ensure_ready()
        self.assertTrue(ready["ok"])
        self.assertEqual(calls, ["stop", "start", "stop", "start"])
        self.assertEqual(ready["lanes"][0]["size"], record["start_offset"])
        manifest = self.session.finalize()
        self.assertEqual(self.lane_entry(manifest, record)["resets"], 2)
        self.assertTrue(manifest["healthy"])

    def test_first_readiness_repairs_exhausted_client_lane(self):
        record = self.allocate_client(budget=ts.TraceBudget(max_bytes=4096, max_events=2))
        self.session.record_event(record["lane_id"], {"n": 1})
        self.session.record_event(record["lane_id"], {"n": 2})
        with self.assertRaises(ts.TraceSessionError) as caught:
            self.session.record_event(record["lane_id"], {"n": 3})
        self.assertEqual(caught.exception.code, "budget_exhausted")
        self.assertEqual(caught.exception.details["resource"], "events")
        ready = self.session.ensure_ready()
        self.assertTrue(ready["ok"])
        self.assertEqual(
            self.session.record_event(record["lane_id"], {"n": 4})["events"],
            1,
        )

    def test_no_repair_after_the_player_phase_begins(self):
        calls = []
        record, calls = self.allocate_server(
            budget=ts.TraceBudget(max_bytes=512, max_events=100),
            calls=calls,
        )
        self.session.begin_player_actions()
        self.assertEqual(self.session.phase, ts.PHASE_PLAYER_ACTIONS)
        self.fs.write(SERVER_PATH, b"x" * 300, append=True)
        with self.assertRaises(ts.TraceSessionError) as caught:
            self.session.ensure_ready()
        self.assertEqual(caught.exception.code, "repair_sealed")
        self.assertEqual(caught.exception.details["failures"][0]["code"], "budget_exhausted")
        self.assertEqual(calls, ["stop", "start"])
        manifest = self.session.finalize()
        entry = self.lane_entry(manifest, record)
        self.assertEqual(entry["resets"], 1)
        self.assertFalse(manifest["healthy"])
        self.assertEqual(entry["failures"][0]["code"], "budget_exhausted")

    def test_begin_player_actions_gates_then_seals(self):
        with self.assertRaises(ts.TraceSessionError) as caught:
            self.session.begin_player_actions()
        self.assertEqual(caught.exception.code, "invalid_configuration")
        self.allocate_client()
        self.allocate_server()
        ready = self.session.begin_player_actions()
        self.assertTrue(ready["ok"])
        self.assertEqual(self.session.phase, ts.PHASE_PLAYER_ACTIONS)
        self.assertTrue(self.session.ready)
        with self.assertRaises(ts.TraceSessionError) as caught:
            self.session.begin_player_actions()
        self.assertEqual(caught.exception.code, "invalid_configuration")

    def test_begin_player_actions_repairs_broken_lane_before_sealing(self):
        record = self.allocate_client(budget=ts.TraceBudget(max_bytes=4096, max_events=1))
        self.session.record_event(record["lane_id"], {"n": 1})
        ready = self.session.begin_player_actions()
        self.assertTrue(ready["ok"])
        self.assertEqual(self.session.phase, ts.PHASE_PLAYER_ACTIONS)
        self.assertEqual(
            self.session.record_event(record["lane_id"], {"n": 2})["events"],
            1,
        )


class DetectionTests(TraceSessionTestCase):
    def test_reset_detected_when_lane_file_vanishes(self):
        record = self.allocate_client()
        self.fs.delete(CLIENT_PATH)
        report = self.session.readiness()
        self.assertFalse(report["ok"])
        self.assertEqual(report["failures"][0]["code"], "lane_reset")
        with self.assertRaises(ts.TraceSessionError) as caught:
            self.session.record_event(record["lane_id"], {"n": 1})
        self.assertEqual(caught.exception.code, "lane_reset")

    def test_truncation_detected_below_start_offset(self):
        self.allocate_client()
        self.fs.write(CLIENT_PATH, b"tiny\n")
        report = self.session.readiness()
        self.assertFalse(report["ok"])
        self.assertEqual(report["failures"][0]["code"], "lane_truncated")

    def test_stale_prefix_rejected_from_foreign_run(self):
        record = self.allocate_client()
        foreign = json.dumps(
            {
                "schema_version": 1,
                "kind": ts.HEADER_KIND,
                "run_id": "tr-20200101T000000Z-" + "a" * 12,
                "lane_id": "lane-" + "b" * 16,
            }
        ).encode("utf-8") + b"\n"
        self.fs.write(CLIENT_PATH, foreign + b"x" * record["start_offset"])
        report = self.session.readiness()
        self.assertFalse(report["ok"])
        self.assertEqual(report["failures"][0]["code"], "stale_prefix")

    def test_stale_prefix_rejected_when_unparseable(self):
        record = self.allocate_client()
        self.fs.write(CLIENT_PATH, b"corrupt output\n" + b"y" * record["start_offset"])
        report = self.session.readiness()
        self.assertFalse(report["ok"])
        self.assertEqual(report["failures"][0]["code"], "stale_prefix")


class BudgetTests(TraceSessionTestCase):
    def test_event_budget_is_enforced_exactly(self):
        record = self.allocate_client(budget=ts.TraceBudget(max_bytes=4096, max_events=3))
        for sequence in range(2):
            result = self.session.record_event(record["lane_id"], {"seq": sequence})
            self.assertEqual(result["events"], sequence + 1)
        report = self.session.readiness()
        self.assertTrue(report["ok"])
        self.assertEqual(report["lanes"][0]["events"], 2)
        self.assertEqual(
            self.session.record_event(record["lane_id"], {"seq": 2})["events"],
            3,
        )
        with self.assertRaises(ts.TraceSessionError) as caught:
            self.session.record_event(record["lane_id"], {"seq": 4})
        self.assertEqual(caught.exception.code, "budget_exhausted")
        self.assertEqual(caught.exception.details["resource"], "events")
        exhausted = self.session.readiness()
        self.assertFalse(exhausted["ok"])
        self.assertEqual(exhausted["failures"][0]["code"], "budget_exhausted")

    def test_byte_budget_rejection_leaves_the_lane_file_intact(self):
        record = self.allocate_client(budget=ts.TraceBudget(max_bytes=512, max_events=100))
        size_before = self.fs.size(CLIENT_PATH)
        with self.assertRaises(ts.TraceSessionError) as caught:
            self.session.record_event(record["lane_id"], {"blob": "z" * 600})
        self.assertEqual(caught.exception.code, "budget_exhausted")
        self.assertEqual(caught.exception.details["resource"], "bytes")
        self.assertEqual(self.fs.size(CLIENT_PATH), size_before)
        rejected = self.session.readiness()
        self.assertFalse(rejected["ok"])
        self.assertEqual(rejected["failures"][0]["code"], "budget_exhausted")

    def test_budget_configuration_is_validated(self):
        for bad in (0, -1, True, 1.5, "64"):
            with self.assertRaises(ts.TraceSessionError) as caught:
                ts.TraceBudget(max_bytes=bad)
            self.assertEqual(caught.exception.code, "invalid_configuration")
        with self.assertRaises(ts.TraceSessionError) as caught:
            ts.TraceBudget(max_events=0)
        self.assertEqual(caught.exception.code, "invalid_configuration")


class SummaryTests(TraceSessionTestCase):
    def test_finalize_reports_offsets_event_counts_and_digest(self):
        record = self.allocate_client()
        payloads = [{"seq": 1}, {"seq": 2}, {"seq": 3}]
        lines = b"".join(
            (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
            for payload in payloads
        )
        for payload in payloads:
            self.session.record_event(record["lane_id"], payload)
        content = self.fs.read(CLIENT_PATH)
        self.assertEqual(content, content[: record["start_offset"]] + lines)
        manifest = self.session.finalize()
        entry = self.lane_entry(manifest, record)
        self.assertEqual(entry["start_offset"], record["start_offset"])
        self.assertEqual(entry["end_offset"], len(content))
        self.assertEqual(entry["events"], 3)
        self.assertEqual(entry["sha256"], hashlib.sha256(content).hexdigest())
        self.assertTrue(manifest["healthy"])

    def test_manifest_carries_run_client_action_revision_correlation(self):
        record = self.allocate_client()
        self.session.record_action("act-1", revision_before=10, revision_after=11)
        manifest = self.session.finalize()
        self.assertEqual(manifest["schema_version"], 1)
        self.assertEqual(manifest["artifact"], "trace_manifest")
        self.assertEqual(manifest["run_id"], self.session.run_id)
        self.assertEqual(manifest["client_instance_id"], "m2c-test")
        self.assertEqual(manifest["character_correlation"], ts.hash_correlation("Bot"))
        self.assertEqual(manifest["phase"], ts.PHASE_ADMINISTRATIVE_SETUP)
        self.assertEqual(
            manifest["limits"][record["lane_id"]],
            {"max_bytes": ts.DEFAULT_MAX_BYTES, "max_events": ts.DEFAULT_MAX_EVENTS},
        )
        self.assertEqual(len(manifest["actions"]), 1)
        action = manifest["actions"][0]
        self.assertEqual(action["action_id"], "act-1")
        self.assertEqual(action["revision_before"], 10)
        self.assertEqual(action["revision_after"], 11)
        self.assertEqual(action["kind"], "semantic_action")

    def test_action_history_is_bounded(self):
        session = ts.TraceSession(
            client_instance_id="m2c-test",
            character="Bot",
            runtime=fixed_runtime(self.fs),
            leases=ts.LaneLeaseRegistry(),
            action_history=3,
        )
        for index in range(10):
            session.record_action(f"act-{index}")
        actions = session.finalize()["actions"]
        self.assertEqual([action["action_id"] for action in actions], ["act-7", "act-8", "act-9"])


class RawExclusionTests(TraceSessionTestCase):
    def test_summaries_exclude_raw_payloads_and_raw_identity(self):
        record = self.allocate_client()
        secret = "SECRET-PAYLOAD-MARKER"
        self.session.record_event(record["lane_id"], {"note": secret, "vnum": 19})
        self.session.record_action("act-1", revision_before=1, revision_after=2)
        artifacts = [self.session.finalize(), self.session.readiness()]
        for artifact in artifacts:
            serialized = json.dumps(artifact)
            self.assertNotIn(secret, serialized)
            self.assertNotIn("Bot", serialized)
        self.assertIn(ts.hash_correlation("Bot"), json.dumps(artifacts[0]))


class ErrorTaxonomyTests(TraceSessionTestCase):
    def test_unknown_lane_fails_stably(self):
        with self.assertRaises(ts.TraceSessionError) as caught:
            self.session.record_event("lane-does-not-exist", {"n": 1})
        self.assertEqual(caught.exception.code, "lane_unknown")

    def test_closed_lane_rejects_events_after_release(self):
        record = self.allocate_client()
        self.session.release()
        with self.assertRaises(ts.TraceSessionError) as caught:
            self.session.record_event(record["lane_id"], {"n": 1})
        self.assertEqual(caught.exception.code, "lane_closed")

    def test_non_object_payload_is_rejected(self):
        record = self.allocate_client()
        with self.assertRaises(ts.TraceSessionError) as caught:
            self.session.record_event(record["lane_id"], ["not", "an", "object"])
        self.assertEqual(caught.exception.code, "invalid_configuration")

    def test_error_vocabulary_is_closed(self):
        with self.assertRaises(ValueError):
            ts.TraceSessionError("not_a_real_code", "bad")


class RepairBoundaryTests(TraceSessionTestCase):
    @staticmethod
    def foreign_prefix():
        return (
            json.dumps(
                {
                    "schema_version": 1,
                    "kind": ts.HEADER_KIND,
                    "run_id": "tr-20200101T000000Z-" + "a" * 12,
                    "lane_id": "lane-" + "b" * 16,
                }
            ).encode("utf-8")
            + b"\n"
        )

    def test_stale_prefix_is_repaired_before_the_player_phase(self):
        record = self.allocate_client()
        blob = self.foreign_prefix() + b"x" * record["start_offset"]
        self.fs.write(CLIENT_PATH, blob)
        report = self.session.readiness()
        self.assertEqual(report["failures"][0]["code"], "stale_prefix")
        ready = self.session.ensure_ready()
        self.assertTrue(ready["ok"])
        self.assertEqual(
            self.session.record_event(record["lane_id"], {"n": 1})["events"],
            1,
        )
        manifest = self.session.finalize()
        self.assertTrue(manifest["healthy"])
        self.assertEqual(self.lane_entry(manifest, record)["resets"], 1)

    def test_readiness_inspection_never_mutates_a_stale_lane(self):
        record = self.allocate_client()
        blob = self.foreign_prefix() + b"y" * record["start_offset"]
        self.fs.write(CLIENT_PATH, blob)
        first = self.session.readiness()
        second = self.session.readiness()
        self.assertEqual([failure["code"] for failure in first["failures"]], ["stale_prefix"])
        self.assertEqual(first["failures"], second["failures"])
        self.assertEqual(self.fs.read(CLIENT_PATH), blob)

    def test_exact_full_event_budget_reads_as_exhausted_and_repairs(self):
        record = self.allocate_client(budget=ts.TraceBudget(max_bytes=4096, max_events=2))
        self.session.record_event(record["lane_id"], {"n": 1})
        self.session.record_event(record["lane_id"], {"n": 2})
        report = self.session.readiness()
        self.assertFalse(report["ok"])
        failure = report["failures"][0]
        self.assertEqual(failure["code"], "budget_exhausted")
        self.assertEqual(failure.get("resource"), "events")
        ready = self.session.ensure_ready()
        self.assertTrue(ready["ok"])
        self.assertEqual(
            self.session.record_event(record["lane_id"], {"n": 3})["events"],
            1,
        )

    def test_stale_prefix_after_seal_raises_repair_sealed(self):
        client_record = self.allocate_client()
        self.allocate_server()
        self.session.begin_player_actions()
        blob = self.foreign_prefix() + b"z" * 64
        self.fs.write(CLIENT_PATH, blob)
        with self.assertRaises(ts.TraceSessionError) as caught:
            self.session.ensure_ready()
        self.assertEqual(caught.exception.code, "repair_sealed")
        self.assertEqual(caught.exception.details["failures"][0]["code"], "stale_prefix")
        manifest = self.session.finalize()
        self.assertFalse(manifest["healthy"])
        client_entry = self.lane_entry(manifest, client_record)
        self.assertEqual(client_entry["failures"][0]["code"], "stale_prefix")


if __name__ == "__main__":
    unittest.main()
