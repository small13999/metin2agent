#!/usr/bin/env python3
"""Deterministic private static-knowledge artifact generation (schema v1).

This module is public, source-independent tooling. It reads operator-supplied
exact-source inputs (r40250 item proto/name extracts, C++ point/affect enum
definitions, effective build-feature declarations) and emits one normalized
private JSON artifact:

    schema_version 1: artifact / provenance / items / points /
    affect_types / affect_bits / extensions

Design rules frozen in agent-harness/KNOWLEDGE-RECOVERY-ARCHITECTURE.md:

  * Raw parser tokens and parser-decoded bits are preserved side by side;
    nothing is silently renamed to a common-enum symbol.
  * HP/SP delayed / nodelay / continue facts are normalized from the
    item-type/subtype symbols and value columns -- never from vnum sets.
  * The artifact digest is content-addressed over sorted logical input
    tuples ("path\\0size\\0sha256\\n") plus the sorted effective feature
    manifest; encoding and line-ending changes therefore invalidate it.
  * Logical input paths are relative identifiers only. Host paths, raw
    private rows, source text, packet payloads, and secrets never enter
    the output; the writer refuses output containing host paths.
  * Malformed, duplicate, or ambiguous inputs are rejected with typed
    errors; there are no guesses and no fallbacks.
  * The artifact is written atomically with mode 0600.

Synthetic fixtures under agent-harness/fixtures/knowledge/ drive the tests;
no private record is ever committed.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1
GENERATOR_VERSION = "agent-harness/knowledge-generator/1.0.0"
ARTIFACT_KIND = "static_knowledge"

#: Exact r40250 item-proto width (ProtoReader.cpp dataArray[33]).
ITEM_COLUMNS = 33
ARTIFACT_KIND = "metin2_static_knowledge"
STACK_CEILING = 200
#: Bound on vnum-range expansion; larger spans are treated as malformed.
MAX_RANGE_SPAN = 100000

EXTENSION_SECTIONS = ("mobs", "skills", "quests", "shops", "navigation")

INPUT_KINDS = (
    "item_proto", "item_names", "enum_names",
    "points", "affect_types", "affect_bits",
)
DEFAULT_LOGICAL_PATHS = {
    "item_proto": "share/conf/item_proto.txt",
    "item_names": "share/conf/item_names.txt",
    "enum_names": "src/ProtoReader.enum_names.txt",
    "points": "src/char.h.points",
    "affect_types": "src/affect.h.affect_types",
    "affect_bits": "src/affect.h.affect_bits",
}
INPUT_CATEGORIES = {
    "item_proto": "server share/conf",
    "item_names": "server share/conf",
    "enum_names": "exact server source extraction",
    "points": "exact server source extraction",
    "affect_types": "exact server source extraction",
    "affect_bits": "exact server source extraction",
}

# ---------------------------------------------------------------------------
# Parser decode tables. Token order and membership follow the exact r40250
# ProtoReader.cpp positional maps; the bit is the positional value. These are
# parser tokens only -- several deliberately do not match the common enum
# spellings (e.g. ITEM_TUNABLE vs ITEM_FLAG_REFINEABLE). The mismatch is
# preserved in artifacts as raw_tokens beside decoded_bits, never renamed.
# ---------------------------------------------------------------------------
ANTI_FLAG_TOKENS = (
    "ANTI_FEMALE", "ANTI_MUSA", "ANTI_ASSASSIN", "ANTI_SURA", "ANTI_MUDANG",
    "ANTI_MALE", "ANTI_GET", "ANTI_DROP", "ANTI_SELL", "ANTI_EMPIRE_A",
    "ANTI_EMPIRE_B", "ANTI_EMPIRE_C", "ANTI_SAVE", "ANTI_GIVE", "ANTI_PKDROP",
    "ANTI_STACK", "ANTI_MYSHOP", "ANTI_SAFEBOX",
)
FLAG_TOKENS = (
    "ITEM_TUNABLE", "ITEM_SAVE", "ITEM_STACKABLE", "COUNT_PER_1GOLD",
    "ITEM_SLOW_QUERY", "ITEM_UNIQUE", "ITEM_MAKECOUNT", "ITEM_IRREMOVABLE",
    "CONFIRM_WHEN_USE", "QUEST_USE", "QUEST_USE_MULTIPLE", "QUEST_GIVE",
    "ITEM_QUEST", "LOG", "STACKABLE", "SLOW_QUERY", "REFINEABLE",
    "IRREMOVABLE", "ITEM_APPLICABLE",
)
WEAR_TOKENS = (
    "WEAR_BODY", "WEAR_HEAD", "WEAR_FOOTS", "WEAR_WRIST", "WEAR_WEAPON",
    "WEAR_NECK", "WEAR_EAR", "WEAR_SHIELD", "WEAR_UNIQUE", "WEAR_ARROW",
    "WEAR_HAIR", "WEAR_ABILITY",
)
IMMUNE_TOKENS = ("PARA", "CURSE", "STUN", "SLEEP", "SLOW", "POISON", "TERROR")
LIMIT_TOKENS = {
    "LIMIT_NONE": 0, "LEVEL": 1, "STR": 2, "DEX": 3, "INT": 4, "CON": 5,
    "PC_BANG": 6, "REAL_TIME": 7, "REAL_TIME_FIRST_USE": 8,
    "TIMER_BASED_ON_WEAR": 9,
}
PARSER_TOKEN_TABLES = {
    "anti_flag": {t: 1 << i for i, t in enumerate(ANTI_FLAG_TOKENS)},
    "flag": {t: 1 << i for i, t in enumerate(FLAG_TOKENS)},
    "wear_flag": {t: 1 << i for i, t in enumerate(WEAR_TOKENS)},
    "immune_flag": {t: 1 << i for i, t in enumerate(IMMUNE_TOKENS)},
}

ENUM_NAME_DOMAINS = ("item_type", "item_use_subtype", "apply")

# Item-proto column indices (dataArray order).
COL_VNUM = 0
COL_NAME = 1
COL_TYPE = 2
COL_SUBTYPE = 3
COL_SIZE = 4
COL_ANTI_FLAG = 5
COL_FLAG = 6
COL_WEAR = 7
COL_IMMUNE = 8
COL_GOLD = 9
COL_SHOP_BUY_PRICE = 10
COL_REFINED_VNUM = 11
COL_REFINE_SET = 12
COL_MAGIC_PCT = 13
COL_LIMIT_TYPE_0 = 14
COL_LIMIT_VALUE_0 = 15
COL_LIMIT_TYPE_1 = 16
COL_LIMIT_VALUE_1 = 17
COL_APPLY_0 = 18
COL_APPLY_VALUE_0 = 19
COL_APPLY_1 = 20
COL_APPLY_VALUE_1 = 21
COL_APPLY_2 = 22
COL_APPLY_VALUE_2 = 23
COL_VALUE_0 = 24
COL_SPECULAR = 30
COL_GAIN_SOCKET_PCT = 31
COL_ADDON_TYPE = 32


# ---------------------------------------------------------------------------
# Typed errors (stable failure taxonomy).
# ---------------------------------------------------------------------------
class KnowledgeGeneratorError(Exception):
    """Base class; ``code`` is a stable machine-readable reason."""

    code = "generator_error"

    def __init__(self, message: str, code: str | None = None) -> None:
        super().__init__(message)
        if code is not None:
            self.code = code


class InputError(KnowledgeGeneratorError):
    code = "input_error"


class ParseError(KnowledgeGeneratorError):
    code = "parse_error"


class DuplicateError(KnowledgeGeneratorError):
    code = "duplicate_input"


class AmbiguityError(KnowledgeGeneratorError):
    code = "ambiguous_input"


class ProvenanceError(KnowledgeGeneratorError):
    code = "fingerprint_mismatch"


class ArtifactSchemaError(KnowledgeGeneratorError):
    code = "invalid_artifact"


class DigestMismatchError(KnowledgeGeneratorError):
    code = "digest_mismatch"


# ---------------------------------------------------------------------------
# Small helpers.
# ---------------------------------------------------------------------------
def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_LOGICAL_PATH_BAD = (
    re.compile(r"^[A-Za-z]:"), re.compile(r"^~"), re.compile(r"^//"),
)
_HOST_INDICATORS = ("\\",)


def clean_logical_path(path: str) -> str:
    """Validate a relative logical identifier; never a host path."""
    if not isinstance(path, str) or not path:
        raise InputError("logical input path must be a non-empty string")
    candidate = path.strip()
    if candidate != path:
        raise InputError(f"logical input path has surrounding whitespace: {path!r}")
    if candidate.startswith("/") or any(p.search(candidate) for p in _LOGICAL_PATH_BAD) \
            or ":" in candidate:
        raise InputError(f"logical input path must be relative: {path!r}")
    if any(marker in candidate for marker in _HOST_INDICATORS):
        raise InputError(f"logical input path must not contain backslashes: {path!r}")
    if ".." in candidate.split("/"):
        raise InputError(f"logical input path must not traverse upward: {path!r}")
    if candidate.endswith("/"):
        raise InputError(f"logical input path must name a file: {path!r}")
    return candidate


def decode_bytes(data: bytes) -> tuple[str, str]:
    """Deterministically decode input bytes; the chosen encoding is recorded."""
    for encoding in ("utf-8", "cp949", "latin-1"):
        try:
            return data.decode(encoding), encoding
        except UnicodeDecodeError:
            continue
    raise InputError("input bytes are undecodable")  # pragma: no cover


def coerce_feature(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        return value
    raise InputError(f"feature values must be bool, int, or str: {value!r}")


def compute_digest(manifest: list[dict[str, Any]], features: dict[str, str]) -> str:
    """SHA-256 over sorted (path, size, sha256) tuples then sorted features."""
    sink = hashlib.sha256()
    for entry in sorted(manifest, key=lambda e: e["path"]):
        sink.update(f"{entry['path']}\0{entry['size']}\0{entry['sha256']}\n".encode("utf-8"))
    for key in sorted(features):
        sink.update(f"{key}={features[key]}\n".encode("utf-8"))
    return sink.hexdigest()


def compute_catalog_digest(artifact: dict[str, Any]) -> str:
    """SHA-256 of canonical JSON over exactly the normalized catalog sections.

    Binds the public records (items, points, affect_types, affect_bits,
    extensions) so a tampered private artifact cannot pass the input-manifest
    digest while serving altered facts.
    """
    catalog = {name: artifact[name] for name in
               ("items", "points", "affect_types", "affect_bits", "extensions")}
    canonical = json.dumps(catalog, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return sha256_hex(canonical.encode("utf-8"))


def compute_build_fingerprint(provenance: dict[str, Any], features: dict[str, str]) -> str:
    """Single scalar comparable fingerprint over provenance identity inputs."""
    sink = hashlib.sha256()
    sink.update(f"source_category={provenance['source_category']}\n".encode("utf-8"))
    sink.update(f"source_tree_sha256={provenance.get('source_tree_sha256') or ''}\n".encode("utf-8"))
    sink.update(f"source_patch_sha256={provenance.get('source_patch_sha256') or ''}\n".encode("utf-8"))
    sink.update(f"locale={provenance['locale']}\n".encode("utf-8"))
    sink.update(f"abi={provenance['abi']}\n".encode("utf-8"))
    for key in sorted(features):
        sink.update(f"{key}={features[key]}\n".encode("utf-8"))
    return sink.hexdigest()


def normalize_created_at(value: str | None) -> str:
    """Normalize an RFC3339 timestamp to UTC 'YYYY-MM-DDTHH:MM:SSZ'."""
    if value is None:
        value = dt.datetime.now(dt.timezone.utc).isoformat()
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        moment = dt.datetime.fromisoformat(text)
    except ValueError as exc:
        raise InputError(f"created_at is not an RFC3339 timestamp: {value!r}") from exc
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=dt.timezone.utc)
    return moment.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------------------
# Spec loading and input reading.
# ---------------------------------------------------------------------------
def load_spec(spec: dict[str, Any]) -> dict[str, Any]:
    """Validate a generation spec; returns a normalized copy."""
    if not isinstance(spec, dict):
        raise InputError("spec must be a JSON object")
    normalized: dict[str, Any] = {}

    provenance = spec.get("provenance")
    if not isinstance(provenance, dict):
        raise InputError("spec.provenance must be an object")
    for field in ("source_category", "locale", "abi"):
        value = provenance.get(field)
        if not isinstance(value, str) or not value.strip():
            raise InputError(f"spec.provenance.{field} must be a non-empty string")
    normalized["provenance"] = {
        "source_category": provenance["source_category"],
        "locale": provenance["locale"],
        "abi": provenance["abi"],
        "source_tree_sha256": _optional_hex(provenance, "source_tree_sha256"),
        "source_patch_sha256": _optional_hex(provenance, "source_patch_sha256"),
    }

    features_raw = spec.get("features", {})
    if not isinstance(features_raw, dict):
        raise InputError("spec.features must be an object")
    normalized["features"] = {}
    for key, value in features_raw.items():
        if not re.fullmatch(r"[A-Za-z0-9_]{1,64}", str(key)):
            raise InputError(f"feature names must be identifier-like: {key!r}")
        normalized["features"][str(key)] = coerce_feature(value)

    inputs = spec.get("inputs")
    if not isinstance(inputs, list) or not inputs:
        raise InputError("spec.inputs must be a non-empty array")
    seen_kinds: set[str] = set()
    normalized_inputs = []
    for entry in inputs:
        if not isinstance(entry, dict):
            raise InputError("each spec.inputs entry must be an object")
        kind = entry.get("kind")
        if kind not in INPUT_KINDS:
            raise InputError(f"unknown input kind: {kind!r}")
        if kind in seen_kinds:
            raise DuplicateError(f"duplicate input kind: {kind}", "duplicate_input_kind")
        seen_kinds.add(kind)
        logical = clean_logical_path(entry.get("logical_path") or DEFAULT_LOGICAL_PATHS[kind])
        file_ref = entry.get("file")
        if not isinstance(file_ref, str) or not file_ref:
            raise InputError(f"input kind {kind} is missing its file reference")
        normalized_inputs.append({"kind": kind, "logical_path": logical, "file": file_ref})
    normalized["inputs"] = normalized_inputs
    normalized["created_at"] = normalize_created_at(spec.get("created_at"))
    return normalized


def _optional_hex(provenance: dict[str, Any], field: str) -> str | None:
    value = provenance.get(field)
    if value is None:
        return None
    if not isinstance(value, str) or not _HEX64.match(value.lower()):
        raise InputError(f"spec.provenance.{field} must be a lowercase hex SHA-256 or null")
    return value.lower()


def read_inputs(normalized: dict[str, Any], base_dir: Path) -> list[dict[str, Any]]:
    """Read every declared input; returns manifest entries plus decoded text."""
    loaded = []
    for entry in normalized["inputs"]:
        path = base_dir / entry["file"]
        try:
            data = path.read_bytes()
        except OSError as exc:
            raise InputError(f"cannot read input {entry['logical_path']}: {exc}") from exc
        text, encoding = decode_bytes(data)
        if text.startswith("\ufeff"):
            text = text[1:]
        loaded.append({
            "kind": entry["kind"],
            "path": entry["logical_path"],
            "category": INPUT_CATEGORIES[entry["kind"]],
            "size": len(data),
            "sha256": sha256_hex(data),
            "encoding": encoding,
            "text": text,
        })
    return loaded


# ---------------------------------------------------------------------------
# Parsers.
# ---------------------------------------------------------------------------
def _parse_int(token: str, label: str, minimum: int | None = None,
               maximum: int | None = None,
               enum_names: dict[tuple[str, int], str] | None = None,
               domain: str | None = None) -> int:
    """Parse one decimal value, or resolve an exact symbolic enum token.

    Exact r40250 text proto rows carry either decimal values or declared
    enum symbols (ITEM_*, USE_*, APPLY_*). A symbol resolves through the
    'domain index symbol' extraction to its unique numeric index; decimal
    input stays accepted unchanged. Unknown or ambiguous symbols fail
    closed.
    """
    text = token.strip()
    if text == "":
        return 0
    if enum_names is not None and domain is not None:
        value = _resolve_enum_index(text, label, enum_names, domain)
    else:
        try:
            value = int(text, 10)
        except ValueError as exc:
            raise ParseError(f"{label} is not an integer: {token!r}", "invalid_integer") from exc
    if minimum is not None and value < minimum:
        raise ParseError(f"{label} below minimum {minimum}: {value}", "out_of_range")
    if maximum is not None and value > maximum:
        raise ParseError(f"{label} above maximum {maximum}: {value}", "out_of_range")
    return value


def _resolve_enum_index(token: str, label: str,
                        enum_names: dict[tuple[str, int], str],
                        domain: str) -> int:
    """Resolve one field token through the declared extraction table.

    Decimal values pass through untouched; otherwise the token must be a
    declared symbol of exactly one index in ``domain``.
    """
    if re.fullmatch(r"-?[0-9]+", token):
        return int(token, 10)
    matches = sorted(index for (dom, index), symbol in enum_names.items()
                     if dom == domain and symbol == token)
    if not matches:
        raise ParseError(
            f"{label} has an unknown {domain} symbol: {token!r}", "unknown_symbol")
    if len(matches) > 1:
        raise AmbiguityError(
            f"{label} symbol {token!r} maps to several {domain} indices "
            f"{matches}; the extraction must be one-to-one", "ambiguous_symbol")
    return matches[0]


FLAG_FIELD_NONE_SENTINEL = "NONE"


def decode_token_field(raw: str, table_name: str) -> tuple[list[str], int]:
    """Decode one flag column into (raw tokens, decoded bits).

    Exact r40250 ProtoReader rows join tokens with `` | `` while the
    synthetic extracts use ``+``; both separators are accepted, never
    mixed. A bare ``NONE`` sentinel (or an empty/``0`` field) decodes to
    no tokens and zero bits. Anything else fails closed.
    """
    text = raw.strip()
    if text in ("", "0", FLAG_FIELD_NONE_SENTINEL):
        return [], 0
    if "|" in text and "+" in text:
        raise ParseError(
            f"mixed flag separators in {table_name} column: {raw!r}", "mixed_flag_separators")
    separator = "|" if "|" in text else "+"
    table = PARSER_TOKEN_TABLES[table_name]
    tokens: list[str] = []
    bits = 0
    for token in text.split(separator):
        token = token.strip()
        if not token:
            raise ParseError(
                f"empty {table_name} parser token in {raw!r}", "empty_flag_token")
        if token == FLAG_FIELD_NONE_SENTINEL:
            raise ParseError(
                f"NONE must be the only {table_name} parser token", "combined_none_sentinel")
        if token not in table:
            raise ParseError(
                f"unknown {table_name} parser token: {token!r}", "unknown_token")
        tokens.append(token)
        bits |= table[token]
    return tokens, bits


_VNUM_RANGE = re.compile(r"^(\d+)~(\d+)$")


def parse_vnum_field(raw: str) -> tuple[int, int, int]:
    """Return (first, last, span) for a single vnum or an a~b range."""
    text = raw.strip()
    match = _VNUM_RANGE.match(text)
    if match is not None:
        first, last = int(match.group(1)), int(match.group(2))
        if last < first:
            raise ParseError(f"inverted vnum range: {raw!r}", "invalid_vnum")
        if last - first + 1 > MAX_RANGE_SPAN:
            raise ParseError(f"vnum range exceeds the expansion bound: {raw!r}", "range_too_large")
        return first, last, last - first + 1
    single = _parse_int(text, "vnum", minimum=1)
    return single, single, 1


def parse_item_proto(text: str) -> list[dict[str, Any]]:
    """Parse the 33-column tab-separated item proto extract into raw rows."""
    rows = []
    intervals: list[tuple[int, int]] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        fields = line.split("\t")
        if len(fields) != ITEM_COLUMNS:
            raise ParseError(
                f"item proto line {lineno} has {len(fields)} columns, expected {ITEM_COLUMNS}",
                "column_count")
        first_col = fields[COL_VNUM].strip()
        if lineno == 1 and not first_col.isdigit():
            continue  # header row
        first, last, _span = parse_vnum_field(first_col)
        rows.append({"lineno": lineno, "first": first, "last": last, "fields": fields})
        intervals.append((first, last))
    if not rows:
        raise ParseError("item proto extract contains no rows", "empty_input")
    intervals.sort()
    for (a_start, a_end), (b_start, b_end) in zip(intervals, intervals[1:]):
        if b_start > a_end:
            continue
        if (a_start, a_end) == (b_start, b_end):
            raise DuplicateError(f"duplicate item proto vnum {a_start}", "duplicate_vnum")
        raise AmbiguityError(
            f"overlapping item proto ranges {a_start}~{a_end} and {b_start}~{b_end}",
            "overlapping_vnum_range")
    return rows


def parse_name_file(text: str) -> dict[int, str]:
    """Parse a two-column VNUM<TAB>LOCALE_NAME file."""
    names: dict[int, str] = {}
    for lineno, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        parts = line.split("\t")
        if len(parts) < 2 or not parts[0].strip().isdigit():
            continue  # header or malformed-free skip of the VNUM/NAME banner
        vnum = int(parts[0].strip())
        name = parts[1].strip()
        if not name:
            raise ParseError(f"name line {lineno} has an empty name", "empty_name")
        if vnum in names:
            raise DuplicateError(f"duplicate locale name for vnum {vnum}", "duplicate_name")
        names[vnum] = name
    return names


def parse_enum_names(text: str) -> dict[tuple[str, int], str]:
    """Parse 'domain index symbol' extraction lines into a lookup table."""
    table: dict[tuple[str, int], str] = {}
    owners: dict[tuple[str, str], int] = {}
    for lineno, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        parts = stripped.split()
        if len(parts) != 3:
            raise ParseError(f"enum name line {lineno} must be 'domain index symbol'", "invalid_enum_name")
        domain, index_raw, symbol = parts
        if domain not in ENUM_NAME_DOMAINS:
            raise ParseError(f"unknown enum name domain: {domain!r}", "unknown_enum_domain")
        index = _parse_int(index_raw, f"enum name line {lineno} index", minimum=0)
        if (domain, index) in table:
            raise DuplicateError(
                f"duplicate enum name for {domain}[{index}]", "duplicate_enum_index")
        if (domain, symbol) in owners:
            raise DuplicateError(
                f"duplicate enum symbol {symbol!r} in {domain}", "duplicate_enum_symbol")
        table[(domain, index)] = symbol
        owners[(domain, symbol)] = index
    return table


_ASSIGN = re.compile(r"^([A-Za-z_]\w*)\s*=\s*(.+?)\s*,?\s*$")
_BARE = re.compile(r"^([A-Za-z_]\w*)\s*,?\s*$")
_SHIFT = re.compile(r"^\(?\s*(\d+)\s*<<\s*(\d+)\s*\)?$")
_HEX = re.compile(r"^0[xX]([0-9A-Fa-f]+)$")


def _parse_enum_value(expr: str, label: str) -> int:
    text = expr.strip()
    shift = _SHIFT.match(text)
    if shift is not None:
        return int(shift.group(1)) << int(shift.group(2))
    hex_match = _HEX.match(text)
    if hex_match is not None:
        return int(hex_match.group(1), 16)
    try:
        return int(text, 10)
    except ValueError as exc:
        raise ParseError(f"{label} has an unsupported value expression: {expr!r}", "invalid_enum_value") from exc


def parse_enum_definitions(text: str) -> list[dict[str, Any]]:
    """Parse C++-style enum definitions, preserving explicit assignments.

    Bare symbols continue the implicit sequence after the previous entry;
    explicit assignments are flagged so artifacts can distinguish the two.
    """
    entries: list[dict[str, Any]] = []
    seen_symbols: set[str] = set()
    seen_values: set[int] = set()
    next_implicit = 0
    for lineno, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        if not stripped or stripped.startswith("//") or stripped.startswith("#"):
            continue
        assign = _ASSIGN.match(stripped)
        if assign is not None:
            symbol, value, explicit = assign.group(1), _parse_enum_value(assign.group(2), f"line {lineno}"), True
        else:
            bare = _BARE.match(stripped)
            if bare is None:
                raise ParseError(f"unparseable enum definition on line {lineno}: {stripped!r}", "invalid_enum_line")
            symbol, value, explicit = bare.group(1), next_implicit, False
        if symbol in seen_symbols:
            raise DuplicateError(f"duplicate symbol {symbol!r} in enum definitions", "duplicate_symbol")
        if value in seen_values:
            raise DuplicateError(f"duplicate value {value} in enum definitions ({symbol})", "duplicate_value")
        seen_symbols.add(symbol)
        seen_values.add(value)
        entries.append({"symbol": symbol, "value": value})
        next_implicit = value + 1
    if not entries:
        raise ParseError("enum definition input is empty", "empty_input")
    return sorted(entries, key=lambda e: (e["value"], e["symbol"]))


# ---------------------------------------------------------------------------
# Normalization.
# ---------------------------------------------------------------------------
def resolve_usage(type_symbol: str | None, subtype_symbol: str | None,
                  values: list[int]) -> tuple[str | None, dict[str, Any] | None]:
    """Derive the consumable usage class from normalized HP/SP facts.

    The derivation reads only the item-type/subtype symbols and the six value
    columns -- never vnum sets -- so any vnum with these facts normalizes
    identically.
    """
    if type_symbol != "ITEM_USE":
        return None, None
    hp_absolute, sp_absolute = values[0], values[1]
    hp_percent, sp_percent = values[3], values[4]
    if subtype_symbol == "USE_POTION":
        if hp_absolute <= 0 and sp_absolute <= 0:
            return None, None
        facts = {
            "mechanism": "delayed",
            "hp": {"absolute": hp_absolute, "percent": 0},
            "sp": {"absolute": sp_absolute, "percent": 0},
        }
        return _combined_class(hp_absolute > 0, sp_absolute > 0, "recovery_delayed"), facts
    if subtype_symbol == "USE_POTION_NODELAY":
        if hp_absolute <= 0 and sp_absolute <= 0 and hp_percent <= 0 and sp_percent <= 0:
            return None, None
        facts = {
            "mechanism": "nodelay",
            "hp": {"absolute": hp_absolute, "percent": hp_percent},
            "sp": {"absolute": sp_absolute, "percent": sp_percent},
        }
        return _combined_class(hp_absolute > 0 or hp_percent > 0,
                               sp_absolute > 0 or sp_percent > 0, "instant"), facts
    if subtype_symbol == "USE_POTION_CONTINUE":
        facts = {"mechanism": "continue", "hp": None, "sp": None}
        return "recovery_continue", facts
    return None, None


def _combined_class(hp: bool, sp: bool, suffix: str) -> str:
    if hp and sp:
        return f"hp_sp_{suffix}"
    if hp:
        return f"hp_{suffix}"
    return f"sp_{suffix}"


def _normalize_item(row: dict[str, Any], names: dict[int, str],
                    enum_names: dict[tuple[str, int], str]) -> dict[str, Any]:
    fields = row["fields"]
    type_value = _parse_int(fields[COL_TYPE], "item type", minimum=0,
                            enum_names=enum_names, domain="item_type")
    subtype_value: int | None = None
    type_symbol = enum_names.get(("item_type", type_value))
    if ("item_type", type_value) not in enum_names:
        raise ParseError(
            f"item type {type_value} (line {row['lineno']}) is absent from the "
            "exact apply/type extraction", "unknown_item_type")
    size_value = _parse_int(fields[COL_SIZE], "size", minimum=0)
    if size_value == 0 and type_symbol != "ITEM_NONE":
        raise ParseError(
            f"size zero is reserved for ITEM_NONE on line {row['lineno']}",
            "out_of_range",
        )
    subtype_symbol = None
    if type_symbol == "ITEM_USE":
        subtype_value = _parse_int(fields[COL_SUBTYPE], "item subtype", minimum=0,
                                   enum_names=enum_names, domain="item_use_subtype")
        if ("item_use_subtype", subtype_value) not in enum_names:
            raise ParseError(
                f"item use subtype {subtype_value} (line {row['lineno']}) is absent "
                "from the exact extraction", "unknown_item_subtype")
        subtype_symbol = enum_names[("item_use_subtype", subtype_value)]

    anti_tokens, anti_bits = decode_token_field(fields[COL_ANTI_FLAG], "anti_flag")
    flag_tokens, flag_bits = decode_token_field(fields[COL_FLAG], "flag")
    wear_tokens, wear_bits = decode_token_field(fields[COL_WEAR], "wear_flag")
    immune_tokens, immune_bits = decode_token_field(fields[COL_IMMUNE], "immune_flag")

    limits = []
    for slot, (type_col, value_col) in enumerate(
            ((COL_LIMIT_TYPE_0, COL_LIMIT_VALUE_0), (COL_LIMIT_TYPE_1, COL_LIMIT_VALUE_1))):
        type_token = fields[type_col].strip() or "LIMIT_NONE"
        if type_token not in LIMIT_TOKENS:
            raise ParseError(
                f"unknown limit token {type_token!r} on line {row['lineno']}", "unknown_limit_token")
        limits.append({
            "slot": slot,
            "type_symbol": type_token,
            "type_value": LIMIT_TOKENS[type_token],
            "value": _parse_int(fields[value_col], f"limit {slot} value"),
        })

    applies = []
    for slot, (index_col, value_col) in enumerate(
            ((COL_APPLY_0, COL_APPLY_VALUE_0), (COL_APPLY_1, COL_APPLY_VALUE_1),
             (COL_APPLY_2, COL_APPLY_VALUE_2))):
        index = _parse_int(fields[index_col], f"apply {slot} index", minimum=0,
                           enum_names=enum_names, domain="apply")
        if index not in {i for (domain, i) in enum_names if domain == "apply"}:
            raise ParseError(
                f"apply index {index} (line {row['lineno']}) is absent from the exact "
                "apply extraction", "unknown_apply_index")
        applies.append({
            "slot": slot,
            "apply_index": index,
            "apply_symbol": enum_names[("apply", index)],
            "point_symbol": None,
            "value": _parse_int(fields[value_col], f"apply {slot} value"),
        })

    values = [_parse_int(fields[COL_VALUE_0 + offset], f"value {offset}")
              for offset in range(6)]
    usage_class, usage_facts = resolve_usage(type_symbol, subtype_symbol, values)

    stack_tokens = {"ITEM_STACKABLE", "STACKABLE"}
    stackable = bool(stack_tokens.intersection(flag_tokens)) and "ANTI_STACK" not in anti_tokens

    items = []
    source_name = fields[COL_NAME].strip()
    for vnum in range(row["first"], row["last"] + 1):
        locale_name = names.get(vnum)
        if locale_name is None:
            if type_symbol == "ITEM_DS" and row["last"] > row["first"] and source_name:
                locale_name = source_name
            else:
                raise ParseError(
                    f"vnum {vnum} (line {row['lineno']}) has no locale name",
                    "missing_locale_name",
                )
        record = {
            "vnum": vnum,
            "vnum_range": [row["first"], row["last"]] if row["last"] > row["first"] else None,
            "source_name": source_name,
            "locale_name": locale_name,
            "item_type": {"symbol": type_symbol, "value": type_value},
            "size": size_value,
            "anti_flags": {"raw_tokens": anti_tokens, "decoded_bits": anti_bits},
            "flags": {"raw_tokens": flag_tokens, "decoded_bits": flag_bits},
            "wear_flags": {"raw_tokens": wear_tokens, "decoded_bits": wear_bits},
            "immune_flags": {"raw_tokens": immune_tokens, "decoded_bits": immune_bits},
            "gold": _parse_int(fields[COL_GOLD], "gold", minimum=0),
            "shop_buy_price": _parse_int(fields[COL_SHOP_BUY_PRICE], "shop buy price", minimum=0),
            "refined_vnum": _parse_int(fields[COL_REFINED_VNUM], "refined vnum", minimum=0),
            "refine_set": _parse_int(fields[COL_REFINE_SET], "refine set", minimum=0),
            "magic_pct": _parse_int(fields[COL_MAGIC_PCT], "magic pct"),
            "limits": limits,
            "applies": applies,
            "values": values,
            "sockets": [0, 0, 0],
            "specular": _parse_int(fields[COL_SPECULAR], "specular", minimum=0),
            "gain_socket_pct": _parse_int(fields[COL_GAIN_SOCKET_PCT], "socket gain", minimum=0),
            "addon_type": _parse_int(
                fields[COL_ADDON_TYPE], "addon type", minimum=-1, maximum=0
            ),
            "stackable": stackable,
            "stack_ceiling": STACK_CEILING,
            "usage_class": usage_class,
        }
        if subtype_symbol is not None:
            if subtype_value is None:
                raise AssertionError("ITEM_USE subtype value was not resolved")
            record["subtype"] = {"symbol": subtype_symbol, "value": subtype_value}
        items.append(record)
    return {"items": items}


def normalize_items(rows: list[dict[str, Any]], names: dict[int, str],
                    enum_names: dict[tuple[str, int], str]) -> dict[str, dict[str, Any]]:
    by_vnum: dict[int, dict[str, Any]] = {}
    for row in rows:
        for item in _normalize_item(row, names, enum_names)["items"]:
            if item["vnum"] in by_vnum:
                raise DuplicateError(f"duplicate normalized vnum {item['vnum']}", "duplicate_vnum")
            by_vnum[item["vnum"]] = item
    return {str(vnum): by_vnum[vnum] for vnum in sorted(by_vnum)}


# ---------------------------------------------------------------------------
# Artifact assembly, validation, and atomic write.
# ---------------------------------------------------------------------------
def build_artifact(loaded_inputs: list[dict[str, Any]], normalized_spec: dict[str, Any],
                   items: dict[str, dict[str, Any]], points: list[dict[str, Any]],
                   affect_types: list[dict[str, Any]], affect_bits: list[dict[str, Any]]) -> dict[str, Any]:
    manifest = [
        {"path": entry["path"], "category": entry["category"], "size": entry["size"],
         "sha256": entry["sha256"], "encoding": entry["encoding"]}
        for entry in loaded_inputs
    ]
    manifest.sort(key=lambda e: e["path"])
    features = normalized_spec["features"]
    provenance = dict(normalized_spec["provenance"])
    provenance["features"] = dict(features)
    provenance["input_manifest"] = manifest
    provenance["fingerprints"] = {
        "build_fingerprint": compute_build_fingerprint(provenance, features),
        "input_manifest_digest": compute_digest(manifest, features),
    }
    catalog = {
        "items": items,
        "points": points,
        "affect_types": affect_types,
        "affect_bits": affect_bits,
        "extensions": {section: {} for section in EXTENSION_SECTIONS},
    }
    return {
        "schema_version": SCHEMA_VERSION,
        "artifact": {
            "kind": ARTIFACT_KIND,
            "generator_version": GENERATOR_VERSION,
            "created_at": normalized_spec["created_at"],
            "digest": provenance["fingerprints"]["input_manifest_digest"],
            "catalog_digest": compute_catalog_digest(catalog),
        },
        "provenance": provenance,
        **catalog,
    }


def validate_artifact(artifact: Any, expected_fingerprint: str | None = None) -> None:
    """Full generation-side acceptance; mirrors the runtime loader's gates."""
    if not isinstance(artifact, dict):
        raise ArtifactSchemaError("artifact must be a JSON object")
    if artifact.get("schema_version") != SCHEMA_VERSION:
        raise ArtifactSchemaError(
            f"unsupported schema version: {artifact.get('schema_version')!r}",
            "unsupported_schema_version")
    for section in ("artifact", "provenance", "items", "points",
                    "affect_types", "affect_bits", "extensions"):
        if section not in artifact:
            raise ArtifactSchemaError(f"missing top-level section: {section}")

    header = artifact["artifact"]
    for field in ("kind", "generator_version", "created_at", "digest"):
        if not isinstance(header.get(field), str) or not header[field]:
            raise ArtifactSchemaError(f"artifact.{field} must be a non-empty string")
    if not _HEX64.match(header["digest"]):
        raise ArtifactSchemaError("artifact.digest must be a lowercase hex SHA-256")
    if not isinstance(header.get("catalog_digest"), str) \
            or not _HEX64.match(header["catalog_digest"]):
        raise ArtifactSchemaError("artifact.catalog_digest must be a lowercase hex SHA-256")
    normalize_created_at(header["created_at"])

    provenance = artifact["provenance"]
    if not isinstance(provenance, dict):
        raise ArtifactSchemaError("provenance must be an object")
    for field in ("source_category", "locale", "abi"):
        if not isinstance(provenance.get(field), str) or not provenance[field]:
            raise ArtifactSchemaError(f"provenance.{field} must be a non-empty string")
    features = provenance.get("features")
    if not isinstance(features, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in features.items()):
        raise ArtifactSchemaError("provenance.features must map strings to strings")

    manifest = provenance.get("input_manifest")
    if not isinstance(manifest, list) or not manifest:
        raise ArtifactSchemaError("provenance.input_manifest must be a non-empty array")
    paths = []
    for entry in manifest:
        if not isinstance(entry, dict):
            raise ArtifactSchemaError("input_manifest entries must be objects")
        path = clean_logical_path(entry.get("path"))
        if not isinstance(entry.get("sha256"), str) or not _HEX64.match(entry["sha256"]):
            raise ArtifactSchemaError(f"input {path} has a malformed sha256")
        size = entry.get("size")
        if not isinstance(size, int) or isinstance(size, bool) or size < 0:
            raise ArtifactSchemaError(f"input {path} has a malformed size")
        if not isinstance(entry.get("encoding"), str) or not entry["encoding"]:
            raise ArtifactSchemaError(f"input {path} has a malformed encoding")
        paths.append(path)
    if paths != sorted(paths):
        raise ArtifactSchemaError("input_manifest must be sorted by path")

    fingerprints = provenance.get("fingerprints")
    if not isinstance(fingerprints, dict):
        raise ArtifactSchemaError("provenance.fingerprints must be an object")
    build_fingerprint = fingerprints.get("build_fingerprint")
    if not isinstance(build_fingerprint, str) or not _HEX64.match(build_fingerprint):
        raise ArtifactSchemaError("build_fingerprint must be a lowercase hex SHA-256")

    recomputed = compute_digest(manifest, features)
    if recomputed != header["digest"]:
        raise DigestMismatchError(
            "artifact digest does not match its input manifest and features")
    if compute_catalog_digest(artifact) != header["catalog_digest"]:
        raise DigestMismatchError(
            "artifact catalog_digest does not match its normalized records")
    if expected_fingerprint is not None:
        if build_fingerprint != expected_fingerprint.lower():
            raise ProvenanceError(
                "artifact build fingerprint does not match the configured runtime fingerprint")

    items = artifact["items"]
    if not isinstance(items, dict):
        raise ArtifactSchemaError("items must be an object keyed by vnum string")
    for key, item in items.items():
        if not re.fullmatch(r"[0-9]+", key) or str(int(key)) != key:
            raise ArtifactSchemaError(f"item key must be a canonical decimal vnum string: {key!r}")
        if not isinstance(item, dict) or item.get("vnum") != int(key):
            raise ArtifactSchemaError(f"item {key} vnum does not match its key")
        if not 0 <= int(key) <= 0xFFFFFFFF:
            raise ArtifactSchemaError(f"item {key} exceeds the DWORD vnum domain")
        if item.get("usage_class") is not None and not isinstance(item["usage_class"], str):
            raise ArtifactSchemaError(f"item {key} usage_class must be a string or null")
        if len(item.get("values", [])) != 6 or len(item.get("sockets", [])) != 3:
            raise ArtifactSchemaError(f"item {key} must carry six values and three sockets")
        if len(item.get("limits", [])) > 2 or len(item.get("applies", [])) > 3:
            raise ArtifactSchemaError(f"item {key} exceeds limit/apply arity")
        for group in ("anti_flags", "flags", "wear_flags", "immune_flags"):
            block = item.get(group)
            if not isinstance(block, dict) or not isinstance(block.get("raw_tokens"), list) \
                    or not isinstance(block.get("decoded_bits"), int) \
                    or isinstance(block.get("decoded_bits"), bool) or block["decoded_bits"] < 0:
                raise ArtifactSchemaError(f"item {key} {group} must pair raw tokens with bits")

    for section in ("points", "affect_types", "affect_bits"):
        entries = artifact[section]
        if not isinstance(entries, list):
            raise ArtifactSchemaError(f"{section} must be an array")
        _validate_enum_entries(section, entries)
        if section == "points" and any(entry["value"] > 254 for entry in entries):
            raise ArtifactSchemaError("points values must stay within POINT_MAX_NUM (255 entries, 0..254)")

    extensions = artifact["extensions"]
    if not isinstance(extensions, dict) or set(extensions) != set(EXTENSION_SECTIONS) \
            or any(extensions[name] != {} for name in EXTENSION_SECTIONS):
        raise ArtifactSchemaError(
            "extensions must carry exactly the schema-only empty sections for this tranche")


