"""Bounded recovery policy and executor for Core Adventuring I.

Recovery restores client-visible HP/SP with semantic consumables and, when
explicitly permitted, revive.  The module follows the frozen architecture
decision exactly:

* :class:`RecoveryConfig` -- immutable, fully validated configuration.
* :class:`RecoveryPolicy` -- pure, deterministic decisions over one canonical
  Observatory snapshot plus bounded static-knowledge results.  No clocks, no
  I/O, no transport or AutoHunt knowledge.
* :class:`RecoveryExecutor` -- bounded orchestration over narrow observation,
  consumable, revive, and cancellation protocols.  It owns deadlines, use and
  no-progress bounds, transition/evidence caps, and an explicit terminal
  reason for every outcome.

Trust boundaries: decisions consume only client-visible snapshots and
normalized static knowledge.  This module contains no potion vnums --
consumable identities come from the loaded knowledge artifact's semantic
usage classes at run time.  Verifier state, database identifiers, hidden
flags, and raw packets never enter here.  The executor keeps no state between
runs; the Observatory remains the only session tracker and no second cache is
created.

Percentage triggers compare ``value * 100 <= maximum * percent`` with integer
arithmetic, so recovery fires at exact equality.  A per-resource reserve
floor is checked before every use; the final protected count is never
consumed.  Delayed consumables progress when the client-visible recovery
accumulators (exact point IDs 35/36, exposed as ``hp_recovery``/``sp_recovery``)
rise; no-delay consumables progress when direct HP/SP rises.  No wall-clock
cooldown is invented: reuse is paced only by action evidence and bounds.
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass, fields
from typing import Any, Callable, Mapping, Protocol

try:
    from .observatory import (
        MAX_EVIDENCE_DELTAS,
        MAX_EVIDENCE_TRANSITIONS,
        STACK_MAX,
        ObservationError,
    )
except ImportError:
    from observatory import (
        MAX_EVIDENCE_DELTAS,
        MAX_EVIDENCE_TRANSITIONS,
        STACK_MAX,
        ObservationError,
    )

RECOVERY_SCHEMA_VERSION = 1

TRIGGER_RESOURCES = ("hp", "sp")
RESOURCE_POINT_FIELDS = {"hp": "hp", "sp": "sp"}
RESOURCE_MAX_FIELDS = {"hp": "max_hp", "sp": "max_sp"}
# Client-visible recovery accumulators backed by exact point IDs 35/36.
RESOURCE_RECOVERY_FIELDS = {"hp": "hp_recovery", "sp": "sp_recovery"}
HP_RECOVERY_POINT_ID = 35
SP_RECOVERY_POINT_ID = 36

INVENTORY_WINDOW = "inventory"
DEFAULT_HP_PREFERENCE = ("potion_hp_delayed", "potion_hp_nodelay")
DEFAULT_SP_PREFERENCE = ("potion_sp_delayed", "potion_sp_nodelay")

USAGE_CLASS_MAX_LENGTH = 64
MAX_PREFERENCE_CLASSES = 8
MAX_USES_LIMIT = 64
MAX_NO_PROGRESS_LIMIT = 16
MAX_REVIVE_ATTEMPTS = 4
MAX_BUDGET_SECONDS = 600.0
MAX_PER_ACTION_TIMEOUT_SECONDS = 60.0
KNOWLEDGE_SEARCH_LIMIT = 20

# Mirror the frozen Observatory evidence bounds; no second convention.
MAX_RECOVERY_TRANSITIONS = MAX_EVIDENCE_TRANSITIONS
MAX_RECOVERY_EVIDENCE = MAX_EVIDENCE_DELTAS

TERMINAL_REASONS = frozenset(
    {
        "not_triggered",
        "resources_restored",
        "resource_full",
        "no_suitable_item",
        "knowledge_unavailable",
        "reserve_floor",
        "player_dead",
        "revived",
        "revive_failed",
        "cancelled",
        "session_changed",
        "map_changed",
        "observation_invalid",
        "observation_failed",
        "action_failed",
        "max_uses_reached",
        "time_budget_exhausted",
        "no_progress",
    }
)
SUCCESS_REASONS = frozenset(
    {"not_triggered", "resources_restored", "resource_full", "revived"}
)

# Action-layer failure reasons that map onto a more precise recovery terminal
# reason.  Every unmapped failure becomes ``action_failed`` with the original
# reason preserved in evidence and detail.
_ACTION_FAILURE_TERMINALS = {
    "resource_full": "resource_full",
    "cancelled": "cancelled",
    "item_unavailable": "no_suitable_item",
    "item_missing": "no_suitable_item",
    "stale_item": "no_suitable_item",
    "item_locked_or_exchanging": "no_suitable_item",
}


class RecoveryError(RuntimeError):
    """Structured recovery failure with a stable machine-readable code."""

    def __init__(self, code: str, message: str | None = None, **details: Any) -> None:
        self.code = code
        self.details = dict(details)
        super().__init__(message or code)


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _int_or_zero(value: Any) -> int:
    """Read a client-visible point as an integer; canonical snapshots omit
    zero-valued points, so absence reads as zero."""
    return value if _is_int(value) else 0


def _bounded_int(value: Any, name: str, low: int, high: int) -> int:
    if not _is_int(value) or not low <= value <= high:
        raise RecoveryError("invalid_config", f"{name} must be an integer in {low}..{high}", field=name)
    return value


def _optional_percent(value: Any, name: str) -> int | None:
    if value is None:
        return None
    return _bounded_int(value, name, 1, 100)


def _positive_number(value: Any, name: str, high: float) -> float:
    if not _is_number(value) or not math.isfinite(float(value)) or not 0 < float(value) <= high:
        raise RecoveryError(
            "invalid_config",
            f"{name} must be a finite number in (0, {high:g}]",
            field=name,
        )
    return float(value)


def _validate_preference(name: str, value: Any) -> tuple[str, ...]:
    if isinstance(value, str) or not isinstance(value, (list, tuple)):
        raise RecoveryError("invalid_config", f"{name} must be a sequence of usage classes", field=name)
    if not 1 <= len(value) <= MAX_PREFERENCE_CLASSES:
        raise RecoveryError(
            "invalid_config",
            f"{name} must hold 1..{MAX_PREFERENCE_CLASSES} usage classes",
            field=name,
        )
    for item in value:
        if not isinstance(item, str) or not 1 <= len(item) <= USAGE_CLASS_MAX_LENGTH:
            raise RecoveryError(
                "invalid_config",
                f"{name} entries must be 1..{USAGE_CLASS_MAX_LENGTH} character strings",
                field=name,
            )
    if len(set(value)) != len(value):
        raise RecoveryError("invalid_config", f"{name} entries must be distinct", field=name)
    return tuple(value)


def _reject_extra(value: Mapping[str, Any], allowed: frozenset[str], label: str) -> None:
    unknown = sorted(set(value) - allowed)
    if unknown:
        raise RecoveryError("invalid_config", f"{label} rejects fields {unknown}", fields=unknown)


class ObservationSource(Protocol):
    """Narrow observation protocol: one canonical Observatory snapshot."""

    def observe(self) -> Mapping[str, Any]: ...


class ConsumableActions(Protocol):
    """Narrow semantic consumable protocol under the shared control lease."""

    def use_item(self, slot: int, *, owner: str, timeout: float) -> Mapping[str, Any]: ...


class ReviveActions(Protocol):
    """Narrow semantic revive protocol under the shared control lease."""

    def revive(self, *, owner: str, timeout: float) -> Mapping[str, Any]: ...


class RecoveryKnowledge(Protocol):
    """Bounded read-only static-knowledge API (semantic usage classes only)."""

    def search_items(
        self,
        usage_class: str | None = None,
        query: str | None = None,
        limit: int = 20,
    ) -> list[Mapping[str, Any]]: ...


@dataclass(frozen=True)
class ConsumableCandidate:
    """One visible inventory stack selected as a semantic consumable."""

    window: str
    cell: int
    generation: int
    signature: str
    vnum: int
    count: int
    usage_class: str

    @classmethod
    def from_record(cls, record: Any, usage_class: str) -> "ConsumableCandidate | None":
        """Parse one canonical inventory record; malformed records are skipped."""
        if not isinstance(record, Mapping):
            return None
        handle = record.get("handle")
        if not isinstance(handle, Mapping):
            return None
        window = handle.get("window")
        cell = handle.get("cell")
        generation = handle.get("generation")
        signature = handle.get("signature")
        vnum = record.get("vnum")
        count = record.get("count")
        if window != INVENTORY_WINDOW:
            return None
        if not (_is_int(cell) and cell >= 0 and _is_int(generation) and generation >= 1):
            return None
        if not isinstance(signature, str) or not signature:
            return None
        if not (_is_int(vnum) and vnum >= 0 and _is_int(count) and count >= 1):
            return None
        return cls(
            window=window,
            cell=cell,
            generation=generation,
            signature=signature,
            vnum=vnum,
            count=count,
            usage_class=usage_class,
        )


@dataclass(frozen=True)
class RecoveryConfig:
    """Immutable, fully validated recovery configuration.

    ``hp_trigger_percent``/``sp_trigger_percent`` are inclusive percentage
    floors compared by integer cross-multiplication.  The preference tuples
    hold semantic usage-class names in deterministic priority order; they
    never contain vnums.  Reserve floors are per-resource visible-stack
    counts that recovery must never reduce.
    """

    hp_trigger_percent: int | None = None
    sp_trigger_percent: int | None = None
    hp_preference: tuple[str, ...] = DEFAULT_HP_PREFERENCE
    sp_preference: tuple[str, ...] = DEFAULT_SP_PREFERENCE
    hp_reserve_count: int = 0
    sp_reserve_count: int = 0
    max_uses: int = 8
    max_elapsed_seconds: float = 30.0
    no_progress_limit: int = 2
    allow_revive: bool = False
    max_revive_attempts: int = 1
    per_action_timeout_seconds: float = 5.0

    def __post_init__(self) -> None:
        for name in ("hp_preference", "sp_preference"):
            value = getattr(self, name)
            if isinstance(value, list):
                object.__setattr__(self, name, tuple(value))
        object.__setattr__(self, "hp_trigger_percent", _optional_percent(self.hp_trigger_percent, "hp_trigger_percent"))
        object.__setattr__(self, "sp_trigger_percent", _optional_percent(self.sp_trigger_percent, "sp_trigger_percent"))
        if self.hp_trigger_percent is None and self.sp_trigger_percent is None:
            raise RecoveryError("invalid_config", "at least one trigger percentage is required")
        object.__setattr__(self, "hp_preference", _validate_preference("hp_preference", self.hp_preference))
        object.__setattr__(self, "sp_preference", _validate_preference("sp_preference", self.sp_preference))
        object.__setattr__(self, "hp_reserve_count", _bounded_int(self.hp_reserve_count, "hp_reserve_count", 0, STACK_MAX))
        object.__setattr__(self, "sp_reserve_count", _bounded_int(self.sp_reserve_count, "sp_reserve_count", 0, STACK_MAX))
        object.__setattr__(self, "max_uses", _bounded_int(self.max_uses, "max_uses", 1, MAX_USES_LIMIT))
        object.__setattr__(
            self,
            "max_elapsed_seconds",
            _positive_number(self.max_elapsed_seconds, "max_elapsed_seconds", MAX_BUDGET_SECONDS),
        )
        object.__setattr__(
            self,
            "no_progress_limit",
            _bounded_int(self.no_progress_limit, "no_progress_limit", 1, MAX_NO_PROGRESS_LIMIT),
        )
        if not isinstance(self.allow_revive, bool):
            raise RecoveryError("invalid_config", "allow_revive must be a boolean", field="allow_revive")
        object.__setattr__(
            self,
            "max_revive_attempts",
            _bounded_int(self.max_revive_attempts, "max_revive_attempts", 1, MAX_REVIVE_ATTEMPTS),
        )
        object.__setattr__(
            self,
            "per_action_timeout_seconds",
            _positive_number(self.per_action_timeout_seconds, "per_action_timeout_seconds", MAX_PER_ACTION_TIMEOUT_SECONDS),
        )

    @classmethod
    def from_mapping(cls, value: Any) -> "RecoveryConfig":
        if not isinstance(value, Mapping):
            raise RecoveryError("invalid_config", "recovery config must be an object")
        allowed = frozenset(field.name for field in fields(cls))
        _reject_extra(value, allowed, "recovery config")
        kwargs: dict[str, Any] = {}
        for name in (
            "hp_trigger_percent",
            "sp_trigger_percent",
            "hp_reserve_count",
            "sp_reserve_count",
            "max_uses",
            "no_progress_limit",
            "max_revive_attempts",
        ):
            if value.get(name) is not None:
                kwargs[name] = value[name]
        for name in ("max_elapsed_seconds", "per_action_timeout_seconds"):
            if value.get(name) is not None:
                kwargs[name] = value[name]
        for name in ("hp_preference", "sp_preference"):
            if value.get(name) is not None:
                kwargs[name] = tuple(value[name])
        if "allow_revive" in value:
            kwargs["allow_revive"] = value["allow_revive"]
        return cls(**kwargs)

    def as_dict(self) -> dict[str, Any]:
        return {
            "hp_trigger_percent": self.hp_trigger_percent,
            "sp_trigger_percent": self.sp_trigger_percent,
            "hp_preference": list(self.hp_preference),
            "sp_preference": list(self.sp_preference),
            "hp_reserve_count": self.hp_reserve_count,
            "sp_reserve_count": self.sp_reserve_count,
            "max_uses": self.max_uses,
            "max_elapsed_seconds": self.max_elapsed_seconds,
            "no_progress_limit": self.no_progress_limit,
            "allow_revive": self.allow_revive,
            "max_revive_attempts": self.max_revive_attempts,
            "per_action_timeout_seconds": self.per_action_timeout_seconds,
        }

    def trigger_percent(self, resource: str) -> int | None:
        return self.hp_trigger_percent if resource == "hp" else self.sp_trigger_percent

    def preference(self, resource: str) -> tuple[str, ...]:
        return self.hp_preference if resource == "hp" else self.sp_preference

    def reserve_count(self, resource: str) -> int:
        return self.hp_reserve_count if resource == "hp" else self.sp_reserve_count


def resource_level(player: Mapping[str, Any], resource: str) -> tuple[int, int] | None:
    """Client-visible ``(value, maximum)`` for one resource, or ``None`` when
    the snapshot does not prove both.  Missing data never infers health."""
    value = player.get(RESOURCE_POINT_FIELDS[resource])
    maximum = player.get(RESOURCE_MAX_FIELDS[resource])
    if not _is_int(value) or not _is_int(maximum) or maximum <= 0:
        return None
    return value, maximum


def evaluate_triggers(config: RecoveryConfig, player: Mapping[str, Any]) -> tuple[str, ...]:
    """Resources at or below their trigger percentage, in canonical hp/sp order.

    Comparison is integer cross-multiplication ``value * 100 <= maximum *
    percent``, so exact equality triggers.  Invalid data for a configured
    resource fails closed instead of guessing a healthy state.
    """
    triggered: list[str] = []
    for resource in TRIGGER_RESOURCES:
        percent = config.trigger_percent(resource)
        if percent is None:
            continue
        level = resource_level(player, resource)
        if level is None:
            raise RecoveryError(
                "observation_invalid",
                f"{resource} trigger requires a client-visible value and positive maximum",
                resource=resource,
            )
        value, maximum = level
        if value * 100 <= maximum * percent:
            triggered.append(resource)
    return tuple(triggered)


class RecoveryPolicy:
    """Pure deterministic recovery decisions.  No clocks, no I/O, no state."""

    triggered_resources = staticmethod(evaluate_triggers)

    @staticmethod
    def select_candidate(
        config: RecoveryConfig,
        resource: str,
        snapshot: Mapping[str, Any],
        candidates_by_class: Mapping[str, tuple[int, ...]],
    ) -> ConsumableCandidate | None:
        """Pick the deterministic consumable stack for one resource.

        Preference order decides the usage class; the lowest inventory cell
        wins among that class's visible stacks.  Equipment-window records and
        foreign vnums are never eligible.  Identical inputs yield identical
        selections.
        """
        inventory = snapshot.get("inventory")
        if not isinstance(inventory, list):
            return None
        for usage_class in config.preference(resource):
            allowed = frozenset(candidates_by_class.get(usage_class) or ())
            if not allowed:
                continue
            best: ConsumableCandidate | None = None
            for record in inventory:
                candidate = ConsumableCandidate.from_record(record, usage_class)
                if candidate is None or candidate.vnum not in allowed:
                    continue
                if best is None or candidate.cell < best.cell:
                    best = candidate
            if best is not None:
                return best
        return None

    @staticmethod
    def protected_count(
        config: RecoveryConfig,
        resource: str,
        snapshot: Mapping[str, Any],
        candidates_by_class: Mapping[str, tuple[int, ...]],
    ) -> int:
        """Total visible count across every candidate stack for one resource.

        Duplicate vnums shared between preference classes are counted once.
        """
        allowed: set[int] = set()
        for usage_class in config.preference(resource):
            allowed.update(candidates_by_class.get(usage_class) or ())
        inventory = snapshot.get("inventory")
        if not isinstance(inventory, list):
            return 0
        total = 0
        for record in inventory:
            if not isinstance(record, Mapping):
                continue
            vnum = record.get("vnum")
            count = record.get("count")
            if _is_int(vnum) and vnum in allowed and _is_int(count) and count > 0:
                total += count
        return total


class RecoveryExecutor:
    """Bounded recovery runs over narrow client-visible protocols.

    The executor re-observes after every action, enforces use/time/no-progress
    bounds, detects session and map changes, and terminates with an explicit
    reason.  It holds no state between runs and never creates a second
    session tracker.
    """

    def __init__(
        self,
        observation: ObservationSource,
        consumables: ConsumableActions,
        *,
        revive: ReviveActions | None = None,
        knowledge: RecoveryKnowledge | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if observation is None or not hasattr(observation, "observe"):
            raise RecoveryError("invalid_argument", "observation must provide observe()")
        if consumables is None or not hasattr(consumables, "use_item"):
            raise RecoveryError("invalid_argument", "consumables must provide use_item()")
        if revive is not None and not hasattr(revive, "revive"):
            raise RecoveryError("invalid_argument", "revive must provide revive()")
        if knowledge is not None and not hasattr(knowledge, "search_items"):
            raise RecoveryError("invalid_argument", "knowledge must provide search_items()")
        if not callable(clock):
            raise RecoveryError("invalid_argument", "clock must be callable")
        self._observation = observation
        self._consumables = consumables
        self._revive = revive
        self._knowledge = knowledge
        self._clock = clock

    def run(
        self,
        config: RecoveryConfig,
        owner: str,
        *,
        cancel: Callable[[], bool] | None = None,
        deadline: float | None = None,
    ) -> dict[str, Any]:
        """Run one bounded recovery attempt and return its terminal result."""
        if not isinstance(config, RecoveryConfig):
            raise RecoveryError("invalid_argument", "config must be a RecoveryConfig")
        if not isinstance(owner, str) or not owner:
            raise RecoveryError("invalid_argument", "owner must be a non-empty string")
        if cancel is not None and not callable(cancel):
            raise RecoveryError("invalid_argument", "cancel must be callable")
        if deadline is not None and (not _is_number(deadline) or not math.isfinite(float(deadline))):
            raise RecoveryError("invalid_argument", "deadline must be a finite number")
        if config.allow_revive and self._revive is None:
            raise RecoveryError("invalid_argument", "revive protocol is required when allow_revive is set")

        started = self._clock()
        effective_end = started + config.max_elapsed_seconds
        if deadline is not None:
            effective_end = min(effective_end, float(deadline))

        uses = 0
        revive_attempts = 0
        observations = 0
        no_progress_streak = 0
        addressed = False
        pending_use: dict[str, Any] | None = None
        last_action_reason: str | None = None
        last_triggered: tuple[str, ...] = ()
        knowledge_error: str | None = None
        malformed_records = 0
        knowledge_cache: dict[str, tuple[int, ...]] | None = None
        baseline: dict[str, Any] = {"session": None, "map": None, "first_revision": None, "last_revision": None}
        transitions: list[dict[str, Any]] = []
        transitions_offered = 0
        evidence: list[dict[str, Any]] = []
        evidence_offered = 0

        def note(event: str, **fields: Any) -> None:
            nonlocal transitions_offered
            transitions_offered += 1
            if len(transitions) < MAX_RECOVERY_TRANSITIONS:
                row = {"event": event}
                row.update(fields)
                transitions.append(row)

        def done(reason: str) -> dict[str, Any]:
            if reason not in TERMINAL_REASONS:
                raise RecoveryError("internal_error", f"unknown terminal reason {reason!r}")
            return {
                "schema_version": RECOVERY_SCHEMA_VERSION,
                "ok": reason in SUCCESS_REASONS,
                "terminal_reason": reason,
                "owner": owner,
                "uses": uses,
                "revive_attempts": revive_attempts,
                "observations": observations,
                "no_progress_streak": no_progress_streak,
                "elapsed_seconds": round(max(0.0, self._clock() - started), 3),
                "session_generation": baseline["session"],
                "map_generation": baseline["map"],
                "view_revision_first": baseline["first_revision"],
                "view_revision_last": baseline["last_revision"],
                "resources_targeted": list(last_triggered),
                "transitions": transitions,
                "transitions_truncated": transitions_offered > len(transitions),
                "evidence": evidence,
                "evidence_truncated": evidence_offered > len(evidence),
                "detail": {
                    "last_action_reason": last_action_reason,
                    "knowledge_error": knowledge_error,
                    "malformed_knowledge_records": malformed_records,
                },
            }

        def cancelled() -> bool:
            return cancel is not None and bool(cancel())

        def next_observation() -> tuple[Mapping[str, Any] | None, str | None]:
            nonlocal observations
            try:
                view = self._observation.observe()
            except ObservationError as error:
                return None, "session_changed" if error.code == "session_changed" else "observation_failed"
            except Exception:
                return None, "observation_failed"
            if not isinstance(view, Mapping):
                return None, "observation_invalid"
            session = view.get("session_generation")
            map_generation = view.get("map_generation")
            revision = view.get("view_revision")
            player = view.get("player")
            inventory = view.get("inventory")
            if not (
                _is_int(session)
                and session >= 0
                and _is_int(map_generation)
                and map_generation >= 0
                and _is_int(revision)
                and revision >= 0
                and isinstance(player, Mapping)
                and isinstance(inventory, list)
            ):
                return None, "observation_invalid"
            if baseline["session"] is None:
                baseline["session"] = session
                baseline["map"] = map_generation
                baseline["first_revision"] = revision
            elif session != baseline["session"]:
                return None, "session_changed"
            elif map_generation != baseline["map"]:
                return None, "map_changed"
            observations += 1
            baseline["last_revision"] = revision
            return view, None

        def candidates_for(resource: str) -> tuple[Mapping[str, tuple[int, ...]] | None, str | None]:
            """Resolve the requested resource's usage classes lazily, caching per class."""
            nonlocal knowledge_cache, knowledge_error, malformed_records
            if self._knowledge is None:
                knowledge_error = "knowledge_store_unavailable"
                return None, "knowledge_unavailable"
            if knowledge_cache is None:
                knowledge_cache = {}
            preference = config.preference(resource)
            try:
                for usage_class in preference:
                    if usage_class in knowledge_cache:
                        continue
                    records = self._knowledge.search_items(usage_class=usage_class, limit=KNOWLEDGE_SEARCH_LIMIT)
                    vnums: list[int] = []
                    for record in records or ():
                        vnum = record.get("vnum") if isinstance(record, Mapping) else None
                        if (
                            _is_int(vnum)
                            and vnum >= 0
                            and record.get("usage_class") == usage_class
                        ):
                            vnums.append(vnum)
                        else:
                            malformed_records += 1
                    knowledge_cache[usage_class] = tuple(sorted(set(vnums)))
            except Exception as error:
                knowledge_error = str(error)[:120] or type(error).__name__
                return None, "knowledge_unavailable"
            return {cls: knowledge_cache.get(cls, ()) for cls in preference}, None

        def invoke_use(candidate: ConsumableCandidate, timeout: float) -> Mapping[str, Any]:
            try:
                result = self._consumables.use_item(candidate.cell, owner=owner, timeout=timeout)
            except Exception as error:
                code = getattr(error, "code", None)
                result = {"ok": False, "reason": code if isinstance(code, str) and code else "internal_error"}
            if not isinstance(result, Mapping):
                return {"ok": False, "reason": "invalid_action_result"}
            return result

        def handle_death() -> str:
            """Death branch: revive within bounds or terminate.  Always terminal."""
            nonlocal revive_attempts, addressed
            addressed = True
            if not config.allow_revive:
                note("death", revive="not_permitted")
                return "player_dead"
            while True:
                if cancelled():
                    return "cancelled"
                if self._clock() >= effective_end:
                    return "time_budget_exhausted"
                if revive_attempts >= config.max_revive_attempts:
                    note("death", revive="exhausted", attempts=revive_attempts)
                    return "revive_failed"
                revive_attempts += 1
                remaining = max(0.001, effective_end - self._clock())
                note("revive_sent", attempt=revive_attempts)
                try:
                    result = self._revive.revive(owner=owner, timeout=min(config.per_action_timeout_seconds, remaining))
                except Exception as error:
                    code = getattr(error, "code", None)
                    result = {"ok": False, "reason": code if isinstance(code, str) and code else "internal_error"}
                reason = str(result.get("reason") or "") if isinstance(result, Mapping) else ""
                if isinstance(result, Mapping) and result.get("ok") is True:
                    snapshot, error = next_observation()
                    if error is not None:
                        return error
                    if snapshot["player"].get("dead") is not True:
                        note("revived", attempt=revive_attempts)
                        return "revived"
                    note("revive_still_dead", attempt=revive_attempts)
                else:
                    note("revive_failed", attempt=revive_attempts, action_reason=reason[:64])
                    if reason == "cancelled":
                        return "cancelled"

        note("run_started", owner=owner)
        while True:
            if cancelled():
                return done("cancelled")
            if self._clock() >= effective_end:
                return done("time_budget_exhausted")
            snapshot, error = next_observation()
            if error is not None:
                return done(error)
            player = snapshot["player"]
            if pending_use is not None:
                progressed = _use_progressed(pending_use["player"], player, pending_use["resources"])
                settled = _direct_progress(pending_use["player"], player, pending_use["resource"])
                evidence_offered += 1
                if len(evidence) < MAX_RECOVERY_EVIDENCE:
                    evidence.append(
                        {
                            "event": "use_progress",
                            "resource": pending_use["resource"],
                            "use_index": pending_use["use"],
                            "progressed": progressed,
                            "settled": settled,
                            "hp_before": _int_or_zero(pending_use["player"].get("hp")),
                            "hp_after": _int_or_zero(player.get("hp")),
                            "sp_before": _int_or_zero(pending_use["player"].get("sp")),
                            "sp_after": _int_or_zero(player.get("sp")),
                        }
                    )
                if progressed:
                    no_progress_streak = 0
                    if settled:
                        note("progress", use=pending_use["use"], gained=True, settled=True)
                        pending_use = None
                    else:
                        # Delayed potion queued progress; wait for the real HP/SP
                        # rise before deciding whether another use is useful.
                        note("progress", use=pending_use["use"], gained=True, settled=False)
                        continue
                else:
                    no_progress_streak += 1
                    note("progress", use=pending_use["use"], gained=False, streak=no_progress_streak)
                    if no_progress_streak >= config.no_progress_limit:
                        return done("no_progress")
                pending_use = None
            if player.get("dead") is True:
                return done(handle_death())
            try:
                triggered = evaluate_triggers(config, player)
            except RecoveryError:
                return done("observation_invalid")
            last_triggered = triggered
            if not triggered:
                return done("resources_restored" if addressed else "not_triggered")
            if uses >= config.max_uses:
                return done("max_uses_reached")
            resource = triggered[0]
            class_map, knowledge_failure = candidates_for(resource)
            if knowledge_failure is not None:
                return done(knowledge_failure)
            candidate = RecoveryPolicy.select_candidate(config, resource, snapshot, class_map)
            if candidate is None:
                return done("no_suitable_item")
            protected = RecoveryPolicy.protected_count(config, resource, snapshot, class_map)
            if protected <= config.reserve_count(resource):
                return done("reserve_floor")
            remaining = effective_end - self._clock()
            if remaining <= 0:
                return done("time_budget_exhausted")
            timeout = min(config.per_action_timeout_seconds, remaining)
            uses += 1
            addressed = True
            note("use_sent", resource=resource, cell=candidate.cell, usage_class=candidate.usage_class)
            result = invoke_use(candidate, timeout)
            reason = str(result.get("reason") or "")
            last_action_reason = reason or None
            evidence_offered += 1
            if len(evidence) < MAX_RECOVERY_EVIDENCE:
                evidence.append(
                    {
                        "resource": resource,
                        "window": candidate.window,
                        "cell": candidate.cell,
                        "generation": candidate.generation,
                        "signature": candidate.signature,
                        "vnum": candidate.vnum,
                        "count_before": candidate.count,
                        "usage_class": candidate.usage_class,
                        "action_ok": result.get("ok") is True,
                        "action_reason": reason[:64],
                        "use_index": uses,
                    }
                )
            note("use_result", resource=resource, action_ok=result.get("ok") is True, action_reason=reason[:64])
            if result.get("ok") is not True:
                return done(_ACTION_FAILURE_TERMINALS.get(reason, "action_failed"))
            pending_use = {"player": player, "resources": triggered, "resource": resource, "use": uses}


