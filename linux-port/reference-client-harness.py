#!/usr/bin/env python3
"""Manage a redacted, manual full-client conformance run.

This harness is deliberately a file protocol, not a client launcher.  The full
Metin2 reference client remains a Windows-only, operator-controlled process.
The Linux side prepares an immutable run contract, accepts only the bounded
metadata trace format emitted by the instrumented client/server lanes, and
invokes the existing metadata-only comparator.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import importlib.util
import json
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any, Iterable

SCHEMA_VERSION = 1
HARNESS_VERSION = "1"
MAX_TRACE_BYTES = 64 * 1024 * 1024
MAX_TRACE_EVENTS = 1_000_000
MAX_LINE_BYTES = 16 * 1024
RUN_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
MARKER_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,63}\Z")
HASH_RE = re.compile(r"[0-9a-fA-F]{8}\Z")

TOP_LEVEL_KEYS = {
    "schema_version",
    "event_id",
    "monotonic_ms",
    "event",
    "character_hash",
    "body",
}
CLIENT_EVENTS = {"intent", "action", "client_packet", "observation", "protocol_error"}
SERVER_EVENTS = {"packet", "move_dispatch", "attack_dispatch"}
BODY_KEYS: dict[str, set[str]] = {
    "intent": {"name"},
    "observation": {"name"},
    "protocol_error": {"name"},
    "client_packet": {"direction", "header", "name", "wire_bytes"},
    "action": {
        "name",
        "function",
        "argument",
        "rotation",
        "x",
        "y",
        "attack_type",
        "target_vid",
        "target_x",
        "target_y",
        "crc_process_piece",
        "crc_file_piece",
        "crc_ready",
    },
    "packet": {
        "direction",
        "header",
        "name",
        "wire_bytes",
        "sequence_checked",
        "sequence_value",
        "accepted",
        "reason",
    },
    "move_dispatch": {
        "direction",
        "function",
        "argument",
        "rotation",
        "x",
        "y",
        "accepted",
        "reason",
    },
    "attack_dispatch": {
        "direction",
        "header",
        "attack_type",
        "target_vid",
        "crc_process_piece",
        "crc_file_piece",
        "sequence_value",
        "sequence_checked",
        "accepted",
        "reason",
    },
}


def default_root() -> Path:
    return Path(__file__).resolve().parent / "reference-harness" / "runs"


def fail(message: str) -> "NoReturn":
    raise RuntimeError(message)


def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def validate_run_id(value: str) -> str:
    if not RUN_ID_RE.fullmatch(value):
        fail("run id must match [A-Za-z0-9][A-Za-z0-9._-]{0,63}")
    return value


def validate_marker_name(value: str) -> str:
    if not MARKER_RE.fullmatch(value):
        fail("marker name contains unsupported characters")
    return value


def validate_text(value: str, name: str, maximum: int) -> str:
    if not value or len(value) > maximum or any(ord(char) < 0x20 for char in value):
        fail(f"{name} must be non-empty printable text of at most {maximum} characters")
    return value


def root_path(value: str | None) -> Path:
    root = Path(value).expanduser() if value else default_root()
    if root.exists() and root.is_symlink():
        fail(f"harness root must not be a symlink: {root}")
    return root.resolve()


def run_path(root: Path, run_id: str) -> Path:
    validate_run_id(run_id)
    run = (root / run_id).resolve()
    if run.parent != root:
        fail("run path escaped harness root")
    return run


def manifest_path(run: Path) -> Path:
    return run / "manifest.json"


def atomic_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(value, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, 0o640)
        os.replace(temporary, path)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def load_manifest(run: Path) -> dict[str, Any]:
    path = manifest_path(run)
    if not path.is_file():
        fail(f"manifest is missing: {path}")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        fail(f"cannot read manifest: {error}")
    if not isinstance(value, dict) or value.get("schema_version") != SCHEMA_VERSION:
        fail(f"unsupported harness manifest: {path}")
    return value


def print_instructions(run: Path) -> None:
    print(
        f"""Manual full-client scenario for {run.name}

1. On an isolated Windows runner, use the owned matching client revision and
   launch it against the private server. Do not put the executable, source,
   credentials, database dumps, screenshots, or raw packets in this run.
2. Exercise one fixed scenario: login, select the fixture character, observe
   its initial state, move to a known coordinate, and stop. If attack CRC
   values came from a matching executable run, perform one bounded attack;
   otherwise omit attack and record that it is blocked.