def _validate_enum_entries(section: str, entries: list[Any]) -> None:
    seen_symbols: set[str] = set()
    seen_values: set[int] = set()
    ordered = []
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("symbol"), str) \
                or not entry["symbol"]:
            raise ArtifactSchemaError(f"{section} entries need non-empty string symbols")
        value = entry.get("value")
        if not isinstance(value, int) or isinstance(value, bool):
            raise ArtifactSchemaError(f"{section} entry {entry['symbol']} needs an integer value")
        if entry["symbol"] in seen_symbols:
            raise DuplicateError(f"duplicate symbol in {section}: {entry['symbol']}", "duplicate_symbol")
        if value in seen_values:
            raise DuplicateError(f"duplicate value in {section}: {value}", "duplicate_value")
        seen_symbols.add(entry["symbol"])
        seen_values.add(value)
        ordered.append((value, entry["symbol"]))
    if ordered != sorted(ordered):
        raise ArtifactSchemaError(f"{section} must be sorted by (value, symbol)")


def serialize_artifact(artifact: dict[str, Any]) -> str:
    return json.dumps(artifact, ensure_ascii=False, indent=2, sort_keys=True) + "\n"


def _assert_no_host_paths(text: str, forbidden: list[Path]) -> None:
    for path in forbidden:
        marker = str(path)
        if marker and marker in text:
            raise ArtifactSchemaError(
                "generated artifact would leak a host path; refusing to write",
                "host_path_leak")