def _use_progressed(before: Mapping[str, Any], after: Mapping[str, Any], resources: tuple[str, ...]) -> bool:
    """Whether any addressed resource rose client-visibly after one use.

    A delayed consumable progresses when its recovery accumulator rises; a
    no-delay consumable progresses when direct HP/SP rises.  Recovery ticks
    draining an accumulator into the direct point also count, because the
    direct value rises.  Absent point fields read as zero.
    """
    for resource in resources:
        direct = RESOURCE_POINT_FIELDS[resource]
        if _int_or_zero(after.get(direct)) > _int_or_zero(before.get(direct)):
            return True
        accumulator = RESOURCE_RECOVERY_FIELDS[resource]
        if _int_or_zero(after.get(accumulator)) > _int_or_zero(before.get(accumulator)):
            return True
    return False


def _direct_progress(before: Mapping[str, Any], after: Mapping[str, Any], resource: str) -> bool:
    """Whether the addressed resource's direct HP/SP rose client-visibly.

    Recovery-tick drain into the point also counts as a settled rise: the
    accumulator falls while the direct value rises.  Absent fields read as
    zero.  Only the addressed resource is inspected.
    """
    direct = RESOURCE_POINT_FIELDS[resource]
    if _int_or_zero(after.get(direct)) > _int_or_zero(before.get(direct)):
        return True
    return False


