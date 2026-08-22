#!/usr/bin/env python3
"""Six-phase sealed Lab scenario machine and mechanical assertions.

Every Lab scenario follows the sealed phases frozen in AGENTS.md and
DEVELOPMENT-TOOLKIT.md:

1. ``administrative_setup``
2. ``player_session_start``
3. ``player_actions``
4. ``player_session_close``
5. ``verifier_checks``
6. ``cleanup``

Administrative mutation is allowed only in ``administrative_setup`` and
``cleanup``. Entering ``player_actions`` seals setup and writes ``setup.json``.
A later administrative mutation raises ``phase_sealed``; the explicit escape
hatch is :meth:`Scenario.reopen_setup`, which starts a new setup generation and
invalidates prior player evidence, forcing an unsuccessful result.

The mechanical assertion vocabulary mirrors the Observatory structured
condition kinds one-to-one plus Lab-side snapshot/verifier checks, so scenario
evidence and Observatory waits share one vocabulary.

This module belongs to the host-side Development Lab. The player MCP server
MUST NOT import it (DEVELOPMENT-TOOLKIT.md, trust architecture).
"""

import math
from typing import Any, Mapping

from benchmark_control import isoformat

from evidence import EvidenceBundle
from lab_control import ProvenanceLog

PHASES = (
    "administrative_setup",
    "player_session_start",
    "player_actions",
    "player_session_close",
    "verifier_checks",
    "cleanup",
)
ADMIN_PHASES = frozenset({"administrative_setup", "cleanup"})
VERIFIER_PHASES = frozenset({"administrative_setup", "verifier_checks"})
PLAYER_EVIDENCE_PHASES = frozenset(
    {"player_session_start", "player_actions", "player_session_close"}
)

#: The ten whitelisted Observatory condition kinds (DEVELOPMENT-TOOLKIT.md,
#: "Structured conditions and waiters"). Names are shared verbatim.
OBSERVATORY_CONDITION_KINDS = (
    "item_exists",
    "item_count_changed",
    "item_moved",
    "equipment_slot_changed",
    "ground_item_disappeared",
    "yang_changed",
    "actor_disappeared_or_dead",
    "player_point_threshold",
    "map_generation_changed",
    "player_position_displaced",
    "no_relevant_state_changed",
)
#: Lab-side extensions: canonical-snapshot completeness and verifier-plane
#: checks that never enter player-visible state.
LAB_ONLY_ASSERTION_KINDS = (
    "snapshot_complete",
    "item_absent",
    "verifier_field_equal",
    "verifier_conserved",
)
ASSERTION_KINDS = OBSERVATORY_CONDITION_KINDS + LAB_ONLY_ASSERTION_KINDS

#: Failure classification layers (AGENTS.md, failure-remediation rule).
LAB_FAILURE_KINDS = (
    "implementation_defect",
    "fixture_defect",
    "environment_defect",
    "trace_defect",
    "expectation_defect",
    "policy_failure",
)

SNAPSHOT_DOMAINS = (
    "map_identity",
    "player",
    "inventory",
    "equipment",
    "ground_items",
    "entities",
)
ENVELOPE_FIELDS = (
    "schema_version",
    "client_instance_id",
    "session_generation",
    "view_revision",
    "map_generation",
    "captured_at_utc",
    "monotonic_ms",
    "source",
)

_WINDOW_CELL_LIMIT = {
    "inventory": 90,
    "equipment": 32,
}

# kind -> tuple of required assertion parameters
_ASSERTION_PARAMS: dict[str, tuple[str, ...]] = {
    "snapshot_complete": (),
    "item_exists": ("window", "cell"),
    "item_absent": ("window", "cell"),
    "item_count_changed": ("window", "cell"),
    "item_moved": ("window", "source_cell", "destination_cell"),
    "equipment_slot_changed": ("slot",),
    "ground_item_disappeared": (),
    "yang_changed": (),
    "actor_disappeared_or_dead": ("key",),
    "player_point_threshold": ("field", "minimum"),
    "player_position_displaced": ("minimum_distance",),
    "map_generation_changed": (),
    "no_relevant_state_changed": (),
    "verifier_field_equal": ("field", "expected"),
    "verifier_conserved": ("fields",),
}