def write_artifact_atomic(path: Path, artifact: dict[str, Any],
                          forbidden_markers: list[Path] | None = None) -> None:
    """Serialize, screen for host-path leakage, and atomically write mode 0600."""
    text = serialize_artifact(artifact)
    _assert_no_host_paths(text, forbidden_markers or [])
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(dir=str(path.parent), prefix=".knowledge-", suffix=".tmp")
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise
    os.chmod(path, 0o600)


# ---------------------------------------------------------------------------
# Orchestration.
# ---------------------------------------------------------------------------
def generate(spec: dict[str, Any], base_dir: Path, output: Path | None = None) -> dict[str, Any]:
    """Generate, validate, and (optionally) persist one schema-v1 artifact."""
    normalized = load_spec(spec)
    base_dir = Path(base_dir)
    loaded = read_inputs(normalized, base_dir)
    by_kind = {entry["kind"]: entry for entry in loaded}

    enum_names = parse_enum_names(by_kind["enum_names"]["text"]) if "enum_names" in by_kind else {}
    names = parse_name_file(by_kind["item_names"]["text"])
    rows = parse_item_proto(by_kind["item_proto"]["text"])
    items = normalize_items(rows, names, enum_names)
    points = parse_enum_definitions(by_kind["points"]["text"])
    affect_types = parse_enum_definitions(by_kind["affect_types"]["text"])
    affect_bits = parse_enum_definitions(by_kind["affect_bits"]["text"])

    artifact = build_artifact(loaded, normalized, items, points, affect_types, affect_bits)
    validate_artifact(artifact)
    if output is not None:
        output = Path(output)
        write_artifact_atomic(output, artifact, forbidden_markers=[base_dir.resolve()])
    return artifact


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--spec", required=True, help="generation spec JSON")
    parser.add_argument("--output", required=True, help="artifact output path (written mode 0600)")
    parser.add_argument("--base-dir", default=".", help="directory resolving spec input file references")
    args = parser.parse_args(argv)

    spec_path = Path(args.spec)
    try:
        spec = json.loads(spec_path.read_text(encoding="utf-8"))
        artifact = generate(spec, spec_path.parent / args.base_dir, Path(args.output))
    except KnowledgeGeneratorError as exc:
        print(f"error[{exc.code}]: {exc}", file=sys.stderr)
        return 1
    print(
        f"wrote {args.output} items={len(artifact['items'])} "
        f"points={len(artifact['points'])} affect_types={len(artifact['affect_types'])} "
        f"affect_bits={len(artifact['affect_bits'])} digest={artifact['artifact']['digest']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
