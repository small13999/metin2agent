#!/usr/bin/env python3
"""Compare an optional client-source protocol view with the server manifest.

This is a bounded static check.  It never builds or executes the Windows client;
it reads Packet.h, selected packet structs, and Visual Studio source metadata.
"""

from __future__ import annotations

import argparse
import ast
import importlib.util
import json
import re
import sys
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
RESOLVER_PATH = SCRIPT_DIR / "resolve-client-source.py"
SCHEMA_VERSION = 2
HEADER_RE = re.compile(
    r"^\s*(?:#\s*define\s+)?"
    r"(HEADER_(?:CG|GC)_[A-Za-z0-9_]+)(?:\s*=\s*|\s+)"
    r"(0x[0-9A-Fa-f]+|[0-9]+)",
    re.MULTILINE,
)
STRUCT_RE = re.compile(
    r"typedef\s+struct(?:\s+[A-Za-z_][A-Za-z0-9_]*)?\s*\{(?P<body>.*?)\}\s*"
    r"(?P<name>TPacket[A-Za-z0-9_]+)\s*;",
    re.DOTALL,
)
FIELD_RE = re.compile(
    r"^\s*(?P<type>"
    r"(?:unsigned\s+|signed\s+)?(?:char|short|int|long)"
    r"|[A-Za-z_][A-Za-z0-9_:<>]*"
    r")\s+"
    r"(?P<name>[A-Za-z_][A-Za-z0-9_]*)\s*"
    r"(?:\[(?P<count>[^\]]+)\])?\s*;",
    re.MULTILINE,
)

TYPE_SIZES = {
    "BYTE": (1, 1),
    "bool": (1, 1),
    "char": (1, 1),
    "signed char": (1, 1),
    "unsigned char": (1, 1),
    "WORD": (2, 2),
    "short": (2, 2),
    "signed short": (2, 2),
    "unsigned short": (2, 2),
    "DWORD": (4, 4),
    "LONG": (4, 4),
    "long": (4, 4),
    "signed long": (4, 4),
    "unsigned long": (4, 4),
    "int": (4, 4),
    "signed int": (4, 4),
    "unsigned int": (4, 4),
    "float": (4, 4),
    "TItemPos": (3, 1),
}
STRUCT_ALIASES = {
    "Attack": "TPacketCGAttack",
    "Move": "TPacketCGMove",
    "Target": "TPacketCGTarget",
    "ItemPickup": "TPacketCGItemPickUp",
    "ItemUse": "TPacketCGItemUse",
    "Login2": "TPacketCGLogin2",
    "Login3": "TPacketCGLogin3",
}
FIELD_ALIASES = {
    "bHeader": "header",
    "byHeader": "header",
    "dwVictimVID": "dwVID",
    "vid": "dwVID",
    "login_key": "dwLoginKey",
    "name": "login",
    "pwd": "passwd",
    "player_index": "index",
    "pos": "Cell",
}

# The r40250 server names its unused extended character-update header 24,
# while the matching client names the same fixed-layout handler 117.  Treat
# this audited pair as one semantic packet identity; do not generalize enum
# number aliases without corresponding layout/handler evidence.
HEADER_SEMANTIC_ALIASES = {
    ("gc", 24): ("gc", 24),
    ("gc", 117): ("gc", 24),
}
PROVENANCE_STATES = (
    "unknown",
    "public_mirror",
    "user_attested_official_authenticated_download",
    "publisher_verified",
)




def load_resolver() -> Any:
    spec = importlib.util.spec_from_file_location("client_source_resolver", RESOLVER_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load resolver: {RESOLVER_PATH}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def strip_comments(text: str) -> str:
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.DOTALL)
    return re.sub(r"//.*", "", text)


def parse_headers(packet_header: Path) -> tuple[dict[str, set[int]], dict[str, set[str]]]:
    text = strip_comments(packet_header.read_text(encoding="utf-8", errors="replace"))
    by_name: dict[str, set[int]] = {}
    for name, value in HEADER_RE.findall(text):
        by_name.setdefault(name, set()).add(int(value, 0))
    by_direction: dict[str, set[str]] = {"cg": set(), "gc": set()}
    for name in by_name:
        by_direction[name[7:9].lower()].add(name)
    return by_name, by_direction


