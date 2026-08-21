#!/usr/bin/env python3
"""Deterministic inventory/equipment scenarios over a Development Lab backend.

The runner owns phase ordering, immutable evidence, mechanical assertions, and
failure classification.  The injected backend owns environment-specific
fixture and client lifecycle operations; no privileged operation is exposed to
the player session.
"""

from __future__ import annotations

import copy
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol

from evidence import EvidenceBundle, REQUIRED_FILES, new_bundle
from scenario import Scenario, evaluate_assertion

SCENARIO_IDS = (
    "inventory_snapshot_completeness",
    "inventory_move",
    "inventory_equip",
    "inventory_unequip",
    "inventory_split_stack",
    "inventory_merge_stack",
    "inventory_reject_incompatible_merge",
    "inventory_full",
    "inventory_stale_handle",
    "inventory_identical_ambiguity",
    "inventory_session_persistence",
)

NORMAL_PROFILE = "inventory_standard"
FULL_PROFILE = "inventory_full"

def fixture_specs_for(scenario_id: str) -> list[dict[str, Any]]:
    """Return the exact naturally attainable seed records for one case."""
    if scenario_id not in SCENARIO_IDS:
        raise InventoryScenarioError("scenario_unknown", f"unknown inventory scenario: {scenario_id}")
    specs = [
        {"window": "inventory", "cell": 0, "vnum": 27001, "count": 10},
        {"window": "inventory", "cell": 1, "vnum": 27001, "count": 5},
        {"window": "inventory", "cell": 2, "vnum": 27002, "count": 5},
        {"window": "inventory", "cell": 30, "vnum": 27003, "count": 1},
        {"window": "inventory", "cell": 31, "vnum": 27003, "count": 1},
        {
            "window": "inventory",
            "cell": 40,
            "vnum": 10,
            "count": 1,
            "sockets": [11, 0, 3],
            "attributes": [{"type": 1, "value": 5}, {"type": 2, "value": -6}],
        },
    ]
    if scenario_id == "inventory_equip":
        specs.append({"window": "inventory", "cell": 20, "vnum": 10, "count": 1})
    else:
        specs.append({"window": "equipment", "cell": 4, "vnum": 10, "count": 1})
    return specs



class InventoryScenarioError(RuntimeError):
    """Stable runner failure carrying its remediation layer."""

    def __init__(self, code: str, message: str, *, failure_kind: str = "implementation_defect"):
        super().__init__(message)
        self.code = code
        self.failure_kind = failure_kind


class InventoryBackend(Protocol):
    """Host-bound Lab operations required by the deterministic runner."""

    def setup(self, profile: str) -> Mapping[str, Any]: ...

    def open_session(self) -> Mapping[str, Any]: ...

    def close_session(self) -> Mapping[str, Any]: ...

    def snapshot(self) -> Mapping[str, Any]: ...

    def item_action(self, operation: str, **arguments: Any) -> Mapping[str, Any]: ...

    def verifier_snapshot(self) -> Mapping[str, Any]: ...

    def client_trace_summary(self) -> Mapping[str, Any]: ...

    def server_trace_summary(self) -> Mapping[str, Any]: ...

    def cleanup(self) -> Mapping[str, Any]: ...


@dataclass
class CallbackInventoryBackend:
    """Concrete adapter for a Lab controller and MCP session callables."""

    setup_call: Callable[[str], Mapping[str, Any]]
    open_call: Callable[[], Mapping[str, Any]]
    close_call: Callable[[], Mapping[str, Any]]
    snapshot_call: Callable[[], Mapping[str, Any]]
    action_call: Callable[..., Mapping[str, Any]]
    verifier_call: Callable[[], Mapping[str, Any]]
    client_trace_call: Callable[[], Mapping[str, Any]]
    server_trace_call: Callable[[], Mapping[str, Any]]
    cleanup_call: Callable[[], Mapping[str, Any]]

    def setup(self, profile: str) -> Mapping[str, Any]:
        return self.setup_call(profile)

    def open_session(self) -> Mapping[str, Any]:
        return self.open_call()

    def close_session(self) -> Mapping[str, Any]:
        return self.close_call()

    def snapshot(self) -> Mapping[str, Any]:
        return self.snapshot_call()

    def item_action(self, operation: str, **arguments: Any) -> Mapping[str, Any]:
        return self.action_call(operation=operation, **arguments)

    def verifier_snapshot(self) -> Mapping[str, Any]:
        return self.verifier_call()

    def client_trace_summary(self) -> Mapping[str, Any]:
        return self.client_trace_call()

    def server_trace_summary(self) -> Mapping[str, Any]:
        return self.server_trace_call()

    def cleanup(self) -> Mapping[str, Any]:
        return self.cleanup_call()


