#!/usr/bin/env python3
"""Immutable, redacted schema-v1 evidence bundles for Development Lab runs.

An evidence bundle is the durable record of one Lab scenario. Every artifact
is validated recursively before it touches disk: passwords, tokens, cipher
material, raw packet payloads, database identifiers, and personal identities
are rejected fail-closed with a typed ``redaction_required`` error so leaked
material is fixed upstream instead of silently shipped. The standalone
:func:`redact` stays available for callers that sanitize explicitly.
``result.json`` is written exactly once and made read-only. The human-readable
summary reads only finalized structured evidence and re-scans itself before
returning.

This module belongs to the host-side Development Lab. The player MCP server
MUST NOT import it (DEVELOPMENT-TOOLKIT.md, trust architecture).
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

from benchmark_control import atomic_json

SCHEMA_VERSION = 1

#: Required bundle layout (DEVELOPMENT-TOOLKIT.md, "Trace sessions and evidence").
REQUIRED_FILES = (
    "manifest.json",
    "setup.json",
    "player-before.json",
    "player-after.json",
    "deltas.jsonl",
    "actions.jsonl",
    "assertions.json",
    "client-trace-summary.json",
    "server-trace-summary.json",
    "verifier-before.json",
    "verifier-after.json",
    "result.json",
)
POINT_IN_TIME_FILES = frozenset(
    {
        "manifest.json",
        "setup.json",
        "player-before.json",
        "player-after.json",
        "assertions.json",
        "client-trace-summary.json",
        "server-trace-summary.json",
        "verifier-before.json",
        "verifier-after.json",
    }
)
JSONL_FILES = frozenset({"deltas.jsonl", "actions.jsonl"})
RESULT_FILE = "result.json"

REDACTED_SECRET = "[redacted:secret]"
REDACTED_DATABASE_ID = "[redacted:database_id]"
REDACTED_RAW_PAYLOAD = "[redacted:raw_payload]"
REDACTED_PERSONAL_DATA = "[redacted:personal_data]"
MARKERS = {
    "secret": REDACTED_SECRET,
    "database_id": REDACTED_DATABASE_ID,
    "raw_payload": REDACTED_RAW_PAYLOAD,
    "personal_data": REDACTED_PERSONAL_DATA,
}

# Key rules. Exact-match identifier keys stay narrow so opaque run/event/action
# IDs (run_id, event_id, action_id, lane_id, ...) are never mistaken for
# database row identifiers.
DATABASE_ID_KEYS = frozenset(
    {
        "id",
        "pid",
        "dwpid",
        "dw_pid",
        "player_id",
        "owner_id",
        "account_id",
        "item_id",
        "char_id",
        "character_id",
        "guild_id",
        "mob_id",
        "npc_id",
    }
)
PERSONAL_DATA_KEYS = frozenset(
    {
        "email",
        "social_id",
        "ip",
        "ip_address",
        "phone",
        "real_name",
        "birthday",
        "birthdate",
        "address",
    }
)
_SECRET_KEY = re.compile(
    r"(?i)(?:^|[^a-z0-9])(?:"
    r"passwords?|passwd|pwd|secrets?|tokens?|credentials?|ciphers?|nonces?|salts?"
    r"|api_?keys?|private_?keys?|access_?keys?|auth_?tokens?|authorization|cookies?"
    r")(?:[^a-z0-9]|$)"
)
_RAW_PAYLOAD_KEY = re.compile(
    r"(?i)(?:^|[^a-z0-9])(?:"
    r"raw_?packets?|raw_?payloads?|raw_?views?|raw_?bytes|raw_?traces?|raw_?bodies"
    r"|payload_?hex|packet_?hex|packet_?bytes|hex_?dumps?|wire_?dumps?"
    r")(?:[^a-z0-9]|$)"
)

# Value rules for string leaves. Hex strings of any length are treated as
# fingerprints/digests (the manifest legitimately carries SHA-256 digests), so
# the base64-blob rule only fires when the text is not pure hexadecimal. A
# 40+ character run over the base64 alphabet that carries ``=`` padding is
# treated as cipher/credential material wherever the padding sits.
_MYSQL_PASSWORD_HASH = re.compile(r"^\*[0-9A-Fa-f]{40}$")
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_IPV4 = re.compile(r"^\d{1,3}(?:\.\d{1,3}){3}$")
_BASE64_BLOB = re.compile(r"^[A-Za-z0-9+/=]{40,}$")
_PURE_HEX = re.compile(r"^[0-9a-fA-F]+$")
_PEM_HEADER = "-----BEGIN"
_CREDENTIAL_ASSIGNMENT = re.compile(
    r"(?i)^(?:password|passwd|secret|token|api_key)\s*[:=]\s*\S+"
)


class EvidenceError(RuntimeError):
    """Stable failure for bundle and redaction problems."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _key_category(key: Any) -> str | None:
    if not isinstance(key, str):
        return None
    lowered = key.lower()
    if lowered in DATABASE_ID_KEYS:
        return "database_id"
    if _SECRET_KEY.search(lowered):
        return "secret"
    if _RAW_PAYLOAD_KEY.search(lowered):
        return "raw_payload"
    if lowered in PERSONAL_DATA_KEYS:
        return "personal_data"
    return None