def _eval_integer(node: ast.AST, constants: dict[str, int], resolving: set[str]) -> int | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, int):
        return node.value
    if isinstance(node, ast.Name):
        if node.id in resolving:
            return None
        return constants.get(node.id)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub, ast.Invert)):
        value = _eval_integer(node.operand, constants, resolving)
        if value is None:
            return None
        if isinstance(node.op, ast.UAdd):
            return value
        if isinstance(node.op, ast.USub):
            return -value
        return ~value
    if isinstance(node, ast.BinOp) and isinstance(
        node.op,
        (ast.Add, ast.Sub, ast.Mult, ast.FloorDiv, ast.Mod, ast.LShift, ast.RShift, ast.BitOr, ast.BitAnd),
    ):
        left = _eval_integer(node.left, constants, resolving)
        right = _eval_integer(node.right, constants, resolving)
        if left is None or right is None:
            return None
        try:
            if isinstance(node.op, ast.Add):
                return left + right
            if isinstance(node.op, ast.Sub):
                return left - right
            if isinstance(node.op, ast.Mult):
                return left * right
            if isinstance(node.op, ast.FloorDiv):
                return left // right
            if isinstance(node.op, ast.Mod):
                return left % right
            if isinstance(node.op, ast.LShift):
                return left << right
            if isinstance(node.op, ast.RShift):
                return left >> right
            if isinstance(node.op, ast.BitOr):
                return left | right
            return left & right
        except (ArithmeticError, ValueError):
            return None
    return None


def parse_integer(value: str, constants: dict[str, int] | None = None) -> int | None:
    expression = value.strip()
    if not expression:
        return None
    try:
        tree = ast.parse(expression, mode="eval").body
    except SyntaxError:
        return None
    return _eval_integer(tree, constants or {}, set())


def parse_integer_constants(text: str) -> dict[str, int]:
    text = strip_comments(text)
    constants: dict[str, int] = {}
    definitions = re.findall(
        r"^\s*#\s*define\s+([A-Za-z_][A-Za-z0-9_]*)\s+(.+?)\s*$",
        text,
        re.MULTILINE,
    )
    enum_bodies = re.findall(r"\benum(?:\s+[A-Za-z_][A-Za-z0-9_]*)?\s*\{(.*?)\}", text, re.DOTALL)
    assignments = [(name, expression) for name, expression in definitions]
    for body in enum_bodies:
        next_value: int | None = None
        for item in body.split(","):
            item = item.strip()
            if not item:
                continue
            if "=" in item:
                name, expression = (part.strip() for part in item.split("=", 1))
                next_value = parse_integer(expression, constants)
            else:
                name, expression = item, ""
                next_value = None if next_value is None else next_value + 1
            if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) and next_value is not None:
                constants[name] = next_value
    for _ in range(len(assignments) + 1):
        changed = False
        for name, expression in assignments:
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
                continue
            value = parse_integer(expression, constants)
            if value is not None and constants.get(name) != value:
                constants[name] = value
                changed = True
        if not changed:
            break
    return constants


def parse_structs(
    packet_header: Path,
    constants: dict[str, int] | None = None,
) -> dict[str, dict[str, Any]]:
    text = strip_comments(packet_header.read_text(encoding="utf-8", errors="replace"))
    constants = constants or parse_integer_constants(text)
    structs: dict[str, dict[str, Any]] = {}
    for match in STRUCT_RE.finditer(text):
        fields: list[dict[str, Any]] = []
        offset = 0
        valid = True
        for field in FIELD_RE.finditer(match.group("body")):
            field_type = field.group("type")
            scalar = TYPE_SIZES.get(field_type)
            if scalar is None:
                valid = False
                continue
            count = parse_integer(field.group("count") or "1", constants)
            if count is None or count < 0:
                valid = False
                continue
            size, _alignment = scalar
            # Packet.h places its wire structs under #pragma pack(1).  The
            # manifest is also a packed wire view, not a host ABI estimate.
            fields.append(
                {
                    "name": field.group("name"),
                    "normalized_name": FIELD_ALIASES.get(field.group("name"), field.group("name")),
                    "offset": offset,
                    "size": size * count,
                    "type": field_type,
                    "count": count,
                }
            )
            offset += size * count
        structs[match.group("name")] = {
            "struct_size": offset,
            "fields": fields,
            "layout_complete": valid,
        }
    return structs

