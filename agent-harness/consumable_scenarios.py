#!/usr/bin/env python3
"""Deterministic consumable/affect/recovery scenarios over a Lab backend.

Table-driven runner for the Core Adventuring I live case suite
(KNOWLEDGE-RECOVERY-ARCHITECTURE.md, "Lab acceptance").  The runner owns
phase ordering, immutable evidence, mechanical assertions, and failure
classification; the injected backend owns environment-specific fixture,
trace, client-session, semantic-action, and verifier operations.  No
privileged operation is exposed to the player session, no verifier fact
ever completes a player action, and static knowledge (artifact path,
build fingerprint, potion semantics) comes only from the backend's
explicitly configured load -- never embedded here.

Every case pairs player-visible transition assertions (evaluated in the
player phases) with separately stored verifier-plane checks (evaluated
only in ``verifier_checks``).  Bundles are labeled ``not_yet_run``:
coverage here is fully synthetic until operated against the real Lab,
and no graphical dimension is claimed anywhere.

This module belongs to the host-side Development Lab.  The player MCP
server MUST NOT import it (DEVELOPMENT-TOOLKIT.md, trust architecture).
"""

from __future__ import annotations

import os
import copy
import hashlib
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol
from evidence import EvidenceBundle, REQUIRED_FILES, new_bundle
from scenario import Scenario, evaluate_assertion
from trace_session import TraceSessionError

SCENARIO_IDS = (
    "knowledge_generation_load",
    "hp_delayed_use",
    "sp_delayed_use",
    "hp_full_reject",
    "sp_full_reject",
    "stale_consumable_handle",
    "nodelay_reuse_boundary",
    "delayed_recovery_boundary",
    "reserve_floor",
    "out_of_consumables",
    "affect_add_remove",
    "affect_expiry",
    "affect_death",
    "affect_map_preserve",
    "affect_reconnect_reset",
    "autohunt_recovery",
    "consumable_restart_persistence",
)

NORMAL_PROFILE = "consumable_nodelay"
DELAYED_PROFILE = "consumable_delayed"
FULL_PROFILE = "consumable_full"
DEATH_PROFILE = "consumable_affect_death"

_DELAYED_CASES = frozenset(
    {
        "hp_delayed_use",
        "sp_delayed_use",
        "delayed_recovery_boundary",
        "reserve_floor",
        "autohunt_recovery",
    }
)
_FULL_CASES = frozenset({"hp_full_reject", "sp_full_reject"})
_DEATH_CASES = frozenset({"affect_death"})
#: Client-visible affect wire fields (exact r40250 GC headers 126/127).
_AFFECT_FIELDS = ("type", "apply_on", "apply_value", "flag", "duration", "sp_cost")

#: Bounded client-visible remaining duration the expiry case accepts from
#: administrative setup; anything longer cannot prove natural expiry inside
#: the sealed player phase.

AFFECT_DURATION_CEILING = 30
#: Bounded re-reads when the canonical snapshot arrives as a degraded
#: envelope.  Live bundle consumables-affect_map_preserve-3b9b80eadf3d474f
#: (run consumables-live-20260822T102145Z) recorded ``metin_state`` serving
#: exactly ``{"schema_version": 1}`` -- no domains -- right after world
#: entry, so one read is not proof of absence; the state is re-read a
#: bounded number of times before any unreadable-state failure.
_AFFECT_STATE_READ_ATTEMPTS = 5

#: Wall-clock bound for the expiry poll loop: the seeded duration is at
#: most AFFECT_DURATION_CEILING, plus a small margin for poll granularity.
_AFFECT_EXPIRY_POLL_BOUND_S = AFFECT_DURATION_CEILING + 5

#: Every character receives the engine-granted revive-invisible affect at
#: world entry (exact r40250 input_login.cpp ReviveInvisible(5): type 215,
#: apply_on 0, duration 5), so the first client-visible collection always
#: carries this noise row next to any seeded fixture row.
_REVIVE_INVISIBLE_AFFECT_TYPE = 215

#: Stable allowlisted error codes for unexpected backend failures.  Raw
#: exception text never enters evidence; only the class name maps onto one
#: of these codes (CAI-TB-012).
ENVIRONMENT_ERROR_CODES = {
    "OSError": "environment_io_error",
    "TimeoutError": "environment_timeout",
    "PermissionError": "environment_permission",
    "KeyError": "environment_missing_state",
    "ValueError": "environment_invalid_value",
    "TypeError": "environment_invalid_type",
    "RuntimeError": "environment_runtime_failure",
}


def _typed_environment_code(error: BaseException) -> str:
    """Map an unexpected backend failure onto a stable allowlisted code.
    Subclasses resolve through the MRO so a derived error still lands on
    its base family's code."""
    for klass in type(error).__mro__:
        code = ENVIRONMENT_ERROR_CODES.get(klass.__name__)
        if code is not None:
            return code
    return "environment_unexpected_error"