3. No Windows client instrumentation is required for this run. If an optional
   redacted client trace is available, it may be exported without payloads,
   credentials, addresses, chat, cipher material, or privileged state.
4. Configure the matching server's bounded redacted trace lane and export its
   JSONL file as the server trace. The server trace is dispatch evidence, not
   database telemetry.
5. Collect the server trace from Linux:

   python3 linux-port/reference-client-harness.py collect --run-id {run.name} \\
     --server-trace /path/to/server.jsonl
   python3 linux-port/reference-client-harness.py status --run-id {run.name} --json

An optional client trace enables protocol/semantic comparison:

   python3 linux-port/reference-client-harness.py collect --run-id {run.name} \\
     --client-trace /path/to/client.jsonl --server-trace /path/to/server.jsonl
   python3 linux-port/reference-client-harness.py compare --run-id {run.name}

The harness never starts a Windows process, reads a Windows filesystem, or
accepts privileged server state. A `match` is packet/semantic evidence for
this scenario only; it is not a complete-client verification.
"""
    )


def new_manifest(run_id: str) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "harness_version": HARNESS_VERSION,
        "run_id": run_id,
        "created_at": utc_now(),
        "updated_at": utc_now(),
        "status_dimensions": {
            "reference_artifact": "manual-required",
            "client_trace": "not_collected",
            "server_trace": "missing",
            "comparison": "not_run",
            "privileged_state": "prohibited",
            "linux_execution": "not_used",
        },
        "contract": {
            "reference_client_execution": "manual-windows-only",
            "action_transport": "native-client-input-or-client-protocol",
            "raw_payloads": False,
            "credentials": False,
            "database_access": False,
            "privileged_state": False,
            "client_trace_optional": True,
        },
        "scenario": {
            "fixed_actions": ["login", "select_character", "observe", "move", "stop"],
            "optional_actions": ["attack_when_crc_is_ready"],
            "server_trace_is_authoritative_dispatch_side": True,
        },
        "markers": [],
        "traces": {},
        "comparison": None,
    }


def command_prepare(args: argparse.Namespace) -> int:
    root = root_path(args.root)
    run_id = validate_run_id(args.run_id)
    run = run_path(root, run_id)
    if run.exists():
        fail(f"run already exists: {run}; use cleanup first")
    (run / "traces").mkdir(parents=True, mode=0o750)
    manifest = new_manifest(run_id)
    atomic_json(manifest_path(run), manifest)
    print(f"prepared {run}")
    print_instructions(run)
    return 0


def normalize_event(event: dict[str, Any], source: str) -> dict[str, Any]:
    if source != "server" or "body" in event:
        return event
    common = {"schema_version", "event_id", "monotonic_ms", "event", "character_hash"}
    normalized = {key: value for key, value in event.items() if key in common}
    normalized["body"] = {key: value for key, value in event.items() if key not in common}
    return normalized


def _trace_shape(event: dict[str, Any], source: str, line_number: int) -> None:
    if set(event) - TOP_LEVEL_KEYS:
        fail(f"{source}:{line_number}: unknown top-level trace field")
    if event.get("schema_version") != 1:
        fail(f"{source}:{line_number}: unsupported trace schema")
    if type(event.get("event_id")) is not int or event["event_id"] <= 0:
        fail(f"{source}:{line_number}: invalid event_id")
    if type(event.get("monotonic_ms")) is not int or event["monotonic_ms"] < 0:
        fail(f"{source}:{line_number}: invalid monotonic_ms")
    event_name = event.get("event")
    allowed_events = CLIENT_EVENTS if source == "client" else SERVER_EVENTS
    if event_name not in allowed_events:
        fail(f"{source}:{line_number}: unsupported event {event_name!r}")
    character_hash = event.get("character_hash")
    if character_hash is not None and (not isinstance(character_hash, str) or not HASH_RE.fullmatch(character_hash)):
        fail(f"{source}:{line_number}: character_hash is not redacted metadata")
    body = event.get("body")
    if not isinstance(body, dict) or set(body) - BODY_KEYS[event_name]:
        fail(f"{source}:{line_number}: body contains non-redacted fields")
    if not isinstance(body.get("name"), str) and event_name in {"intent", "observation", "client_packet", "packet"}:
        fail(f"{source}:{line_number}: missing metadata name")
    if event_name in {"client_packet", "packet"}:
        allowed_directions = {"outgoing", "incoming"} if event_name == "client_packet" else {"client_to_server", "server_to_client"}
        if body.get("direction") not in allowed_directions:
            fail(f"{source}:{line_number}: invalid packet direction")
        if type(body.get("header")) is not int or not 0 <= body["header"] <= 255:
            fail(f"{source}:{line_number}: invalid packet header")
        if type(body.get("wire_bytes")) is not int or body["wire_bytes"] <= 0:
            fail(f"{source}:{line_number}: invalid packet wire size")
        if not isinstance(body.get("name"), str) or not body["name"]:
            fail(f"{source}:{line_number}: invalid packet name")
    for key, value in body.items():
        if isinstance(value, str):
            validate_text(value, f"{source}:{line_number}:{key}", 128)
        elif isinstance(value, (dict, list)):
            fail(f"{source}:{line_number}: nested trace payload is not allowed")


def validate_trace(path: Path, source: str) -> tuple[list[dict[str, Any]], dict[str, int]]:
    if source not in {"client", "server"}:
        fail(f"unsupported trace source: {source}")
    if not path.is_file():
        fail(f"trace is missing: {path}")
    if path.stat().st_size > MAX_TRACE_BYTES:
        fail(f"trace exceeds {MAX_TRACE_BYTES} bytes: {path}")
    events: list[dict[str, Any]] = []
    stats = {"event_count": 0, "packet_count": 0, "action_count": 0, "dispatch_count": 0}
    with path.open("rb") as handle:
        for line_number, raw in enumerate(handle, 1):
            if len(raw) > MAX_LINE_BYTES:
                fail(f"{path}:{line_number}: trace line is too large")
            if not raw.strip():
                continue
            try:
                event = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as error:
                fail(f"{path}:{line_number}: invalid JSON: {error}")
            if not isinstance(event, dict):
                fail(f"{path}:{line_number}: event is not an object")
            event = normalize_event(event, source)
            _trace_shape(event, source, line_number)
            events.append(event)
            stats["event_count"] += 1
            if event["event"] in {"client_packet", "packet"}:
                stats["packet_count"] += 1
            if source == "client" and event["event"] == "action":
                stats["action_count"] += 1
            if source == "server" and event["event"] in {"move_dispatch", "attack_dispatch"}:
                stats["dispatch_count"] += 1
            if len(events) > MAX_TRACE_EVENTS:
                fail(f"trace exceeds {MAX_TRACE_EVENTS} events: {path}")
    return events, stats


def canonical_trace(events: Iterable[dict[str, Any]]) -> str:
    return "".join(json.dumps(event, separators=(",", ":"), sort_keys=True) + "\n" for event in events)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def command_collect(args: argparse.Namespace) -> int:
    root = root_path(args.root)
    run = run_path(root, args.run_id)
    manifest = load_manifest(run)
    inputs = {"server": Path(args.server_trace).expanduser().resolve()}
    if args.client_trace:
        inputs["client"] = Path(args.client_trace).expanduser().resolve()
    outputs = {"client": run / "traces" / "client.jsonl", "server": run / "traces" / "server.jsonl"}
    for source, input_path in inputs.items():
        if input_path == outputs[source].resolve():
            fail("input trace must not already be the harness output")
        events, stats = validate_trace(input_path, source)
        output = canonical_trace(events)
        outputs[source].parent.mkdir(parents=True, exist_ok=True)
        outputs[source].write_text(output, encoding="utf-8")
        os.chmod(outputs[source], 0o640)
        manifest["traces"][source] = {
            "path": str(outputs[source].relative_to(run)),
            "sha256": sha256_file(outputs[source]),
            "bytes": outputs[source].stat().st_size,
            **stats,
        }
    manifest["status_dimensions"].update(
        {
            "client_trace": "present" if args.client_trace else "not_collected",
            "server_trace": "present",
            "comparison": "not_run",
        }
    )
    manifest["comparison"] = None
    manifest["markers"].append({"name": "traces_collected", "at": utc_now()})
    manifest["updated_at"] = utc_now()
    atomic_json(manifest_path(run), manifest)
    print(json.dumps({"run_id": args.run_id, "traces": manifest["traces"]}, indent=2, sort_keys=True))
    return 0


def load_comparator() -> ModuleType:
    path = Path(__file__).resolve().with_name("compare-agent-traces.py")
    spec = importlib.util.spec_from_file_location("m2_compare_agent_traces", path)
    if spec is None or spec.loader is None:
        fail(f"cannot load comparator: {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def command_compare(args: argparse.Namespace) -> int:
    root = root_path(args.root)
    run = run_path(root, args.run_id)
    manifest = load_manifest(run)
    try:
        client = run / manifest["traces"]["client"]["path"]
        server = run / manifest["traces"]["server"]["path"]
    except (KeyError, TypeError) as error:
        fail(f"collect both traces before compare: {error}")
    comparator = load_comparator()
    try:
        result = comparator.compare(SimpleNamespace(client_trace=str(client), server_trace=str(server)))
    except Exception as error:
        fail(f"comparison failed: {error}")
    atomic_json(run / "comparison.json", result)
    manifest["comparison"] = {
        "path": "comparison.json",
        "status": result.get("status"),
        "status_dimensions": result.get("status_dimensions"),
        "blockers": result.get("blockers", []),
    }
    manifest["status_dimensions"]["comparison"] = str(result.get("status", "invalid"))
    manifest["updated_at"] = utc_now()
    atomic_json(manifest_path(run), manifest)
    print(json.dumps(result, indent=2, sort_keys=True))
    return {"match": 0, "mismatch": 3, "blocked": 4}.get(result.get("status"), 2)


def command_status(args: argparse.Namespace) -> int:
    root = root_path(args.root)
    run = run_path(root, args.run_id)
    manifest = load_manifest(run)
    for source in ("client", "server"):
        trace = manifest.get("traces", {}).get(source)
        if not isinstance(trace, dict):
            continue
        path = run / str(trace.get("path", ""))
        if not path.is_file():
            manifest["status_dimensions"][f"{source}_trace"] = "missing"
    manifest["updated_at"] = utc_now()
    atomic_json(manifest_path(run), manifest)
    if args.json:
        print(json.dumps(manifest, indent=2, sort_keys=True))
    else:
        dimensions = manifest["status_dimensions"]
        print(f"{args.run_id}: " + ", ".join(f"{key}={dimensions[key]}" for key in sorted(dimensions)))
    return 0


def command_mark(args: argparse.Namespace) -> int:
    root = root_path(args.root)
    run = run_path(root, args.run_id)
    manifest = load_manifest(run)
    marker: dict[str, str] = {"name": validate_marker_name(args.name), "at": utc_now()}
    if args.value is not None:
        marker["value"] = validate_text(args.value, "marker value", 128)
    manifest["markers"].append(marker)
    manifest["updated_at"] = utc_now()
    atomic_json(manifest_path(run), manifest)
    print(json.dumps(marker, sort_keys=True))
    return 0


def command_cleanup(args: argparse.Namespace) -> int:
    if not args.yes:
        fail("cleanup requires --yes")
    root = root_path(args.root)
    run = run_path(root, args.run_id)
    if not run.is_dir() or run.is_symlink():
        fail(f"run directory is missing or unsafe: {run}")
    shutil.rmtree(run)
    print(f"removed {run}")
    return 0


def add_run_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--root", help=f"run root (default: {default_root()})")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    prepare = subparsers.add_parser("prepare", help="create a manual run contract")
    add_run_args(prepare)
    prepare.set_defaults(function=command_prepare)

    status = subparsers.add_parser("status", help="show run status")
    add_run_args(status)
    status.add_argument("--json", action="store_true")
    status.set_defaults(function=command_status)

    mark = subparsers.add_parser("mark", help="append a non-sensitive scenario marker")
    add_run_args(mark)
    mark.add_argument("--name", required=True)
    mark.add_argument("--value")
    mark.set_defaults(function=command_mark)

    collect = subparsers.add_parser("collect", help="validate and copy redacted traces")
    add_run_args(collect)
    collect.add_argument("--client-trace")
    collect.add_argument("--server-trace", required=True)
    collect.set_defaults(function=command_collect)

    compare = subparsers.add_parser("compare", help="compare collected traces")
    add_run_args(compare)
    compare.set_defaults(function=command_compare)

    cleanup = subparsers.add_parser("cleanup", help="remove one generated run")
    add_run_args(cleanup)
    cleanup.add_argument("--yes", action="store_true")
    cleanup.set_defaults(function=command_cleanup)

    instructions = subparsers.add_parser("instructions", help="print the manual Windows scenario")
    add_run_args(instructions)
    instructions.set_defaults(function=lambda args: (print_instructions(run_path(root_path(args.root), args.run_id)) or 0))
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.function(args))
    except (OSError, RuntimeError, ValueError) as error:
        print(json.dumps({"schema_version": SCHEMA_VERSION, "status": "invalid", "error": str(error)}, sort_keys=True), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