def _value_category(value: str) -> str | None:
    text = value.strip()
    if not text:
        return None
    if _MYSQL_PASSWORD_HASH.match(text) or _CREDENTIAL_ASSIGNMENT.match(text):
        return "secret"
    if text.startswith(_PEM_HEADER) or "PASSWORD(" in text.upper():
        return "secret"
    if _EMAIL.match(text) or _IPV4.match(text):
        return "personal_data"
    if "=" in text and _BASE64_BLOB.match(text) and not _PURE_HEX.match(text):
        return "secret"
    return None


def _walk(value: Any, path: str, visit: Any) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            category = _key_category(key)
            child = f"{path}.{key}"
            if category is not None:
                visit(child, category)
            else:
                _walk(item, child, visit)
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            _walk(item, f"{path}[{index}]", visit)
    elif isinstance(value, str):
        category = _value_category(value)
        if category is not None:
            visit(path, category)


def scan_violations(value: Any) -> list[str]:
    """List every ``path: category`` redaction site in ``value``."""
    found: list[str] = []

    def visit(path: str, category: str) -> None:
        found.append(f"{path}: {category}")

    _walk(value, "$", visit)
    return found


def redact(value: Any, *, strict: bool = False) -> Any:
    """Return a deep copy of ``value`` with forbidden material replaced.

    With ``strict=True`` no replacement happens; any violation raises
    :class:`EvidenceError` with code ``redaction_required`` instead.
    """
    violations = scan_violations(value)
    if violations:
        if strict:
            raise EvidenceError(
                "redaction_required",
                "forbidden material present: " + "; ".join(violations[:8]),
            )

        def replace(node: Any, path: str) -> Any:
            if isinstance(node, dict):
                return {
                    key: (
                        MARKERS[_key_category(key)]
                        if _key_category(key) is not None
                        else replace(item, f"{path}.{key}")
                    )
                    for key, item in node.items()
                }
            if isinstance(node, (list, tuple)):
                return [
                    replace(item, f"{path}[{index}]") for index, item in enumerate(node)
                ]
            if isinstance(node, str):
                category = _value_category(node)
                if category is not None:
                    return MARKERS[category]
                return node
            return node

        return replace(value, "$")
    return _deep_copy(value)


