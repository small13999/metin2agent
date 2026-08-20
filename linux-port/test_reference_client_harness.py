from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import tempfile
import unittest
from pathlib import Path


SCRIPT = Path(__file__).with_name("reference-client-harness.py")
SPEC = importlib.util.spec_from_file_location("reference_client_harness", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


class ReferenceClientHarnessTests(unittest.TestCase):
    def invoke(self, root: Path, *arguments: str) -> int:
        with contextlib.redirect_stdout(io.StringIO()):
            return MODULE.main([arguments[0], "--root", str(root), *arguments[1:]])

    def write_trace(self, root: Path, name: str, event: dict) -> Path:
        path = root / name
        path.write_text(json.dumps(event) + "\n", encoding="utf-8")
        return path

    def test_prepare_collect_compare_mark_status_and_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.assertEqual(self.invoke(root, "prepare", "--run-id", "case-1"), 0)
            client = self.write_trace(
                root,
                "client.jsonl",
                {
                    "schema_version": 1,
                    "event_id": 1,
                    "monotonic_ms": 10,
                    "event": "client_packet",
                    "body": {"direction": "outgoing", "header": 3, "name": "move", "wire_bytes": 16},
                },
            )
            server = self.write_trace(
                root,
                "server.jsonl",
                {
                    "schema_version": 1,
                    "event_id": 7,
                    "monotonic_ms": 11,
                    "event": "packet",
                    "direction": "client_to_server",
                    "header": 3,
                    "name": "move",
                    "wire_bytes": 16,
                },
            )
            self.assertEqual(
                self.invoke(
                    root,
                    "collect",
                    "--run-id",
                    "case-1",
                    "--client-trace",
                    str(client),
                    "--server-trace",
                    str(server),
                ),
                0,
            )
            self.assertEqual(self.invoke(root, "mark", "--run-id", "case-1", "--name", "manual_move"), 0)
            self.assertEqual(self.invoke(root, "compare", "--run-id", "case-1"), 0)
            manifest = json.loads((root / "case-1" / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["status_dimensions"]["comparison"], "match")
            self.assertTrue((root / "case-1" / "comparison.json").is_file())
            self.assertEqual(self.invoke(root, "cleanup", "--run-id", "case-1", "--yes"), 0)
            self.assertFalse((root / "case-1").exists())

    def test_collect_accepts_incoming_client_packets(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.assertEqual(self.invoke(root, "prepare", "--run-id", "case-incoming"), 0)
            client = self.write_trace(
                root,
                "client.jsonl",
                {
                    "schema_version": 1,
                    "event_id": 1,
                    "monotonic_ms": 10,
                    "event": "client_packet",
                    "body": {"direction": "incoming", "header": 3, "name": "move", "wire_bytes": 24},
                },
            )
            server = self.write_trace(
                root,
                "server.jsonl",
                {
                    "schema_version": 1,
                    "event_id": 1,
                    "monotonic_ms": 11,
                    "event": "packet",
                    "direction": "client_to_server",
                    "header": 3,
                    "name": "move",
                    "wire_bytes": 24,
                },
            )
            self.assertEqual(
                self.invoke(
                    root,
                    "collect",
                    "--run-id",
                    "case-incoming",
                    "--client-trace",
                    str(client),
                    "--server-trace",
                    str(server),
                ),
                0,
            )


    def test_collect_server_only_without_client_trace(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.assertEqual(self.invoke(root, "prepare", "--run-id", "server-only"), 0)
            server = self.write_trace(
                root,
                "server-only.jsonl",
                {
                    "schema_version": 1,
                    "event_id": 1,
                    "monotonic_ms": 11,
                    "event": "packet",
                    "direction": "server_to_client",
                    "header": 3,
                    "name": "move",
                    "wire_bytes": 16,
                },
            )
            self.assertEqual(
                self.invoke(
                    root,
                    "collect",
                    "--run-id",
                    "server-only",
                    "--server-trace",
                    str(server),
                ),
                0,
            )
            manifest = json.loads((root / "server-only" / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["status_dimensions"]["client_trace"], "not_collected")
            self.assertEqual(manifest["status_dimensions"]["server_trace"], "present")
            self.assertNotIn("client", manifest["traces"])
            self.assertTrue((root / "server-only" / "traces" / "server.jsonl").is_file())

    def test_collect_rejects_payload_fields(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.assertEqual(self.invoke(root, "prepare", "--run-id", "case-2"), 0)
            client = self.write_trace(
                root,
                "client.jsonl",
                {
                    "schema_version": 1,
                    "event_id": 1,
                    "monotonic_ms": 10,
                    "event": "client_packet",
                    "body": {
                        "direction": "outgoing",
                        "header": 3,
                        "name": "move",
                        "wire_bytes": 16,
                        "payload": "must-not-cross-boundary",
                    },
                },
            )
            server = self.write_trace(root, "server.jsonl", {})
            result = self.invoke(
                root,
                "collect",
                "--run-id",
                "case-2",
                "--client-trace",
                str(client),
                "--server-trace",
                str(server),
            )
            self.assertEqual(result, 2)
            self.assertFalse((root / "case-2" / "traces" / "client.jsonl").is_file())


if __name__ == "__main__":
    unittest.main()