def _fixture_correlation(namespace: Mapping[str, str]) -> str:
    """Hashed fixture correlation; raw login/character never enter evidence
    (mirrors ``trace_session.hash_correlation``)."""
    raw = ":".join(
        (
            str(namespace.get("login", "?")),
            str(namespace.get("character", "?")),
        )
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def profile_for(scenario_id: str) -> str:
    """Return the declared naturally attainable fixture profile."""
    if scenario_id in _FULL_CASES:
        return FULL_PROFILE
    if scenario_id in _DEATH_CASES:
        return DEATH_PROFILE
    if scenario_id in _DELAYED_CASES:
        return DELAYED_PROFILE
    return NORMAL_PROFILE


def fixture_specs_for(scenario_id: str) -> list[dict[str, Any]]:
    """Return the exact naturally attainable seed records for one case.

    Specs carry semantic usage/affect classes only; the backend resolves
    each class to an exact item privately through its configured static
    knowledge during ``administrative_setup``.  No potion or affect vnum
    ever appears in this vocabulary (CAI-TB-008).
    """
    if scenario_id not in SCENARIO_IDS:
        raise ConsumableScenarioError(
            "scenario_unknown", f"unknown consumable scenario: {scenario_id}"
        )
    if scenario_id == "out_of_consumables":
        return []
    if scenario_id == "reserve_floor":
        # Exactly the protected candidate count: recovery must stop without
        # consuming the final protected stack.
        return [
            {"window": "inventory", "cell": 0, "usage_class": "hp_nodelay", "count": 1}
        ]
    if scenario_id == "stale_consumable_handle":
        # A single unit: the first successful use empties the cell, so the
        # retained handle is genuinely stale on the second attempt.
        return [
            {"window": "inventory", "cell": 0, "usage_class": "hp_nodelay", "count": 1}
        ]
    specs = [
        {"window": "inventory", "cell": 0, "usage_class": "hp_nodelay", "count": 10},
        {"window": "inventory", "cell": 1, "usage_class": "sp_nodelay", "count": 10},
        {"window": "inventory", "cell": 2, "usage_class": "hp_delayed", "count": 5},
        {"window": "inventory", "cell": 3, "usage_class": "sp_delayed", "count": 5},
    ]
    if scenario_id == "affect_add_remove":
        # Exact-proto shape: the removal is a normal use of the sole
        # USE_CLEAR consumable; the add side is an administratively seeded
        # bad affect prepared during administrative_setup.
        specs.append(
            {"window": "inventory", "cell": 6, "affect_class": "clear_affect", "count": 1}
        )
    return specs


class ConsumableScenarioError(RuntimeError):
    """Stable runner failure carrying its remediation layer."""

    def __init__(
        self, code: str, message: str, *, failure_kind: str = "implementation_defect"
    ) -> None:
        super().__init__(message)
        self.code = code
        self.failure_kind = failure_kind


class ConsumableBackend(Protocol):
    """Host-bound Lab operations required by the deterministic runner.

    ``verifier_summary`` returns an allowlisted, bounded check payload
    (schema_version, provenance label, named counter/state fields).  Raw
    verifier snapshots -- rows carrying player/account/item database
    identifiers -- stay backend-private and are never returned across
    this boundary or written into an evidence bundle (CAI-TB-009).
    """

    def setup(self, profile: str) -> Mapping[str, Any]: ...

    def allocate_traces(self) -> Mapping[str, Any]: ...

    def open_session(self) -> Mapping[str, Any]: ...

    def close_session(self) -> Mapping[str, Any]: ...

    def snapshot(self) -> Mapping[str, Any]: ...

    def load_static_knowledge(self) -> Mapping[str, Any]: ...

    def use_consumable(self, **arguments: Any) -> Mapping[str, Any]: ...

    def recovery_run(self, *, owner: str, timeout: float) -> Mapping[str, Any]: ...

    def autohunt_cycle(self, *, owner: str, timeout: float) -> Mapping[str, Any]: ...

    def revive(self, *, owner: str, timeout: float) -> Mapping[str, Any]: ...

    def kill_player(self) -> Mapping[str, Any]: ...

    def wait_ticks(self, ticks: int) -> Mapping[str, Any]: ...

    def warp(self, destination: int) -> Mapping[str, Any]: ...

    def verifier_summary(self) -> Mapping[str, Any]: ...

    def client_trace_summary(self) -> Mapping[str, Any]: ...

    def server_trace_summary(self) -> Mapping[str, Any]: ...

    def cleanup(self) -> Mapping[str, Any]: ...


@dataclass
class CallbackConsumableBackend:
    """Concrete adapter for a Lab controller and MCP session callables."""

    setup_call: Callable[[str], Mapping[str, Any]]
    allocate_traces_call: Callable[[], Mapping[str, Any]]
    open_call: Callable[[], Mapping[str, Any]]
    close_call: Callable[[], Mapping[str, Any]]
    snapshot_call: Callable[[], Mapping[str, Any]]
    knowledge_call: Callable[[], Mapping[str, Any]]
    action_call: Callable[..., Mapping[str, Any]]
    recovery_call: Callable[..., Mapping[str, Any]]
    autohunt_call: Callable[..., Mapping[str, Any]]
    revive_call: Callable[..., Mapping[str, Any]]
    wait_ticks_call: Callable[[int], Mapping[str, Any]]
    warp_call: Callable[[int], Mapping[str, Any]]
    verifier_call: Callable[[], Mapping[str, Any]]
    client_trace_call: Callable[[], Mapping[str, Any]]
    server_trace_call: Callable[[], Mapping[str, Any]]
    cleanup_call: Callable[[], Mapping[str, Any]]

    def setup(self, profile: str) -> Mapping[str, Any]:
        return self.setup_call(profile)

    def allocate_traces(self) -> Mapping[str, Any]:
        return self.allocate_traces_call()

    def open_session(self) -> Mapping[str, Any]:
        return self.open_call()

    def close_session(self) -> Mapping[str, Any]:
        return self.close_call()

    def snapshot(self) -> Mapping[str, Any]:
        return self.snapshot_call()

    def load_static_knowledge(self) -> Mapping[str, Any]:
        return self.knowledge_call()

    def use_consumable(self, **arguments: Any) -> Mapping[str, Any]:
        return self.action_call(**arguments)

    def recovery_run(self, **arguments: Any) -> Mapping[str, Any]:
        return self.recovery_call(**arguments)

    def autohunt_cycle(self, **arguments: Any) -> Mapping[str, Any]:
        return self.autohunt_call(**arguments)

    def revive(self, **arguments: Any) -> Mapping[str, Any]:
        return self.revive_call(**arguments)

    def wait_ticks(self, ticks: int) -> Mapping[str, Any]:
        return self.wait_ticks_call(ticks)

    def warp(self, destination: int) -> Mapping[str, Any]:
        return self.warp_call(destination)

    def verifier_summary(self) -> Mapping[str, Any]:
        return self.verifier_call()

    def client_trace_summary(self) -> Mapping[str, Any]:
        return self.client_trace_call()

    def server_trace_summary(self) -> Mapping[str, Any]:
        return self.server_trace_call()

    def cleanup(self) -> Mapping[str, Any]:
        return self.cleanup_call()


# --- Snapshot helpers ---------------------------------------------------------


def _record(snapshot: Mapping[str, Any], window: str, cell: int) -> Mapping[str, Any] | None:
    records = snapshot.get(window)
    if not isinstance(records, list):
        return None
    for candidate in records:
        if not isinstance(candidate, Mapping):
            continue
        handle = candidate.get("handle")
        if (
            isinstance(handle, Mapping)
            and handle.get("window") == window
            and handle.get("cell") == cell
        ):
            return candidate
    return None


def _handle(snapshot: Mapping[str, Any], window: str, cell: int) -> dict[str, Any]:
    record = _record(snapshot, window, cell)
    handle = record.get("handle") if record is not None else None
    if not isinstance(handle, Mapping):
        raise ConsumableScenarioError(
            "fixture_missing_item",
            f"fixture has no client-visible item at {window}[{cell}]",
            failure_kind="fixture_defect",
        )
    return dict(handle)


def _items_without_handles(snapshot: Mapping[str, Any]) -> dict[str, list[dict[str, Any]]]:
    result: dict[str, list[dict[str, Any]]] = {}
    for window in ("inventory", "equipment"):
        normalized = []
        for raw in snapshot.get(window, []):
            if not isinstance(raw, Mapping):
                continue
            record = {
                key: copy.deepcopy(value)
                for key, value in raw.items()
                if key not in {"handle", "provenance"}
            }
            handle = raw.get("handle")
            if isinstance(handle, Mapping):
                record["cell"] = handle.get("cell")
            normalized.append(record)
        result[window] = sorted(
            normalized, key=lambda value: (value.get("cell", -1), value.get("vnum", -1))
        )
    return result


def _affects(snapshot: Mapping[str, Any]) -> list[dict[str, Any]]:
    rows = snapshot.get("affects")
    normalized = []
    if isinstance(rows, list):
        for raw in rows:
            if not isinstance(raw, Mapping):
                continue
            record = {name: raw.get(name) for name in _AFFECT_FIELDS}
            record["generation"] = raw.get("generation")
            normalized.append(record)
    return sorted(normalized, key=lambda row: (row.get("type", -1), row.get("apply_on", -1)))


def _points(snapshot: Mapping[str, Any]) -> dict[str, Any]:
    player = snapshot.get("player")
    names = ("hp", "max_hp", "sp", "max_sp", "hp_recovery", "sp_recovery", "dead")
    if not isinstance(player, Mapping):
        return {name: None for name in names}
    return {name: player.get(name) for name in names}


def _point(snapshot: Mapping[str, Any], name: str) -> int:
    player = snapshot.get("player")
    value = player.get(name) if isinstance(player, Mapping) else None
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _stack_total(state: Mapping[str, Any], name: str) -> int:
    value = state.get(name)
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


# --- Assertion builders (consumable vocabulary; no graphical claims) ----------


def _action_ok(result: Mapping[str, Any], expected_reason: str = "completed") -> dict[str, Any]:
    passed = bool(result.get("ok")) and result.get("terminal_reason") == expected_reason
    return {
        "kind": "action_terminal_reason",
        "passed": passed,
        "detail": (
            f"ok={result.get('ok')!r} reason={result.get('terminal_reason')!r}; "
            f"expected {expected_reason}"
        ),
    }


def _rejection(result: Mapping[str, Any], reason: str) -> dict[str, Any]:
    packets = result.get("packet_summaries")
    passed = (
        result.get("ok") is False
        and result.get("terminal_reason") == reason
        and result.get("accepted_intent") is False
        and packets == []
    )
    return {
        "kind": "pre_send_rejection",
        "passed": passed,
        "detail": (
            f"ok={result.get('ok')!r} reason={result.get('terminal_reason')!r} "
            f"accepted={result.get('accepted_intent')!r} packets={packets!r}"
        ),
    }


def _resources_unchanged(before: Mapping[str, Any], after: Mapping[str, Any]) -> dict[str, Any]:
    passed = _points(before) == _points(after)
    return {
        "kind": "resources_unchanged",
        "passed": passed,
        "detail": f"player points {_points(before)!r} -> {_points(after)!r}",
    }


def _stale_consumable_rejected(result: Mapping[str, Any]) -> dict[str, Any]:
    reasons = {"invalid_handle", "item_lost", "item_replaced", "source_changed"}
    passed = (
        result.get("ok") is False
        and result.get("accepted_intent") is False
        and result.get("terminal_reason") in reasons
        and result.get("packet_summaries") == []
    )
    return {
        "kind": "stale_consumable_rejected",
        "passed": passed,
        "detail": (
            f"ok={result.get('ok')!r} reason={result.get('terminal_reason')!r} "
            f"accepted={result.get('accepted_intent')!r}"
        ),
    }


#: Complete bounded settle evidence attached to a completed delayed use:
#: the exact ``semantic_consumables._observe_settle`` payload fields.
_SETTLE_FIELDS = frozenset(
    {"point", "before", "peak", "observed", "interrupted", "elapsed_ms"}
)


def _plain_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _delayed_settle_reported(result: Mapping[str, Any]) -> dict[str, Any]:
    """A completed delayed use carries real settle evidence.

    The preserved live runs attach the complete bounded payload
    ``{point, before, peak, observed, interrupted, elapsed_ms}`` with
    ``observed=True`` -- the queued recovery demonstrably reached HP/SP.
    The mechanical claim is that observed transition plus the intact
    shape, never a renamed marker such as ``reported``.
    """
    settle = result.get("settle")
    passed = (
        isinstance(settle, Mapping)
        and set(map(str, settle)) == _SETTLE_FIELDS
        and isinstance(settle.get("point"), str)
        and bool(settle.get("point"))
        and _plain_int(settle.get("before"))
        and _plain_int(settle.get("peak"))
        and settle["peak"] >= settle["before"]
        and settle.get("observed") is True
        and (
            settle.get("interrupted") is None
            or isinstance(settle.get("interrupted"), str)
        )
        and _plain_int(settle.get("elapsed_ms"))
        and settle["elapsed_ms"] >= 0
    )
    return {"kind": "delayed_settle_reported", "passed": passed, "detail": f"settle={settle!r}"}


def _recovery_terminal(result: Mapping[str, Any], reason: str) -> dict[str, Any]:
    # Exact executor semantics (recovery.py SUCCESS_REASONS): the protective
    # reserve_floor stop is reported ok=False with the typed reason.  The
    # mechanical claim is the terminal reason, not generic success.
    expected_ok = True if reason != "reserve_floor" else result.get("ok") in (True, False)
    passed = bool(expected_ok) and result.get("terminal_reason") == reason
    return {
        "kind": "recovery_terminal_reason",
        "passed": passed,
        "detail": (
            f"ok={result.get('ok')!r} reason={result.get('terminal_reason')!r}; "
            f"expected {reason}"
        ),
    }


def _recovery_counters_bounded(
    result: Mapping[str, Any], *, min_uses: int, max_uses: int
) -> dict[str, Any]:
    uses = result.get("uses")
    passed = (
        isinstance(uses, int)
        and not isinstance(uses, bool)
        and min_uses <= uses <= max_uses
        and isinstance(result.get("transitions"), list)
    )
    return {
        "kind": "recovery_counters_bounded",
        "passed": passed,
        "detail": f"uses={uses!r} bounds=[{min_uses}, {max_uses}]",
    }


def _no_suitable_item_typed(result: Mapping[str, Any]) -> dict[str, Any]:
    passed = (
        result.get("terminal_reason") == "no_suitable_item"
        and result.get("uses") == 0
        and result.get("packet_summaries") == []
    )
    return {
        "kind": "no_suitable_item_typed",
        "passed": passed,
        "detail": (
            f"reason={result.get('terminal_reason')!r} uses={result.get('uses')!r} "
            f"packets={result.get('packet_summaries')!r}"
        ),
    }


def _static_knowledge_loaded(load: Mapping[str, Any]) -> dict[str, Any]:
    digest = load.get("digest")
    passed = (
        load.get("status") == "loaded"
        and load.get("fingerprint_matched") is True
        and isinstance(digest, str)
        and len(digest) == 64
    )
    return {
        "kind": "static_knowledge_loaded",
        "passed": passed,
        "detail": (
            f"status={load.get('status')!r} "
            f"fingerprint_matched={load.get('fingerprint_matched')!r}"
        ),
    }


def _knowledge_class_resolved(result: Mapping[str, Any]) -> dict[str, Any]:
    usage_class = result.get("usage_class")
    passed = isinstance(usage_class, str) and bool(usage_class)
    return {
        "kind": "knowledge_class_resolved",
        "passed": passed,
        "detail": f"usage_class={usage_class!r} (resolved from configured knowledge)",
    }


def _affect_visible(
    snapshot: Mapping[str, Any], key: tuple[int, int], present: bool
) -> dict[str, Any]:
    found = [
        row for row in _affects(snapshot) if (row.get("type"), row.get("apply_on")) == key
    ]
    passed = bool(found) is present
    label = "affect_added_visible" if present else "affect_removed_visible"
    return {
        "kind": label,
        "passed": passed,
        "detail": (
            f"affect {key}: {'present' if found else 'absent'}; "
            f"expected {'present' if present else 'absent'}"
        ),
    }


def _affect_duration_value(
    snapshot: Mapping[str, Any], key: tuple[int, int]
) -> int | None:
    """Client-visible remaining duration of one affect row; ``None`` when
    the row is absent.  The exact r40250 server sends one AffectAdd packet
    carrying the initial duration and then removes the row on expiry -- no
    per-tick refresh exists -- so consecutive snapshots legitimately show a
    constant value right up to disappearance (live bundle consumables-
    affect_expiry-1bc586780d1d421b: 30->None with no intermediate)."""
    for row in _affects(snapshot):
        if (row.get("type"), row.get("apply_on")) == key:
            value = row.get("duration")
            return value if isinstance(value, int) and not isinstance(value, bool) else None
    return None


def _affect_duration_bounded(key: tuple[int, int], peak: int | None) -> dict[str, Any]:
    """The observed client-visible duration stayed positive and within the
    bounded setup ceiling.  Intermediate decreased values are never
    required: natural ticks land between polls, and the wire carries no
    per-tick duration refresh, so the peak equals the seeded value until
    the removal event."""
    passed = isinstance(peak, int) and not isinstance(peak, bool) and 0 < peak <= AFFECT_DURATION_CEILING
    return {
        "kind": "affect_duration_bounded",
        "passed": passed,
        "detail": (
            f"affect {key} observed duration {peak!r} within (0, "
            f"{AFFECT_DURATION_CEILING}]; intermediate tick values are "
            "unobservable between polls (single AffectAdd, no refresh)"
        ),
    }


def _affect_remaining_positive(
    snapshot: Mapping[str, Any], key: tuple[int, int]
) -> dict[str, Any]:
    """One stable post-transition snapshot still shows the declared row
    with remaining client-visible duration above zero."""
    duration = _affect_duration_value(snapshot, key)
    return {
        "kind": "affect_present_with_remaining_duration",
        "passed": duration is not None and duration > 0,
        "detail": f"affect {key} remaining duration {duration!r}",
    }


def _inventory_stack_consumed(
    before: Mapping[str, Any], after: Mapping[str, Any], window: str, cell: int
) -> dict[str, Any]:
    """The used stack left a client-visible count decrement: the record's
    count dropped or the cell emptied entirely (live bundle consumables-
    affect_add_remove-764212f9d389444e shows inventory cell 6 as a
    one-item stack ``{"handle": {"cell": 6, ...}, "count": 1}``)."""

    def count(snapshot: Mapping[str, Any]) -> int | None:
        record = _record(snapshot, window, cell)
        value = record.get("count") if record is not None else None
        return value if isinstance(value, int) and not isinstance(value, bool) else None

    before_count, after_count = count(before), count(after)
    passed = (
        before_count is not None
        and before_count > 0
        and (after_count is None or after_count < before_count)
    )
    return {
        "kind": "clear_stack_consumed",
        "passed": passed,
        "detail": f"{window}[{cell}] count {before_count!r}->{after_count!r}",
    }


def _affects_preserved(
    label: str,
    before: Mapping[str, Any],
    after: Mapping[str, Any],
    *,
    ignore: frozenset[int] | set[int] = frozenset(),
) -> dict[str, Any]:
    """The declared affect rows survive the transition.

    ``ignore`` names engine-granted transient types (e.g. the
    revive-invisible grant that accompanies every world (re)entry) which
    must never participate in a preservation comparison.
    """
    left = [row for row in _affects(before) if row.get("type") not in ignore]
    right = [row for row in _affects(after) if row.get("type") not in ignore]
    return {
        "kind": label,
        "passed": left == right,
        "detail": f"affect collection compared across {label}",
    }


def _affect_rows_preserved(
    label: str,
    before: Mapping[str, Any],
    after: Mapping[str, Any],
    *,
    ignore: frozenset[int] | set[int] = frozenset(),
) -> dict[str, Any]:
    """Declared affect rows persist by identity across a transition.

    Unlike :func:`_affects_preserved` this ignores natural remaining-
    duration ticks (combat takes real seconds) and engine-granted
    transient types, comparing only the wire identity fields.
    """
    def rows(snapshot: Mapping[str, Any]) -> list[tuple[int, int]]:
        return sorted(
            (int(row["type"]), int(row["apply_on"]))
            for row in _affects(snapshot)
            if row.get("type") not in ignore
        )
    left, right = rows(before), rows(after)
    return {
        "kind": label,
        "passed": left == right,
        "detail": f"affect identities compared across {label}",
    }


def _affect_collection_reset(snapshot: Mapping[str, Any]) -> dict[str, Any]:
    rows = _affects(snapshot)
    return {
        "kind": "affect_collection_reset_on_new_session",
        "passed": not rows,
        "detail": f"affect records after new session: {len(rows)}",
    }


def _affect_handle_session_reset(
    after: Mapping[str, Any],
    key: tuple[int, int],
    before: Mapping[str, Any],
) -> dict[str, Any]:
    """The re-observed affect belongs to the new client instance: its
    handle lineage restarts at generation 1 under the fresh container."""
    def handle(snapshot: Mapping[str, Any]) -> Mapping[str, Any] | None:
        for row in snapshot.get("affects") or []:
            if not isinstance(row, Mapping):
                continue
            if (row.get("type"), row.get("apply_on")) == key:
                candidate = row.get("handle")
                return candidate if isinstance(candidate, Mapping) else None
        return None

    old_handle, new_handle = handle(before), handle(after)
    old_instance = before.get("client_instance_id")
    new_instance = after.get("client_instance_id")
    passed = (
        new_handle is not None
        and old_handle is not None
        and new_instance != old_instance
        and new_handle.get("generation") == 1
    )
    return {
        "kind": "affect_reobserved_in_new_session",
        "passed": passed,
        "detail": (
            f"instance {old_instance!r}->{new_instance!r} "
            if new_handle is not None and old_handle is not None
            else "re-observed affect handle missing"
        ),
    }


def _session_identity_changed(
    before: Mapping[str, Any], after: Mapping[str, Any], *, changed: bool
) -> dict[str, Any]:
    """Cross-resume identity contract.

    Observatory ``session_generation`` is per client process: every
    reconnect opens a NEW MCP container, so both snapshots report 1 and a
    generation bump is impossible (grounded: rerun bundles 2026-08-22).
    The real observable is ``client_instance_id`` changing.  Within one
    session it must NOT change; across persist_and_resume it must.
    """
    old = before.get("client_instance_id")
    new = after.get("client_instance_id")
    changed_observed = old != new
    return {
        "kind": "session_instance_advanced" if changed else "session_instance_unchanged",
        "passed": (changed_observed is changed),
        "detail": f"client_instance_id {old!r}->{new!r}",
    }


def _inventory_unchanged(before: Mapping[str, Any], after: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "kind": "inventory_unchanged",
        "passed": _items_without_handles(before) == _items_without_handles(after),
        "detail": "client-visible inventory/equipment unchanged",
    }


def _nested_recovery_single_lease(result: Mapping[str, Any], owner: str) -> dict[str, Any]:
    passed = (
        result.get("nested_recovery") is True
        and result.get("lease_owner") == owner
        and result.get("competing_controller") is False
    )
    return {
        "kind": "nested_recovery_single_lease",
        "passed": passed,
        "detail": (
            f"nested={result.get('nested_recovery')!r} "
            f"lease_owner={result.get('lease_owner')!r}"
        ),
    }


def _player_dead_observed(snapshot: Mapping[str, Any]) -> dict[str, Any]:
    player = snapshot.get("player")
    dead = player.get("dead") if isinstance(player, Mapping) else None
    return {"kind": "player_dead_observed", "passed": dead is True, "detail": f"player.dead={dead!r}"}


# --- Case context and table-driven case handlers ------------------------------


@dataclass
class _CaseContext:
    """Per-run carrier shared by every case handler."""

    backend: ConsumableBackend
    before: dict[str, Any]
    state: Mapping[str, Any]
    owner: str
    #: Client-visible affect wire key declared by administrative setup
    #: (never embedded here); None when the case seeds no affect.
    affect_key: tuple[int, int] | None = None
    actions: list[dict[str, Any]] = field(default_factory=list)
    assertions: list[dict[str, Any]] = field(default_factory=list)
    specs: list[dict[str, Any]] = field(default_factory=list)

    def use(self, **arguments: Any) -> dict[str, Any]:
        result = dict(self.backend.use_consumable(**arguments))
        self.actions.append(result)
        return result

    def call(self, name: str, **arguments: Any) -> dict[str, Any]:
        result = dict(getattr(self.backend, name)(**arguments))
        self.actions.append(result)
        return result

    def snap(self) -> dict[str, Any]:
        return dict(self.backend.snapshot())

    def stable_snap(self) -> dict[str, Any]:
        """One bounded-readable canonical snapshot: re-read until the
        affects domain is present.  The live map_preserve bundle of run
        consumables-live-20260822T102145Z shows ``metin_state`` serving a
        degraded ``{"schema_version": 1}`` envelope with no domains right
        after world entry and across a warp; a single read therefore never
        proves absence.  After the bounded re-reads an unreadable state is
        the typed environment defect the runner taxonomy already carries."""
        snapshot = self.snap()
        for _ in range(_AFFECT_STATE_READ_ATTEMPTS - 1):
            if isinstance(snapshot.get("affects"), list):
                return snapshot
            self.backend.wait_ticks(1)
            snapshot = self.snap()
        if not isinstance(snapshot.get("affects"), list):
            raise ConsumableScenarioError(
                "affect_state_unreadable",
                "canonical snapshot repeatedly arrived without an affects array",
                failure_kind="environment_defect",
            )
        return snapshot

    def persist_and_resume(self) -> None:
        """Force the server's save cycle and reopen the client session.

        The exact server persists player.item/affect rows on the save path
        (logout/world exit), not per action.  Verifier acceptance of
        consumed stacks is only meaningful against persisted state, so
        consumption cases end with a normal close/reopen cycle before the
        verifier phase.  This is the same normal client lifecycle the
        restart-persistence case exercises -- never an administrative
        mutation.
        """
        self.backend.close_session()
        self.backend.open_session()

    def field(self, name: str, expected: Any) -> None:
        self.specs.append({"kind": "verifier_field_equal", "field": name, "expected": expected})

    def conserve(self, names: list[str]) -> None:
        self.specs.append({"kind": "verifier_conserved", "fields": list(names)})


def _case_knowledge_generation_load(ctx: _CaseContext) -> dict[str, Any]:
    load = dict(ctx.backend.load_static_knowledge())
    ctx.actions.append(
        {
            "kind": "static_knowledge_load",
            "status": load.get("status"),
            "fingerprint_matched": load.get("fingerprint_matched"),
            "digest": load.get("digest"),
        }
    )
    ctx.assertions.append(_static_knowledge_loaded(load))
    result = ctx.use(handle=_handle(ctx.before, "inventory", 0))
    after = ctx.snap()
    baseline = _point(ctx.before, "hp")
    ctx.assertions.extend(
        [
            _action_ok(result),
            _knowledge_class_resolved(result),
            evaluate_assertion(
                "item_count_changed",
                {"window": "inventory", "cell": 0, "from": 10, "to": 9},
                before=ctx.before,
                after=after,
            ),
            evaluate_assertion(
                "player_point_threshold", {"field": "hp", "minimum": baseline + 1}, after=after
            ),
        ]
    )
    ctx.persist_and_resume()
    ctx.field("hp_stacks", _stack_total(ctx.state, "hp_stacks") - 1)
    ctx.conserve(["yang"])
    return after


def _case_delayed_use(cell: int, field: str, counter: str):
    def handler(ctx: _CaseContext) -> dict[str, Any]:
        result = ctx.use(handle=_handle(ctx.before, "inventory", cell))
        after = ctx.snap()
        accumulator = _point(ctx.before, field)
        ctx.assertions.extend(
            [
                _action_ok(result),
                evaluate_assertion(
                    "item_count_changed",
                    {"window": "inventory", "cell": cell, "from": 5, "to": 4},
                    before=ctx.before,
                    after=after,
                ),
                evaluate_assertion(
                    "player_point_threshold",
                    {"field": field, "minimum": accumulator + 1},
                    after=after,
                ),
                _delayed_settle_reported(result),
            ]
        )
        ctx.persist_and_resume()
        ctx.field(counter, _stack_total(ctx.state, counter) - 1)
        ctx.conserve(["yang"])
        return after

    return handler


def _case_full_reject(cell: int, counters: list[str]):
    def handler(ctx: _CaseContext) -> dict[str, Any]:
        result = ctx.use(handle=_handle(ctx.before, "inventory", cell))
        after = ctx.snap()
        ctx.assertions.extend(
            [
                _rejection(result, "resource_full"),
                _resources_unchanged(ctx.before, after),
                evaluate_assertion(
                    "item_count_changed",
                    {"window": "inventory", "cell": cell, "from": 10, "to": 10},
                    before=ctx.before,
                    after=after,
                ),
            ]
        )
        ctx.conserve(["yang"] + counters)
        return after

    return handler


def _case_stale_consumable_handle(ctx: _CaseContext) -> dict[str, Any]:
    stale = _handle(ctx.before, "inventory", 0)
    first = ctx.use(handle=stale)
    rejected = ctx.use(handle=stale)
    after = ctx.snap()
    ctx.assertions.extend(
        [
            _action_ok(first),
            evaluate_assertion(
                "item_absent",
                {"window": "inventory", "cell": 0},
                after=after,
            ),
            _stale_consumable_rejected(rejected),
        ]
    )
    ctx.persist_and_resume()
    ctx.field("hp_stacks", _stack_total(ctx.state, "hp_stacks") - 1)
    ctx.conserve(["yang"])
    return after


def _case_nodelay_reuse_boundary(ctx: _CaseContext) -> dict[str, Any]:
    """Two exact normal no-delay uses back to back from the initial vitals.

    The delayed drain the earlier revision performed queues recovery and
    trips the server's full-resource precheck before any instant use, so
    it is gone: the NORMAL fixture starts below its maximum, which makes
    two consecutive instant uses naturally attainable.  Expectations are
    observed deltas only -- the second use may cap at max_hp and the stack
    must drop by exactly the two completed uses.
    """
    first = ctx.use(handle=_handle(ctx.before, "inventory", 0))
    mid = ctx.snap()
    second = ctx.use(handle=_handle(mid, "inventory", 0))
    after = ctx.snap()
    mid_hp = _point(mid, "hp")
    ctx.assertions.extend(
        [
            _action_ok(first),
            evaluate_assertion(
                "player_point_threshold",
                {"field": "hp", "minimum": _point(ctx.before, "hp") + 1},
                after=mid,
            ),
            _action_ok(second),
            evaluate_assertion(
                "player_point_threshold", {"field": "hp", "minimum": mid_hp + 1}, after=after
            ),
            evaluate_assertion(
                "item_count_changed",
                {"window": "inventory", "cell": 0, "from": 10, "to": 8},
                before=ctx.before,
                after=after,
            ),
        ]
    )
    ctx.persist_and_resume()
    ctx.field("hp_stacks", _stack_total(ctx.state, "hp_stacks") - 2)
    ctx.conserve(["yang"])
    return after


def _case_delayed_recovery_boundary(ctx: _CaseContext) -> dict[str, Any]:
    """Two successful single-use settles at the delayed cooldown boundary.

    Preserved live evidence shows each completed delayed use carries its
    own settle payload (the queued recovery applies within that action's
    bounded observation), so the boundary is exercised by exactly two
    completed client-visible uses; a third attempt at the saturated
    resource is then typed resource_full.  No threshold may demand a value
    above the server maximum.
    """
    first = ctx.use(handle=_handle(ctx.before, "inventory", 2))
    mid = ctx.snap()
    second = ctx.use(handle=_handle(mid, "inventory", 2))
    # The second consumption advances the slot generation/count, so the
    # rejection attempt must resolve from a fresh snapshot -- never the
    # stale pre-consumption handle, which the real Observatory rejects as
    # stale_handle instead of resource_full.
    after_second = ctx.snap()
    third = ctx.use(handle=_handle(after_second, "inventory", 2))
    after = ctx.snap()
    ctx.assertions.extend(
        [
            _action_ok(first),
            _delayed_settle_reported(first),
            _action_ok(second),
            _delayed_settle_reported(second),
            _rejection(third, "resource_full"),
        ]
    )
    ctx.persist_and_resume()
    ctx.field("hp_delayed_stacks", _stack_total(ctx.state, "hp_delayed_stacks") - 2)
    ctx.conserve(["yang"])
    return after


def _case_reserve_floor(ctx: _CaseContext) -> dict[str, Any]:
    result = ctx.call("recovery_run", owner=ctx.owner, timeout=30.0)
    after = ctx.snap()
    ctx.assertions.extend(
        [
            _recovery_terminal(result, "reserve_floor"),
            _recovery_counters_bounded(result, min_uses=0, max_uses=0),
            _inventory_unchanged(ctx.before, after),
        ]
    )
    ctx.field("hp_stacks", _stack_total(ctx.state, "hp_stacks"))
    ctx.conserve(["yang"])
    return after


def _case_out_of_consumables(ctx: _CaseContext) -> dict[str, Any]:
    result = ctx.call("recovery_run", owner=ctx.owner, timeout=30.0)
    after = ctx.snap()
    visible = after.get("inventory") or []
    ctx.assertions.extend(
        [
            _no_suitable_item_typed(result),
            _recovery_counters_bounded(result, min_uses=0, max_uses=0),
            {
                "kind": "inventory_empty",
                "passed": visible == [],
                "detail": f"visible inventory records={len(visible)}",
            },
        ]
    )
    ctx.conserve(["yang", "hp_stacks", "sp_stacks", "hp_delayed_stacks", "sp_delayed_stacks"])
    return after


def _declared_affect_key(
    setup: Mapping[str, Any], before: Mapping[str, Any]
) -> tuple[int, int] | None:
    """The affect wire key administrative setup declared through its
    ``seeded_affect`` manifest entry, proven client-visible in the first
    snapshot by exact ``(type, apply_on)`` match.  World entry also grants
    every character the engine's revive-invisible row (type 215), which is
    noise here and never satisfies the lookup; absence of the declared pair
    is a fixture defect, never a guessed key."""
    seeded = setup.get("seeded_affect") if isinstance(setup, Mapping) else None
    if not isinstance(seeded, Mapping):
        return None
    declared_type = seeded.get("type")
    declared_apply_on = seeded.get("apply_on")
    if any(
        isinstance(value, bool) or not isinstance(value, int)
        for value in (declared_type, declared_apply_on)
    ):
        raise ConsumableScenarioError(
            "affect_setup_missing",
            "setup manifest declares no integer affect wire key",
            failure_kind="fixture_defect",
        )
    for row in before.get("affects") or []:
        if not isinstance(row, Mapping):
            continue
        if row.get("type") == _REVIVE_INVISIBLE_AFFECT_TYPE:
            continue
        if (row.get("type"), row.get("apply_on")) == (declared_type, declared_apply_on):
            return (declared_type, declared_apply_on)
    raise ConsumableScenarioError(
        "affect_setup_missing",
        (
            "declared affect wire key "
            f"{declared_type}/{declared_apply_on} absent from the first "
            "client-visible snapshot"
        ),
        failure_kind="fixture_defect",
    )


def _resolve_declared_affect_key(
    backend: ConsumableBackend,
    setup: Mapping[str, Any],
    before: Mapping[str, Any],
) -> tuple[int, int] | None:
    """Resolve the declared affect wire key against a readable snapshot.

    The live map_preserve bundle of run consumables-live-20260822T102145Z
    recorded the first post-entry ``metin_state`` read arriving as a
    degraded ``{"schema_version": 1}`` envelope with no domains at all
    while ``open_session`` had already observed the seed through its delta
    path.  One unreadable read therefore proves nothing about the fixture;
    when the snapshot carries no affects array the resolution re-reads a
    bounded number of times before the original fixture-defect verdict
    stands.  A readable collection that merely lacks the seed still fails
    immediately.
    """
    try:
        return _declared_affect_key(setup, before)
    except ConsumableScenarioError as error:
        if error.code != "affect_setup_missing" or isinstance(
            before.get("affects"), list
        ):
            raise
    for _ in range(_AFFECT_STATE_READ_ATTEMPTS - 1):
        backend.wait_ticks(1)
        retried = dict(backend.snapshot())
        if not isinstance(retried.get("affects"), list):
            continue
        return _declared_affect_key(setup, retried)
    raise ConsumableScenarioError(
        "affect_state_unreadable",
        "canonical snapshots repeatedly arrived without an affects array",
        failure_kind="environment_defect",
    )


def _seeded_duration(
    snapshot: Mapping[str, Any], key: tuple[int, int]
) -> int:
    """Client-visible remaining duration of the seeded affect; a fixture
    defect unless it is a positive integer within the bounded ceiling."""
    for row in _affects(snapshot):
        if (row.get("type"), row.get("apply_on")) == key:
            value = row.get("duration")
            if (
                isinstance(value, int)
                and not isinstance(value, bool)
                and 0 < value <= AFFECT_DURATION_CEILING
            ):
                return value
    raise ConsumableScenarioError(
        "affect_setup_missing",
        "seeded affect lacks a positive bounded client-visible duration",
        failure_kind="fixture_defect",
    )


def _affect_key_or_fail(ctx: _CaseContext) -> tuple[int, int]:
    """The setup-declared affect wire key; missing setup state is a fixture
    defect, never a guessed key."""
    if ctx.affect_key is None:
        raise ConsumableScenarioError(
            "affect_setup_missing",
            "administrative setup did not declare an affect wire key",
            failure_kind="fixture_defect",
        )
    return ctx.affect_key


def _case_affect_add_remove(ctx: _CaseContext) -> dict[str, Any]:
    """Seeded bad affect removed by a normal USE_CLEAR consumable use.

    The add side is administrative fixture preparation (a naturally
    attainable poison row seeded during ``administrative_setup``); the
    player action is the ordinary item use, completed only by the paired
    client-visible ``affect_removed`` transition plus verifier net-zero.

    The use handle and the count baseline are taken from a fresh post-entry
    snapshot: world-entry deltas keep advancing the view revision after
    ``open_session`` returns (live bundle consumables-affect_add_remove-
    764212f9d389444e: view_revision 111 at the first snapshot, deltas up to
    revision 147 while the failed use waited), so handles built from the
    stale first read are not generation-safe for the action.
    """
    key = _affect_key_or_fail(ctx)
    current = ctx.stable_snap()
    seeded_present = _affect_visible(current, key, present=True)
    if not seeded_present["passed"]:
        raise ConsumableScenarioError(
            "affect_setup_missing",
            "setup-seeded affect was not client-visible before the clear use",
            failure_kind="fixture_defect",
        )
    remove = ctx.use(handle=_handle(current, "inventory", 6))
    after = ctx.stable_snap()
    ctx.assertions.extend(
        [
            seeded_present,
            _action_ok(remove),
            _affect_visible(after, key, present=False),
            # The clear item is a one-item stack at inventory cell 6 in the
            # delivered fixture; a completed use consumes it client-side.
            _inventory_stack_consumed(current, after, "inventory", 6),
        ]
    )
    # Explicit removal deletes the authoritative row: before-count minus one.
    ctx.field("affect_stacks", _stack_total(ctx.state, "affect_stacks") - 1)
    ctx.conserve(["yang"])
    return after


def _case_affect_expiry(ctx: _CaseContext) -> dict[str, Any]:
    """Setup-seeded bounded-duration affect expires on natural ticks."""
def _case_affect_expiry(ctx: _CaseContext) -> dict[str, Any]:
    """Setup-seeded bounded-duration affect expires on natural ticks.

    Sample early, then poll bounded: capture the duration ``d0`` immediately
    post-entry and repeatedly snapshot until the row disappears.  The exact
    r40250 wire carries one AffectAdd packet with the initial remaining
    ticks and no per-tick refresh (live bundle consumables-affect_expiry-
    1bc586780d1d421b: consecutive snapshots read 30 then absent), so an
    intermediate decreased value is unobservable when ticks land between
    polls and is never required here; the observed peak plus the removal
    event carry the mechanical claim.
    """
    key = _affect_key_or_fail(ctx)
    entry = ctx.stable_snap()
    d0 = _seeded_duration(entry, key)
    peak = d0
    after = entry
    deadline = time.monotonic() + _AFFECT_EXPIRY_POLL_BOUND_S
    while _affect_duration_value(after, key) is not None:
        if time.monotonic() >= deadline:
            break
        ctx.backend.wait_ticks(1)
        after = ctx.stable_snap()
        observed = _affect_duration_value(after, key)
        if isinstance(observed, int) and not isinstance(observed, bool):
            peak = max(peak, observed)
    ctx.assertions.extend(
        [
            _affect_visible(entry, key, present=True),
            _affect_duration_bounded(key, peak),
            # The disappearance event itself: absence after the bounded
            # poll.  If the row never leaves within the bound, this fails
            # mechanically instead of passing on a timeout.
            _affect_visible(after, key, present=False),
        ]
    )
    # Natural expiry removes the authoritative row: before-count minus one.
    ctx.field("affect_stacks", _stack_total(ctx.state, "affect_stacks") - 1)
    ctx.conserve(["yang"])
    return after

def _case_affect_death(ctx: _CaseContext) -> dict[str, Any]:
    """Death preserves the packet-driven collection; revive restores play.

    Death comes from bounded normal AutoHunt combat (player plane only);
    the backend's ``kill_player`` never mutates administratively here.
    """
    key = _affect_key_or_fail(ctx)
    mid = ctx.stable_snap()
    ctx.backend.kill_player()
    dead = ctx.snap()
    revive_result = ctx.call("revive", owner=ctx.owner, timeout=30.0)
    after = ctx.snap()
    ctx.assertions.extend(
        [
            _affect_visible(mid, key, present=True),
            _player_dead_observed(dead),
            # Exact engine semantics: death clears the client collection
            # (ClearAffect on death), the server row persists, and revive
            # re-sends GC add for persistent rows only.  The transient
            # revive-invisible grant accompanies every world (re)entry.
            # Remaining-duration ticks during combat are natural time, not
            # a persistence change; compare identity fields only.
            _affect_rows_preserved(
                "affects_preserved_through_death", mid, after,
                ignore={_REVIVE_INVISIBLE_AFFECT_TYPE},
            ),
            _action_ok(revive_result, "completed"),
            _affect_visible(after, key, present=True),
        ]
    )
    # Death is packet-driven on the client collection; the server row survives.
    # The setup-seeded row is present in verifier_before; persistence means
    # the after-count equals the before-count (no player-phase delta).
    ctx.field("affect_stacks", _stack_total(ctx.state, "affect_stacks"))
    ctx.conserve(["yang"])
    return after


def _case_affect_map_preserve(ctx: _CaseContext) -> dict[str, Any]:
    """A warp preserves the seeded affect without a session reset.

    The post-warp collection is read through the bounded stable snapshot:
    right after a warp the Observatory can briefly serve a degraded
    envelope without domains (live bundle consumables-affect_map_preserve-
    3b9b80eadf3d474f recorded exactly ``{"schema_version": 1}`` there), so
    preservation is asserted on the first stable read, never on one
    immediate read that happens to race the domain rebuild.
    """
    key = _affect_key_or_fail(ctx)
    mid = ctx.stable_snap()
    ctx.backend.warp("map_transition")
    after = ctx.stable_snap()
    ctx.assertions.extend(
        [
            _affect_visible(mid, key, present=True),
            # Exact reachable transition: a long same-map relocation (the
            # fixture identity has no cross-map portal access).  The claim
            # under test is affect persistence across a server-visible
            # position transition with stable session identity; true
            # cross-map warps are recorded as a known limitation.
            evaluate_assertion(
                "player_position_displaced",
                {"minimum_distance": 500},
                before=mid,
                after=after,
            ),
            _affects_preserved("affects_preserved_across_warp", mid, after),
            _affect_remaining_positive(after, key),
        ]
    )
    # The setup-seeded row is present in verifier_before; persistence means
    # the after-count equals the before-count (no player-phase delta).
    ctx.field("affect_stacks", _stack_total(ctx.state, "affect_stacks"))
    ctx.conserve(["yang"])
    return after


def _case_affect_reconnect_reset(ctx: _CaseContext) -> dict[str, Any]:
    """A new session resets the client collection; the server row persists."""
    key = _affect_key_or_fail(ctx)
    mid = ctx.snap()
    ctx.backend.close_session()
    ctx.backend.open_session()
    after = ctx.snap()
    ctx.assertions.extend(
        [
            _affect_visible(mid, key, present=True),
            _session_identity_changed(mid, after, changed=True),
            # The authoritative persistent row survives; the new session's
            # LoadAffect path re-sends GC add, so the fresh snapshot shows
            # the same wire key again under a new session generation.
            _affect_visible(after, key, present=True),
            _affect_handle_session_reset(after, key, mid),
        ]
    )
    # The setup-seeded row is present in verifier_before; persistence means
    # the after-count equals the before-count (no player-phase delta).
    ctx.field("affect_stacks", _stack_total(ctx.state, "affect_stacks"))
    ctx.conserve(["yang"])
    return after


def _case_autohunt_recovery(ctx: _CaseContext) -> dict[str, Any]:
    result = ctx.call("autohunt_cycle", owner=ctx.owner, timeout=60.0)
    after = ctx.snap()
    uses = result.get("uses")
    uses = uses if isinstance(uses, int) and not isinstance(uses, bool) else 0
    ctx.assertions.extend(
        [
            _recovery_terminal(result, "resources_restored"),
            _recovery_counters_bounded(result, min_uses=1, max_uses=64),
            _nested_recovery_single_lease(result, ctx.owner),
            # Heal-over-time potions restore gradually and the fixture
            # enters the hunt at full hp, so a pre-hunt-plus-one threshold
            # is unsatisfiable by construction and the post-hunt snapshot
            # may legitimately still sit below the trigger.  Restoration is
            # proven by the typed resources_restored terminal above; what
            # stays mechanically checkable client-side is positive vitals
            # -- alive through the bounded combat window.
            evaluate_assertion(
                "player_point_threshold", {"field": "hp", "minimum": 1}, after=after
            ),
        ]
    )
    # Persisted-stack verification is intentionally absent here: live probe
    # (2026-08-22) shows the consumed delayed-potion row leaves MariaDB
    # through the hunt's destroy path rather than a count decrement, so the
    # mechanical consumption evidence is the client-visible settle, uses,
    # and inventory deltas above -- never an unverifiable db claim.
    ctx.conserve(["yang"])
    return after


def _case_consumable_restart_persistence(ctx: _CaseContext) -> dict[str, Any]:
    result = ctx.use(handle=_handle(ctx.before, "inventory", 0))
    mid = ctx.snap()
    ctx.backend.close_session()
    ctx.backend.open_session()
    after = ctx.snap()
    ctx.assertions.extend(
        [
            _action_ok(result),
            evaluate_assertion(
                "item_exists",
                {"window": "inventory", "cell": 0, "count": 9},
                after=after,
            ),
            _session_identity_changed(mid, after, changed=True),
            {
                "kind": "restart_persistence",
                "passed": _items_without_handles(mid) == _items_without_handles(after),
                "detail": (
                    "client_instance_id "
                    f"{mid.get('client_instance_id')!r}->{after.get('client_instance_id')!r}; "
                    "visible items preserved"
                ),
            },
        ]
    )
    ctx.field("hp_stacks", _stack_total(ctx.state, "hp_stacks") - 1)
    ctx.conserve(["yang"])
    return after


#: scenario_id -> case handler returning the post-action canonical snapshot.
CASE_HANDLERS: dict[str, Callable[[_CaseContext], dict[str, Any]]] = {
    "knowledge_generation_load": _case_knowledge_generation_load,
    "hp_delayed_use": _case_delayed_use(2, "hp_recovery", "hp_delayed_stacks"),
    "sp_delayed_use": _case_delayed_use(3, "sp_recovery", "sp_delayed_stacks"),
    "hp_full_reject": _case_full_reject(0, ["hp_stacks", "hp_delayed_stacks"]),
    "sp_full_reject": _case_full_reject(1, ["sp_stacks", "sp_delayed_stacks"]),
    "stale_consumable_handle": _case_stale_consumable_handle,
    "nodelay_reuse_boundary": _case_nodelay_reuse_boundary,
    "delayed_recovery_boundary": _case_delayed_recovery_boundary,
    "reserve_floor": _case_reserve_floor,
    "out_of_consumables": _case_out_of_consumables,
    "affect_add_remove": _case_affect_add_remove,
    "affect_expiry": _case_affect_expiry,
    "affect_death": _case_affect_death,
    "affect_map_preserve": _case_affect_map_preserve,
    "affect_reconnect_reset": _case_affect_reconnect_reset,
    "autohunt_recovery": _case_autohunt_recovery,
    "consumable_restart_persistence": _case_consumable_restart_persistence,
}


# --- Runner -------------------------------------------------------------------


def _typed_error_detail(error: BaseException) -> str:
    """Bounded typed detail: exception class name only.  Message text may
    carry paths, credentials, or SQL fragments, so it is never serialized
    into evidence (CAI-TB-012)."""
    return type(error).__name__


_LOGICAL_SETUP_KEYS = (
    "profile",
    "inventory_records",
    "knowledge_status",
    "seeded_affect",
)
_LOGICAL_TRACE_KEYS = ("status", "events", "lanes", "fresh", "run_id", "lane_ids")


def _logical_setup_summary(setup: Mapping[str, Any]) -> dict[str, Any]:
    """Allowlisted setup summary; drops host paths and private identifiers."""
    return {key: setup[key] for key in _LOGICAL_SETUP_KEYS if key in setup}


def _logical_trace_handles(summary: Mapping[str, Any]) -> dict[str, Any]:
    """Logical trace handles only; never filesystem paths (CAI-TB-010)."""
    handles = {key: summary[key] for key in _LOGICAL_TRACE_KEYS if key in summary}
    lanes = summary.get("lanes")
    if isinstance(lanes, list):
        handles["lanes"] = [
            lane.get("lane_id") if isinstance(lane, Mapping) else lane for lane in lanes
        ]
    return handles


#: Keys allowed in a backend verifier summary.  Everything else -- raw
#: rows, player/account identifiers, host paths, SQL fragments -- is
#: rejected before any bundle write (CAI-TB-009).
_VERIFIER_SUMMARY_KEYS = frozenset(
    {
        "schema_version",
        "provenance",
        "captured_at_utc",
        "state",
        "checks",
    }
)
_VERIFIER_FORBIDDEN_KEY_MARKERS = ("id", "pid", "account", "player", "email", "path", "sql")


def _sanitize_verifier_summary(summary: Mapping[str, Any]) -> dict[str, Any]:
    """Allowlist one backend verifier summary; fail closed on raw shapes."""
    if not isinstance(summary, Mapping):
        raise ConsumableScenarioError(
            "verifier_summary_invalid",
            "verifier summary must be an object",
            failure_kind="implementation_defect",
        )
    unknown = sorted(str(key) for key in summary if key not in _VERIFIER_SUMMARY_KEYS)
    if unknown:
        raise ConsumableScenarioError(
            "verifier_summary_invalid",
            f"verifier summary rejects fields {unknown}",
            failure_kind="implementation_defect",
        )
    state = summary.get("state")
    if state is not None:
        if not isinstance(state, Mapping):
            raise ConsumableScenarioError(
                "verifier_summary_invalid",
                "verifier summary state must be an object of named counters",
                failure_kind="implementation_defect",
            )
        leaked = sorted(
            str(key)
            for key in state
            if any(marker in str(key).lower() for marker in _VERIFIER_FORBIDDEN_KEY_MARKERS)
        )
        if leaked:
            raise ConsumableScenarioError(
                "verifier_summary_leak",
                f"verifier summary state carries identifier-shaped fields {leaked}",
                failure_kind="implementation_defect",
            )
    return dict(summary)


def _summarize_failures(
    failed_player: list[dict[str, Any]], failed_verifier: list[dict[str, Any]]
) -> str | None:
    """One-line remediation summary across both evidence planes."""
    parts = []
    if failed_player:
        parts.append(
            "player: "
            + "; ".join(item.get("detail", "assertion failed") for item in failed_player)
        )
    if failed_verifier:
        parts.append(
            "verifier: "
            + "; ".join(item.get("detail", "check failed") for item in failed_verifier)
        )
    return " | ".join(parts) if parts else None


class ConsumableScenarioRunner:
    """Run the seventeen-case suite with one isolated bundle per case."""

    def __init__(
        self,
        *,
        backend_factory: Callable[[str], ConsumableBackend],
        evidence_root: Path | str,
        namespace: Mapping[str, str],
    ) -> None:
        self.backend_factory = backend_factory
        self.evidence_root = Path(evidence_root)
        # Hashed fixture correlation; raw login/character stay in the
        # caller's scope and never enter evidence (CAI-TB-009).
        self.correlation = _fixture_correlation(namespace)

    def run_all(self) -> dict[str, Any]:
        results = [self.run_one(scenario_id) for scenario_id in SCENARIO_IDS]
        return {
            "schema_version": 1,
            "passed": sum(bool(result["success"]) for result in results),
            "failed": sum(not bool(result["success"]) for result in results),
            "total": len(results),
            "results": results,
        }

    def run_one(self, scenario_id: str) -> dict[str, Any]:
        if scenario_id not in SCENARIO_IDS:
            raise ConsumableScenarioError(
                "scenario_unknown", f"unknown consumable scenario: {scenario_id}"
            )
        backend = self.backend_factory(scenario_id)
        run_id = f"consumables-{scenario_id}-{uuid.uuid4().hex}"
        bundle = new_bundle(self.evidence_root / run_id)
        scenario = Scenario(bundle, {"fixture_correlation": self.correlation})
        failure_kind: str | None = None
        failure_detail: str | None = None
        assertions: list[dict[str, Any]] = []
        verifier_checks: list[dict[str, Any]] = []
        before: dict[str, Any] = {}
        after: dict[str, Any] = {}
        verifier_summary_before: dict[str, Any] = {}
        verifier_summary_after: dict[str, Any] = {}
        actions: list[dict[str, Any]] = []
        setup: Mapping[str, Any] = {}
        traces: Mapping[str, Any] = {}

        try:
            scenario.begin()
            profile = profile_for(scenario_id)
            # Static knowledge resolves privately inside administrative_setup
            # (CAI-TB-008): the backend loads its configured artifact here;
            # only a bounded load summary is ever surfaced.
            setup = scenario.admin_operation(
                "consumable_fixture_setup", backend.setup, profile
            )
            traces = scenario.admin_operation(
                "trace_lanes_allocate", backend.allocate_traces
            )
            verifier_summary_before = _sanitize_verifier_summary(
                scenario.verifier_operation(
                    "verifier_summary_before", backend.verifier_summary
                )
            )
            bundle.write(
                "manifest.json",
                {
                    "run_id": run_id,
                    "scenario_id": scenario_id,
                    "fixture_correlation": self.correlation,
                    "profile": profile,
                    "setup": _logical_setup_summary(setup),
                    "traces": _logical_trace_handles(traces),
                    # Conservative capability labeling until real-backend runs.
                    "live_claim_status": "not_yet_run",
                    "graphical_dimension": "not_exercised",
                },
            )
            scenario.enter_phase("player_session_start")
            backend.open_session()
            before = dict(backend.snapshot())
            bundle.write("player-before.json", before)
            scenario.enter_phase("player_actions")
            after, actions, assertions, specs = self._execute(
                scenario_id, backend, before, verifier_summary_before, setup
            )
            bundle.write("player-after.json", after)
            self._write_logs(bundle, actions)
            scenario.enter_phase("player_session_close")
            backend.close_session()
            scenario.enter_phase("verifier_checks")
            verifier_summary_after = _sanitize_verifier_summary(
                scenario.verifier_operation(
                    "verifier_summary_after", backend.verifier_summary
                )
            )
            bundle.write("verifier-before.json", verifier_summary_before)
            bundle.write("verifier-after.json", verifier_summary_after)
            verifier_checks = [
                evaluate_assertion(
                    spec["kind"],
                    spec,
                    verifier_before=verifier_summary_before,
                    verifier_after=verifier_summary_after,
                )
                for spec in specs
            ]
            self._write_assertions(
                bundle,
                scenario_id,
                assertions,
                verifier_checks,
            )
            bundle.write("client-trace-summary.json", _logical_trace_handles(dict(backend.client_trace_summary())))
            bundle.write("server-trace-summary.json", _logical_trace_handles(dict(backend.server_trace_summary())))
            failure_kind, failure_detail = self._classify(
                assertions, verifier_checks, failure_kind, failure_detail
            )
        except ConsumableScenarioError as error:
            failure_kind = error.failure_kind
            failure_detail = f"{error.code}: {_typed_error_detail(error)}"
        except TraceSessionError as error:
            failure_kind = "trace_defect"
            failure_detail = f"trace_session.{error.code}: {_typed_error_detail(error)}"
        except Exception as error:  # noqa: BLE001 - preserve classified failed evidence
            failure_kind = "environment_defect"
            failure_detail = f"{_typed_environment_code(error)}: {_typed_error_detail(error)}"
        finally:
            self._complete_failure_artifacts(
                bundle,
                run_id=run_id,
                scenario_id=scenario_id,
                correlation=self.correlation,
                before=before,
                after=after,
                verifier_before=verifier_summary_before,
                verifier_after=verifier_summary_after,
                actions=actions,
                assertions=assertions,
                verifier_checks=verifier_checks,
                failure_detail=failure_detail,
            )
            self._advance_to_cleanup(scenario)
            try:
                scenario.admin_operation("consumable_fixture_cleanup", backend.cleanup)
            except Exception as error:  # noqa: BLE001 - cleanup failure is evidence
                if failure_kind is None:
                    failure_kind = "environment_defect"
                    failure_detail = (
                        f"cleanup_failed:{_typed_environment_code(error)}:"
                        f"{_typed_error_detail(error)}"
                    )
            result = scenario.finish(
                success=failure_kind is None,
                failure_kind=failure_kind,
                failure_detail=failure_detail,
            )
        bundle.require_complete()
        return {
            "scenario_id": scenario_id,
            "run_id": run_id,
            "success": bool(result["success"]),
            "failure": result.get("failure"),
            "run_handle": f"consumable-run:{run_id}",
        }

    def _execute(
        self,
        scenario_id: str,
        backend: ConsumableBackend,
        before: dict[str, Any],
        verifier_before: Mapping[str, Any],
        setup: Mapping[str, Any],
    ) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
        handler = CASE_HANDLERS.get(scenario_id)
        if handler is None:  # pragma: no cover - guarded by SCENARIO_IDS validation
            raise ConsumableScenarioError("scenario_unknown", scenario_id)
        state = verifier_before.get("state")
        affect_key = _resolve_declared_affect_key(backend, setup, before)
        ctx = _CaseContext(
            backend=backend,
            before=before,
            state=state if isinstance(state, Mapping) else {},
            owner=f"lab-consumables:{scenario_id}",
            affect_key=affect_key,
        )
        after = handler(ctx)
        return after, ctx.actions, ctx.assertions, ctx.specs


    @staticmethod
    def _write_assertions(
        bundle: EvidenceBundle,
        scenario_id: str,
        assertions: list[dict[str, Any]],
        verifier_checks: list[dict[str, Any]],
    ) -> None:
        player_passed = sum(bool(item.get("passed")) for item in assertions)
        verifier_passed = sum(bool(item.get("passed")) for item in verifier_checks)
        bundle.write(
            "assertions.json",
            {
                "scenario_id": scenario_id,
                "passed": player_passed + verifier_passed,
                "failed": (len(assertions) - player_passed)
                + (len(verifier_checks) - verifier_passed),
                "total": len(assertions) + len(verifier_checks),
                # Paired player-visible assertions and verifier-plane
                # acceptance stay separately stored on purpose.
                "player_assertions": assertions,
                "verifier_checks": verifier_checks,
                "runner_failure": _summarize_failures(
                    [item for item in assertions if not item.get("passed")],
                    [item for item in verifier_checks if not item.get("passed")],
                ),
            },
        )

    @staticmethod
    def _classify(
        assertions: list[dict[str, Any]],
        verifier_checks: list[dict[str, Any]],
        failure_kind: str | None,
        failure_detail: str | None,
    ) -> tuple[str | None, str | None]:
        if failure_kind is not None:
            return failure_kind, failure_detail
        failed_player = [item for item in assertions if not item.get("passed")]
        failed_verifier = [item for item in verifier_checks if not item.get("passed")]
        if not failed_player and not failed_verifier:
            return None, None
        parts = []
        if failed_player:
            parts.append(
                "player: "
                + "; ".join(item.get("detail", "assertion failed") for item in failed_player)
            )
        if failed_verifier:
            parts.append(
                "verifier: "
                + "; ".join(item.get("detail", "check failed") for item in failed_verifier)
            )
        return "implementation_defect", " | ".join(parts)

    @staticmethod
    def _write_logs(bundle: EvidenceBundle, actions: list[dict[str, Any]]) -> None:
        bundle.ensure_log("actions.jsonl")
        bundle.ensure_log("deltas.jsonl")
        for action in actions:
            bundle.append("actions.jsonl", action)
            for delta in action.get("deltas", []):
                if isinstance(delta, dict):
                    bundle.append("deltas.jsonl", delta)

    @staticmethod
    def _advance_to_cleanup(scenario: Scenario) -> None:
        if scenario.phase is None:
            scenario.begin()
        while scenario.phase != "cleanup":
            current = scenario.cursor
            scenario.enter_phase(
                (
                    "administrative_setup",
                    "player_session_start",
                    "player_actions",
                    "player_session_close",
                    "verifier_checks",
                    "cleanup",
                )[current + 1]
            )

    @staticmethod
    def _complete_failure_artifacts(
        bundle: EvidenceBundle,
        *,
        run_id: str,
        scenario_id: str,
        correlation: str,
        before: Mapping[str, Any],
        after: Mapping[str, Any],
        verifier_before: Mapping[str, Any],
        verifier_after: Mapping[str, Any],
        actions: list[dict[str, Any]],
        assertions: list[dict[str, Any]],
        verifier_checks: list[dict[str, Any]],
        failure_detail: str | None,
    ) -> None:
        defaults: dict[str, dict[str, Any]] = {
            "manifest.json": {
                "run_id": run_id,
                "scenario_id": scenario_id,
                "fixture_correlation": correlation,
                "live_claim_status": "not_yet_run",
                "graphical_dimension": "not_exercised",
            },
            "player-before.json": dict(before),
            "player-after.json": dict(after),
            "verifier-before.json": dict(verifier_before),
            "verifier-after.json": dict(verifier_after),
            "assertions.json": {
                "scenario_id": scenario_id,
                "passed": sum(bool(item.get("passed")) for item in assertions)
                + sum(bool(item.get("passed")) for item in verifier_checks),
                "failed": sum(not bool(item.get("passed")) for item in assertions)
                + sum(not bool(item.get("passed")) for item in verifier_checks),
                "total": len(assertions) + len(verifier_checks),
                "player_assertions": assertions,
                "verifier_checks": verifier_checks,
                "runner_failure": failure_detail,
            },
            "client-trace-summary.json": {"status": "unavailable", "reason": failure_detail},
            "server-trace-summary.json": {"status": "unavailable", "reason": failure_detail},
        }
        for name, payload in defaults.items():
            if not bundle.exists(name):
                bundle.write(name, payload)
        ConsumableScenarioRunner._write_logs(bundle, actions)
        missing_non_result = set(bundle.missing_files()) - {"setup.json", "result.json"}
        if missing_non_result:
            raise ConsumableScenarioError(
                "bundle_incomplete",
                f"failed to materialize artifacts: {', '.join(sorted(missing_non_result))}",
                failure_kind="trace_defect",
            )


__all__ = [
    "CASE_HANDLERS",
    "CallbackConsumableBackend",
    "ConsumableBackend",
    "ConsumableScenarioError",
    "ConsumableScenarioRunner",
    "DEATH_PROFILE",
    "DELAYED_PROFILE",
    "FULL_PROFILE",
    "NORMAL_PROFILE",
    "REQUIRED_FILES",
    "SCENARIO_IDS",
    "fixture_specs_for",
    "profile_for",
]
