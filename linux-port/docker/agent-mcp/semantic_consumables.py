"""Generation-safe semantic consumable actions over static knowledge.

This layer implements the semantic consumable action frozen in
``agent-harness/KNOWLEDGE-RECOVERY-ARCHITECTURE.md``: a request selects an
exact current inventory slot or a generation-safe item handle, resolves the
item meaning exclusively through the bounded read-only knowledge API, sends
exactly one normal client use-item intention, and accepts completion only
from paired client-visible transitions observed through the one Observatory.

No potion vnum, cooldown, affect claim, raw packet field, verifier state, or
database identifier is embedded or emitted.  Ordinary HP/SP consumables never
claim an affect transition; consumption without the paired HP/SP or recovery
transition is ``consumed_without_point``, never success.
"""

from __future__ import annotations

import contextlib
import time
import uuid
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Protocol

try:
    from .observatory import ObservationError, Observatory
    from .semantic_items import INVENTORY_CELLS, ItemActionError, ItemHandle, ItemRecord
except ImportError:
    from observatory import ObservationError, Observatory
    from semantic_items import INVENTORY_CELLS, ItemActionError, ItemHandle, ItemRecord

DEFAULT_TIMEOUT_MS = 3000
MAX_TIMEOUT_MS = 30000
DEFAULT_SETTLE_TIMEOUT_MS = 4000
MAX_SETTLE_TIMEOUT_MS = 15000
DEFAULT_POLL_MS = 50
MAX_TRANSITION_EVENTS = 1000

# Usage-class vocabulary frozen by agent-harness/static_knowledge.schema.json
# and produced by the knowledge generator from item-type/subtype symbols plus
# the six value columns -- never from vnum sets.
SUPPORTED_USAGE_CLASSES = frozenset(
    {"hp_instant", "sp_instant", "hp_recovery_delayed", "sp_recovery_delayed"}
)
# Artifact-known classes this action layer deliberately does not execute.
UNSUPPORTED_USAGE_CLASSES = frozenset(
    {"hp_sp_instant", "hp_sp_recovery_delayed", "recovery_continue"}
)
USAGE_CLASSES = SUPPORTED_USAGE_CLASSES | UNSUPPORTED_USAGE_CLASSES
HP_RECOVERY_POINT_ID = 35
SP_RECOVERY_POINT_ID = 36
RECOVERY_FIELDS = {HP_RECOVERY_POINT_ID: "hp_recovery", SP_RECOVERY_POINT_ID: "sp_recovery"}
RECOVERY_POINT_SYMBOLS = {
    HP_RECOVERY_POINT_ID: "POINT_HP_RECOVERY",
    SP_RECOVERY_POINT_ID: "POINT_SP_RECOVERY",
}
TERMINAL_REASONS = frozenset(
    {
        "completed",
        "consumed_without_point",
        "resource_full",
        "unsupported_consumable",
        "knowledge_unavailable",
        "invalid_handle",
        "item_lost",
        "item_replaced",
        "source_changed",
        "session_changed",
        "map_changed",
        "dead",
        "cancelled",
        "timeout",
        "server_rejected",
        "state_not_converged",
    }
)


class ConsumableError(RuntimeError):
    """Structured consumable failure with a stable machine-readable code."""

    def __init__(self, code: str, message: str | None = None, **details: Any) -> None:
        if code not in TERMINAL_REASONS and code != "invalid_argument":
            raise ValueError(f"unknown consumable error code: {code}")
        self.code = code
        self.details = dict(details)
        super().__init__(message or code)


class ConsumableDriver(Protocol):
    """The narrow transport contract consumed by :class:`SemanticConsumables`."""

    def observe_raw(self) -> dict[str, Any]: ...

    def send_use_item(self, slot: int) -> dict[str, Any]: ...


class ConsumableKnowledge(Protocol):
    """Bounded read-only static knowledge API; typed errors, no guesses."""

    def item(self, vnum: int) -> dict[str, Any]: ...

    def point(self, id_or_name: Any) -> dict[str, Any]: ...


@dataclass(frozen=True)
class Classification:
    """Client-visible completion contract for one consumable usage class."""

    usage_class: str
    point: str
    max_field: str
    recovery_field: str | None


CLASSIFICATIONS = {
    "hp_instant": Classification("hp_instant", "hp", "max_hp", None),
    "sp_instant": Classification("sp_instant", "sp", "max_sp", None),
    "hp_recovery_delayed": Classification(
        "hp_recovery_delayed", "hp", "max_hp", RECOVERY_FIELDS[HP_RECOVERY_POINT_ID]
    ),
    "sp_recovery_delayed": Classification(
        "sp_recovery_delayed", "sp", "max_sp", RECOVERY_FIELDS[SP_RECOVERY_POINT_ID]
    ),
}


