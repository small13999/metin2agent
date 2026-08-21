"""Generation-safe semantic inventory and equipment actions.

This layer consumes canonical Observatory snapshots and emits only the private
native ``move_item`` intention. It never constructs packet fields, reads a
verifier, or invents an item identity.
"""

from __future__ import annotations

import contextlib
import time
import uuid
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Protocol

try:
    from .observatory import ITEM_FAILURE_REASONS, ObservationError, Observatory
except ImportError:
    from observatory import ITEM_FAILURE_REASONS, ObservationError, Observatory

STACK_MAX = 200
INVENTORY_CELLS = 90
EQUIPMENT_CELLS = 32
WINDOW_LIMITS = {"inventory": INVENTORY_CELLS, "equipment": EQUIPMENT_CELLS}
OPERATIONS = frozenset({"move", "equip", "unequip", "split", "merge"})
DEFAULT_TIMEOUT_MS = 3000
MAX_TIMEOUT_MS = 30000
DEFAULT_POLL_MS = 50
MAX_TRANSITIONS = 64


class ItemActionDriver(Protocol):
    def observe_raw(self) -> dict[str, Any]: ...

    def send_item_move(
        self,
        source_window: str,
        source_cell: int,
        destination_window: str,
        destination_cell: int,
        quantity: int,
    ) -> dict[str, Any]: ...


class ItemActionError(RuntimeError):
    def __init__(self, code: str, message: str | None = None, **details: Any) -> None:
        if code not in ITEM_FAILURE_REASONS and code not in {
            "invalid_handle", "invalid_operation", "invalid_destination"
        }:
            raise ValueError(f"unknown item action error code: {code}")
        self.code = code
        self.details = details
        super().__init__(message or code)


@dataclass(frozen=True)
class ItemHandle:
    window: str
    cell: int
    generation: int
    first_seen_revision: int
    view_revision: int
    session_generation: int
    signature: str

    @classmethod
    def from_value(cls, value: Any) -> "ItemHandle":
        if not isinstance(value, Mapping):
            raise ItemActionError("invalid_handle", "item handle must be an object")
        required = {
            "window", "cell", "generation", "first_seen_revision",
            "view_revision", "session_generation", "signature",
        }
        if set(value) != required:
            raise ItemActionError("invalid_handle", "item handle has unexpected fields")
        window = value["window"]
        if window not in WINDOW_LIMITS:
            raise ItemActionError("invalid_handle", "item handle window is unsupported")
        integers = {
            name: value[name]
            for name in ("cell", "generation", "first_seen_revision", "view_revision", "session_generation")
        }
        if any(isinstance(item, bool) or not isinstance(item, int) for item in integers.values()):
            raise ItemActionError("invalid_handle", "item handle integers are invalid")
        if not 0 <= integers["cell"] < WINDOW_LIMITS[window]:
            raise ItemActionError("invalid_handle", "item handle cell is outside its window")
        if integers["generation"] < 1 or min(
            integers["first_seen_revision"], integers["view_revision"], integers["session_generation"]
        ) < 0:
            raise ItemActionError("invalid_handle", "item handle generation or revision is invalid")
        signature = value["signature"]
        if not isinstance(signature, str) or not signature or len(signature) > 128:
            raise ItemActionError("invalid_handle", "item handle signature is invalid")
        return cls(signature=signature, **integers, window=window)

    def as_dict(self) -> dict[str, Any]:
        return {
            "window": self.window,
            "cell": self.cell,
            "generation": self.generation,
            "first_seen_revision": self.first_seen_revision,
            "view_revision": self.view_revision,
            "session_generation": self.session_generation,
            "signature": self.signature,
        }


