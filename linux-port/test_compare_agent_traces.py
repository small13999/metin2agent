from __future__ import annotations

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path


SCRIPT = Path(__file__).with_name("compare-agent-traces.py")
SPEC = importlib.util.spec_from_file_location("compare_agent_traces", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


class AgentTraceComparisonTests(unittest.TestCase):
    def write_trace(self, root: Path, name: str, events: list[dict]) -> Path:
        path = root / name
        with path.open("w", encoding="utf-8") as handle:
            for event in events:
                handle.write(json.dumps(event) + "\n")
        return path

    def test_matching_outgoing_packets_ignores_observations_and_dispatch_details(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            client = self.write_trace(
                root,
                "client.jsonl",
                [
                    {"schema_version": 1, "event_id": 1, "event": "intent", "body": {"name": "attack"}},
                    {
                        "schema_version": 1,
                        "event_id": 2,
                        "event": "client_packet",
                        "body": {"direction": "outgoing", "header": 2, "name": "target", "wire_bytes": 5},
                    },
                    {
                        "schema_version": 1,
                        "event_id": 3,
                        "event": "client_packet",
                        "body": {"direction": "outgoing", "header": 1, "name": "attack", "wire_bytes": 8},
                    },
                ],
            )
            server = self.write_trace(
                root,
                "server.jsonl",
                [
                    {
                        "schema_version": 1,
                        "event_id": 1,
                        "event": "packet",
                        "body": {
                            "direction": "client_to_server",
                            "header": 2,
                            "name": "target",
                            "wire_bytes": 5,
                            "accepted": True,
                        },
                    },
                    {
                        "schema_version": 1,
                        "event_id": 2,
                        "event": "attack_dispatch",
                        "body": {"header": 1, "attack_type": 0, "target_vid": 7, "accepted": True},
                    },
                    {
                        "schema_version": 1,
                        "event_id": 3,
                        "event": "packet",
                        "body": {
                            "direction": "client_to_server",
                            "header": 1,
                            "name": "attack",
                            "wire_bytes": 8,
                            "accepted": True,
                        },
                    },
                ],
            )
            result = MODULE.compare(type("Args", (), {"client_trace": str(client), "server_trace": str(server)})())
            self.assertEqual(result["status"], "match")
            self.assertEqual(result["comparison"]["matched_prefix"], 2)


    def test_semantic_move_dispatch_is_compared_when_both_lanes_capture_it(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            client = self.write_trace(
                root,
                "client.jsonl",
                [
                    {
                        "schema_version": 1,
                        "event_id": 1,
                        "event": "client_packet",
                        "body": {"direction": "outgoing", "header": 3, "name": "move", "wire_bytes": 16},
                    },
                    {
                        "schema_version": 1,
                        "event_id": 2,
                        "event": "action",
                        "body": {
                            "name": "move",
                            "function": 0,
                            "argument": 0,
                            "rotation": 4,
                            "x": 10,
                            "y": 20,
                        },
                    },
                ],
            )
            server = self.write_trace(
                root,
                "server.jsonl",
                [
                    {
                        "schema_version": 1,
                        "event_id": 1,
                        "event": "packet",
                        "body": {
                            "direction": "client_to_server",
                            "header": 3,
                            "name": "move",
                            "wire_bytes": 16,
                        },
                    },
                    {
                        "schema_version": 1,
                        "event_id": 2,
                        "event": "move_dispatch",
                        "body": {
                            "direction": "client_to_server",
                            "function": 0,
                            "argument": 0,
                            "rotation": 4,
                            "x": 10,
                            "y": 20,
                            "accepted": True,
                        },
                    },
                ],
            )
            result = MODULE.compare(type("Args", (), {"client_trace": str(client), "server_trace": str(server)})())
            self.assertEqual(result["status"], "match")
            self.assertEqual(result["semantic_comparison"]["status"], "match")

    def test_semantic_attack_rejection_is_not_reported_as_a_match(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            client = self.write_trace(
                root,
                "client.jsonl",
                [
                    {
                        "schema_version": 1,
                        "event_id": 1,
                        "event": "client_packet",
                        "body": {"direction": "outgoing", "header": 1, "name": "attack", "wire_bytes": 8},
                    },
                    {
                        "schema_version": 1,
                        "event_id": 2,
                        "event": "action",
                        "body": {"name": "attack", "attack_type": 0, "target_vid": 7},
                    },
                ],
            )
            server = self.write_trace(
                root,
                "server.jsonl",
                [
                    {
                        "schema_version": 1,
                        "event_id": 1,
                        "event": "packet",
                        "body": {
                            "direction": "client_to_server",
                            "header": 1,
                            "name": "attack",
                            "wire_bytes": 8,
                        },
                    },
                    {
                        "schema_version": 1,
                        "event_id": 2,
                        "event": "attack_dispatch",
                        "body": {
                            "direction": "client_to_server",
                            "attack_type": 0,
                            "target_vid": 7,
                            "accepted": False,
                        },
                    },
                ],
            )
            result = MODULE.compare(type("Args", (), {"client_trace": str(client), "server_trace": str(server)})())
            self.assertEqual(result["status"], "mismatch")
            self.assertEqual(result["semantic_comparison"]["status"], "mismatch")

    def test_semantics_normalize_spawn_offsets_and_dynamic_target_ids(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            client = self.write_trace(
                root,
                "client.jsonl",
                [
                    {
                        "schema_version": 1,
                        "event_id": 1,
                        "monotonic_ms": 100,
                        "event": "client_packet",
                        "body": {"direction": "outgoing", "header": 3, "name": "move", "wire_bytes": 16},
                    },
                    {
                        "schema_version": 1,
                        "event_id": 2,
                        "monotonic_ms": 100,
                        "event": "action",
                        "body": {"name": "move", "function": 0, "argument": 0, "rotation": 1, "x": 100, "y": 200},
                    },
                    {
                        "schema_version": 1,
                        "event_id": 3,
                        "monotonic_ms": 1100,
                        "event": "client_packet",
                        "body": {"direction": "outgoing", "header": 1, "name": "attack", "wire_bytes": 8},
                    },
                    {
                        "schema_version": 1,
                        "event_id": 4,
                        "monotonic_ms": 1100,
                        "event": "action",
                        "body": {"name": "attack", "attack_type": 0, "target_vid": 7},
                    },
                ],
            )
            server = self.write_trace(
                root,
                "server.jsonl",
                [
                    {
                        "schema_version": 1,
                        "event_id": 1,
                        "monotonic_ms": 500,
                        "event": "packet",
                        "body": {
                            "direction": "client_to_server",
                            "header": 3,
                            "name": "move",
                            "wire_bytes": 16,
                        },
                    },
                    {
                        "schema_version": 1,
                        "event_id": 2,
                        "monotonic_ms": 500,
                        "event": "move_dispatch",
                        "body": {
                            "direction": "client_to_server",
                            "function": 0,
                            "argument": 0,
                            "rotation": 1,
                            "x": 900,
                            "y": 1200,
                            "accepted": True,
                        },
                    },
                    {
                        "schema_version": 1,
                        "event_id": 3,
                        "monotonic_ms": 1500,
                        "event": "packet",
                        "body": {
                            "direction": "client_to_server",
                            "header": 1,
                            "name": "attack",
                            "wire_bytes": 8,
                        },
                    },
                    {
                        "schema_version": 1,
                        "event_id": 4,
                        "monotonic_ms": 1500,
                        "event": "attack_dispatch",
                        "body": {
                            "direction": "client_to_server",
                            "attack_type": 0,
                            "target_vid": 99,
                            "accepted": True,
                        },
                    },
                ],
            )
            result = MODULE.compare(type("Args", (), {"client_trace": str(client), "server_trace": str(server)})())
            self.assertEqual(result["status"], "match")
            self.assertEqual(result["semantic_comparison"]["timing"]["status"], "match")

    def test_semantic_timing_drift_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            common_client = [
                {
                    "schema_version": 1,
                    "event_id": 1,
                    "monotonic_ms": 0,
                    "event": "client_packet",
                    "body": {"direction": "outgoing", "header": 1, "name": "attack", "wire_bytes": 8},
                },
                {
                    "schema_version": 1,
                    "event_id": 2,
                    "monotonic_ms": 2500,
                    "event": "action",
                    "body": {"name": "attack", "attack_type": 0, "target_vid": 7},
                },
                {
                    "schema_version": 1,
                    "event_id": 3,
                    "monotonic_ms": 4000,
                    "event": "client_packet",
                    "body": {"direction": "outgoing", "header": 1, "name": "attack", "wire_bytes": 8},
                },
                {
                    "schema_version": 1,
                    "event_id": 4,
                    "monotonic_ms": 4000,
                    "event": "action",
                    "body": {"name": "attack", "attack_type": 0, "target_vid": 7},
                },
            ]
            common_server = [
                {
                    "schema_version": 1,
                    "event_id": 1,
                    "monotonic_ms": 100,
                    "event": "packet",
                    "body": {
                        "direction": "client_to_server",
                        "header": 1,
                        "name": "attack",
                        "wire_bytes": 8,
                    },
                },
                {
                    "schema_version": 1,
                    "event_id": 2,
                    "monotonic_ms": 100,
                    "event": "attack_dispatch",
                    "body": {
                        "direction": "client_to_server",
                        "attack_type": 0,
                        "target_vid": 7,
                        "accepted": True,
                    },
                },
                {
                    "schema_version": 1,
                    "event_id": 3,
                    "monotonic_ms": 100,
                    "event": "packet",
                    "body": {
                        "direction": "client_to_server",
                        "header": 1,
                        "name": "attack",
                        "wire_bytes": 8,
                    },
                },
                {
                    "schema_version": 1,
                    "event_id": 4,
                    "monotonic_ms": 100,
                    "event": "attack_dispatch",
                    "body": {
                        "direction": "client_to_server",
                        "attack_type": 0,
                        "target_vid": 7,
                        "accepted": True,
                    },
                },
            ]
            client = self.write_trace(root, "client.jsonl", common_client)
            server = self.write_trace(root, "server.jsonl", common_server)
            result = MODULE.compare(type("Args", (), {"client_trace": str(client), "server_trace": str(server)})())
            self.assertEqual(result["status"], "mismatch")
            self.assertEqual(result["semantic_comparison"]["timing"]["status"], "mismatch")

    def test_mismatch_report_does_not_copy_payloads(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            client = self.write_trace(
                root,
                "client.jsonl",
                [
                    {
                        "schema_version": 1,
                        "event_id": 1,
                        "event": "client_packet",
                        "body": {
                            "direction": "outgoing",
                            "header": 1,
                            "name": "move",
                            "wire_bytes": 16,
                            "payload": "secret-client-payload",
                        },
                    }
                ],
            )
            server = self.write_trace(
                root,
                "server.jsonl",
                [
                    {
                        "schema_version": 1,
                        "event_id": 1,
                        "event": "packet",
                        "body": {
                            "direction": "client_to_server",
                            "header": 2,
                            "name": "attack",
                            "wire_bytes": 8,
                            "payload": "secret-server-payload",
                        },
                    }
                ],
            )
            result = MODULE.compare(type("Args", (), {"client_trace": str(client), "server_trace": str(server)})())
            self.assertEqual(result["status"], "mismatch")
            self.assertNotIn("secret", json.dumps(result))


    def test_legacy_flat_server_events_are_compared(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            client = self.write_trace(
                root,
                "client.jsonl",
                [
                    {
                        "schema_version": 1,
                        "event_id": 1,
                        "event": "client_packet",
                        "body": {"direction": "outgoing", "header": 3, "name": "move", "wire_bytes": 16},
                    }
                ],
            )
            server = self.write_trace(
                root,
                "server.jsonl",
                [
                    {
                        "schema_version": 1,
                        "event_id": 1,
                        "event": "packet",
                        "direction": "client_to_server",
                        "header": 3,
                        "name": "move",
                        "wire_bytes": 16,
                    }
                ],
            )
            result = MODULE.compare(type("Args", (), {"client_trace": str(client), "server_trace": str(server)})())
            self.assertEqual(result["status"], "match")
    def test_empty_lane_is_blocked_not_a_protocol_match(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            client = self.write_trace(root, "client.jsonl", [])
            server = self.write_trace(root, "server.jsonl", [])
            result = MODULE.compare(type("Args", (), {"client_trace": str(client), "server_trace": str(server)})())
            self.assertEqual(result["status"], "blocked")
            self.assertEqual(
                result["blockers"],
                ["client_trace_has_no_outgoing_packets", "server_trace_has_no_client_packets"],
            )

    def test_invalid_trace_schema_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            path = root / "invalid.jsonl"
            path.write_text('{"schema_version": 99}\n', encoding="utf-8")
            with self.assertRaises(MODULE.TraceError):
                MODULE.load_trace(path)


if __name__ == "__main__":
    unittest.main()