def _deep_copy(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _deep_copy(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_deep_copy(item) for item in value]
    return value


class EvidenceBundle:
    """Writer and reader for one run's evidence directory."""

    def __init__(self, run_dir: Path | str) -> None:
        self.run_dir = Path(run_dir)

    def path(self, name: str) -> Path:
        self._require_known(name)
        return self.run_dir / name

    def exists(self, name: str) -> bool:
        return self.path(name).exists()

    def missing_files(self) -> list[str]:
        return [name for name in REQUIRED_FILES if not (self.run_dir / name).exists()]

    def is_complete(self) -> bool:
        return not self.missing_files()

    def require_complete(self) -> None:
        missing = self.missing_files()
        if missing:
            raise EvidenceError(
                "bundle_incomplete",
                f"missing required artifacts: {', '.join(missing)}",
            )

    def write(self, name: str, payload: dict[str, Any]) -> Path:
        """Write a redacted point-in-time artifact exactly once."""
        self._require_known(name)
        if name not in POINT_IN_TIME_FILES:
            raise EvidenceError(
                "unknown_artifact",
                f"{name} requires write_result() or append()",
            )
        target = self.path(name)
        if target.exists():
            raise EvidenceError("artifact_immutable", f"artifact already written: {name}")
        prepared = self._prepare(name, payload)
        atomic_json(target, prepared)
        residual = scan_violations(self.load(name))
        if residual:
            raise EvidenceError(
                "redaction_required", f"{name} still contains: {'; '.join(residual[:4])}"
            )
        return target

    def append(self, name: str, entry: dict[str, Any]) -> None:
        """Append one JSONL event after fail-closed redaction validation."""
        self._require_known(name)
        if name not in JSONL_FILES:
            raise EvidenceError("unknown_artifact", f"{name} is not a JSONL artifact")
        if not isinstance(entry, dict):
            raise EvidenceError("value_invalid", "jsonl entries must be objects")
        version = entry.get("schema_version")
        if version is not None and version != SCHEMA_VERSION:
            raise EvidenceError(
                "value_invalid", f"unsupported entry schema_version: {version!r}"
            )
        line = json.dumps(
            redact(entry, strict=True), separators=(",", ":"), sort_keys=True
        )
        target = self.path(name)
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
            handle.flush()
            os.fsync(handle.fileno())

    def ensure_log(self, name: str) -> None:
        """Create an empty JSONL artifact so the bundle layout is complete."""
        self._require_known(name)
        if name not in JSONL_FILES:
            raise EvidenceError("unknown_artifact", f"{name} is not a JSONL artifact")
        target = self.path(name)
        if not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            target.touch()

    def write_result(self, result: dict[str, Any]) -> Path:
        """Write the immutable final result; refused forever afterwards."""
        target = self.path(RESULT_FILE)
        if target.exists():
            raise EvidenceError(
                "result_immutable", "result.json is already finalized and immutable"
            )
        prepared = self._prepare(RESULT_FILE, result)
        atomic_json(target, prepared, mode=0o444)
        residual = scan_violations(self.load(RESULT_FILE))
        if residual:
            raise EvidenceError(
                "redaction_required",
                f"result.json still contains: {'; '.join(residual[:4])}",
            )
        return target

    def load(self, name: str) -> Any:
        target = self.path(name)
        if not target.exists():
            raise EvidenceError("bundle_incomplete", f"artifact not written yet: {name}")
        with target.open(encoding="utf-8") as handle:
            if name in JSONL_FILES:
                return [json.loads(line) for line in handle if line.strip()]
            return json.load(handle)

    def line_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for name in sorted(JSONL_FILES):
            target = self.run_dir / name
            if target.exists():
                with target.open(encoding="utf-8") as handle:
                    counts[name] = sum(1 for line in handle if line.strip())
            else:
                counts[name] = 0
        return counts

    def summary(self) -> str:
        """Human-readable summary built only from finalized structured evidence."""
        self.require_complete()
        artifacts = {
            "manifest.json": self.load("manifest.json"),
            "setup.json": self.load("setup.json"),
            "assertions.json": self.load("assertions.json"),
            RESULT_FILE: self.load(RESULT_FILE),
        }
        for name, artifact in artifacts.items():
            residual = scan_violations(artifact)
            if residual:
                raise EvidenceError(
                    "redaction_required",
                    f"{name} contains forbidden material: {'; '.join(residual[:4])}",
                )
        manifest = artifacts["manifest.json"]
        setup = artifacts["setup.json"]
        assertions = artifacts["assertions.json"]
        result = artifacts[RESULT_FILE]
        counts = self.line_counts()
        fixture = manifest.get("fixture") or setup.get("namespace") or {}
        phase_path = " -> ".join(
            entry.get("phase", "?") for entry in setup.get("phases_entered", [])
        )
        provenance = setup.get("provenance_counts", {})
        passed = assertions.get("passed", 0)
        total = assertions.get("total", 0)
        failure = result.get("failure")
        lines = [
            "Development Lab scenario summary",
            f"run_id: {manifest.get('run_id', '?')}",
            f"schema_version: {manifest.get('schema_version', '?')}",
            (
                f"fixture: login={fixture.get('login', '?')} "
                f"character={fixture.get('character', '?')}"
            ),
            f"phases: {phase_path or '?'}",
            f"setup_generation: {setup.get('setup_generation', '?')}",
            "provenance: "
            + ", ".join(f"{key}={value}" for key, value in sorted(provenance.items())),
            f"assertions: {passed}/{total} passed",
            f"deltas: {counts['deltas.jsonl']} events; "
            f"actions: {counts['actions.jsonl']} events",
            "result: "
            + ("success" if result.get("success") else "failure")
            + (
                ""
                if not failure
                else f" kind={failure.get('kind', '?')} detail={failure.get('detail', '')}"
            ),
            f"player_evidence_valid: {result.get('player_evidence_valid', '?')}",
        ]
        text = "\n".join(lines) + "\n"
        residual = scan_violations(text)
        if residual:
            raise EvidenceError(
                "redaction_required",
                "summary would leak forbidden material: " + "; ".join(residual[:4]),
            )
        return text

    def _prepare(self, name: str, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise EvidenceError("value_invalid", f"{name} payload must be an object")
        version = payload.get("schema_version")
        if version is None:
            payload = {"schema_version": SCHEMA_VERSION, **payload}
        elif version != SCHEMA_VERSION:
            raise EvidenceError(
                "value_invalid", f"{name} requires schema_version {SCHEMA_VERSION}"
            )
        return redact(payload, strict=True)

    @staticmethod
    def _require_known(name: str) -> None:
        if name not in REQUIRED_FILES:
            raise EvidenceError("unknown_artifact", f"unknown bundle artifact: {name}")


def new_bundle(run_dir: Path | str) -> EvidenceBundle:
    """Create the run directory (ignored tree) and return its bundle writer."""
    bundle = EvidenceBundle(run_dir)
    bundle.run_dir.mkdir(parents=True, exist_ok=True)
    return bundle