@dataclass(frozen=True)
class ItemRecord:
    handle: ItemHandle
    vnum: int
    count: int
    sockets: tuple[int, int, int]
    attributes: tuple[tuple[int, int], ...]
    flags: tuple[tuple[str, Any], ...]
    equipped: bool

    @classmethod
    def from_value(cls, value: Any) -> "ItemRecord":
        if not isinstance(value, Mapping):
            raise ItemActionError("source_changed", "item record must be an object")
        handle = ItemHandle.from_value(value.get("handle"))
        vnum, count = value.get("vnum"), value.get("count")
        if any(isinstance(item, bool) or not isinstance(item, int) for item in (vnum, count)):
            raise ItemActionError("source_changed", "item vnum/count is invalid")
        if vnum < 0 or not 1 <= count <= STACK_MAX:
            raise ItemActionError("source_changed", "item vnum/count is outside exact limits")
        sockets = value.get("sockets")
        if not isinstance(sockets, list) or len(sockets) != 3 or any(
            isinstance(item, bool) or not isinstance(item, int) for item in sockets
        ):
            raise ItemActionError("source_changed", "item sockets are invalid")
        raw_attributes = value.get("attributes")
        if not isinstance(raw_attributes, list):
            raise ItemActionError("source_changed", "item attributes are invalid")
        attributes: list[tuple[int, int]] = []
        for attribute in raw_attributes:
            if not isinstance(attribute, Mapping) or set(attribute) != {"type", "value"}:
                raise ItemActionError("source_changed", "item attribute is invalid")
            attr_type, attr_value = attribute["type"], attribute["value"]
            if any(isinstance(item, bool) or not isinstance(item, int) for item in (attr_type, attr_value)):
                raise ItemActionError("source_changed", "item attribute width is invalid")
            attributes.append((attr_type, attr_value))
        flags = value.get("flags")
        if not isinstance(flags, Mapping):
            raise ItemActionError("source_changed", "item flags are invalid")
        equipped = value.get("equipped")
        if not isinstance(equipped, bool) or equipped != (handle.window == "equipment"):
            raise ItemActionError("source_changed", "item equipped state conflicts with its window")
        return cls(
            handle=handle,
            vnum=vnum,
            count=count,
            sockets=tuple(sockets),
            attributes=tuple(attributes),
            flags=tuple(sorted(flags.items())),
            equipped=equipped,
        )

    def identity(self) -> tuple[Any, ...]:
        return self.vnum, self.sockets, self.attributes, self.flags