__all__ = [
    "ConsumableActions",
    "ConsumableCandidate",
    "DEFAULT_HP_PREFERENCE",
    "DEFAULT_SP_PREFERENCE",
    "HP_RECOVERY_POINT_ID",
    "INVENTORY_WINDOW",
    "KNOWLEDGE_SEARCH_LIMIT",
    "MAX_BUDGET_SECONDS",
    "MAX_NO_PROGRESS_LIMIT",
    "MAX_PER_ACTION_TIMEOUT_SECONDS",
    "MAX_PREFERENCE_CLASSES",
    "MAX_RECOVERY_EVIDENCE",
    "MAX_RECOVERY_TRANSITIONS",
    "MAX_REVIVE_ATTEMPTS",
    "MAX_USES_LIMIT",
    "ObservationSource",
    "RECOVERY_SCHEMA_VERSION",
    "RESOURCE_MAX_FIELDS",
    "RESOURCE_POINT_FIELDS",
    "RESOURCE_RECOVERY_FIELDS",
    "RecoveryConfig",
    "RecoveryError",
    "RecoveryExecutor",
    "RecoveryKnowledge",
    "RecoveryPolicy",
    "SP_RECOVERY_POINT_ID",
    "SUCCESS_REASONS",
    "TERMINAL_REASONS",
    "TRIGGER_RESOURCES",
    "evaluate_triggers",
    "resource_level",
]