def _record(snapshot: Mapping[str, Any], window: str, cell: int) -> Mapping[str, Any] | None:
    records = snapshot.get(window)
    if not isinstance(records, list):
        return None
    for candidate in records:
        if not isinstance(candidate, Mapping):
            continue
        handle = candidate.get("handle")
        if isinstance(handle, Mapping) and handle.get("window") == window and handle.get("cell") == cell:
            return candidate
    return None


def _handle(snapshot: Mapping[str, Any], window: str, cell: int) -> dict[str, Any]:
    record = _record(snapshot, window, cell)
    handle = record.get("handle") if record is not None else None
    if not isinstance(handle, Mapping):
        raise InventoryScenarioError(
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
            record = {key: copy.deepcopy(value) for key, value in raw.items() if key not in {"handle", "provenance"}}
            handle = raw.get("handle")
            if isinstance(handle, Mapping):
                record["cell"] = handle.get("cell")
            normalized.append(record)
        result[window] = sorted(normalized, key=lambda value: (value.get("cell", -1), value.get("vnum", -1)))
    return result


def _action_ok(result: Mapping[str, Any], expected_reason: str = "completed") -> dict[str, Any]:
    passed = bool(result.get("ok")) and result.get("terminal_reason") == expected_reason
    return {
        "kind": "action_terminal_reason",
        "passed": passed,
        "detail": f"ok={result.get('ok')!r} reason={result.get('terminal_reason')!r}; expected {expected_reason}",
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


class InventoryScenarioRunner:
    """Run the frozen eleven-case inventory suite with one isolated bundle each."""

    def __init__(
        self,
        *,
        backend_factory: Callable[[str], InventoryBackend],
        evidence_root: Path | str,
        namespace: Mapping[str, str],
    ) -> None:
        self.backend_factory = backend_factory
        self.evidence_root = Path(evidence_root)
        self.namespace = {
            "login": str(namespace.get("login", "?")),
            "character": str(namespace.get("character", "?")),
        }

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
            raise InventoryScenarioError("scenario_unknown", f"unknown inventory scenario: {scenario_id}")
        backend = self.backend_factory(scenario_id)
        run_id = f"inventory-{scenario_id}-{uuid.uuid4().hex}"
        bundle = new_bundle(self.evidence_root / run_id)
        scenario = Scenario(bundle, self.namespace)
        failure_kind: str | None = None
        failure_detail: str | None = None
        assertions: list[dict[str, Any]] = []
        before: dict[str, Any] = {}
        after: dict[str, Any] = {}
        verifier_before: dict[str, Any] = {}
        verifier_after: dict[str, Any] = {}
        actions: list[dict[str, Any]] = []
        setup: Mapping[str, Any] = {}

        try:
            scenario.begin()
            profile = FULL_PROFILE if scenario_id == "inventory_full" else NORMAL_PROFILE
            setup = scenario.admin_operation("inventory_fixture_setup", backend.setup, profile)
            verifier_before = dict(
                scenario.verifier_operation("verifier_snapshot_before", backend.verifier_snapshot)
            )
            bundle.write(
                "manifest.json",
                {
                    "run_id": run_id,
                    "scenario_id": scenario_id,
                    "fixture": dict(self.namespace),
                    "profile": profile,
                    "setup": dict(setup),
                },
            )
            scenario.enter_phase("player_session_start")
            backend.open_session()
            before = dict(backend.snapshot())
            bundle.write("player-before.json", before)
            scenario.enter_phase("player_actions")
            after, actions, assertions = self._execute(scenario_id, backend, before)
            bundle.write("player-after.json", after)
            self._write_logs(bundle, actions)
            scenario.enter_phase("player_session_close")
            backend.close_session()
            scenario.enter_phase("verifier_checks")
            verifier_after = dict(
                scenario.verifier_operation("verifier_snapshot_after", backend.verifier_snapshot)
            )
            bundle.write("verifier-before.json", verifier_before)
            bundle.write("verifier-after.json", verifier_after)
            passed = sum(bool(assertion.get("passed")) for assertion in assertions)
            bundle.write(
                "assertions.json",
                {
                    "scenario_id": scenario_id,
                    "passed": passed,
                    "failed": len(assertions) - passed,
                    "total": len(assertions),
                    "assertions": assertions,
                },
            )
            bundle.write("client-trace-summary.json", dict(backend.client_trace_summary()))
            bundle.write("server-trace-summary.json", dict(backend.server_trace_summary()))
            if passed != len(assertions):
                failure_kind = "implementation_defect"
                failure_detail = "; ".join(
                    assertion.get("detail", "assertion failed")
                    for assertion in assertions
                    if not assertion.get("passed")
                )
        except InventoryScenarioError as error:
            failure_kind = error.failure_kind
            failure_detail = f"{error.code}: {error}"
        except Exception as error:  # noqa: BLE001 - preserve classified failed evidence
            failure_kind = "environment_defect"
            failure_detail = f"{type(error).__name__}: {error}"
        finally:
            self._complete_failure_artifacts(
                bundle,
                run_id=run_id,
                scenario_id=scenario_id,
                before=before,
                after=after,
                verifier_before=verifier_before,
                verifier_after=verifier_after,
                actions=actions,
                assertions=assertions,
                failure_detail=failure_detail,
            )
            self._advance_to_cleanup(scenario)
            try:
                scenario.admin_operation("inventory_fixture_cleanup", backend.cleanup)
            except Exception as error:  # noqa: BLE001 - cleanup failure is evidence, not a silent pass
                if failure_kind is None:
                    failure_kind = "environment_defect"
                    failure_detail = f"cleanup failed: {type(error).__name__}: {error}"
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
            "bundle": str(bundle.run_dir),
        }

    def _execute(
        self,
        scenario_id: str,
        backend: InventoryBackend,
        before: dict[str, Any],
    ) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
        actions: list[dict[str, Any]] = []
        assertions: list[dict[str, Any]] = []

        def act(operation: str, **arguments: Any) -> dict[str, Any]:
            result = dict(backend.item_action(operation, **arguments))
            actions.append(result)
            return result

        if scenario_id == "inventory_snapshot_completeness":
            after = dict(backend.snapshot())
            assertions.append(evaluate_assertion("snapshot_complete", {}, after=after))
            return after, actions, assertions

        if scenario_id == "inventory_move":
            result = act("move", handle=_handle(before, "inventory", 2), destination={"window": "inventory", "cell": 10})
            after = dict(backend.snapshot())
            assertions.extend([
                _action_ok(result),
                evaluate_assertion("item_moved", {"window": "inventory", "source_cell": 2, "destination_cell": 10}, before=before, after=after),
            ])
            return after, actions, assertions

        if scenario_id == "inventory_equip":
            result = act("equip", handle=_handle(before, "inventory", 20), slot=4)
            after = dict(backend.snapshot())
            assertions.extend([
                _action_ok(result),
                evaluate_assertion("equipment_slot_changed", {"slot": 4}, before=before, after=after),
                evaluate_assertion("item_absent", {"window": "inventory", "cell": 20}, after=after),
            ])
            return after, actions, assertions

        if scenario_id == "inventory_unequip":
            result = act("unequip", handle=_handle(before, "equipment", 4), destination_cell=21)
            after = dict(backend.snapshot())
            assertions.extend([
                _action_ok(result),
                evaluate_assertion("equipment_slot_changed", {"slot": 4}, before=before, after=after),
                evaluate_assertion("item_exists", {"window": "inventory", "cell": 21, "vnum": 10}, after=after),
            ])
            return after, actions, assertions

        if scenario_id == "inventory_split_stack":
            result = act("split", handle=_handle(before, "inventory", 0), quantity=3, destination={"window": "inventory", "cell": 11})
            after = dict(backend.snapshot())
            assertions.extend([
                _action_ok(result),
                evaluate_assertion("item_count_changed", {"window": "inventory", "cell": 0, "from": 10, "to": 7}, before=before, after=after),
                evaluate_assertion("item_exists", {"window": "inventory", "cell": 11, "vnum": 27001, "count": 3}, after=after),
            ])
            return after, actions, assertions

        if scenario_id == "inventory_merge_stack":
            result = act("merge", handle=_handle(before, "inventory", 1), destination={"window": "inventory", "cell": 0})
            after = dict(backend.snapshot())
            assertions.extend([
                _action_ok(result),
                evaluate_assertion("item_count_changed", {"window": "inventory", "cell": 0, "from": 10, "to": 15}, before=before, after=after),
                evaluate_assertion("item_absent", {"window": "inventory", "cell": 1}, after=after),
            ])
            return after, actions, assertions

        if scenario_id == "inventory_reject_incompatible_merge":
            result = act("merge", handle=_handle(before, "inventory", 2), destination={"window": "inventory", "cell": 0})
            after = dict(backend.snapshot())
            assertions.extend([
                _rejection(result, "incompatible_stack"),
                {
                    "kind": "inventory_unchanged",
                    "passed": _items_without_handles(before) == _items_without_handles(after),
                    "detail": "client-visible inventory/equipment unchanged after rejected intent",
                },
            ])
            return after, actions, assertions

        if scenario_id == "inventory_full":
            result = act("unequip", handle=_handle(before, "equipment", 4))
            after = dict(backend.snapshot())
            assertions.extend([
                _rejection(result, "inventory_full"),
                {
                    "kind": "inventory_exactly_full",
                    "passed": len(after.get("inventory", [])) == 90,
                    "detail": f"visible inventory records={len(after.get('inventory', []))}",
                },
            ])
            return after, actions, assertions

        if scenario_id == "inventory_stale_handle":
            stale = _handle(before, "inventory", 2)
            first = act("move", handle=stale, destination={"window": "inventory", "cell": 10})
            rejected = act("move", handle=stale, destination={"window": "inventory", "cell": 12})
            after = dict(backend.snapshot())
            assertions.extend([
                _action_ok(first),
                {
                    "kind": "stale_handle_rejected",
                    "passed": rejected.get("ok") is False and rejected.get("accepted_intent") is False and rejected.get("terminal_reason") in {"item_lost", "item_replaced", "source_changed"},
                    "detail": f"reason={rejected.get('terminal_reason')!r} accepted={rejected.get('accepted_intent')!r}",
                },
            ])
            return after, actions, assertions

        if scenario_id == "inventory_identical_ambiguity":
            result = act("move", handle=_handle(before, "inventory", 30), destination={"window": "inventory", "cell": 32})
            after = dict(backend.snapshot())
            assertions.append({
                "kind": "identical_item_ambiguity",
                "passed": result.get("ok") is False and result.get("terminal_reason") == "ambiguous_item_identity",
                "detail": f"ok={result.get('ok')!r} reason={result.get('terminal_reason')!r}",
            })
            return after, actions, assertions

        if scenario_id == "inventory_session_persistence":
            result = act("move", handle=_handle(before, "inventory", 2), destination={"window": "inventory", "cell": 10})
            expected = dict(backend.snapshot())
            backend.close_session()
            backend.open_session()
            after = dict(backend.snapshot())
            assertions.extend([
                _action_ok(result),
                {
                    "kind": "clean_reentry_persistence",
                    "passed": _items_without_handles(expected) == _items_without_handles(after) and after.get("session_generation") != expected.get("session_generation"),
                    "detail": f"session_generation {expected.get('session_generation')!r}->{after.get('session_generation')!r}; visible items preserved",
                },
            ])
            return after, actions, assertions

        raise InventoryScenarioError("scenario_unknown", scenario_id)  # pragma: no cover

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
            scenario.enter_phase((
                "administrative_setup",
                "player_session_start",
                "player_actions",
                "player_session_close",
                "verifier_checks",
                "cleanup",
            )[current + 1])

    @staticmethod
    def _complete_failure_artifacts(
        bundle: EvidenceBundle,
        *,
        run_id: str,
        scenario_id: str,
        before: Mapping[str, Any],
        after: Mapping[str, Any],
        verifier_before: Mapping[str, Any],
        verifier_after: Mapping[str, Any],
        actions: list[dict[str, Any]],
        assertions: list[dict[str, Any]],
        failure_detail: str | None,
    ) -> None:
        defaults: dict[str, dict[str, Any]] = {
            "manifest.json": {"run_id": run_id, "scenario_id": scenario_id},
            "player-before.json": dict(before),
            "player-after.json": dict(after),
            "verifier-before.json": dict(verifier_before),
            "verifier-after.json": dict(verifier_after),
            "assertions.json": {
                "scenario_id": scenario_id,
                "passed": sum(bool(value.get("passed")) for value in assertions),
                "failed": sum(not bool(value.get("passed")) for value in assertions),
                "total": len(assertions),
                "assertions": assertions,
                "runner_failure": failure_detail,
            },
            "client-trace-summary.json": {"status": "unavailable", "reason": failure_detail},
            "server-trace-summary.json": {"status": "unavailable", "reason": failure_detail},
        }
        for name, payload in defaults.items():
            if not bundle.exists(name):
                bundle.write(name, payload)
        InventoryScenarioRunner._write_logs(bundle, actions)
        missing_non_result = set(bundle.missing_files()) - {"setup.json", "result.json"}
        if missing_non_result:
            raise InventoryScenarioError(
                "bundle_incomplete",
                f"failed to materialize artifacts: {', '.join(sorted(missing_non_result))}",
                failure_kind="trace_defect",
            )


__all__ = [
    "CallbackInventoryBackend",
    "fixture_specs_for",
    "FULL_PROFILE",
    "InventoryBackend",
    "InventoryScenarioError",
    "InventoryScenarioRunner",
    "NORMAL_PROFILE",
    "REQUIRED_FILES",
    "SCENARIO_IDS",
]
