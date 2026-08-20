#!/usr/bin/env python3
"""Compare redacted client and server packet and semantic traces.

The comparator consumes only metadata emitted by the native client and server
trace lanes. It never needs packet payloads, credentials, or database state.
It compares ordered wire signatures first, then compares action/dispatch
semantics when both sides captured them, including normalized movement,
dynamic target identity, dispatch acceptance, and relative timing.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1
MAX_TRACE_BYTES = 64 * 1024 * 1024
MAX_TRACE_EVENTS = 1_000_000
MAX_DIFFERENCES = 32


class TraceError(RuntimeError):
    """The trace is not a bounded, valid JSON-lines stream."""


def load_trace(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        raise TraceError(f"trace file is missing: {path}")
    if path.stat().st_size > MAX_TRACE_BYTES:
        raise TraceError(f"trace file exceeds {MAX_TRACE_BYTES} bytes: {path}")
    events: list[dict[str, Any]] = []
    with path.open(encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, 1):
            if not line.strip():
                continue
            if len(events) >= MAX_TRACE_EVENTS:
                raise TraceError(f"trace exceeds {MAX_TRACE_EVENTS} events: {path}")
            try:
                event = json.loads(line)
            except json.JSONDecodeError as error:
                raise TraceError(f"invalid JSON at {path}:{line_number}: {error.msg}") from error
            if not isinstance(event, dict):
                raise TraceError(f"trace event is not an object at {path}:{line_number}")
            if event.get("schema_version") != SCHEMA_VERSION:
                raise TraceError(
                    f"unsupported trace schema at {path}:{line_number}: "
                    f"{event.get('schema_version')!r}"
                )
            events.append(event)
    return events


def event_body(event: dict[str, Any], *, source: str) -> dict[str, Any] | None:
    body = event.get("body")
    if body is not None:
        return body if isinstance(body, dict) else None
    # The server trace writer in older game images emitted dispatch metadata
    # beside the common event fields. Accept that historical shape and
    # normalize it at comparison time; newly collected harness traces use the
    # nested client shape.
    if source != "server":
        return None
    common = {"schema_version", "event_id", "monotonic_ms", "event", "character_hash"}
    return {key: value for key, value in event.items() if key not in common}


def packet_signature(event: dict[str, Any], *, source: str, index: int) -> dict[str, Any] | None:
    event_name = event.get("event")
    if source == "client":
        if event_name != "client_packet":
            return None
        expected_direction = "outgoing"
    else:
        if event_name != "packet":
            return None
        expected_direction = "client_to_server"
    body = event_body(event, source=source)
    if not isinstance(body, dict) or body.get("direction") != expected_direction:
        return None
    header = body.get("header")
    wire_bytes = body.get("wire_bytes")
    name = body.get("name")
    if (
        type(header) is not int
        or type(wire_bytes) is not int
        or not isinstance(name, str)
        or not name
        or header < 0
        or header > 255
        or wire_bytes <= 0
    ):
        raise TraceError(f"invalid {source} packet metadata at event {index}")
    return {"header": header, "name": name, "wire_bytes": wire_bytes}


def packet_events(events: list[dict[str, Any]], *, source: str) -> list[dict[str, Any]]:
    packets: list[dict[str, Any]] = []
    for index, event in enumerate(events, 1):
        signature = packet_signature(event, source=source, index=index)
        if signature is not None:
            packets.append(signature)
    return packets


def _semantic_int(body: dict[str, Any], key: str, *, index: int, minimum: int, maximum: int) -> int:
    value = body.get(key)
    if type(value) is not int or value < minimum or value > maximum:
        raise TraceError(f"invalid semantic field {key!r} at event {index}")
    return value


def _semantic_bool(body: dict[str, Any], key: str, *, index: int) -> bool:
    value = body.get(key)
    if type(value) is not bool:
        raise TraceError(f"invalid semantic field {key!r} at event {index}")
    return value


def semantic_signature(event: dict[str, Any], *, source: str, index: int) -> dict[str, Any] | None:
    event_name = event.get("event")
    body = event_body(event, source=source)
    if not isinstance(body, dict):
        if (source == "client" and event_name == "action") or (
            source == "server" and event_name in {"move_dispatch", "attack_dispatch"}
        ):
            raise TraceError(f"invalid {source} semantic metadata at event {index}")
        return None

    if source == "client":
        if event_name != "action":
            return None
        action_name = body.get("name")
        if action_name == "move":
            return {
                "name": "move",
                "function": _semantic_int(body, "function", index=index, minimum=0, maximum=255),
                "argument": _semantic_int(body, "argument", index=index, minimum=0, maximum=255),
                "rotation": _semantic_int(body, "rotation", index=index, minimum=0, maximum=255),
                "x": _semantic_int(body, "x", index=index, minimum=-2147483648, maximum=2147483647),
                "y": _semantic_int(body, "y", index=index, minimum=-2147483648, maximum=2147483647),
                "accepted": True,
            }
        if action_name == "attack":
            return {
                "name": "attack",
                "attack_type": _semantic_int(body, "attack_type", index=index, minimum=0, maximum=255),
                "target_vid": _semantic_int(body, "target_vid", index=index, minimum=1, maximum=4294967295),
                "accepted": True,
            }
        return None

    if event_name == "move_dispatch":
        if body.get("direction") not in (None, "client_to_server"):
            raise TraceError(f"invalid server semantic direction at event {index}")
        return {
            "name": "move",
            "function": _semantic_int(body, "function", index=index, minimum=0, maximum=255),
            "argument": _semantic_int(body, "argument", index=index, minimum=0, maximum=255),
            "rotation": _semantic_int(body, "rotation", index=index, minimum=0, maximum=255),
            "x": _semantic_int(body, "x", index=index, minimum=-2147483648, maximum=2147483647),
            "y": _semantic_int(body, "y", index=index, minimum=-2147483648, maximum=2147483647),
            "accepted": _semantic_bool(body, "accepted", index=index),
        }
    if event_name == "attack_dispatch":
        if body.get("direction") not in (None, "client_to_server"):
            raise TraceError(f"invalid server semantic direction at event {index}")
        return {
            "name": "attack",
            "attack_type": _semantic_int(body, "attack_type", index=index, minimum=0, maximum=255),
            "target_vid": _semantic_int(body, "target_vid", index=index, minimum=0, maximum=4294967295),
            "accepted": _semantic_bool(body, "accepted", index=index),
        }
    return None


SEMANTIC_TIME_TOLERANCE_MS = 1000


def _event_time(event: dict[str, Any], *, index: int) -> int | None:
    value = event.get("monotonic_ms")
    if value is None:
        return None
    if type(value) is not int or value < 0:
        raise TraceError(f"invalid monotonic_ms at event {index}")
    return value


def _normalize_semantics(semantics: list[dict[str, Any]]) -> list[dict[str, Any]]:
    origin: tuple[int, int] | None = None
    target_refs: dict[int, int] = {}
    normalized: list[dict[str, Any]] = []
    for signature in semantics:
        value = dict(signature)
        if value.get("name") == "move":
            if origin is None:
                origin = (value["x"], value["y"])
            value["x"] -= origin[0]
            value["y"] -= origin[1]
        elif value.get("name") == "attack":
            target_vid = value.pop("target_vid")
            if target_vid == 0:
                value["target_ref"] = 0
            else:
                target_refs.setdefault(target_vid, len(target_refs) + 1)
                value["target_ref"] = target_refs[target_vid]
        normalized.append(value)
    return normalized


def semantic_events(events: list[dict[str, Any]], *, source: str) -> list[dict[str, Any]]:
    semantics: list[dict[str, Any]] = []
    for index, event in enumerate(events, 1):
        signature = semantic_signature(event, source=source, index=index)
        if signature is not None:
            signature["_monotonic_ms"] = _event_time(event, index=index)
            semantics.append(signature)
    return _normalize_semantics(semantics)


def _comparable_semantics(semantics: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {key: value for key, value in signature.items() if key != "_monotonic_ms"}
        for signature in semantics
    ]


def compare_semantic_timing(client: list[dict[str, Any]], server: list[dict[str, Any]]) -> dict[str, Any]:
    client_times = [signature["_monotonic_ms"] for signature in client]
    server_times = [signature["_monotonic_ms"] for signature in server]
    if (
        any(value is None for value in client_times)
        or any(value is None for value in server_times)
    ):
        return {
            "status": "not_run",
            "reason": "timestamps_missing",
            "tolerance_ms": SEMANTIC_TIME_TOLERANCE_MS,
            "differences": [],
        }

    client_base = client_times[0]
    server_base = server_times[0]
    differences: list[dict[str, Any]] = []
    for index, (client_time, server_time) in enumerate(zip(client_times, server_times)):
        client_elapsed = client_time - client_base
        server_elapsed = server_time - server_base
        delta = abs(client_elapsed - server_elapsed)
        if delta > SEMANTIC_TIME_TOLERANCE_MS and len(differences) < MAX_DIFFERENCES:
            differences.append(
                {
                    "index": index,
                    "client_elapsed_ms": client_elapsed,
                    "server_elapsed_ms": server_elapsed,
                    "delta_ms": delta,
                }
            )
    return {
        "status": "match" if not differences else "mismatch",
        "tolerance_ms": SEMANTIC_TIME_TOLERANCE_MS,
        "differences": differences,
    }


def compare_semantics(client: list[dict[str, Any]], server: list[dict[str, Any]]) -> dict[str, Any]:
    client_values = _comparable_semantics(client)
    server_values = _comparable_semantics(server)
    differences: list[dict[str, Any]] = []
    matched = 0
    for index, (expected, observed) in enumerate(zip(client_values, server_values)):
        if expected == observed:
            matched += 1
            continue
        if len(differences) < MAX_DIFFERENCES:
            differences.append(
                {
                    "index": index,
                    "expected": expected,
                    "observed": observed,
                }
            )
    if len(client_values) != len(server_values) and len(differences) < MAX_DIFFERENCES:
        differences.append(
            {
                "reason": "semantic_count_differs",
                "client_count": len(client_values),
                "server_count": len(server_values),
            }
        )
    timing = compare_semantic_timing(client, server)
    return {
        "status": "match" if not differences and timing["status"] != "mismatch" else "mismatch",
        "client_action_count": len(client_values),
        "server_dispatch_count": len(server_values),
        "matched_prefix": matched,
        "differences": differences,
        "timing": timing,
    }




def compare_packets(client: list[dict[str, Any]], server: list[dict[str, Any]]) -> dict[str, Any]:
    differences: list[dict[str, Any]] = []
    matched = 0
    for index, (expected, observed) in enumerate(zip(client, server)):
        if expected == observed:
            matched += 1
            continue
        if len(differences) < MAX_DIFFERENCES:
            differences.append(
                {
                    "index": index,
                    "expected": expected,
                    "observed": observed,
                }
            )
    if len(client) != len(server) and len(differences) < MAX_DIFFERENCES:
        differences.append(
            {
                "reason": "packet_count_differs",
                "client_count": len(client),
                "server_count": len(server),
            }
        )
    return {
        "status": "match" if not differences else "mismatch",
        "client_packet_count": len(client),
        "server_packet_count": len(server),
        "matched_prefix": matched,
        "differences": differences,
    }


def compare(args: argparse.Namespace) -> dict[str, Any]:
    client_path = Path(args.client_trace).expanduser().resolve()
    server_path = Path(args.server_trace).expanduser().resolve()
    client_events = load_trace(client_path)
    server_events = load_trace(server_path)
    client_packets = packet_events(client_events, source="client")
    server_packets = packet_events(server_events, source="server")
    client_actions = semantic_events(client_events, source="client")
    server_dispatches = semantic_events(server_events, source="server")

    blockers: list[str] = []
    if not client_packets:
        blockers.append("client_trace_has_no_outgoing_packets")
    if not server_packets:
        blockers.append("server_trace_has_no_client_packets")
    if blockers:
        status = "blocked"
        comparison: dict[str, Any] = {
            "status": "not_run",
            "client_packet_count": len(client_packets),
            "server_packet_count": len(server_packets),
            "matched_prefix": 0,
            "differences": [],
        }
    else:
        comparison = compare_packets(client_packets, server_packets)
        status = str(comparison["status"])

    if client_actions and server_dispatches:
        semantic_comparison = compare_semantics(client_actions, server_dispatches)
        if status == "match" and semantic_comparison["status"] != "match":
            status = "mismatch"
    else:
        semantic_comparison = {
            "status": "not_run",
            "client_action_count": len(client_actions),
            "server_dispatch_count": len(server_dispatches),
            "matched_prefix": 0,
            "differences": [],
        }

    return {
        "schema_version": SCHEMA_VERSION,
        "status": status,
        "status_dimensions": {
            "client_trace": "present" if client_events else "empty",
            "server_trace": "present" if server_events else "empty",
            "comparison": comparison["status"],
            "semantic_comparison": semantic_comparison["status"],
        },
        "blockers": blockers,
        "client_trace": {
            "path": str(client_path),
            "event_count": len(client_events),
            "outgoing_packet_count": len(client_packets),
            "action_count": len(client_actions),
        },
        "server_trace": {
            "path": str(server_path),
            "event_count": len(server_events),
            "client_packet_count": len(server_packets),
            "dispatch_count": len(server_dispatches),
        },
        "comparison": comparison,
        "semantic_comparison": semantic_comparison,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--client-trace", required=True)
    parser.add_argument("--server-trace", required=True)
    parser.add_argument("--output")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        result = compare(args)
    except (OSError, TraceError) as error:
        print(
            json.dumps(
                {"schema_version": SCHEMA_VERSION, "status": "invalid", "error": str(error)},
                indent=2,
                sort_keys=True,
            ),
            file=sys.stderr,
        )
        return 2
    payload = json.dumps(result, indent=2, sort_keys=True) + "\n"
    if args.output:
        Path(args.output).write_text(payload, encoding="utf-8")
    else:
        print(payload, end="")
    return {"match": 0, "mismatch": 3, "blocked": 4}[result["status"]]


if __name__ == "__main__":
    raise SystemExit(main())
