"""Immutable bounded runtime for the normalized static-knowledge artifact.

Loads the private JSON knowledge artifact (``schema_version`` 1) generated
from operator-owned exact r40250 source inputs and exposes the agreed
read-only player-facing API: exact item lookup by vnum, bounded item search
by normalized semantic class, exact point lookup, exact affect lookup, and
artifact metadata.  The store fails closed: missing artifacts, unsupported
schema versions, malformed or duplicate records, digest mismatches, and
build-fingerprint mismatches raise typed errors instead of guessing a
fallback.  Every accessor returns defensive deep copies; internal state is
never shared with callers and no unbounded dump endpoint exists.

Expected artifact shape (frozen with the generator stream):

    {
      "schema_version": 1,
      "artifact": {"kind", "generator_version", "created_at", "digest"},
      "provenance": {"source_category", "locale", "abi",
                     "input_manifest": [{"path", "size", "sha256"}, ...],
                     "features": {name: true|false|int|str, ...},
                     "fingerprints": {"build_fingerprint": "<hex64>", ...}},
      "items": {"<decimal vnum>": {normalized item facts, ...}, ...},
      "points": [{"symbol", "value", ...}, ...],
      "affect_types": [{"symbol", "value", ...}, ...],
      "affect_bits": [{"symbol", "value", ...}, ...],
      "extensions": {"mobs": {...}, ...}          # schema-only sections
    }

Digest recipe (must stay identical to the generator):

    blob = ""
    for entry in sorted(provenance.input_manifest, key=path):
        blob += f"{entry.path}\\0{entry.size}\\0{entry.sha256}\\n"
    for name in sorted(provenance.features):
        blob += f"{name}={rendered_scalar}\\n"
    artifact.digest = sha256(blob.encode("utf-8")).hexdigest()

Boolean scalars render as ``true``/``false``, integers as ``str(int)``;
strings render verbatim and must not contain newlines or NUL.  Input paths
are relative logical identifiers, never host paths.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
from typing import Any, Mapping

SCHEMA_VERSION = 1
SUPPORTED_SCHEMA_VERSIONS = (SCHEMA_VERSION,)
ARTIFACT_KIND = "metin2_static_knowledge"

DEFAULT_SEARCH_LIMIT = 20
MAX_SEARCH_LIMIT = 100
MAX_QUERY_LENGTH = 128
MAX_USAGE_CLASS_LENGTH = 64
MAX_SYMBOL_LENGTH = 64
MAX_INPUT_PATH_LENGTH = 512
MAX_INPUT_ENTRIES = 4096
MAX_ITEMS = 65536
MAX_NUMERIC_DOMAIN_RECORDS = 4096
MAX_EXTENSION_SECTIONS = 32
MAX_RECORD_KEYS = 128
# Hard ceiling on the serialized artifact file. The fully expanded exact
# r40250 catalog measures 39,660,582 bytes, so 64 MiB is the smallest boring
# power-of-two that covers it with headroom; load() still reads at most
# MAX_ARTIFACT_BYTES + 1 bytes and hard-rejects anything larger. Structural
# bounds (MAX_ITEMS, per-record limits) remain authoritative for content;
# this constant only bounds total file size.
MAX_ARTIFACT_BYTES = 64 * 1024 * 1024

# Exact-source record bounds (common/length.h, common/item_length.h).
ITEM_VALUES_MAX_NUM = 6
ITEM_LIMIT_MAX_NUM = 2
ITEM_APPLY_MAX_NUM = 3
SOCKET_COUNT = 3
STACK_CEILING = 200
MAX_NAME_LENGTH = 64
MAX_RAW_TOKENS = 32
MAX_FLAG_BITS = 2**64 - 1
SIGNED_32_MIN = -(2**31)
SIGNED_32_MAX = 2**31 - 1

# Exact-source bounds (common/length.h, game/src/packet.h): item vnums and
# affect type/bit values travel as DWORD wire values; POINT_MAX_NUM=255
# bounds point identifiers exclusively.
MAX_ITEM_VNUM = 0xFFFFFFFF
MAX_POINT_ID = 254
MAX_AFFECT_VALUE = 0xFFFFFFFF

# Exact apply enum identifier domain: APPLY_* ids travel as one unsigned BYTE
# in item-attribute records (common/item_length.h TItemApply), so valid
# identifiers span 0..254 (255 stays reserved). This bounds the apply *id*
# only; the per-record apply *slot* stays separately bounded by
# ITEM_APPLY_MAX_NUM.
MAX_APPLY_ID = 254

# Point identifiers the player plane maps to hp_recovery/sp_recovery
# (POINT_HP_RECOVERY / POINT_SP_RECOVERY in EPointTypes).
HP_RECOVERY_POINT_ID = 35
SP_RECOVERY_POINT_ID = 36

# Frozen normalized semantic consumable vocabulary (generator contract).
USAGE_CLASSES = frozenset(
    {
        "hp_recovery_delayed",
        "sp_recovery_delayed",
        "hp_sp_recovery_delayed",
        "hp_instant",
        "sp_instant",
        "hp_sp_instant",
        "recovery_continue",
    }
)

# Ordered item-record string fields scanned by search_items queries.
NAME_FIELDS = ("locale_name", "source_name")

# Closed item-record allowlist; every generated field must be declared here
# and unknown nested fields are rejected (boundary review CAI-TB-002).
ITEM_FIELDS = frozenset(
    {
        "vnum",
        "vnum_range",
        "source_name",
        "locale_name",
        "item_type",
        "subtype",
        "size",
        "anti_flags",
        "flags",
        "wear_flags",
        "immune_flags",
        "gold",
        "shop_buy_price",
        "refined_vnum",
        "refine_set",
        "magic_pct",
        "limits",
        "applies",
        "values",
        "sockets",
        "specular",
        "gain_socket_pct",
        "addon_type",
        "stackable",
        "stack_ceiling",
        "usage_class",
    }
)
_ITEM_REQUIRED_FIELDS = ITEM_FIELDS - {"subtype"}
_ITEM_NON_NEGATIVE_INTS = (
    "gold",
    "shop_buy_price",
    "refined_vnum",
    "refine_set",
    "magic_pct",
    "specular",
    "gain_socket_pct",
)
_FLAG_SETS = ("anti_flags", "flags", "wear_flags", "immune_flags")

# Explicit allowlisted player-facing DTO projections; raw records never
# cross the public boundary.
_ITEM_DTO_FIELDS = (
    "vnum",
    "vnum_range",
    "locale_name",
    "source_name",
    "item_type",
    "subtype",
    "size",
    "values",
    "limits",
    "applies",
    "sockets",
    "stackable",
    "stack_ceiling",
    "usage_class",
)
_POINT_DTO_FIELDS = ("symbol", "value")
_AFFECT_DTO_FIELDS = ("symbol", "value")

# Catalog sections bound by artifact.catalog_digest, in generator order.
_CATALOG_DIGEST_SECTIONS = ("items", "points", "affect_types", "affect_bits", "extensions")

# Schema-only extension sections; this tranche publishes no records.
EXTENSION_SECTIONS = {
    "mobs": frozenset({"ordered_columns", "parser_symbol_maps", "constants"}),
    "skills": frozenset(),
    "quests": frozenset(),
    "shops": frozenset(),
    "navigation": frozenset(),
}

_TOP_LEVEL_SECTIONS = frozenset(
    {
        "schema_version",
        "artifact",
        "provenance",
        "items",
        "points",
        "affect_types",
        "affect_bits",
        "extensions",
    }
)
_ARTIFACT_FIELDS = frozenset({"kind", "generator_version", "created_at", "digest", "catalog_digest"})
_PROVENANCE_SUMMARY_FIELDS = ("source_category", "locale", "abi")
_HEX64 = re.compile(r"\A[0-9a-fA-F]{64}\Z")
_SYMBOL = re.compile(r"\A[A-Za-z0-9_]{1,64}\Z")

# Single forbidden-field convention shared with the Observatory boundary.
FORBIDDEN_KEYS = frozenset(
    {
        "verifier",
        "verifier_only",
        "verifier_state",
        "verifier_snapshot",
        "verifier_telemetry",
        "admin",
        "administrative",
        "administrative_setup",
        "gm",
        "gm_command",
        "gm_level",
        "sql",
        "query",
        "raw_packet",
        "raw_packets",
        "packet_bytes",
        "packet_payload",
        "cipher",
        "cipher_material",
        "secret",
        "secrets",
        "password",
        "token",
        "db_id",
        "database_id",
        "db_key",
        "item_id",
        "owner_id",
        "hidden_flag",
        "server_flag",
    }
)


class KnowledgeError(RuntimeError):
    """Structured knowledge failure with a stable machine-readable code."""

    def __init__(self, code: str, message: str | None = None, **details: Any) -> None:
        self.code = code
        self.details = dict(details)
        super().__init__(message or code)


class KnowledgeUnavailableError(KnowledgeError):
    """Missing artifact or missing knowledge record; never a guessed fallback."""


class KnowledgeSchemaError(KnowledgeError):
    """Unsupported schema version or structurally malformed artifact."""


class KnowledgeIntegrityError(KnowledgeError):
    """Duplicate keys, digest/fingerprint mismatch, or leaked restricted field."""


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _reject_forbidden(value: Any, depth: int = 0) -> None:
    """Fail closed on verifier/admin/secret/database-identity fields."""
    if depth > 8:
        return
    if isinstance(value, Mapping):
        for key in value.keys():
            if isinstance(key, str) and key.lower() in FORBIDDEN_KEYS:
                raise KnowledgeIntegrityError(
                    "forbidden_field_rejected",
                    f"restricted field {key!r} may not appear in a knowledge artifact",
                    field=key,
                )
            _reject_forbidden(value[key], depth + 1)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _reject_forbidden(item, depth + 1)


def _require_mapping(value: Any, where: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise KnowledgeSchemaError("malformed_record", f"{where} must be a JSON object", record=where)
    return value


def _require_text(value: Any, where: str, maximum: int) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= maximum:
        raise KnowledgeSchemaError("malformed_record", f"{where} must be a string of length 1..{maximum}", record=where)
    return value


def _require_hex64(value: Any, where: str) -> str:
    if not isinstance(value, str) or not _HEX64.match(value):
        raise KnowledgeSchemaError("malformed_record", f"{where} must be a hex SHA-256 digest", record=where)
    return value.lower()


def _feature_scalar(value: Any) -> str:
    if value is True:
        return "true"
    if value is False:
        return "false"
    return str(value)


def _logical_input_path(value: str) -> str:
    """Validate a relative logical identifier, refusing host-path shapes."""
    if "\\" in value or ":" in value or any(part in ("", ".", "..") for part in value.split("/")):
        raise KnowledgeIntegrityError(
            "invalid_input_path",
            "input manifest paths must be relative logical identifiers",
            path=value,
        )
    return value


def _object_pairs_no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """JSON object_pairs_hook rejecting duplicate keys at parse time."""
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise KnowledgeIntegrityError("duplicate_key", f"duplicate JSON object key {key!r}", key=key)
        result[key] = value
    return result


class KnowledgeStore:
    """Immutable, bounded, read-only view over one verified knowledge artifact."""

    def __init__(self, document: Mapping[str, Any], *, source: str | None = None) -> None:
        if not isinstance(document, Mapping):
            raise KnowledgeSchemaError("malformed_artifact", "artifact document must be a JSON object")
        _reject_forbidden(document)
        unknown = sorted(str(key) for key in document.keys() if key not in _TOP_LEVEL_SECTIONS)
        if unknown:
            raise KnowledgeSchemaError("malformed_artifact", "unknown top-level sections", sections=unknown)
        # Snapshot once: later mutation of the caller's document cannot
        # change verified store state.
        document = copy.deepcopy(dict(document))
        self._source = str(source) if source is not None else None
        self._schema_version = self._require_schema_version(document)
        self._artifact = self._validate_artifact(_section(document, "artifact"))
        summary, manifest, features, fingerprints = self._validate_provenance(_section(document, "provenance"))
        self._provenance_summary = summary
        self._input_manifest = manifest
        self._features = features
        self._fingerprints = fingerprints
        self._verify_digest(self._artifact["digest"])
        self._items = self._validate_items(_section(document, "items"))
        self._points_by_value, self._points_by_symbol = self._validate_numeric_domain(
            _section(document, "points"), "points", MAX_POINT_ID
        )
        self._affect_types_by_value, self._affect_types_by_symbol = self._validate_numeric_domain(
            _section(document, "affect_types"), "affect_types", MAX_AFFECT_VALUE
        )
        self._affect_bits_by_value, self._affect_bits_by_symbol = self._validate_numeric_domain(
            _section(document, "affect_bits"), "affect_bits", MAX_AFFECT_VALUE
        )
        self._extension_names = self._validate_extensions(document)
        self._verify_catalog_digest(
            self._artifact["catalog_digest"],
            {
                "items": document["items"],
                "points": document["points"],
                "affect_types": document["affect_types"],
                "affect_bits": document["affect_bits"],
                "extensions": document.get("extensions", {}),
            },
        )

    # -- loading ---------------------------------------------------------

    @classmethod
    def load(cls, path: str | os.PathLike[str], expected_fingerprint: str | None = None) -> "KnowledgeStore":
        filepath = os.fspath(path)
        try:
            with open(filepath, "rb") as handle:
                payload = handle.read(MAX_ARTIFACT_BYTES + 1)
        except FileNotFoundError:
            raise KnowledgeUnavailableError(
                "artifact_unavailable", "knowledge artifact not found", path=str(filepath)
            ) from None
        except OSError as error:
            raise KnowledgeUnavailableError(
                "artifact_unreadable", str(error), path=str(filepath)
            ) from None
        if len(payload) > MAX_ARTIFACT_BYTES:
            raise KnowledgeSchemaError(
                "artifact_too_large", "knowledge artifact exceeds the bounded size limit", limit=MAX_ARTIFACT_BYTES
            )
        try:
            document = json.loads(payload.decode("utf-8"), object_pairs_hook=_object_pairs_no_duplicates)
        except UnicodeDecodeError:
            raise KnowledgeSchemaError("malformed_json", "knowledge artifact is not valid UTF-8") from None
        except json.JSONDecodeError as error:
            raise KnowledgeSchemaError("malformed_json", str(error)) from None
        store = cls(document, source=filepath)
        if expected_fingerprint is not None:
            store.check_fingerprint(expected_fingerprint)
        return store

    def check_fingerprint(self, expected_fingerprint: str) -> None:
        """Compare the declared build fingerprint against the runtime expectation."""
        if not isinstance(expected_fingerprint, str) or not 1 <= len(expected_fingerprint) <= 128:
            raise KnowledgeError("invalid_argument", "expected_fingerprint must be a non-empty string")
        declared = self._fingerprints.get("build_fingerprint")
        if declared is None:
            raise KnowledgeIntegrityError(
                "fingerprint_unavailable", "artifact declares no comparable build fingerprint"
            )
        if declared.lower() != expected_fingerprint.lower():
            raise KnowledgeIntegrityError(
                "fingerprint_mismatch",
                "artifact build fingerprint does not match the configured runtime fingerprint",
                expected=expected_fingerprint.lower(),
                declared=declared.lower(),
            )

    def metadata(self) -> dict[str, Any]:
        """Bounded artifact/provenance summary; never raw records."""
        return copy.deepcopy(
            {
                "schema_version": SCHEMA_VERSION,
                "source": self._source,
                "artifact": dict(self._artifact),
                "provenance": dict(self._provenance_summary),
                "counts": {
                    "items": len(self._items),
                    "points": len(self._points_by_value),
                    "affect_types": len(self._affect_types_by_value),
                    "affect_bits": len(self._affect_bits_by_value),
                },
                "extensions": list(self._extension_names),
            }
        )

    def item(self, vnum: int) -> dict[str, Any]:
        """Exact normalized item lookup by vnum."""
        if not _is_int(vnum) or not 0 <= vnum <= MAX_ITEM_VNUM:
            raise KnowledgeError(
                "invalid_argument", "vnum must be an integer in [0, 4294967295]", vnum=vnum
            )
        record = self._items.get(vnum)
        if record is None:
            raise KnowledgeUnavailableError("unknown_item", "no item fact for vnum", vnum=vnum)
        return _projected(record, _ITEM_DTO_FIELDS)

    def search_items(
        self,
        usage_class: str | None = None,
        query: str | None = None,
        limit: int = DEFAULT_SEARCH_LIMIT,
    ) -> list[dict[str, Any]]:
        """Bounded deterministic search by semantic class and/or name substring."""
        if not _is_int(limit) or not 1 <= limit <= MAX_SEARCH_LIMIT:
            raise KnowledgeError(
                "invalid_argument",
                f"limit must be an integer in [1, {MAX_SEARCH_LIMIT}]",
                limit=limit,
            )
        if usage_class is not None:
            if not isinstance(usage_class, str) or not 1 <= len(usage_class) <= MAX_USAGE_CLASS_LENGTH:
                raise KnowledgeError(
                    "invalid_argument",
                    f"usage_class must be a string of length 1..{MAX_USAGE_CLASS_LENGTH}",
                )
        if query is not None:
            if not isinstance(query, str) or not 1 <= len(query) <= MAX_QUERY_LENGTH:
                raise KnowledgeError(
                    "invalid_argument",
                    f"query must be a string of length 1..{MAX_QUERY_LENGTH}",
                )
        if usage_class is None and query is None:
            raise KnowledgeError(
                "invalid_argument", "search requires usage_class and/or query; no dump endpoint exists"
            )
        needle = query.casefold() if query is not None else None
        results: list[dict[str, Any]] = []
        for vnum in sorted(self._items):
            record = self._items[vnum]
            if usage_class is not None and record.get("usage_class") != usage_class:
                continue
            if needle is not None and not _matches_query(record, needle):
                continue
            results.append(_projected(record, _ITEM_DTO_FIELDS))
            if len(results) >= limit:
                break
        return results

    def point(self, id_or_name: int | str) -> dict[str, Any]:
        """Exact point lookup by numeric identifier or symbolic name."""
        record = self._numeric_lookup(id_or_name, self._points_by_value, self._points_by_symbol, MAX_POINT_ID)
        if record is None:
            raise KnowledgeUnavailableError("unknown_point", "no point definition", identifier=id_or_name)
        return {field: copy.deepcopy(record[field]) for field in _POINT_DTO_FIELDS}

    def affect(self, id_or_name: int | str) -> dict[str, Any]:
        """Exact affect lookup across the separate type and bit namespaces."""
        if _is_int(id_or_name):
            if not 0 <= id_or_name <= MAX_AFFECT_VALUE:
                raise KnowledgeError(
                    "invalid_argument", "affect identifier out of the DWORD domain", identifier=id_or_name
                )
            candidates = []
            type_record = self._affect_types_by_value.get(id_or_name)
            if type_record is not None:
                candidates.append(("affect_type", type_record))
            bit_record = self._affect_bits_by_value.get(id_or_name)
            if bit_record is not None:
                candidates.append(("affect_bit", bit_record))
        elif isinstance(id_or_name, str) and 1 <= len(id_or_name) <= MAX_SYMBOL_LENGTH:
            candidates = []
            type_record = self._affect_types_by_symbol.get(id_or_name)
            if type_record is not None:
                candidates.append(("affect_type", type_record))
            bit_record = self._affect_bits_by_symbol.get(id_or_name)
            if bit_record is not None:
                candidates.append(("affect_bit", bit_record))
        else:
            raise KnowledgeError(
                "invalid_argument", "affect identifier must be an integer or symbolic name", identifier=id_or_name
            )
        if not candidates:
            raise KnowledgeUnavailableError("unknown_affect", "no affect definition", identifier=id_or_name)
        if len(candidates) > 1:
            raise KnowledgeIntegrityError(
                "ambiguous_affect",
                "identifier resolves in more than one affect namespace",
                identifier=id_or_name,
                domains=sorted(domain for domain, _ in candidates),
            )
        domain, record = candidates[0]
        result = {field: copy.deepcopy(record[field]) for field in _AFFECT_DTO_FIELDS}
        result["domain"] = domain
        return result

    # -- validation --------------------------------------------------------

    @staticmethod
    def _require_schema_version(document: Mapping[str, Any]) -> int:
        value = document.get("schema_version")
        if value is None:
            raise KnowledgeSchemaError("malformed_artifact", "missing schema_version")
        if not _is_int(value):
            raise KnowledgeSchemaError("malformed_artifact", "schema_version must be an integer")
        if value not in SUPPORTED_SCHEMA_VERSIONS:
            raise KnowledgeSchemaError(
                "unsupported_schema_version",
                "knowledge artifact schema version is not supported",
                supported=list(SUPPORTED_SCHEMA_VERSIONS),
                found=value,
            )
        return value

    @staticmethod
    def _require_kind(value: Any) -> str:
        kind = _require_text(value, "artifact.kind", 64)
        if kind != ARTIFACT_KIND:
            raise KnowledgeSchemaError(
                "unsupported_artifact_kind",
                "knowledge artifact kind is not supported",
                expected=ARTIFACT_KIND,
                found=kind,
            )
        return kind

    @staticmethod
    def _validate_artifact(artifact: Mapping[str, Any]) -> dict[str, Any]:
        _require_mapping(artifact, "artifact")
        _reject_forbidden(artifact)
        unknown = sorted(str(key) for key in artifact.keys() if key not in _ARTIFACT_FIELDS)
        if unknown:
            raise KnowledgeSchemaError("malformed_artifact", "unknown artifact fields", fields=unknown)
        validated: dict[str, Any] = {
            "kind": KnowledgeStore._require_kind(artifact.get("kind")),
            "digest": _require_hex64(artifact.get("digest"), "artifact.digest"),
            "catalog_digest": _require_hex64(
                artifact.get("catalog_digest"), "artifact.catalog_digest"
            ),
        }
        for optional in ("generator_version", "created_at"):
            if optional in artifact:
                validated[optional] = _require_text(artifact[optional], f"artifact.{optional}", 64)
        return validated

    @staticmethod
    def _verify_catalog_digest(declared: str, sections: Mapping[str, Any]) -> None:
        computed = compute_catalog_digest(sections)
        if computed != declared.lower():
            raise KnowledgeIntegrityError(
                "catalog_digest_mismatch",
                "recomputed catalog digest does not match the declared catalog_digest",
                declared=declared.lower(),
                computed=computed,
            )

    @staticmethod
    def _validate_provenance(
        provenance: Mapping[str, Any],
    ) -> tuple[dict[str, Any], list[tuple[str, int, str]], dict[str, Any], dict[str, str]]:
        _require_mapping(provenance, "provenance")
        _reject_forbidden(provenance)
        manifest_raw = provenance.get("input_manifest", [])
        if not isinstance(manifest_raw, list):
            raise KnowledgeSchemaError("malformed_record", "provenance.input_manifest must be an array")
        if len(manifest_raw) > MAX_INPUT_ENTRIES:
            raise KnowledgeSchemaError(
                "manifest_too_large", "input manifest exceeds the bounded entry limit", limit=MAX_INPUT_ENTRIES
            )
        entries: list[tuple[str, int, str]] = []
        seen_paths: set[str] = set()
        for raw in manifest_raw:
            _require_mapping(raw, "provenance.input_manifest entry")
            _reject_forbidden(raw)
            path = _require_text(raw.get("path"), "input_manifest.path", MAX_INPUT_PATH_LENGTH)
            _logical_input_path(path)
            if path in seen_paths:
                raise KnowledgeIntegrityError("duplicate_key", "duplicate input manifest path", key=path)
            seen_paths.add(path)
            size = raw.get("size")
            if not _is_int(size) or size < 0:
                raise KnowledgeSchemaError("malformed_record", "input_manifest.size must be a non-negative integer")
            digest = _require_hex64(raw.get("sha256"), "input_manifest.sha256")
            entries.append((path, size, digest))
        features_raw = provenance.get("features", {})
        _require_mapping(features_raw, "provenance.features")
        features: dict[str, Any] = {}
        for key, value in features_raw.items():
            name = _require_text(key, "provenance.features key", MAX_SYMBOL_LENGTH)
            if not _SYMBOL.match(name):
                raise KnowledgeSchemaError("malformed_record", "feature names must be identifier-like", name=name)
            if not isinstance(value, (bool, int, str)) or isinstance(value, float):
                raise KnowledgeSchemaError(
                    "malformed_record", "feature values must be boolean, integer, or string", name=name
                )
            if isinstance(value, str) and ("\n" in value or "\0" in value):
                raise KnowledgeSchemaError("malformed_record", "feature string values must be single-line", name=name)
            features[name] = value
        fingerprints_raw = provenance.get("fingerprints", {})
        _require_mapping(fingerprints_raw, "provenance.fingerprints")
        fingerprints: dict[str, str] = {}
        for key, value in fingerprints_raw.items():
            name = _require_text(key, "provenance.fingerprints key", MAX_SYMBOL_LENGTH)
            fingerprints[name] = _require_text(value, f"provenance.fingerprints.{name}", 128)
        summary: dict[str, Any] = {"features": dict(sorted(features.items()))}
        summary["fingerprints"] = dict(sorted(fingerprints.items()))
        for field in _PROVENANCE_SUMMARY_FIELDS:
            if field in provenance:
                summary[field] = _require_text(provenance[field], f"provenance.{field}", 128)
        summary["input_count"] = len(entries)
        return summary, entries, features, fingerprints

    def _verify_digest(self, declared: str) -> None:
        computed = compute_digest(self._input_manifest, self._features)
        if computed != declared.lower():
            raise KnowledgeIntegrityError(
                "digest_mismatch",
                "recomputed artifact digest does not match the declared digest",
                declared=declared.lower(),
                computed=computed,
            )

    @staticmethod
    def _validate_items(items: Mapping[str, Any]) -> dict[int, dict[str, Any]]:
        _require_mapping(items, "items")
        if len(items) > MAX_ITEMS:
            raise KnowledgeSchemaError(
                "catalog_too_large", "item catalog exceeds the bounded record limit", limit=MAX_ITEMS
            )
        validated: dict[int, dict[str, Any]] = {}
        for key, record in items.items():
            if not isinstance(key, str) or not key.isdigit() or str(int(key)) != key:
                raise KnowledgeSchemaError(
                    "malformed_record", "item keys must be canonical decimal vnum strings", key=str(key)
                )
            key_vnum = int(key)
            _require_mapping(record, f"items.{key}")
            _reject_forbidden(record)
            unknown = sorted(str(field) for field in record.keys() if field not in ITEM_FIELDS)
            if unknown:
                raise KnowledgeSchemaError(
                    "unknown_field", "unknown item record fields", key=key, fields=unknown
                )
            missing = sorted(_ITEM_REQUIRED_FIELDS - set(record.keys()))
            if missing:
                raise KnowledgeSchemaError(
                    "malformed_record", "missing required item fields", key=key, fields=missing
                )
            vnum = record.get("vnum")
            if not _is_int(vnum) or vnum != key_vnum or not 1 <= vnum <= MAX_ITEM_VNUM:
                raise KnowledgeSchemaError(
                    "malformed_record", "item record vnum must match its canonical key", key=key
                )
            vnum_range = record.get("vnum_range")
            if vnum_range is not None:
                if (
                    not isinstance(vnum_range, list)
                    or len(vnum_range) != 2
                    or not all(_is_int(bound) and 1 <= bound <= MAX_ITEM_VNUM for bound in vnum_range)
                ):
                    raise KnowledgeSchemaError(
                        "malformed_record", "item vnum_range must be null or two in-range integers", key=key
                    )
            for text_field in ("source_name", "locale_name"):
                value = record.get(text_field)
                if not isinstance(value, str) or not 1 <= len(value) <= MAX_NAME_LENGTH:
                    raise KnowledgeSchemaError(
                        "malformed_record", f"items.{key}.{text_field} must be a string of length 1..{MAX_NAME_LENGTH}", key=key
                    )
            KnowledgeStore._validate_symbol_value(record.get("item_type"), f"items.{key}.item_type")
            subtype = record.get("subtype")
            if subtype is not None:
                KnowledgeStore._validate_symbol_value(subtype, f"items.{key}.subtype")
            size = record.get("size")
            item_type = record.get("item_type")
            if (
                not _is_int(size)
                or not 0 <= size <= 255
                or (size == 0 and (not isinstance(item_type, Mapping) or item_type.get("symbol") != "ITEM_NONE"))
            ):
                raise KnowledgeSchemaError(
                    "malformed_record", "item size must be an integer in [1, 255], or 0 only for ITEM_NONE", key=key
                )
            addon_type = record.get("addon_type")
            if not _is_int(addon_type) or not -1 <= addon_type <= 0:
                raise KnowledgeSchemaError(
                    "malformed_record", f"items.{key}.addon_type must be an integer in [-1, 0]", key=key
                )
            for flag_set in _FLAG_SETS:
                KnowledgeStore._validate_token_bits(record.get(flag_set), f"items.{key}.{flag_set}")
            for int_field in _ITEM_NON_NEGATIVE_INTS:
                value = record.get(int_field)
                if not _is_int(value) or value < 0:
                    raise KnowledgeSchemaError(
                        "malformed_record", f"items.{key}.{int_field} must be a non-negative integer", key=key
                    )
            limits = record.get("limits")
            if not isinstance(limits, list) or len(limits) > ITEM_LIMIT_MAX_NUM:
                raise KnowledgeSchemaError(
                    "malformed_record", f"item limits must be an array of at most {ITEM_LIMIT_MAX_NUM} entries", key=key
                )
            for entry in limits:
                KnowledgeStore._validate_limit_entry(entry, key)
            applies = record.get("applies")
            if not isinstance(applies, list) or len(applies) > ITEM_APPLY_MAX_NUM:
                raise KnowledgeSchemaError(
                    "malformed_record", f"item applies must be an array of at most {ITEM_APPLY_MAX_NUM} entries", key=key
                )
            for entry in applies:
                KnowledgeStore._validate_apply_entry(entry, key)
            values = record.get("values")
            if (
                not isinstance(values, list)
                or len(values) != ITEM_VALUES_MAX_NUM
                or not all(_is_int(component) and SIGNED_32_MIN <= component <= SIGNED_32_MAX for component in values)
            ):
                raise KnowledgeSchemaError(
                    "malformed_record",
                    f"item values must be exactly {ITEM_VALUES_MAX_NUM} signed 32-bit integers",
                    key=key,
                )
            sockets = record.get("sockets")
            if (
                not isinstance(sockets, list)
                or len(sockets) != SOCKET_COUNT
                or not all(_is_int(socket) and 0 <= socket <= SIGNED_32_MAX for socket in sockets)
            ):
                raise KnowledgeSchemaError(
                    "malformed_record", f"item sockets must be exactly {SOCKET_COUNT} non-negative integers", key=key
                )
            stackable = record.get("stackable")
            if not isinstance(stackable, bool):
                raise KnowledgeSchemaError("malformed_record", "item stackable must be boolean", key=key)
            ceiling = record.get("stack_ceiling")
            if ceiling != STACK_CEILING:
                raise KnowledgeSchemaError(
                    "malformed_record", f"item stack_ceiling must be {STACK_CEILING}", key=key
                )
            usage_class = record.get("usage_class")
            if usage_class is not None and usage_class not in USAGE_CLASSES:
                raise KnowledgeSchemaError(
                    "unknown_usage_class", "item usage_class outside the frozen vocabulary", key=key
                )
            validated[vnum] = dict(record)
        return validated

    @staticmethod
    def _validate_numeric_domain(
        records: Any, domain: str, max_value: int
    ) -> tuple[dict[int, dict[str, Any]], dict[str, dict[str, Any]]]:
        if not isinstance(records, list):
            raise KnowledgeSchemaError("malformed_record", f"{domain} must be an array")
        if len(records) > min(max_value + 1, MAX_NUMERIC_DOMAIN_RECORDS):
            raise KnowledgeSchemaError(
                "catalog_too_large", f"{domain} exceeds the bounded record limit", domain=domain
            )
        by_value: dict[int, dict[str, Any]] = {}
        by_symbol: dict[str, dict[str, Any]] = {}
        for record in records:
            _require_mapping(record, domain)
            _reject_forbidden(record)
            if set(record.keys()) != {"symbol", "value"}:
                raise KnowledgeSchemaError(
                    "unknown_field",
                    f"{domain} entries must be exactly {{symbol, value}}",
                    domain=domain,
                    fields=sorted(str(field) for field in record.keys()),
                )
            symbol = _require_text(record.get("symbol"), f"{domain}.symbol", MAX_SYMBOL_LENGTH)
            if not _SYMBOL.match(symbol):
                raise KnowledgeSchemaError(
                    "malformed_record", f"{domain}.symbol must be identifier-like", symbol=symbol
                )
            value = record.get("value")
            if not _is_int(value) or not 0 <= value <= max_value:
                raise KnowledgeSchemaError(
                    "malformed_record",
                    f"{domain}.value must be an integer in [0, {max_value}]",
                    domain=domain,
                    symbol=symbol,
                )
            if symbol in by_symbol:
                raise KnowledgeIntegrityError(
                    "duplicate_key", f"duplicate {domain} symbol", domain=domain, key=symbol
                )
            if value in by_value:
                raise KnowledgeIntegrityError(
                    "duplicate_key", f"duplicate {domain} value", domain=domain, key=value
                )
            entry = {"symbol": symbol, "value": value}
            by_symbol[symbol] = entry
            by_value[value] = entry
        return by_value, by_symbol

    @staticmethod
    def _validate_extensions(document: Mapping[str, Any]) -> tuple[str, ...]:
        extensions = document.get("extensions")
        if not isinstance(extensions, Mapping):
            raise KnowledgeSchemaError("malformed_artifact", "extensions must be a JSON object")
        if len(extensions) > MAX_EXTENSION_SECTIONS:
            raise KnowledgeSchemaError(
                "malformed_artifact", "extensions exceed the bounded section count", limit=MAX_EXTENSION_SECTIONS
            )
        for name, section in extensions.items():
            _require_text(name, "extensions section name", MAX_SYMBOL_LENGTH)
            _require_mapping(section, f"extensions.{name}")
            _reject_forbidden(section)
            allowed = EXTENSION_SECTIONS.get(name)
            if allowed is None:
                raise KnowledgeSchemaError(
                    "unknown_field", "unknown extension section", section=name
                )
            unknown = sorted(str(key) for key in section.keys() if key not in allowed)
            if unknown:
                raise KnowledgeSchemaError(
                    "unknown_field", f"unknown fields in extensions.{name}", fields=unknown
                )
        return tuple(sorted(str(name) for name in extensions.keys()))

    @staticmethod
    def _validate_symbol_value(value: Any, where: str) -> None:
        if not isinstance(value, Mapping):
            raise KnowledgeSchemaError("malformed_record", f"{where} must be a JSON object", record=where)
        if set(value.keys()) - {"symbol", "value"}:
            raise KnowledgeSchemaError(
                "unknown_field", f"{where} allows only symbol/value fields", record=where
            )
        if "symbol" not in value or "value" not in value:
            raise KnowledgeSchemaError("malformed_record", f"{where} requires symbol and value", record=where)
        symbol = value["symbol"]
        if symbol is not None and (not isinstance(symbol, str) or not 1 <= len(symbol) <= MAX_SYMBOL_LENGTH):
            raise KnowledgeSchemaError(
                "malformed_record", f"{where}.symbol must be a string of length 1..{MAX_SYMBOL_LENGTH} or null"
            )
        numeric = value["value"]
        if not _is_int(numeric) or not 0 <= numeric <= 255:
            raise KnowledgeSchemaError(
                "malformed_record", f"{where}.value must be an integer in [0, 255]"
            )

    @staticmethod
    def _validate_token_bits(value: Any, where: str) -> None:
        if not isinstance(value, Mapping):
            raise KnowledgeSchemaError("malformed_record", f"{where} must be a JSON object", record=where)
        if set(value.keys()) != {"raw_tokens", "decoded_bits"}:
            raise KnowledgeSchemaError(
                "unknown_field", f"{where} must be exactly {{raw_tokens, decoded_bits}}"
            )
        tokens = value["raw_tokens"]
        if (
            not isinstance(tokens, list)
            or len(tokens) > MAX_RAW_TOKENS
            or not all(isinstance(token, str) and 1 <= len(token) <= MAX_SYMBOL_LENGTH for token in tokens)
        ):
            raise KnowledgeSchemaError(
                "malformed_record",
                f"{where}.raw_tokens must be at most {MAX_RAW_TOKENS} strings of length 1..{MAX_SYMBOL_LENGTH}",
            )
        bits = value["decoded_bits"]
        if not _is_int(bits) or not 0 <= bits <= MAX_FLAG_BITS:
            raise KnowledgeSchemaError(
                "malformed_record", f"{where}.decoded_bits must be an integer in [0, 2^64-1]"
            )

    @staticmethod
    def _validate_limit_entry(entry: Any, key: str) -> None:
        _require_mapping(entry, f"items.{key} limit entry")
        _reject_forbidden(entry)
        unknown = sorted(str(field) for field in entry.keys() if field not in {"slot", "type_symbol", "type_value", "value"})
        if unknown:
            raise KnowledgeSchemaError("unknown_field", "unknown limit entry fields", key=key, fields=unknown)
        missing = {"slot", "type_symbol", "type_value", "value"} - set(entry.keys())
        if missing:
            raise KnowledgeSchemaError("malformed_record", "missing limit entry fields", key=key, fields=sorted(missing))
        slot = entry["slot"]
        if not _is_int(slot) or not 0 <= slot <= ITEM_LIMIT_MAX_NUM - 1:
            raise KnowledgeSchemaError("malformed_record", "limit slot must be an integer in [0, 1]", key=key)
        type_symbol = entry["type_symbol"]
        if not isinstance(type_symbol, str) or not 1 <= len(type_symbol) <= MAX_SYMBOL_LENGTH:
            raise KnowledgeSchemaError("malformed_record", "limit type_symbol must be a bounded string", key=key)
        type_value = entry["type_value"]
        if not _is_int(type_value) or not 0 <= type_value <= 255:
            raise KnowledgeSchemaError("malformed_record", "limit type_value must be an integer in [0, 255]", key=key)
        value = entry["value"]
        if not _is_int(value) or not SIGNED_32_MIN <= value <= SIGNED_32_MAX:
            raise KnowledgeSchemaError("malformed_record", "limit value must be a signed 32-bit integer", key=key)

    @staticmethod
    def _validate_apply_entry(entry: Any, key: str) -> None:
        _require_mapping(entry, f"items.{key} apply entry")
        _reject_forbidden(entry)
        allowed = {"slot", "apply_index", "apply_symbol", "point_symbol", "value"}
        unknown = sorted(str(field) for field in entry.keys() if field not in allowed)
        if unknown:
            raise KnowledgeSchemaError("unknown_field", "unknown apply entry fields", key=key, fields=unknown)
        missing = allowed - set(entry.keys())
        if missing:
            raise KnowledgeSchemaError("malformed_record", "missing apply entry fields", key=key, fields=sorted(missing))
        slot = entry["slot"]
        if not _is_int(slot) or not 0 <= slot <= ITEM_APPLY_MAX_NUM - 1:
            raise KnowledgeSchemaError("malformed_record", "apply slot must be an integer in [0, 2]", key=key)
        apply_index = entry["apply_index"]
        if not _is_int(apply_index) or not 0 <= apply_index <= MAX_APPLY_ID:
            raise KnowledgeSchemaError(
                "malformed_record", f"apply_index must be an integer in [0, {MAX_APPLY_ID}]", key=key
            )
        apply_symbol = entry["apply_symbol"]
        if not isinstance(apply_symbol, str) or not 1 <= len(apply_symbol) <= MAX_SYMBOL_LENGTH:
            raise KnowledgeSchemaError("malformed_record", "apply_symbol must be a bounded string", key=key)
        point_symbol = entry["point_symbol"]
        if point_symbol is not None and (
            not isinstance(point_symbol, str) or not 1 <= len(point_symbol) <= MAX_SYMBOL_LENGTH
        ):
            raise KnowledgeSchemaError("malformed_record", "point_symbol must be a bounded string or null", key=key)
        value = entry["value"]
        if not _is_int(value) or not SIGNED_32_MIN <= value <= SIGNED_32_MAX:
            raise KnowledgeSchemaError("malformed_record", "apply value must be a signed 32-bit integer", key=key)

    # -- lookups -------------------------------------------------------------

    @staticmethod
    def _numeric_lookup(
        id_or_name: Any,
        by_value: Mapping[int, dict[str, Any]],
        by_symbol: Mapping[str, dict[str, Any]],
        max_value: int,
    ) -> dict[str, Any] | None:
        if _is_int(id_or_name):
            if not 0 <= id_or_name <= max_value:
                raise KnowledgeError(
                    "invalid_argument", "point identifier out of range", identifier=id_or_name, maximum=max_value
                )
            return by_value.get(id_or_name)
        if isinstance(id_or_name, str) and 1 <= len(id_or_name) <= MAX_SYMBOL_LENGTH:
            return by_symbol.get(id_or_name)
        raise KnowledgeError(
            "invalid_argument", "point identifier must be an integer or symbolic name", identifier=id_or_name
        )



def _projected(record: Mapping[str, Any], fields: tuple[str, ...]) -> dict[str, Any]:
    """Explicit allowlisted projection; raw records never cross the boundary."""
    return {field: copy.deepcopy(record[field]) for field in fields if field in record}


def compute_catalog_digest(sections: Mapping[str, Any]) -> str:
    """SHA-256 of canonical JSON over exactly the normalized catalog sections.

    Must stay byte-identical to the generator recipe: json.dumps with
    sort_keys=True, separators=(",", ":"), ensure_ascii=True over
    {"items", "points", "affect_types", "affect_bits", "extensions"}.
    """
    catalog = {name: sections[name] for name in _CATALOG_DIGEST_SECTIONS if name in sections}
    canonical = json.dumps(catalog, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _matches_query(record: Mapping[str, Any], needle: str) -> bool:
    for field in NAME_FIELDS:
        value = record.get(field)
        if isinstance(value, str) and needle in value.casefold():
            return True
    return False


def _section(document: Mapping[str, Any], name: str) -> Any:
    if name not in document:
        raise KnowledgeSchemaError("malformed_artifact", f"missing required section {name}", section=name)
    return document[name]


def compute_digest(manifest: list[tuple[str, int, str]], features: Mapping[str, Any]) -> str:
    """Recompute the artifact digest over sorted inputs plus sorted features."""
    blob = bytearray()
    for path, size, digest in sorted(manifest):
        blob += f"{path}\0{size}\0{digest}\n".encode("utf-8")
    for name in sorted(features):
        blob += f"{name}={_feature_scalar(features[name])}\n".encode("utf-8")
    return hashlib.sha256(bytes(blob)).hexdigest()


def load(path: str | os.PathLike[str], expected_fingerprint: str | None = None) -> KnowledgeStore:
    """Load and fully verify a knowledge artifact (see :meth:`KnowledgeStore.load`)."""
    return KnowledgeStore.load(path, expected_fingerprint=expected_fingerprint)


__all__ = [
    "ARTIFACT_KIND",
    "DEFAULT_SEARCH_LIMIT",
    "MAX_APPLY_ID",
    "FORBIDDEN_KEYS",
    "HP_RECOVERY_POINT_ID",
    "MAX_AFFECT_VALUE",
    "MAX_ARTIFACT_BYTES",
    "MAX_ITEMS",
    "MAX_ITEM_VNUM",
    "MAX_POINT_ID",
    "MAX_SEARCH_LIMIT",
    "NAME_FIELDS",
    "SCHEMA_VERSION",
    "SP_RECOVERY_POINT_ID",
    "SUPPORTED_SCHEMA_VERSIONS",
    "KnowledgeError",
    "KnowledgeIntegrityError",
    "KnowledgeSchemaError",
    "KnowledgeStore",
    "KnowledgeUnavailableError",
    "compute_digest",
    "load",
]