def source_markers(source_dir: Path) -> dict[str, str]:
    resolver = load_resolver()
    return resolver.find_required(source_dir)

def canonical_header_identity(direction: str, header: int) -> tuple[str, int]:
    return HEADER_SEMANTIC_ALIASES.get((direction, header), (direction, header))


def compare_headers(
    server_packets: list[dict[str, Any]],
    candidate_headers: dict[str, set[int]],
) -> dict[str, Any]:
    candidate_numbers: dict[str, set[int]] = {"cg": set(), "gc": set()}
    for name, values in candidate_headers.items():
        candidate_numbers[name[7:9].lower()].update(values)
    candidate_identities = {
        canonical_header_identity(direction, header)
        for direction, values in candidate_numbers.items()
        for header in values
    }
    missing: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    aliased: list[dict[str, Any]] = []
    for packet in server_packets:
        item = {"direction": packet["direction"], "header": packet["header"], "name": packet["name"]}
        if not packet.get("supported", True):
            skipped.append(item)
            continue
        exact = packet["header"] in candidate_numbers[packet["direction"]]
        identity = canonical_header_identity(packet["direction"], packet["header"])
        if exact:
            continue
        if identity in candidate_identities:
            aliased.append(
                {
                    **item,
                    "canonical_identity": list(identity),
                    "candidate_headers": sorted(
                        header
                        for header in candidate_numbers[packet["direction"]]
                        if canonical_header_identity(packet["direction"], header) == identity
                    ),
                }
            )
            continue
        missing.append(item)
    return {
        "server_packet_count": len(server_packets),
        "checked_server_packet_count": len(server_packets) - len(skipped),
        "skipped_unsupported_packets": skipped,
        "aliased_server_headers": aliased,
        "missing_server_headers": missing,
        "candidate_header_count": sum(len(values) for values in candidate_headers.values()),
    }