class SemanticItemActions:
    """Bounded semantic item mutations over one authenticated client session."""

    def __init__(
        self,
        driver: ItemActionDriver,
        observatory: Observatory,
        *,
        lease: Any = None,
        clock: Callable[[], float] = time.monotonic,
        sleeper: Callable[[float], None] = time.sleep,
        poll_ms: int = DEFAULT_POLL_MS,
    ) -> None:
        if not isinstance(observatory, Observatory):
            raise TypeError("observatory must be an Observatory")
        if isinstance(poll_ms, bool) or not isinstance(poll_ms, int) or not 1 <= poll_ms <= 1000:
            raise ValueError("poll_ms must be in 1..1000")
        self.driver = driver
        self.observatory = observatory
        self.lease = lease
        self.clock = clock
        self.sleeper = sleeper
        self.poll_ms = poll_ms

    def move(self, handle: Any, destination: Any, *, quantity: int | None = None,
             timeout_ms: int = DEFAULT_TIMEOUT_MS, cancel: Callable[[], bool] | None = None) -> dict[str, Any]:
        return self.execute("move", handle, destination=destination, quantity=quantity,
                            timeout_ms=timeout_ms, cancel=cancel)

    def equip(self, handle: Any, slot: int, *, timeout_ms: int = DEFAULT_TIMEOUT_MS,
              cancel: Callable[[], bool] | None = None) -> dict[str, Any]:
        return self.execute("equip", handle, destination={"window": "equipment", "cell": slot},
                            timeout_ms=timeout_ms, cancel=cancel)

    def unequip(self, handle: Any, destination_cell: int | None = None, *,
                timeout_ms: int = DEFAULT_TIMEOUT_MS, cancel: Callable[[], bool] | None = None) -> dict[str, Any]:
        destination = None if destination_cell is None else {"window": "inventory", "cell": destination_cell}
        return self.execute("unequip", handle, destination=destination,
                            timeout_ms=timeout_ms, cancel=cancel)

    def split(self, handle: Any, quantity: int, destination: Any, *,
              timeout_ms: int = DEFAULT_TIMEOUT_MS, cancel: Callable[[], bool] | None = None) -> dict[str, Any]:
        return self.execute("split", handle, destination=destination, quantity=quantity,
                            timeout_ms=timeout_ms, cancel=cancel)

    def merge(self, handle: Any, destination: Any, *, quantity: int | None = None,
              timeout_ms: int = DEFAULT_TIMEOUT_MS, cancel: Callable[[], bool] | None = None) -> dict[str, Any]:
        return self.execute("merge", handle, destination=destination, quantity=quantity,
                            timeout_ms=timeout_ms, cancel=cancel)

    def execute(
        self,
        operation: str,
        handle: Any,
        *,
        destination: Any = None,
        quantity: int | None = None,
        timeout_ms: int = DEFAULT_TIMEOUT_MS,
        cancel: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        action_id = uuid.uuid4().hex
        started = self.clock()
        transitions: list[dict[str, Any]] = []
        packet_summaries: list[dict[str, Any]] = []
        intent: dict[str, Any] = {"operation": operation, "handle": dict(handle) if isinstance(handle, Mapping) else handle}
        if destination is not None:
            intent["destination"] = dict(destination) if isinstance(destination, Mapping) else destination
        if quantity is not None:
            intent["quantity"] = quantity
        before_revision = None
        accepted = False
        try:
            if operation not in OPERATIONS:
                raise ItemActionError("invalid_operation", "unsupported item operation")
            if isinstance(timeout_ms, bool) or not isinstance(timeout_ms, int) or not 1 <= timeout_ms <= MAX_TIMEOUT_MS:
                raise ItemActionError("quantity_invalid", "timeout_ms is outside the bounded range")
            if cancel is not None and not callable(cancel):
                raise ItemActionError("cancelled", "cancel must be callable")
            parsed_handle = ItemHandle.from_value(handle)
            before = self.observatory.capture(self.driver.observe_raw())
            before_revision = before["view_revision"]
            source = self._resolve(parsed_handle, before)
            destination_window, destination_cell = self._prepare_destination(operation, destination, before)
            if (
                destination_window == source.handle.window
                and destination_cell == source.handle.cell
            ):
                raise ItemActionError("destination_invalid", "source and destination are the same cell")
            destination_raw = self._record_at(before, destination_window, destination_cell)
            destination_before = (
                ItemRecord.from_value(destination_raw)
                if destination_raw is not None
                else None
            )
            move_quantity = self._prepare_quantity(operation, quantity, source, destination_before)
            self._validate_operation(operation, source, destination_before, move_quantity)
            if cancel is not None and cancel():
                raise ItemActionError("cancelled", "item action was cancelled before send")
            intent["destination"] = {"window": destination_window, "cell": destination_cell}
            intent["quantity"] = move_quantity
            transitions.append(self._transition("validated", before_revision))
            accepted = True
            holder = self.lease.hold(action_id) if self.lease is not None else contextlib.nullcontext()
            with holder:
                try:
                    reply = self.driver.send_item_move(
                        source.handle.window, source.handle.cell,
                        destination_window, destination_cell, move_quantity,
                    )
                except Exception as error:
                    raise ItemActionError(
                        "server_rejected", "native client rejected the item intention"
                    ) from error
                if not isinstance(reply, Mapping) or reply.get("ok") is not True:
                    raise ItemActionError("server_rejected", "native client rejected the item intention")
                summary = reply.get("packet_summary")
                if isinstance(summary, Mapping):
                    packet_summaries.append(dict(summary))
                transitions.append(self._transition("intent_sent", before_revision))
                terminal, after, deltas = self._wait_transition(
                    operation, source, destination_before, destination_window,
                    destination_cell, move_quantity, before, timeout_ms,
                    cancel, transitions,
                )
            evidence = self.observatory.action_evidence(
                action_id=action_id,
                intent=intent,
                before_revision=before_revision,
                after_revision=after.get("view_revision") if after else before_revision,
                deltas=deltas,
                condition=self._completion_condition(operation, source, destination_window, destination_cell, move_quantity),
                terminal_reason=terminal,
                elapsed_ms=max(0, int((self.clock() - started) * 1000)),
                transitions=transitions,
                packet_summaries=packet_summaries,
            )
            evidence["accepted_intent"] = accepted
            return evidence
        except (ItemActionError, ObservationError) as error:
            reason = self._normalize_error(error)
            transitions.append(self._transition("failed", before_revision, reason=reason))
            evidence = self.observatory.action_evidence(
                action_id=action_id,
                intent=intent if isinstance(intent, Mapping) else {"operation": str(operation)},
                before_revision=before_revision,
                after_revision=before_revision,
                deltas=[],
                condition=None,
                terminal_reason=reason,
                elapsed_ms=max(0, int((self.clock() - started) * 1000)),
                transitions=transitions,
                packet_summaries=packet_summaries,
            )
            evidence["accepted_intent"] = accepted
            return evidence

    def _prepare_destination(self, operation: str, destination: Any, snapshot: Mapping[str, Any]) -> tuple[str, int]:
        if operation == "unequip" and destination is None:
            occupied = {record["handle"]["cell"] for record in snapshot["inventory"] if record["handle"]["window"] == "inventory"}
            free = next((cell for cell in range(INVENTORY_CELLS) if cell not in occupied), None)
            if free is None:
                raise ItemActionError("inventory_full", "no inventory cell is free")
            return "inventory", free
        if not isinstance(destination, Mapping) or set(destination) != {"window", "cell"}:
            raise ItemActionError("destination_invalid", "destination requires window and cell")
        window, cell = destination["window"], destination["cell"]
        if window not in WINDOW_LIMITS or isinstance(cell, bool) or not isinstance(cell, int) or not 0 <= cell < WINDOW_LIMITS[window]:
            raise ItemActionError("destination_invalid", "destination is outside a supported window")
        if operation == "equip" and window != "equipment":
            raise ItemActionError("equipment_slot_invalid", "equip destination must be an equipment slot")
        if operation == "unequip" and window != "inventory":
            raise ItemActionError("destination_invalid", "unequip destination must be inventory")
        return window, cell

    @staticmethod
    def _prepare_quantity(operation: str, quantity: int | None, source: ItemRecord,
                          destination: ItemRecord | None) -> int:
        if quantity is None:
            quantity = source.count
        if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity < 1 or quantity > source.count:
            raise ItemActionError("quantity_invalid", "quantity must fit the visible source count")
        if operation == "split" and quantity >= source.count:
            raise ItemActionError("quantity_invalid", "split quantity must leave a non-empty source")
        if operation in {"equip", "unequip"} and quantity != source.count:
            raise ItemActionError("quantity_invalid", "equip and unequip move the complete record")
        if operation == "merge" and destination is not None and destination.count + quantity > STACK_MAX:
            raise ItemActionError("quantity_invalid", "merge would exceed the exact stack maximum")
        return quantity

    @staticmethod
    def _validate_operation(operation: str, source: ItemRecord,
                            destination: ItemRecord | None, quantity: int) -> None:
        if operation == "equip" and source.handle.window != "inventory":
            raise ItemActionError("item_not_equippable", "equip source must be inventory")
        if operation == "unequip" and source.handle.window != "equipment":
            raise ItemActionError("source_changed", "unequip source must be equipment")
        if operation in {"move", "equip", "unequip", "split"} and destination is not None:
            raise ItemActionError("destination_occupied", "destination is occupied")
        if operation == "merge":
            if destination is None:
                raise ItemActionError("incompatible_stack", "merge destination is empty")
            if source.identity() != destination.identity():
                raise ItemActionError("incompatible_stack", "visible stack records are incompatible")
            if source.handle.window != "inventory" or destination.handle.window != "inventory":
                raise ItemActionError("incompatible_stack", "merge requires ordinary inventory stacks")
        if operation == "split" and source.handle.window != "inventory":
            raise ItemActionError("source_changed", "split requires an inventory stack")

    def _wait_transition(
        self, operation: str, source: ItemRecord, destination_before: ItemRecord | None,
        destination_window: str, destination_cell: int, quantity: int,
        before: Mapping[str, Any], timeout_ms: int, cancel: Callable[[], bool] | None,
        transitions: list[dict[str, Any]],
    ) -> tuple[str, dict[str, Any], list[dict[str, Any]]]:
        cursor = self.observatory.cursor()
        deadline = self.clock() + timeout_ms / 1000.0
        after = dict(before)
        while self.clock() < deadline:
            if cancel is not None and cancel():
                return "cancelled", after, self._events_since(cursor)
            try:
                after = self.observatory.capture(self.driver.observe_raw())
            except ObservationError as error:
                if error.code == "session_changed":
                    return "session_changed", after, self._events_since(cursor)
                raise
            source_after = self._record_at(after, source.handle.window, source.handle.cell)
            destination_after = self._record_at(after, destination_window, destination_cell)
            if self._converged(operation, source, destination_before, source_after, destination_after, quantity):
                deltas = self._events_since(cursor)
                ambiguous = self._ambiguous_transition(operation, source, before, after, deltas)
                reason = "ambiguous_item_identity" if ambiguous else "completed"
                transitions.append(self._transition("converged", after["view_revision"], reason=reason))
                return reason, after, deltas
            if source_after is not None:
                current = ItemRecord.from_value(source_after)
                if current.handle.generation != source.handle.generation or current.handle.signature != source.handle.signature:
                    return "item_replaced", after, self._events_since(cursor)
            self.sleeper(self.poll_ms / 1000.0)
        transitions.append(self._transition("timeout", after.get("view_revision"), reason="timeout"))
        return "timeout", after, self._events_since(cursor)

    @staticmethod
    def _converged(operation: str, source: ItemRecord, destination_before: ItemRecord | None,
                   source_after_raw: Mapping[str, Any] | None,
                   destination_after_raw: Mapping[str, Any] | None, quantity: int) -> bool:
        source_after = ItemRecord.from_value(source_after_raw) if source_after_raw is not None else None
        destination_after = ItemRecord.from_value(destination_after_raw) if destination_after_raw is not None else None
        if destination_after is None or destination_after.identity() != source.identity():
            return False
        expected_source = source.count - quantity
        if expected_source == 0:
            if source_after is not None:
                return False
        elif source_after is None or source_after.identity() != source.identity() or source_after.count != expected_source:
            return False
        expected_destination = quantity + (destination_before.count if destination_before is not None else 0)
        if destination_after.count != expected_destination:
            return False
        before_total = source.count + (destination_before.count if destination_before is not None else 0)
        after_total = (source_after.count if source_after is not None else 0) + destination_after.count
        return before_total == after_total

    @staticmethod
    def _ambiguous_transition(operation: str, source: ItemRecord, before: Mapping[str, Any],
                              after: Mapping[str, Any], deltas: list[dict[str, Any]]) -> bool:
        if operation not in {"move", "equip", "unequip"}:
            return False
        identical_before = sum(
            1 for raw in list(before["inventory"]) + list(before["equipment"])
            if ItemRecord.from_value(raw).identity() == source.identity()
        )
        if identical_before <= 1:
            return False
        typed = {event.get("type") for event in deltas}
        expected = "item_equipped" if operation == "equip" else "item_unequipped" if operation == "unequip" else "inventory_item_moved"
        return expected not in typed

    def _resolve(self, handle: ItemHandle, snapshot: Mapping[str, Any]) -> ItemRecord:
        if snapshot.get("session_generation") != handle.session_generation:
            raise ItemActionError("session_changed", "item handle belongs to another session")
        raw = self._record_at(snapshot, handle.window, handle.cell)
        if raw is None:
            raise ItemActionError("item_lost", "item is no longer in its source cell")
        current = ItemRecord.from_value(raw)
        if current.handle.generation != handle.generation:
            raise ItemActionError("item_replaced", "source cell generation changed")
        if current.handle.signature != handle.signature:
            raise ItemActionError("source_changed", "source visible signature changed")
        return current

    @staticmethod
    def _record_at(snapshot: Mapping[str, Any], window: str, cell: int) -> Mapping[str, Any] | None:
        pool = snapshot.get("equipment", []) if window == "equipment" else snapshot.get("inventory", [])
        for record in pool:
            if not isinstance(record, Mapping):
                continue
            handle = record.get("handle")
            if isinstance(handle, Mapping) and handle.get("window") == window and handle.get("cell") == cell:
                return record
        return None

    def _events_since(self, cursor: Mapping[str, Any]) -> list[dict[str, Any]]:
        try:
            return self.observatory.changes(cursor, limit=1000)["events"]
        except ObservationError as error:
            if error.code == "cursor_expired":
                return []
            raise

    @staticmethod
    def _completion_condition(operation: str, source: ItemRecord,
                              destination_window: str, destination_cell: int,
                              quantity: int) -> dict[str, Any]:
        if operation == "equip":
            return {"kind": "equipment_slot_changed", "slot": destination_cell}
        if operation == "unequip":
            return {"kind": "equipment_slot_changed", "slot": source.handle.cell}
        if operation == "move" and quantity == source.count:
            return {
                "kind": "item_moved", "window": source.handle.window,
                "cell": source.handle.cell, "generation": source.handle.generation,
                "signature": source.handle.signature, "to_window": destination_window,
                "to_cell": destination_cell,
            }
        return {
            "kind": "item_count_changed", "window": source.handle.window,
            "cell": source.handle.cell, "from_count": source.count,
            "to_count": source.count - quantity,
        }

    @staticmethod
    def _transition(state: str, revision: int | None, *, reason: str | None = None) -> dict[str, Any]:
        result: dict[str, Any] = {"state": state}
        if revision is not None:
            result["view_revision"] = revision
        if reason is not None:
            result["reason"] = reason
        return result

    @staticmethod
    def _normalize_error(error: Exception) -> str:
        code = getattr(error, "code", "state_not_converged")
        if code in ITEM_FAILURE_REASONS:
            return code
        if code in {"invalid_handle", "invalid_destination"}:
            return "source_changed" if code == "invalid_handle" else "destination_invalid"
        if code == "invalid_operation":
            return "state_not_converged"
        if code == "revision_regressed":
            return "source_changed"
        return "state_not_converged"


__all__ = [
    "DEFAULT_TIMEOUT_MS", "EQUIPMENT_CELLS", "INVENTORY_CELLS",
    "ItemActionDriver", "ItemActionError", "ItemHandle", "ItemRecord",
    "OPERATIONS", "SemanticItemActions", "STACK_MAX",
]