def _plain_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _resource_value(value: Any) -> int | None:
    return value if _plain_int(value) and value >= 0 else None


def _queued_recovery(value: Any) -> int:
    number = _resource_value(value)
    return number if number is not None else 0


class SemanticConsumables:
    """Bounded semantic consumable use over one authenticated client session."""

    def __init__(
        self,
        driver: ConsumableDriver,
        observatory: Observatory,
        knowledge: ConsumableKnowledge,
        *,
        lease: Any = None,
        clock: Callable[[], float] = time.monotonic,
        sleeper: Callable[[float], None] = time.sleep,
        poll_ms: int = DEFAULT_POLL_MS,
    ) -> None:
        if driver is None or knowledge is None:
            raise TypeError("driver and knowledge are required")
        if not isinstance(observatory, Observatory):
            raise TypeError("observatory must be an Observatory")
        if not _plain_int(poll_ms) or not 1 <= poll_ms <= 1000:
            raise ValueError("poll_ms must be in 1..1000")
        self.driver = driver
        self.observatory = observatory
        self.knowledge = knowledge
        self.lease = lease
        self.clock = clock
        self.sleeper = sleeper
        self.poll_ms = poll_ms

    def use(
        self,
        target: Any,
        *,
        timeout_ms: int = DEFAULT_TIMEOUT_MS,
        settle_timeout_ms: int = DEFAULT_SETTLE_TIMEOUT_MS,
        cancel: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        """Use one consumable and wait for its paired client-visible transition."""
        action_id = uuid.uuid4().hex
        started = self.clock()
        transitions: list[dict[str, Any]] = []
        packet_summaries: list[dict[str, Any]] = []
        intent: dict[str, Any] = {"action": "consume"}
        before_revision = None
        accepted = False
        try:
            if not _plain_int(timeout_ms) or not 1 <= timeout_ms <= MAX_TIMEOUT_MS:
                raise ConsumableError("invalid_argument", "timeout_ms is outside the bounded range")
            if not _plain_int(settle_timeout_ms) or not 0 <= settle_timeout_ms <= MAX_SETTLE_TIMEOUT_MS:
                raise ConsumableError("invalid_argument", "settle_timeout_ms is outside the bounded range")
            if cancel is not None and not callable(cancel):
                raise ConsumableError("invalid_argument", "cancel must be callable")
            handle, slot = self._parse_target(target)
            raw_before = self.driver.observe_raw()
            before = self.observatory.capture(raw_before)
            before_revision = before["view_revision"]
            record, slot = self._resolve_target(handle, slot, before)
            intent["target"] = (
                handle.as_dict() if handle is not None else {"window": "inventory", "cell": slot}
            )
            classification = self._classify(record.vnum)
            self._precheck(classification, before["player"], self._raw_player(raw_before))
            if cancel is not None and cancel():
                raise ConsumableError("cancelled", "consumable use was cancelled before send")
            cursor = self.observatory.cursor()
            transitions.append({"state": "validated", "view_revision": before_revision})
            holder = self.lease.hold(action_id) if self.lease is not None else contextlib.nullcontext()
            with holder:
                try:
                    reply = self.driver.send_use_item(slot)
                except Exception as error:
                    raise ConsumableError(
                        "server_rejected", "native client rejected the use intention"
                    ) from error
                if not isinstance(reply, Mapping) or reply.get("ok") is not True:
                    raise ConsumableError("server_rejected", "native client rejected the use intention")
                accepted = True
                summary = reply.get("packet_summary")
                if isinstance(summary, Mapping):
                    packet_summaries.append(dict(summary))
                transitions.append({"state": "intent_sent", "view_revision": before_revision})
                terminal, after, raw_after, latches = self._wait_pair(
                    record, classification, before, raw_before, cursor,
                    timeout_ms, cancel, transitions,
                )
            evidence = self._evidence(
                action_id, intent, before_revision, after, cursor, classification,
                terminal, started, transitions, packet_summaries, latches, accepted,
            )
            if terminal == "completed" and classification.recovery_field is not None:
                evidence["settle"] = self._observe_settle(
                    classification, latches["point_after"], settle_timeout_ms, cancel
                )
            return evidence
        except (ConsumableError, ItemActionError, ObservationError) as error:
            reason = self._normalize_error(error)
            transitions.append({"state": "failed", "reason": reason})
            evidence = self.observatory.action_evidence(
                action_id=action_id,
                intent=intent,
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
            evidence["consumed"] = False
            return evidence

    # ------------------------------------------------------------------
    # Target resolution and static classification
    # ------------------------------------------------------------------

    @staticmethod
    def _parse_target(target: Any) -> tuple[ItemHandle | None, int]:
        if _plain_int(target):
            return None, target
        if isinstance(target, Mapping):
            handle = ItemHandle.from_value(target)
            if handle.window != "inventory":
                raise ConsumableError("invalid_handle", "consumables resolve only in the inventory window")
            return handle, handle.cell
        raise ConsumableError("invalid_handle", "target must be an inventory slot or an item handle")

    def _resolve_target(
        self, handle: ItemHandle | None, slot: int, snapshot: Mapping[str, Any]
    ) -> tuple[ItemRecord, int]:
        if handle is not None:
            if snapshot.get("session_generation") != handle.session_generation:
                raise ConsumableError("session_changed", "item handle belongs to another session")
            cell = handle.cell
        else:
            if not 0 <= slot < INVENTORY_CELLS:
                raise ConsumableError("invalid_handle", "slot is outside the inventory window")
            cell = slot
        raw = self._record_at(snapshot, cell)
        if raw is None:
            raise ConsumableError("item_lost", "no item occupies the requested inventory cell")
        record = ItemRecord.from_value(raw)
        if handle is not None:
            if record.handle.generation != handle.generation:
                raise ConsumableError("item_replaced", "source cell generation changed")
            if record.handle.signature != handle.signature:
                raise ConsumableError("source_changed", "source visible signature changed")
        return record, cell

    def _classify(self, vnum: int) -> Classification:
        try:
            facts = self.knowledge.item(vnum)
        except Exception as error:
            raise ConsumableError(
                "knowledge_unavailable", "static knowledge rejected the item lookup"
            ) from error
        if not isinstance(facts, Mapping):
            raise ConsumableError("knowledge_unavailable", "static knowledge returned no item facts")
        usage_class = self._declared_usage_class(facts)
        if usage_class is None:
            raise ConsumableError(
                "unsupported_consumable",
                "item carries no consumable usage class in static knowledge",
            )
        if usage_class in UNSUPPORTED_USAGE_CLASSES:
            raise ConsumableError(
                "unsupported_consumable",
                "usage class is known to the artifact but not executable by this action",
                usage_class=usage_class,
            )
        classification = CLASSIFICATIONS[usage_class]
        if classification.recovery_field is not None:
            self._verify_recovery_point(classification)
        return classification

    @staticmethod
    def _declared_usage_class(facts: Mapping[str, Any]) -> str | None:
        """Read the artifact's normalized usage classification, never a vnum set."""
        declared = facts.get("usage_class")
        if isinstance(declared, str) and declared in USAGE_CLASSES:
            return declared
        return None

    def _verify_recovery_point(self, classification: Classification) -> None:
        """Confirm the artifact defines the exact recovery point (IDs 35/36).

        KnowledgeStore point records are enum entries keyed by ``symbol`` and
        ``value``; both spellings are accepted and must agree.
        """
        point_id = (
            HP_RECOVERY_POINT_ID
            if classification.recovery_field == RECOVERY_FIELDS[HP_RECOVERY_POINT_ID]
            else SP_RECOVERY_POINT_ID
        )
        expected_symbol = RECOVERY_POINT_SYMBOLS[point_id]
        try:
            definition = self.knowledge.point(point_id)
        except Exception as error:
            raise ConsumableError(
                "knowledge_unavailable", "static knowledge rejected the recovery point lookup"
            ) from error
        if not isinstance(definition, Mapping):
            raise ConsumableError(
                "knowledge_unavailable", "static knowledge does not define the recovery point"
            )
        value = definition.get("value")
        symbol = definition.get("symbol")
        if not _plain_int(value) or value != point_id:
            raise ConsumableError(
                "knowledge_unavailable",
                "static knowledge recovery point has an unexpected value",
                expected=point_id,
            )
        if symbol is not None and symbol != expected_symbol:
            raise ConsumableError(
                "knowledge_unavailable",
                "static knowledge recovery point has an unexpected symbol",
                expected=expected_symbol,
            )

    def _precheck(
        self,
        classification: Classification,
        player: Mapping[str, Any],
        raw_player: Mapping[str, Any],
    ) -> None:
        if player.get("dead") is True:
            raise ConsumableError("dead", "player is client-visibly dead")
        current = _resource_value(player.get(classification.point))
        maximum = _resource_value(player.get(classification.max_field))
        if current is None or maximum is None or maximum <= 0:
            return
        if classification.recovery_field is None:
            full = current >= maximum
        else:
            queued = _queued_recovery(raw_player.get(classification.recovery_field))
            full = current + queued >= maximum
        if full:
            raise ConsumableError("resource_full", "client-visible resource is already full")

    # ------------------------------------------------------------------
    # Paired-transition wait and bounded settle observation
    # ------------------------------------------------------------------

    def _wait_pair(
        self,
        record: ItemRecord,
        classification: Classification,
        before: Mapping[str, Any],
        raw_before: Mapping[str, Any],
        cursor: Mapping[str, Any],
        timeout_ms: int,
        cancel: Callable[[], bool] | None,
        transitions: list[dict[str, Any]],
    ) -> tuple[str, dict[str, Any], dict[str, Any], dict[str, Any]]:
        deadline = self.clock() + timeout_ms / 1000.0
        base_map = before["map_generation"]
        base_point = _resource_value(before["player"].get(classification.point))
        base_recovery = _queued_recovery(
            self._raw_player(raw_before).get(classification.recovery_field)
        )
        after = dict(before)
        raw_after = dict(raw_before)
        consumed = False
        point_progress = False
        recovery_progress = False

        def latches() -> dict[str, Any]:
            return self._latches(consumed, point_progress, recovery_progress, after, raw_after, classification)

        while self.clock() < deadline:
            if cancel is not None and cancel():
                return "cancelled", after, raw_after, latches()
            try:
                raw_after = self.driver.observe_raw()
                after = self.observatory.capture(raw_after)
            except ObservationError as error:
                if error.code == "session_changed":
                    return "session_changed", after, raw_after, latches()
                raise
            if after["map_generation"] != base_map:
                return "map_changed", after, raw_after, latches()
            cell_now = self._record_at(after, record.handle.cell)
            if not consumed:
                if cell_now is None:
                    consumed = True
                else:
                    current = ItemRecord.from_value(cell_now)
                    if current.vnum != record.vnum:
                        return "item_replaced", after, raw_after, latches()
                    if (
                        current.handle.generation != record.handle.generation
                        or current.handle.signature != record.handle.signature
                    ):
                        return "source_changed", after, raw_after, latches()
                    if current.count == record.count - 1:
                        consumed = True
                    elif current.count != record.count:
                        raise ConsumableError("source_changed", "stack moved by more than one use")
            player_now = after["player"]
            point_now = _resource_value(player_now.get(classification.point))
            if base_point is not None and point_now is not None and point_now > base_point:
                point_progress = True
            if classification.recovery_field is not None:
                queued_now = _queued_recovery(self._raw_player(raw_after).get(classification.recovery_field))
                if queued_now > base_recovery:
                    recovery_progress = True
            satisfied = recovery_progress if classification.recovery_field is not None else point_progress
            if consumed and satisfied:
                transitions.append({"state": "converged", "view_revision": after["view_revision"]})
                return "completed", after, raw_after, latches()
            if player_now.get("dead") is True:
                return "dead", after, raw_after, latches()
            self.sleeper(self.poll_ms / 1000.0)
        transitions.append({"state": "timeout", "reason": "timeout"})
        if consumed:
            satisfied = recovery_progress if classification.recovery_field is not None else point_progress
            terminal = "consumed_without_point" if not satisfied else "timeout"
        else:
            terminal = self._full_or_timeout(after, raw_after, classification)
        return terminal, after, raw_after, latches()

    @staticmethod
    def _latches(
        consumed: bool,
        point_progress: bool,
        recovery_progress: bool,
        after: Mapping[str, Any],
        raw_after: Mapping[str, Any],
        classification: Classification,
    ) -> dict[str, Any]:
        recovery_after = None
        if classification.recovery_field is not None:
            recovery_after = _queued_recovery(
                SemanticConsumables._raw_player(raw_after).get(classification.recovery_field)
            )
        return {
            "consumed": consumed,
            "point_progress": point_progress,
            "recovery_progress": recovery_progress,
            "point_after": _resource_value(after["player"].get(classification.point)),
            "recovery_after": recovery_after,
        }

    @staticmethod
    def _full_or_timeout(
        after: Mapping[str, Any],
        raw_after: Mapping[str, Any],
        classification: Classification,
    ) -> str:
        player = after["player"]
        raw_player = SemanticConsumables._raw_player(raw_after)
        current = _resource_value(player.get(classification.point))
        maximum = _resource_value(player.get(classification.max_field))
        if current is None or maximum is None or maximum <= 0:
            return "timeout"
        if classification.recovery_field is None:
            full = current >= maximum
        else:
            full = current + _queued_recovery(raw_player.get(classification.recovery_field)) >= maximum
        return "resource_full" if full else "timeout"

    def _observe_settle(
        self,
        classification: Classification,
        base_point: int | None,
        settle_timeout_ms: int,
        cancel: Callable[[], bool] | None,
    ) -> dict[str, Any]:
        """Bounded follow-up observation of delayed recovery reaching HP/SP."""
        started = self.clock()
        deadline = started + settle_timeout_ms / 1000.0
        peak = base_point
        observed = False
        interrupted: str | None = None
        while self.clock() < deadline:
            if cancel is not None and cancel():
                interrupted = "cancelled"
                break
            try:
                snapshot = self.observatory.capture(self.driver.observe_raw())
            except ObservationError as error:
                interrupted = error.code
                break
            value = _resource_value(snapshot["player"].get(classification.point))
            if peak is not None and value is not None and value > peak:
                peak = value
                observed = True
                break
            self.sleeper(self.poll_ms / 1000.0)
        return {
            "point": classification.point,
            "before": base_point,
            "peak": peak,
            "observed": observed,
            "interrupted": interrupted,
            "elapsed_ms": max(0, int((self.clock() - started) * 1000)),
        }

    # ------------------------------------------------------------------
    # Evidence assembly
    # ------------------------------------------------------------------

    def _evidence(
        self,
        action_id: str,
        intent: Mapping[str, Any],
        before_revision: int | None,
        after: Mapping[str, Any],
        cursor: Mapping[str, Any],
        classification: Classification,
        terminal: str,
        started: float,
        transitions: list[dict[str, Any]],
        packet_summaries: list[dict[str, Any]],
        latches: Mapping[str, Any],
        accepted: bool,
    ) -> dict[str, Any]:
        evidence = self.observatory.action_evidence(
            action_id=action_id,
            intent=intent,
            before_revision=before_revision,
            after_revision=after.get("view_revision", before_revision),
            deltas=self._events_since(cursor),
            condition={
                "kind": "consumable_transition",
                "usage_class": classification.usage_class,
                "point": classification.point,
            },
            terminal_reason=terminal,
            elapsed_ms=max(0, int((self.clock() - started) * 1000)),
            transitions=transitions,
            packet_summaries=packet_summaries,
        )
        evidence["accepted_intent"] = accepted
        evidence["usage_class"] = classification.usage_class
        evidence["consumed"] = bool(latches["consumed"])
        evidence["resource"] = {
            "point": classification.point,
            "progress": bool(latches["point_progress"]),
            "after": latches["point_after"],
        }
        if classification.recovery_field is not None:
            evidence["recovery"] = {
                "field": classification.recovery_field,
                "progress": bool(latches["recovery_progress"]),
                "after": latches["recovery_after"],
            }
        return evidence

    def _events_since(self, cursor: Mapping[str, Any]) -> list[dict[str, Any]]:
        try:
            return self.observatory.changes(cursor, limit=MAX_TRANSITION_EVENTS)["events"]
        except ObservationError as error:
            if error.code == "cursor_expired":
                return []
            raise

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _raw_player(raw_view: Mapping[str, Any]) -> Mapping[str, Any]:
        player = raw_view.get("player")
        return player if isinstance(player, Mapping) else {}

    @staticmethod
    def _record_at(snapshot: Mapping[str, Any], cell: int) -> Mapping[str, Any] | None:
        for record in snapshot.get("inventory", []):
            if not isinstance(record, Mapping):
                continue
            handle = record.get("handle")
            if isinstance(handle, Mapping) and handle.get("window") == "inventory" and handle.get("cell") == cell:
                return record
        return None

    @staticmethod
    def _normalize_error(error: Exception) -> str:
        if isinstance(error, ConsumableError):
            return error.code
        code = getattr(error, "code", "")
        if code in TERMINAL_REASONS:
            return code
        if code == "revision_regressed":
            return "state_not_converged"
        return "state_not_converged"


__all__ = [
    "CLASSIFICATIONS", "Classification", "ConsumableDriver", "ConsumableError",
    "ConsumableKnowledge", "DEFAULT_POLL_MS", "DEFAULT_SETTLE_TIMEOUT_MS",
    "DEFAULT_TIMEOUT_MS", "HP_RECOVERY_POINT_ID", "MAX_SETTLE_TIMEOUT_MS",
    "MAX_TIMEOUT_MS", "RECOVERY_FIELDS", "RECOVERY_POINT_SYMBOLS",
    "SP_RECOVERY_POINT_ID", "SUPPORTED_USAGE_CLASSES", "SemanticConsumables",
    "TERMINAL_REASONS", "UNSUPPORTED_USAGE_CLASSES", "USAGE_CLASSES",
]