def compare_critical(
    server_packets: list[dict[str, Any]],
    structs: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    by_name = {(packet["direction"], packet["name"]): packet for packet in server_packets}
    results: dict[str, Any] = {}
    mismatches: list[str] = []
    for semantic_name, struct_name in STRUCT_ALIASES.items():
        direction = "cg"
        packet = by_name.get((direction, semantic_name))
        candidate = structs.get(struct_name)
        result: dict[str, Any] = {"candidate_struct": struct_name}
        if packet is None:
            result["status"] = "server_manifest_missing"
            results[semantic_name] = result
            continue
        if candidate is None:
            result["status"] = "candidate_struct_missing"
            mismatches.append(f"{semantic_name}: candidate struct {struct_name} is missing")
            results[semantic_name] = result
            continue
        result["server_struct_size"] = packet["struct_size"]
        result["candidate_struct_size"] = candidate["struct_size"]
        result["candidate_fields"] = candidate["fields"]
        result["layout_complete"] = candidate["layout_complete"]
        if not candidate["layout_complete"]:
            mismatches.append(f"{semantic_name}: candidate struct layout is incomplete")
        if candidate["struct_size"] != packet["struct_size"]:
            mismatches.append(
                f"{semantic_name}: struct size {candidate['struct_size']} != {packet['struct_size']}"
            )
        server_fields = {
            FIELD_ALIASES.get(field["name"], field["name"]): field
            for field in packet.get("fields", [])
        }
        candidate_fields = {field["normalized_name"]: field for field in candidate["fields"]}
        field_mismatches = []
        for name, server_field in server_fields.items():
            candidate_field = candidate_fields.get(name)
            if candidate_field is None:
                field_mismatches.append({"field": name, "reason": "missing"})
                continue
            if (
                candidate_field["offset"] != server_field["offset"]
                or candidate_field["size"] != server_field["size"]
            ):
                field_mismatches.append(
                    {
                        "field": name,
                        "server": {"offset": server_field["offset"], "size": server_field["size"]},
                        "candidate": {
                            "offset": candidate_field["offset"],
                            "size": candidate_field["size"],
                        },
                    }
                )
        result["field_mismatches"] = field_mismatches
        if field_mismatches:
            mismatches.append(f"{semantic_name}: critical field layout differs")
        result["status"] = (
            "match"
            if candidate["layout_complete"]
            and not field_mismatches
            and candidate["struct_size"] == packet["struct_size"]
            else "mismatch"
        )
        results[semantic_name] = result
    return {"packets": results, "mismatches": mismatches}




def compare(args: argparse.Namespace) -> dict[str, Any]:
    source_dir = Path(args.source_dir).expanduser().resolve()
    server_manifest = json.loads(Path(args.server_manifest).read_text(encoding="utf-8"))
    markers = source_markers(source_dir)
    packet_header = source_dir / markers["packet_header"]
    constants: dict[str, int] = {}
    for relative in (
        markers["packet_header"],
        "source/UserInterface/StdAfx.h",
        "source/UserInterface/GameType.h",
    ):
        path = source_dir / relative
        if path.is_file():
            constants.update(
                parse_integer_constants(path.read_text(encoding="utf-8", errors="replace"))
            )
    headers, _ = parse_headers(packet_header)
    structs = parse_structs(packet_header, constants)
    packets = server_manifest.get("packets", [])
    header_result = compare_headers(packets, headers)
    critical_result = compare_critical(packets, structs)
    mismatches = list(critical_result["mismatches"])
    mismatches.extend(
        f"{item['direction']} header {item['header']} ({item['name']}) missing from candidate"
        for item in header_result["missing_server_headers"]
    )
    if mismatches:
        compatibility = "incompatible"
    elif args.pinned:
        compatibility = "compatible_for_checked_packets"
    else:
        compatibility = "untested"
    classification = compatibility if args.pinned or mismatches else "candidate"
    blockers = list(mismatches)
    if not args.pinned:
        blockers.append("provenance_unpinned")
    return {
        "schema_version": SCHEMA_VERSION,
        "status": classification,
        "compatibility_classification": compatibility,
        "reference_dimensions": {
            "integrity": "locally_locked" if args.pinned else "unlocked",
            "provenance": args.provenance,
            "source_validation": "structurally_valid",
            "protocol_compatibility": compatibility,
        },
        "status_dimensions": {
            "artifact": "present",
            "integrity": "verified" if args.pinned else "unverified",
            "provenance": "pinned" if args.pinned else "unpinned",
            "source": "valid",
            "compatibility": compatibility,
            "runtime": "not_run",
        },
        "blockers": blockers,
        "source_dir": str(source_dir),
        "source_tree_sha256": args.source_tree_sha256 or None,
        "provenance_pinned": bool(args.pinned),
        "server_manifest": str(Path(args.server_manifest).resolve()),
        "required_markers": markers,
        "candidate_manifest": {
            "packet_header": str(packet_header),
            "header_ids": {
                name: sorted(values) for name, values in sorted(headers.items())
            },
            "layout_constants": {
                name: constants[name]
                for name in ("ID_MAX_NUM", "PASS_MAX_NUM", "CHARACTER_NAME_MAX_LEN")
                if name in constants
            },
            "critical_structs": structs,
        },
        "comparison": {
            "headers": header_result,
            "critical_layouts": critical_result["packets"],
        },
        "mismatches": mismatches,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-dir", required=True)
    parser.add_argument("--server-manifest", required=True)
    parser.add_argument("--source-tree-sha256", default="")
    parser.add_argument("--pinned", action="store_true")
    parser.add_argument("--provenance", choices=PROVENANCE_STATES, default="unknown")
    parser.add_argument("--output")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        result = compare(args)
    except (OSError, ValueError, KeyError, RuntimeError) as error:
        print(json.dumps({"schema_version": SCHEMA_VERSION, "status": "error", "error": str(error)}, indent=2), file=sys.stderr)
        return 2
    payload = json.dumps(result, indent=2, sort_keys=True) + "\n"
    if args.output:
        Path(args.output).write_text(payload, encoding="utf-8")
    else:
        print(payload, end="")
    return 0 if result["status"] != "incompatible" else 3


if __name__ == "__main__":
    raise SystemExit(main())