class ScenarioError(RuntimeError):
    """Stable scenario-machine failure with a machine-readable code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class Scenario:
    """Sealed six-phase orchestration over one evidence bundle."""

    def __init__(
        self,
        bundle: EvidenceBundle,
        namespace: dict[str, str],
        provenance_log: Any | None = None,
    ) -> None:
        self.bundle = bundle
        self.namespace = {
            "login": namespace.get("login", "?"),
            "character": namespace.get("character", "?"),
        }
        self.provenance = provenance_log if provenance_log is not None else ProvenanceLog()
        self.phase: str | None = None
        self.cursor = -1
        self.setup_generation = 0
        self.sealed = False
        self.player_evidence_valid = True
        self.invalidations: list[dict[str, Any]] = []
        self.phases_entered: list[dict[str, str]] = []
        self._cycle_phases: list[str] = []
        self._setup_written = False
        self._reseals: list[dict[str, Any]] = []

    # -- phase machine ---------------------------------------------------------

    def begin(self) -> dict[str, Any]:
        if self.phase is not None:
            raise ScenarioError(
                "phase_order", f"scenario already begun in phase {self.phase}"
            )
        self.setup_generation = 1
        return self.enter_phase("administrative_setup")

    def enter_phase(self, phase: str) -> dict[str, Any]:
        if phase not in PHASES:
            raise ScenarioError("unknown_phase", f"unknown phase: {phase!r}")
        target = PHASES.index(phase)
        if target != self.cursor + 1:
            expected = (
                PHASES[self.cursor + 1]
                if self.cursor + 1 < len(PHASES)
                else "nothing (scenario finished)"
            )
            raise ScenarioError(
                "phase_order",
                f"cannot enter {phase} from {self.phase}; next phase is {expected}",
            )
        self.cursor = target
        self.phase = phase
        entry = {"phase": phase, "at": isoformat()}
        self.phases_entered.append(entry)
        self._cycle_phases.append(phase)
        sealed_now = False
        if phase == "player_actions":
            self.sealed = True
            sealed_now = True
            self._write_setup()
        return {"phase": phase, "at": entry["at"], "sealed": sealed_now}

    def _write_setup(self) -> None:
        document = {
            "schema_version": 1,
            "namespace": dict(self.namespace),
            "setup_generation": self.setup_generation,
            "sealed_at_utc": isoformat(),
            "phases_entered": list(self.phases_entered),
            "provenance_entries": list(self.provenance.entries),
            "provenance_counts": self.provenance.counts(),
        }
        if self._setup_written:
            self._reseals.append(
                {"at": isoformat(), "setup_generation": self.setup_generation}
            )
            return
        self.bundle.write("setup.json", document)
        self._setup_written = True

    def admin_operation(self, operation: str, action: Any, *args: Any, **kwargs: Any):
        if self.phase not in ADMIN_PHASES:
            raise ScenarioError(
                "phase_sealed",
                f"administrative mutation {operation!r} forbidden in phase "
                f"{self.phase}; setup is sealed",
            )
        self.provenance.record(
            operation, self.namespace, "administrative_setup", self.phase
        )
        return action(*args, **kwargs)

    def verifier_operation(self, operation: str, action: Any, *args: Any, **kwargs: Any):
        if self.phase not in VERIFIER_PHASES:
            raise ScenarioError(
                "operation_forbidden",
                f"verifier operation {operation!r} forbidden in phase {self.phase}",
            )
        self.provenance.record(operation, self.namespace, "verifier_only", self.phase)
        return action(*args, **kwargs)

    def reopen_setup(self, reason: str) -> dict[str, Any]:
        """Explicitly start a new setup phase, invalidating player evidence."""
        if self.phase is None or self.cursor < PHASES.index("player_actions"):
            raise ScenarioError(
                "phase_order", "reopen_setup requires a sealed setup to reopen"
            )
        invalidated = any(
            phase in PLAYER_EVIDENCE_PHASES for phase in self._cycle_phases
        )
        if invalidated:
            self.player_evidence_valid = False
            self.invalidations.append(
                {
                    "at": isoformat(),
                    "reason": reason,
                    "setup_generation": self.setup_generation,
                }
            )
        self.cursor = PHASES.index("administrative_setup")
        self.phase = "administrative_setup"
        self.sealed = False
        self.setup_generation += 1
        self._cycle_phases = []
        self.provenance.record(
            "reopen_setup", self.namespace, "administrative_setup", self.phase
        )
        return {
            "phase": self.phase,
            "setup_generation": self.setup_generation,
            "player_evidence_invalidated": invalidated,
        }

    def finish(
        self,
        *,
        success: bool,
        failure_kind: str | None = None,
        failure_detail: str | None = None,
    ) -> dict[str, Any]:
        if self.phase != PHASES[-1]:
            raise ScenarioError(
                "phase_order", "finish requires the cleanup phase to be entered"
            )
        if not self.player_evidence_valid:
            success = False
            if failure_kind is None:
                failure_kind = "policy_failure"
                failure_detail = (
                    failure_detail
                    or "player evidence invalidated by an out-of-phase administrative "
                    "mutation; rerun setup and player phases"
                )
        if not success and failure_kind is None:
            raise ScenarioError(
                "value_invalid", "an unsuccessful result requires failure_kind"
            )
        if success and failure_kind is not None:
            raise ScenarioError(
                "value_invalid", "a successful result cannot carry a failure"
            )
        if failure_kind is not None and failure_kind not in LAB_FAILURE_KINDS:
            raise ScenarioError(
                "value_invalid", f"unknown failure kind: {failure_kind!r}"
            )
        failure = (
            None
            if failure_kind is None
            else {"kind": failure_kind, "detail": failure_detail}
        )
        result = {
            "schema_version": 1,
            "success": success,
            "failure": failure,
            "player_evidence_valid": self.player_evidence_valid,
            "setup_generation": self.setup_generation,
            "phases": list(self.phases_entered),
            "invalidations": list(self.invalidations),
            "reseals": list(self._reseals),
            "finished_at_utc": isoformat(),
        }
        self.bundle.write_result(result)
        return result


# --- Mechanical assertion evaluation -------------------------------------------

def _require_params(kind: str, assertion: Any) -> dict[str, Any]:
    if not isinstance(assertion, dict):
        raise ScenarioError("assertion_invalid", f"{kind}: assertion must be an object")
    required = _ASSERTION_PARAMS[kind]
    missing = [name for name in required if name not in assertion]
    if missing:
        raise ScenarioError(
            "assertion_invalid", f"{kind}: missing parameters {', '.join(missing)}"
        )
    return assertion


def _validated_window_cell(kind: str, assertion: dict[str, Any], key: str) -> tuple[str, int]:
    window = assertion.get("window")
    if window not in _WINDOW_CELL_LIMIT:
        raise ScenarioError(
            "assertion_invalid",
            f"{kind}: window must be one of {sorted(_WINDOW_CELL_LIMIT)}",
        )
    cell = assertion[key]
    if isinstance(cell, bool) or not isinstance(cell, int):
        raise ScenarioError("assertion_invalid", f"{kind}: {key} must be an integer")
    limit = _WINDOW_CELL_LIMIT[window]
    if not 0 <= cell < limit:
        raise ScenarioError(
            "assertion_invalid", f"{kind}: {key} outside {window} range 0..{limit - 1}"
        )
    return window, cell


def _record_at(snapshot: dict[str, Any] | None, window: str, cell: int) -> dict[str, Any] | None:
    if not isinstance(snapshot, dict):
        return None
    domain = "equipment" if window == "equipment" else "inventory"
    for record in snapshot.get(domain) or []:
        handle = record.get("handle") or {}
        if handle.get("window") == window and handle.get("cell") == cell:
            return record
    return None


def _visible_identity(record: dict[str, Any]) -> dict[str, Any]:
    return {
        key: record.get(key) for key in ("vnum", "count", "sockets", "attributes", "flags")
    }


def _int_or_none(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _evaluate(kind: str, a: dict[str, Any], *, before, after, verifier_before, verifier_after) -> dict[str, Any]:
    if kind == "snapshot_complete":
        if not isinstance(after, dict):
            return {"kind": kind, "passed": False, "detail": "no after snapshot"}
        missing = [field for field in ENVELOPE_FIELDS if field not in after]
        if after.get("source") != "client_packets":
            missing.append("source!=client_packets")
        provenance = after.get("domain_provenance")
        if not isinstance(provenance, dict):
            missing.append("domain_provenance")
        else:
            for domain in SNAPSHOT_DOMAINS:
                if provenance.get(domain) != "client_packets":
                    missing.append(f"provenance.{domain}")
        revision = _int_or_none(after.get("view_revision"))
        session = _int_or_none(after.get("session_generation"))
        if revision is None or revision < 0:
            missing.append("view_revision")
        if session is None or session < 1:
            missing.append("session_generation")
        return {
            "kind": kind,
            "passed": not missing,
            "detail": "envelope complete" if not missing else f"missing: {', '.join(missing)}",
        }

    if kind == "item_exists":
        window, cell = _validated_window_cell(kind, a, "cell")
        record = _record_at(after, window, cell)
        if record is None:
            return {"kind": kind, "passed": False, "detail": f"no item at {window}[{cell}]"}
        mismatches = [
            f"{field}={a[field]!r}!={record.get(field)!r}"
            for field in ("vnum", "count", "equipped")
            if field in a and record.get(field) != a[field]
        ]
        return {
            "kind": kind,
            "passed": not mismatches,
            "detail": "; ".join(mismatches) or f"item present at {window}[{cell}]",
        }

    if kind == "item_absent":
        window, cell = _validated_window_cell(kind, a, "cell")
        present = _record_at(after, window, cell) is not None
        return {
            "kind": kind,
            "passed": not present,
            "detail": f"{window}[{cell}] " + ("occupied" if present else "empty"),
        }

    if kind == "item_count_changed":
        window, cell = _validated_window_cell(kind, a, "cell")
        old = _record_at(before, window, cell)
        new = _record_at(after, window, cell)
        old_count = (old or {}).get("count")
        new_count = (new or {}).get("count")
        problems = []
        if "from" in a and a["from"] != old_count:
            problems.append(f"expected from={a['from']!r}, saw {old_count!r}")
        if "to" in a and a["to"] != new_count:
            problems.append(f"expected to={a['to']!r}, saw {new_count!r}")
        if "from" not in a and "to" not in a and old_count == new_count:
            problems.append(f"count unchanged at {new_count!r}")
        return {
            "kind": kind,
            "passed": not problems,
            "detail": "; ".join(problems) or f"count {old_count!r}->{new_count!r}",
        }

    if kind == "item_moved":
        window, source = _validated_window_cell(kind, a, "source_cell")
        _, destination = _validated_window_cell(kind, a, "destination_cell")
        moved_from = _record_at(before, window, source)
        still_there = _record_at(after, window, source)
        arrived = _record_at(after, window, destination)
        if moved_from is None:
            return {"kind": kind, "passed": False, "detail": f"no item at source {window}[{source}] before"}
        if still_there is not None:
            return {"kind": kind, "passed": False, "detail": f"source {window}[{source}] still occupied"}
        if arrived is None:
            return {"kind": kind, "passed": False, "detail": f"destination {window}[{destination}] empty after"}
        if _visible_identity(moved_from) != _visible_identity(arrived):
            return {"kind": kind, "passed": False, "detail": "visible identity changed during move"}
        return {
            "kind": kind,
            "passed": True,
            "detail": f"{window}: {source}->{destination} identity preserved",
        }

    if kind == "equipment_slot_changed":
        slot = a["slot"]
        if isinstance(slot, bool) or not isinstance(slot, int) or not 0 <= slot < 32:
            raise ScenarioError("assertion_invalid", "equipment_slot_changed: slot outside 0..31")
        old = _record_at(before, "equipment", slot)
        new = _record_at(after, "equipment", slot)
        changed = (old or {}).get("vnum") != (new or {}).get("vnum") or (old is None) != (new is None)
        return {
            "kind": kind,
            "passed": changed,
            "detail": f"slot {slot}: {(old or {}).get('vnum')!r}->{(new or {}).get('vnum')!r}",
        }

    if kind == "ground_item_disappeared":
        def matches(record: dict[str, Any]) -> bool:
            return all(record.get(field) == value for field, value in a.items() if field in ("cell", "vnum"))

        before_items = [r for r in ((before or {}).get("ground_items") or []) if matches(r)]
        after_items = [r for r in ((after or {}).get("ground_items") or []) if matches(r)]
        if not before_items:
            return {"kind": kind, "passed": False, "detail": "no matching ground item before"}
        passed = len(after_items) < len(before_items)
        return {
            "kind": kind,
            "passed": passed,
            "detail": f"ground items {len(before_items)}->{len(after_items)}",
        }

    if kind == "yang_changed":
        old_gold = ((before or {}).get("player") or {}).get("gold")
        new_gold = ((after or {}).get("player") or {}).get("gold")
        problems = []
        if "from" in a and a["from"] != old_gold:
            problems.append(f"expected from={a['from']!r}, saw {old_gold!r}")
        if "to" in a and a["to"] != new_gold:
            problems.append(f"expected to={a['to']!r}, saw {new_gold!r}")
        if "from" not in a and "to" not in a and old_gold == new_gold:
            problems.append(f"yang unchanged at {new_gold!r}")
        return {
            "kind": kind,
            "passed": not problems,
            "detail": "; ".join(problems) or f"yang {old_gold!r}->{new_gold!r}",
        }

    if kind == "actor_disappeared_or_dead":
        key = a["key"]

        def find(snapshot):
            for entity in (snapshot or {}).get("entities") or []:
                if entity.get("key") == key or entity.get("name") == key:
                    return entity
            return None

        target_after = find(after)
        if target_after is None:
            return {"kind": kind, "passed": True, "detail": f"actor {key!r} absent after"}
        if target_after.get("dead"):
            return {"kind": kind, "passed": True, "detail": f"actor {key!r} dead after"}
        return {"kind": kind, "passed": False, "detail": f"actor {key!r} alive after"}

    if kind == "player_point_threshold":
        field = a["field"]
        minimum = a["minimum"]
        if not isinstance(field, str) or not field:
            raise ScenarioError("assertion_invalid", "player_point_threshold: field required")
        if isinstance(minimum, bool) or not isinstance(minimum, int):
            raise ScenarioError("assertion_invalid", "player_point_threshold: minimum must be an integer")
        player = (after or {}).get("player") or {}
        value = player.get(field)
        numeric = _int_or_none(value)
        passed = numeric is not None and numeric >= minimum
        return {
            "kind": kind,
            "passed": passed,
            "detail": f"{field}={value!r} vs minimum {minimum}",
        }

    if kind == "map_generation_changed":
        old_map = _int_or_none((before or {}).get("map_generation"))
        new_map = _int_or_none((after or {}).get("map_generation"))
        passed = old_map is not None and new_map is not None and old_map != new_map
        return {"kind": kind, "passed": passed, "detail": f"{old_map!r}->{new_map!r}"}

    if kind == "player_position_displaced":
        def _pos(snapshot: Any) -> tuple[float, float] | None:
            player = (snapshot or {}).get("player")
            if not isinstance(player, Mapping):
                return None
            x, y = player.get("x"), player.get("y")
            if isinstance(x, bool) or isinstance(y, bool):
                return None
            if not isinstance(x, int) or not isinstance(y, int):
                return None
            return (float(x), float(y))

        start, end = _pos(before), _pos(after)
        if start is None or end is None:
            return {"kind": kind, "passed": False, "detail": "position unavailable"}
        distance = math.hypot(end[0] - start[0], end[1] - start[1])
        minimum = a["minimum_distance"]
        passed = distance >= minimum
        return {
            "kind": kind,
            "passed": passed,
            "detail": f"displacement {distance:.0f}u >= {minimum}u",
        }

    if kind == "no_relevant_state_changed":
        domains = a.get("domains", list(SNAPSHOT_DOMAINS))
        if not isinstance(domains, list) or not domains:
            raise ScenarioError("assertion_invalid", "no_relevant_state_changed: domains required")
        problems = []
        old_revision = _int_or_none((before or {}).get("view_revision"))
        new_revision = _int_or_none((after or {}).get("view_revision"))
        if old_revision is None or old_revision != new_revision:
            problems.append(f"revision {old_revision!r}->{new_revision!r}")
        for domain in domains:
            if (before or {}).get(domain) != (after or {}).get(domain):
                problems.append(f"domain {domain} changed")
        return {
            "kind": kind,
            "passed": not problems,
            "detail": "; ".join(problems) or "quiet interval confirmed",
        }

    if kind == "verifier_field_equal":
        field = a["field"]
        state = (verifier_after or {}).get("state") or {}
        actual = state.get(field)
        passed = actual == a["expected"]
        return {
            "kind": kind,
            "passed": passed,
            "detail": f"verifier {field}={actual!r} vs expected {a['expected']!r}",
        }

    if kind == "verifier_conserved":
        fields = a["fields"]
        if not isinstance(fields, list) or not fields:
            raise ScenarioError("assertion_invalid", "verifier_conserved: fields list required")
        old_state = (verifier_before or {}).get("state") or {}
        new_state = (verifier_after or {}).get("state") or {}
        drifted = [
            field for field in fields if old_state.get(field) != new_state.get(field)
        ]
        return {
            "kind": kind,
            "passed": not drifted,
            "detail": "conserved" if not drifted else f"drifted: {', '.join(drifted)}",
        }

    raise ScenarioError("assertion_unknown", f"unknown assertion kind: {kind!r}")  # pragma: no cover


def evaluate_assertion(
    kind: str,
    assertion: dict[str, Any],
    *,
    before: dict[str, Any] | None = None,
    after: dict[str, Any] | None = None,
    verifier_before: dict[str, Any] | None = None,
    verifier_after: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Evaluate one mechanical assertion against canonical snapshots."""
    if kind not in ASSERTION_KINDS:
        raise ScenarioError("assertion_unknown", f"unknown assertion kind: {kind!r}")
    _require_params(kind, assertion)
    try:
        return _evaluate(
            kind,
            assertion,
            before=before,
            after=after,
            verifier_before=verifier_before,
            verifier_after=verifier_after,
        )
    except ScenarioError:
        raise
    except Exception as error:  # noqa: BLE001 - failures stay mechanical, never silent passes
        return {"kind": kind, "passed": False, "detail": f"assertion error: {error}"}


def run_assertions(
    assertions: list[dict[str, Any]],
    *,
    before: dict[str, Any] | None = None,
    after: dict[str, Any] | None = None,
    verifier_before: dict[str, Any] | None = None,
    verifier_after: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    results = []
    for assertion in assertions:
        if not isinstance(assertion, dict) or "kind" not in assertion:
            raise ScenarioError("assertion_invalid", "each assertion needs a kind")
        results.append(
            evaluate_assertion(
                assertion["kind"],
                assertion,
                before=before,
                after=after,
                verifier_before=verifier_before,
                verifier_after=verifier_after,
            )
        )
    return results
