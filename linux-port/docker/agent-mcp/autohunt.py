"""Bounded, client-visible AutoHunt orchestration.

AutoHunt is intentionally a job controller, not a privileged game shortcut.  It
selects only actors and drops present in the authenticated client's PlayerView
and delegates every mutation to :mod:`semantic_actions`.
"""

from __future__ import annotations

import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Mapping

from semantic_actions import (
    ActionError,
    LogicalGroundItem,
    LogicalTarget,
    Position,
    SemanticActionLayer,
    ground_item_ownership_allows_pickup,
)

try:
    from .recovery import (
        INVENTORY_WINDOW,
        RecoveryConfig,
        RecoveryError,
        RecoveryExecutor,
        evaluate_triggers,
    )
except ImportError:
    from recovery import (
        INVENTORY_WINDOW,
        RecoveryConfig,
        RecoveryError,
        RecoveryExecutor,
        evaluate_triggers,
    )

PACK_CLUSTER_RADIUS = 800
PACK_REACQUIRE_SECONDS = 3.0
DROP_PUBLICATION_SECONDS = 2.0
MAX_JOB_TRANSITIONS = 256
MAX_JOB_ACTION_TRACE = 512
MAX_RETAINED_JOBS = 16
MAX_JOB_RECOVERY_HISTORY = 32



class AutoHuntState(str, Enum):
    CREATED = "created"
    INITIALIZING = "initializing"
    SEEKING = "seeking"
    APPROACHING = "approaching"
    ATTACKING = "attacking"
    LOOTING = "looting"
    STOPPING = "stopping"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


# Stable AutoHunt stop codes for failed recovery decisions.  Successful
# terminals resume the hunt and never appear here; details remain in the
# bounded recovery history while this mapping fixes the job-level taxonomy.
_RECOVERY_STOP_CODES = {
    "cancelled": "cancelled",
    "player_dead": "player_dead",
    "revive_failed": "revive_failed",
    "session_changed": "recovery_session_changed",
    "map_changed": "map_changed",
    "no_suitable_item": "recovery_item_unavailable",
    "knowledge_unavailable": "recovery_item_unavailable",
    "reserve_floor": "recovery_item_unavailable",
    "no_progress": "recovery_no_progress",
    "max_uses_reached": "recovery_exhausted",
    "action_failed": "recovery_exhausted",
    "time_budget_exhausted": "recovery_timeout",
    "observation_invalid": "session_invalid",
    "observation_failed": "session_invalid",
}


@dataclass(frozen=True)
class CircleArea:
    map_index: int | None
    center: Position
    radius: int

    def contains(self, view: Mapping[str, Any], position: Position, *, tolerance: int = 0) -> bool:
        identity = view.get("map_identity")
        if self.map_index is not None and (
            not isinstance(identity, Mapping)
            or identity.get("source") not in {"client_packet", "client_map_resolver"}
            or identity.get("map_index") != self.map_index
        ):
            return False
        return self.center.distance_to(position) <= self.radius + tolerance

    def as_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {"type": "circle", "center": self.center.as_dict(), "radius": self.radius}
        if self.map_index is not None:
            result["map_index"] = self.map_index
        return result


@dataclass(frozen=True)
class TargetSelector:
    allowed_races: frozenset[int] = frozenset()
    excluded_races: frozenset[int] = frozenset()
    allowed_names: frozenset[str] = frozenset()
    min_level: int | None = None
    max_level: int | None = None
    priority: str = "nearest"
    max_shape_distance: int | None = None
    max_target_distance: int = 1200

    def accepts(self, target: LogicalTarget, view: Mapping[str, Any], area: CircleArea) -> bool:
        player = view.get("player")
        if not isinstance(player, Mapping):
            return False
        if not target.alive or not target.attackable or target.entity_type != "monster":
            return False
        if self.allowed_races and target.race not in self.allowed_races:
            return False
        if target.race in self.excluded_races:
            return False
        if self.allowed_names and target.name not in self.allowed_names:
            return False
        if self.max_shape_distance is not None and area.center.distance_to(target.position) > self.max_shape_distance:
            return False
        try:
            player_position = Position.from_value(player)
        except ActionError:
            return False
        if player_position.distance_to(target.position) > self.max_target_distance:
            return False
        level = target_level(target)
        if self.min_level is not None and (level is None or level < self.min_level):
            return False
        if self.max_level is not None and (level is None or level > self.max_level):
            return False
        return area.contains(view, target.position)

    def sort_key(self, target: LogicalTarget, player: Mapping[str, Any]) -> tuple[Any, ...]:
        player_position = Position.from_value(player)
        distance = player_position.distance_to(target.position)
        level = target_level(target)
        if self.priority == "lowest_level":
            return (level if level is not None else 2**31, distance, target.vid)
        if self.priority == "highest_level":
            return (-(level if level is not None else -1), distance, target.vid)
        if self.priority == "lowest_hp":
            return (target.hp_percent if target.hp_percent is not None else 101, distance, target.vid)
        return (distance, target.vid)


@dataclass(frozen=True)
class LootPolicy:
    enabled: bool = True
    allowed_item_vnums: frozenset[int] = frozenset()
    excluded_item_vnums: frozenset[int] = frozenset()
    ownership_only: bool = True
    max_detour_distance: int = 600

    def accepts(self, item: LogicalGroundItem, area: CircleArea, anchor: Position) -> bool:
        if not self.enabled:
            return False
        if self.allowed_item_vnums and item.vnum not in self.allowed_item_vnums:
            return False
        if item.vnum in self.excluded_item_vnums:
            return False
        return anchor.distance_to(item.position) <= self.max_detour_distance


@dataclass(frozen=True)
class AutoHuntConfig:
    area: CircleArea
    target: TargetSelector = TargetSelector()
    loot: LootPolicy = LootPolicy()
    duration_seconds: int = 120
    max_kills: int | None = None
    max_target_failures: int = 2
    max_consecutive_action_errors: int = 5
    no_target_seconds: int = 30
    hp_below_percent: int | None = None
    sp_below_percent: int | None = None
    poll_seconds: float = 0.25
    finish_send_stop: bool = True
    finish_return_to_anchor: bool = False
    recovery: RecoveryConfig | None = None

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "AutoHuntConfig":
        if not isinstance(value, Mapping):
            raise ActionError("invalid_config", "autohunt config must be an object")
        _reject_extra(
            value,
            {"area", "target", "loot", "duration_seconds", "max_kills", "max_target_failures", "max_consecutive_action_errors", "no_target_seconds", "hp_below_percent", "sp_below_percent", "poll_seconds", "stop_conditions", "finish", "recovery"},
            "config",
        )
        area_raw = value.get("area")
        if not isinstance(area_raw, Mapping):
            raise ActionError("invalid_config", "area must be an object")
        _reject_extra(area_raw, {"type", "map_index", "center", "radius"}, "area")
        if area_raw.get("type", "circle") != "circle":
            raise ActionError("invalid_config", "area must be a circle")
        center = Position.from_value(area_raw.get("center"), name="area center")
        radius = _bounded_int(area_raw.get("radius"), "area radius", 1, 10000)
        map_index = area_raw.get("map_index")
        if map_index is not None:
            map_index = _bounded_int(map_index, "area map_index", 0, 2**31 - 1)
        area = CircleArea(map_index, center, radius)

        target_raw = value.get("target", {})
        if not isinstance(target_raw, Mapping):
            raise ActionError("invalid_config", "target must be an object")
        _reject_extra(
            target_raw,
            {"allowed_races", "allowed_race_vnums", "excluded_races", "allowed_names", "min_level", "max_level", "priority", "max_shape_distance", "max_target_distance"},
            "target",
        )
        if "allowed_races" in target_raw and "allowed_race_vnums" in target_raw:
            raise ActionError("invalid_config", "target cannot define both allowed_races and allowed_race_vnums")
        allowed_races = _int_set(target_raw.get("allowed_races", target_raw.get("allowed_race_vnums", [])), "allowed_races", 0, 2**31 - 1)
        excluded_races = _int_set(target_raw.get("excluded_races", []), "excluded_races", 0, 2**31 - 1)
        allowed_names = _string_set(target_raw.get("allowed_names", []), "allowed_names")
        min_level = _optional_bounded_int(target_raw.get("min_level"), "min_level", 0, 255)
        max_level = _optional_bounded_int(target_raw.get("max_level"), "max_level", 0, 255)
        if min_level is not None and max_level is not None and min_level > max_level:
            raise ActionError("invalid_config", "min_level cannot exceed max_level")
        priority = target_raw.get("priority", "nearest")
        if priority not in {"nearest", "lowest_level", "highest_level", "lowest_hp"}:
            raise ActionError("invalid_config", "target priority is not supported")
        max_shape_distance = _optional_bounded_int(target_raw.get("max_shape_distance"), "max_shape_distance", 1, radius)
        max_target_distance = _bounded_int(target_raw.get("max_target_distance", 1200), "max_target_distance", 1, 10000)
        target = TargetSelector(allowed_races, excluded_races, allowed_names, min_level, max_level, priority, max_shape_distance, max_target_distance)

        loot_raw = value.get("loot", {})
        if not isinstance(loot_raw, Mapping):
            raise ActionError("invalid_config", "loot must be an object")
        _reject_extra(loot_raw, {"enabled", "allowed_item_vnums", "excluded_item_vnums", "ownership_only", "max_detour_distance"}, "loot")
        loot = LootPolicy(
            enabled=_bool_field(loot_raw.get("enabled", True), "loot.enabled"),
            allowed_item_vnums=frozenset(_int_set(loot_raw.get("allowed_item_vnums", []), "allowed_item_vnums", 0, 2**31 - 1)),
            excluded_item_vnums=frozenset(_int_set(loot_raw.get("excluded_item_vnums", []), "excluded_item_vnums", 0, 2**31 - 1)),
            ownership_only=_bool_field(loot_raw.get("ownership_only", True), "loot.ownership_only"),
            max_detour_distance=_bounded_int(loot_raw.get("max_detour_distance", 600), "loot.max_detour_distance", 0, 2500),
        )
        if loot.allowed_item_vnums & loot.excluded_item_vnums:
            raise ActionError("invalid_config", "loot allow and exclude lists overlap")

        stop_raw = value.get("stop_conditions", {})
        if not isinstance(stop_raw, Mapping):
            raise ActionError("invalid_config", "stop_conditions must be an object")
        _reject_extra(
            stop_raw,
            {"max_target_failures", "max_consecutive_action_errors", "no_target_seconds", "hp_below_percent", "sp_below_percent", "poll_seconds"},
            "stop_conditions",
        )
        duration = _bounded_int(value.get("duration_seconds", 120), "duration_seconds", 1, 600)
        max_kills = _optional_bounded_int(value.get("max_kills"), "max_kills", 1, 10000)
        max_target_failures = _bounded_int(stop_raw.get("max_target_failures", value.get("max_target_failures", 2)), "max_target_failures", 1, 32)
        max_errors = _bounded_int(stop_raw.get("max_consecutive_action_errors", value.get("max_consecutive_action_errors", 5)), "max_consecutive_action_errors", 1, 32)
        no_target = _bounded_int(stop_raw.get("no_target_seconds", value.get("no_target_seconds", 30)), "no_target_seconds", 1, 600)
        hp_below = _optional_bounded_int(stop_raw.get("hp_below_percent"), "hp_below_percent", 1, 100)
        sp_below = _optional_bounded_int(stop_raw.get("sp_below_percent"), "sp_below_percent", 1, 100)
        poll = stop_raw.get("poll_seconds", value.get("poll_seconds", 0.25))
        if isinstance(poll, bool) or not isinstance(poll, (int, float)) or not 0.05 <= float(poll) <= 2.0:
            raise ActionError("invalid_config", "poll_seconds must be between 0.05 and 2")
        finish_raw = value.get("finish", {})
        if not isinstance(finish_raw, Mapping):
            raise ActionError("invalid_config", "finish must be an object")
        _reject_extra(finish_raw, {"send_stop", "return_to_anchor"}, "finish")
        recovery_raw = value.get("recovery")
        recovery: RecoveryConfig | None = None
        if recovery_raw is not None:
            if not isinstance(recovery_raw, Mapping):
                raise ActionError("invalid_config", "recovery must be an object")
            try:
                recovery = RecoveryConfig.from_mapping(recovery_raw)
            except RecoveryError as error:
                code = getattr(error, "code", None)
                raise ActionError(code if isinstance(code, str) and code else "invalid_config", f"recovery config rejected: {error}") from error
        return cls(
            area=area,
            target=target,
            loot=loot,
            duration_seconds=duration,
            max_kills=max_kills,
            max_target_failures=max_target_failures,
            max_consecutive_action_errors=max_errors,
            no_target_seconds=no_target,
            hp_below_percent=hp_below,
            sp_below_percent=sp_below,
            poll_seconds=float(poll),
            finish_send_stop=_bool_field(finish_raw.get("send_stop", True), "finish.send_stop"),
            finish_return_to_anchor=_bool_field(finish_raw.get("return_to_anchor", False), "finish.return_to_anchor"),
            recovery=recovery,
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "area": self.area.as_dict(),
            "target": {
                "allowed_races": sorted(self.target.allowed_races),
                "excluded_races": sorted(self.target.excluded_races),
                "allowed_names": sorted(self.target.allowed_names),
                "min_level": self.target.min_level,
                "max_level": self.target.max_level,
                "priority": self.target.priority,
                "max_shape_distance": self.target.max_shape_distance,
                "max_target_distance": self.target.max_target_distance,
            },
            "loot": {
                "enabled": self.loot.enabled,
                "allowed_item_vnums": sorted(self.loot.allowed_item_vnums),
                "excluded_item_vnums": sorted(self.loot.excluded_item_vnums),
                "ownership_only": self.loot.ownership_only,
                "max_detour_distance": self.loot.max_detour_distance,
            },
            "duration_seconds": self.duration_seconds,
            "max_kills": self.max_kills,
            "stop_conditions": {
                "max_target_failures": self.max_target_failures,
                "max_consecutive_action_errors": self.max_consecutive_action_errors,
                "no_target_seconds": self.no_target_seconds,
                "hp_below_percent": self.hp_below_percent,
                "sp_below_percent": self.sp_below_percent,
                "poll_seconds": self.poll_seconds,
            },
            "finish": {"send_stop": self.finish_send_stop, "return_to_anchor": self.finish_return_to_anchor},
            "recovery": self.recovery.as_dict() if self.recovery is not None else None,
        }


_RECOVERY_PROVENANCE = "client_packets"


class _SemanticRecoveryObservation:
    """Projects the authenticated raw PlayerView onto the recovery
    ObservationSource protocol.

    The projection copies only client-visible fields the executor reads
    (identity generations, player points, inventory stacks).  Inventory
    handles are rebuilt from the visible slot/vnum/count on every
    observation, so recovery always addresses the latest visible stack and
    can never act on a stale handle.  Recovery-accumulator points are not
    exposed by raw views today, so delayed-consumable progress is evidenced
    by the direct HP/SP rise; no accumulator value is invented here.
    """

    def __init__(self, layer: SemanticActionLayer) -> None:
        self._layer = layer

    def observe(self) -> dict[str, Any]:
        view = self._layer.observe()
        session = view.get("session_generation")
        if isinstance(session, bool) or not isinstance(session, int) or session < 0:
            session = 0
        map_generation = view.get("map_generation")
        if isinstance(map_generation, bool) or not isinstance(map_generation, int) or map_generation < 0:
            map_generation = 0
        revision = view.get("sequence")
        if isinstance(revision, bool) or not isinstance(revision, int) or revision < 0:
            revision = 0
        inventory: list[dict[str, Any]] = []
        raw_inventory = view.get("inventory")
        if isinstance(raw_inventory, list):
            for record in raw_inventory:
                projected = _project_inventory_record(record, session, revision)
                if projected is not None:
                    inventory.append(projected)
        player = view.get("player")
        return {
            "session_generation": session,
            "map_generation": map_generation,
            "view_revision": revision,
            "source": "semantic_action_layer",
            "player": dict(player) if isinstance(player, Mapping) else {},
            "inventory": inventory,
            "equipment": [],
        }


def _project_inventory_record(record: Any, session: int, revision: int) -> dict[str, Any] | None:
    if not isinstance(record, Mapping):
        return None
    slot = record.get("slot")
    vnum = record.get("vnum")
    count = record.get("count")
    if (
        isinstance(slot, bool) or not isinstance(slot, int) or slot < 0
        or isinstance(vnum, bool) or not isinstance(vnum, int) or vnum < 0
        or isinstance(count, bool) or not isinstance(count, int) or count < 1
    ):
        return None
    return {
        "handle": {
            "window": INVENTORY_WINDOW,
            "cell": slot,
            "generation": 1,
            "first_seen_revision": 0,
            "view_revision": revision,
            "session_generation": session,
            "signature": f"{INVENTORY_WINDOW}/{slot}/{vnum}/{count}",
        },
        "vnum": vnum,
        "count": count,
        "sockets": [],
        "attributes": [],
        "flags": {},
        "equipped": False,
        "provenance": _RECOVERY_PROVENANCE,
    }


class _SemanticRecoveryConsumables:
    """ConsumableActions adapter: one exact visible slot under the shared lease."""

    def __init__(self, layer: SemanticActionLayer) -> None:
        self._layer = layer

    def use_item(self, slot: int, *, owner: str, timeout: float) -> Mapping[str, Any]:
        return self._layer.use_item(slot, timeout=timeout, owner=owner)


class _SemanticRecoveryRevive:
    """ReviveActions adapter: the normal client revive under the shared lease."""

    def __init__(self, layer: SemanticActionLayer) -> None:
        self._layer = layer

    def revive(self, *, owner: str, timeout: float) -> Mapping[str, Any]:
        return self._layer.revive(timeout=timeout, owner=owner)


def build_recovery_executor(
    layer: SemanticActionLayer,
    *,
    clock: Callable[[], float] = time.monotonic,
    allow_revive: bool = False,
    knowledge: Any = None,
) -> RecoveryExecutor:
    """Assemble the default in-process recovery executor over one layer.

    Adapters run through the layer's control lease, so a recovery nested in
    an AutoHunt job shares the job's owner.  ``knowledge`` must be injected
    by the integrator; without it the executor fails closed with
    ``knowledge_unavailable`` instead of guessing consumable identities.
    """
    return RecoveryExecutor(
        _SemanticRecoveryObservation(layer),
        _SemanticRecoveryConsumables(layer),
        revive=_SemanticRecoveryRevive(layer) if allow_revive else None,
        knowledge=knowledge,
        clock=clock,
    )


@dataclass
class AutoHuntJob:
    layer: SemanticActionLayer
    config: AutoHuntConfig
    job_id: str = field(default_factory=lambda: f"autohunt-{uuid.uuid4().hex}")
    clock: Callable[[], float] = time.monotonic
    sleeper: Callable[[float], None] = time.sleep
    state: AutoHuntState = AutoHuntState.CREATED
    state_reason: str = "created"
    transitions: deque[dict[str, Any]] = field(
        default_factory=lambda: deque(maxlen=MAX_JOB_TRANSITIONS)
    )
    action_trace: deque[dict[str, Any]] = field(
        default_factory=lambda: deque(maxlen=MAX_JOB_ACTION_TRACE)
    )
    kills: int = 0
    attacks: int = 0
    target_failures: int = 0
    action_errors: int = 0
    pickups: int = 0
    visible_eligible_drops: int = 0
    pickup_attempts: int = 0
    pickup_successes: int = 0
    skipped_unowned_items: int = 0
    skipped_unreachable_items: int = 0
    stale_disappeared_items: int = 0
    inventory_pressure_skips: int = 0
    skipped_unreachable_targets: int = 0
    selected_targets: int = 0
    combo_chains: int = 0
    combo_stages: int = 0
    multi_victim_swings: int = 0
    finisher_count: int = 0
    push_sync_count: int = 0
    last_combo_motion_index: int = 0
    last_victims_hit: list[int] = field(default_factory=list)
    start_position: Position | None = None
    _unreachable_target_handles: set[tuple[int, int]] = field(default_factory=set, repr=False)
    final_position: Position | None = None
    anchor: Position | None = None
    start_map_generation: Any = None
    result: dict[str, Any] | None = None
    recovery_executor: Any = field(default=None, repr=False)
    recovery_attempts: int = 0
    recovery_successes: int = 0
    recovery_failures: int = 0
    recovery_item_uses: int = 0
    recovery_revive_attempts: int = 0
    recovery_observations: int = 0
    recovery_elapsed_seconds: float = 0.0
    recovery_history: deque[dict[str, Any]] = field(
        default_factory=lambda: deque(maxlen=MAX_JOB_RECOVERY_HISTORY)
    )
    recovery_history_truncated: bool = False
    last_recovery: dict[str, Any] | None = None
    _cancel_event: threading.Event = field(default_factory=threading.Event, repr=False)
    _pack_vids: set[int] = field(default_factory=set, repr=False)
    _pack_missing_since: float | None = field(default=None, repr=False)
    _lock: threading.RLock = field(default_factory=threading.RLock, repr=False)

    def __post_init__(self) -> None:
        if self.config.recovery is None:
            self.recovery_executor = None
        elif self.recovery_executor is None:
            self.recovery_executor = build_recovery_executor(
                self.layer,
                clock=self.clock,
                allow_revive=self.config.recovery.allow_revive,
            )

    def cancel(self) -> bool:
        with self._lock:
            if self.state in {AutoHuntState.COMPLETED, AutoHuntState.FAILED, AutoHuntState.CANCELLED}:
                return False
            self._cancel_event.set()
            self.layer.cancel(self.job_id)
            return True

    def status(self) -> dict[str, Any]:
        with self._lock:
            result = dict(self.result or {})
            return {
                "job_id": self.job_id,
                "state": self.state.value,
                "reason": self.state_reason,
                "kills": self.kills,
                "attacks": self.attacks,
                "target_failures": self.target_failures,
                "action_errors": self.action_errors,
                "pickups": self.pickups,
                "visible_eligible_drops": self.visible_eligible_drops,
                "pickup_attempts": self.pickup_attempts,
                "pickup_successes": self.pickup_successes,
                "skipped_unowned_items": self.skipped_unowned_items,
                "skipped_unreachable_items": self.skipped_unreachable_items,
                "stale_disappeared_items": self.stale_disappeared_items,
                "inventory_pressure_skips": self.inventory_pressure_skips,
                "skipped_unreachable_targets": self.skipped_unreachable_targets,
                "selected_targets": self.selected_targets,
                "combo_chains": self.combo_chains,
                "combo_stages": self.combo_stages,
                "multi_victim_swings": self.multi_victim_swings,
                "finisher_count": self.finisher_count,
                "push_sync_count": self.push_sync_count,
                "last_combo_motion_index": self.last_combo_motion_index,
                "last_victims_hit": list(self.last_victims_hit),
                "pack_targets_remaining": len(self._pack_vids),
                **({"recovery": self._recovery_summary()} if self.config.recovery is not None else {}),
                **result,
            }

    def run(self) -> dict[str, Any]:
        started = self.clock()
        deadline = started + self.config.duration_seconds
        finish_actions_done = False
        try:
            with self.layer.lease.hold(self.job_id):
                self._set_state(AutoHuntState.INITIALIZING, "job_started")
                view = self.layer.observe()
                self._require_area(view)
                self.start_position = Position.from_value(view["player"])
                self.anchor = self.start_position
                self._set_state(AutoHuntState.SEEKING, "initial_state_ready", view)
                no_target_started = self.clock()
                consecutive_errors = 0
                self.start_map_generation = view.get("map_generation")
                while self.clock() < deadline:
                    self._check_stop(deadline)
                    view = self.layer.observe()
                    self._require_area(view)
                    player = view["player"]
                    if bool(player.get("dead")):
                        if self._recovery_decision(view, deadline, "loop_observation"):
                            continue
                        raise ActionError("player_dead", "player died during AutoHunt")
                    if self._recovery_decision(view, deadline, "pre_attack"):
                        # Resources were restored client-visibly; rescan before
                        # locking a target instead of trusting the stale scan.
                        continue
                    if (
                        self.config.max_kills is not None
                        and self.kills >= self.config.max_kills
                        and not self._pack_vids
                    ):
                        break
                    target = self._select_candidate(view)
                    if target is None:
                        if self.clock() - no_target_started >= self.config.no_target_seconds:
                            raise ActionError("no_target_timeout", "no eligible visible target appeared")
                        self._set_state(AutoHuntState.SEEKING, "no_eligible_target", view)
                        self.sleeper(self.config.poll_seconds)
                        continue
                    no_target_started = self.clock()
                    self.selected_targets += 1
                    self._set_state(AutoHuntState.ATTACKING, "automatic_target_locked", view, target)
                    attack = self.layer.attack_until(
                        target,
                        {"max_attempts": 32, "hp_below_percent": self._stop_hp(view), "sp_below_percent": self._stop_sp(view)},
                        timeout=min(30.0, max(1.0, deadline - self.clock())),
                        owner=self.job_id,
                    )
                    self._record_action_result("attack_until", attack)
                    self.attacks += int(attack.get("attempts", 0))
                    self._merge_combo_result(attack)
                    if not attack.get("ok"):
                        self._record_action_error(attack)
                        reason = str(attack.get("reason", "attack_failed"))
                        if reason in {"target_lost", "target_replaced"}:
                            self.target_failures += 1
                            if self.target_failures >= self.config.max_target_failures:
                                raise ActionError("target_failures", "target repeatedly disappeared during attack")
                            continue
                        if reason == "crc_unavailable":
                            raise ActionError("crc_unavailable", "attack CRC is not runtime-verified")
                        if reason in {"hp_threshold", "sp_threshold", "player_dead"}:
                            if self.recovery_executor is not None:
                                crossed = self.layer.observe()
                                self._require_area(crossed)
                                if self._recovery_decision(crossed, deadline, f"attack_{reason}"):
                                    continue
                            raise ActionError(reason, "AutoHunt stop condition reached")
                        if reason in {"map_changed", "outside_area"}:
                            raise ActionError(reason, "AutoHunt stop condition reached")
                        if consecutive_errors >= self.config.max_consecutive_action_errors:
                            raise ActionError("action_errors", "too many consecutive client action errors")
                        consecutive_errors += 1
                        continue
                    consecutive_errors = 0
                    self.target_failures = 0
                    if attack.get("reason") not in {"target_dead", "target_lost", "target_disappeared"}:
                        # A bounded attack job must not treat an ambiguous response
                        # as a kill; continue only after a fresh visible scan.
                        self._set_state(AutoHuntState.SEEKING, "attack_result_requires_rescan", view, target)
                        continue
                    if attack.get("reason") == "target_lost":
                        self.target_failures += 1
                        continue
                    view = self.layer.observe()
                    self._require_area(view)
                    if bool(view["player"].get("dead")):
                        if self._recovery_decision(view, deadline, "post_combat_death"):
                            self._pack_vids.discard(target.vid)
                            continue
                        raise ActionError("player_dead", "player died during AutoHunt")
                    if self._recovery_decision(view, deadline, "post_combat"):
                        # A threshold crossed during the final swing; the
                        # client-visible target death stands and loot proceeds
                        # only on fresh observations.
                        pass
                    self._pack_vids.discard(target.vid)
                    self._pack_missing_since = None
                    self.kills += 1
                    no_target_started = self.clock()
                    self._set_state(AutoHuntState.LOOTING, "target_dead", view, target)
                    if self.config.loot.enabled:
                        self._loot(view, target, deadline)
                self._set_state(AutoHuntState.STOPPING, "bound_reached")
                self._finish_actions(deadline)
                finish_actions_done = True
                self._set_state(AutoHuntState.COMPLETED, "completed")
        except ActionError as error:
            if error.code == "cancelled" or self._cancel_event.is_set():
                self._set_state(AutoHuntState.CANCELLED, error.code)
            else:
                self._set_state(AutoHuntState.FAILED, error.code)
        except Exception:
            self._set_state(AutoHuntState.FAILED, "internal_error")
        finally:
            self.layer.clear_cancel(self.job_id)
            if not finish_actions_done:
                try:
                    with self.layer.lease.hold(self.job_id):
                        self._finish_actions(deadline, force_stop=True)
                except Exception:
                    self._record_action_error({"ok": False, "reason": "stop_failed"})
            try:
                final_view = self.layer.observe()
                self.final_position = Position.from_value(final_view["player"])
            except Exception:
                self.final_position = None
            ended = self.clock()
            self.result = {
                "started_at": started,
                "ended_at": ended,
                "elapsed_seconds": round(max(0.0, ended - started), 3),
                "remaining_seconds": round(max(0.0, deadline - ended), 3),
                "final_state": self.state.value,
                "stop_reason": self.state_reason,
                "start_position": self.start_position.as_dict() if self.start_position else None,
                "final_position": self.final_position.as_dict() if self.final_position else None,
                "config": self.config.as_dict(),
                "transitions": list(self.transitions),
                "action_trace": list(self.action_trace),
                **({"recovery": self._recovery_summary()} if self.config.recovery is not None else {}),
            }
            return self.status()

    def _set_state(self, state: AutoHuntState, reason: str, view: Mapping[str, Any] | None = None, target: LogicalTarget | None = None) -> None:
        with self._lock:
            self.state = state
            self.state_reason = reason
            transition = {
                "timestamp": self.clock(),
                "state": state.value,
                "reason": reason,
            }
            if view is not None:
                transition["view_revision"] = view.get("sequence", 0)
            if target is not None:
                transition["target"] = target.as_dict()
            self.transitions.append(transition)

    def _check_stop(self, deadline: float) -> None:
        if self._cancel_event.is_set():
            raise ActionError("cancelled", "autohunt cancellation requested")
        if self.clock() >= deadline:
            raise ActionError("duration_expired", "autohunt duration expired")

    def _require_area(self, view: Mapping[str, Any]) -> None:
        player = view.get("player")
        if not isinstance(player, Mapping):
            raise ActionError("session_invalid", "player state is unavailable")
        position = Position.from_value(player)
        if self.start_map_generation is not None and view.get("map_generation") != self.start_map_generation:
            raise ActionError("map_changed", "client-visible map changed during AutoHunt")
        if self.config.area.map_index is not None:
            identity = view.get("map_identity")
            if not isinstance(identity, Mapping) or identity.get("source") not in {
                "client_packet", "client_map_resolver",
            }:
                raise ActionError("map_identity_unavailable", "client PlayerView does not expose a client-derived map identity")
            map_index = identity.get("map_index")
            if isinstance(map_index, bool) or not isinstance(map_index, int):
                raise ActionError("map_identity_unavailable", "client PlayerView map identity is malformed")
            if map_index != self.config.area.map_index:
                raise ActionError("map_changed", "player is outside configured map")
        if not self.config.area.contains(view, position):
            raise ActionError("outside_area", "player is outside configured AutoHunt area")
    def _select_candidate(self, view: Mapping[str, Any]) -> LogicalTarget | None:
        """Prefer the current spatial pack; the protocol exposes no pack ID."""
        player = view["player"]
        candidates = [
            target
            for target in self.layer.visible_targets(view)
            if self.config.target.accepts(target, view, self.config.area)
        ]
        reachable: list[LogicalTarget] = []
        for target in candidates:
            probe = self.layer.route_probe(
                target.position,
                view=view,
                tolerance=self.layer.max_attack_range,
            )
            if probe.get("reachable"):
                reachable.append(target)
                continue
            handle = (target.vid, target.generation)
            if handle not in self._unreachable_target_handles:
                self._unreachable_target_handles.add(handle)
                self.skipped_unreachable_targets += 1
                self.action_trace.append(
                    {
                        "timestamp": self.clock(),
                        "action": "target_route_probe",
                        "result": {
                            "ok": False,
                            "reason": probe.get("reason", "route_not_found"),
                            "target": {
                                "vid": target.vid,
                                "race": target.race,
                                "generation": target.generation,
                            },
                        },
                    }
                )
        candidates = reachable
        if not candidates:
            if self._pack_vids:
                if self._pack_missing_since is None:
                    self._pack_missing_since = self.clock()
                if self.clock() - self._pack_missing_since < PACK_REACQUIRE_SECONDS:
                    return None
            self._pack_vids.clear()
            self._pack_missing_since = None
            return None
        current_pack = [target for target in candidates if target.vid in self._pack_vids]
        if current_pack:
            self._pack_missing_since = None
            current_pack.sort(key=lambda target: self.config.target.sort_key(target, player))
            return current_pack[0]
        if self._pack_vids:
            if self._pack_missing_since is None:
                self._pack_missing_since = self.clock()
            if self.clock() - self._pack_missing_since < PACK_REACQUIRE_SECONDS:
                return None
            self._pack_vids.clear()
        candidates.sort(key=lambda target: self.config.target.sort_key(target, player))
        seed = candidates[0]
        self._pack_vids = {
            target.vid
            for target in candidates
            if target.position.distance_to(seed.position) <= PACK_CLUSTER_RADIUS
        }
        self._pack_missing_since = None
        return seed


    def _stop_hp(self, view: Mapping[str, Any]) -> int | None:
        return self.config.hp_below_percent

    def _stop_sp(self, view: Mapping[str, Any]) -> int | None:
        return self.config.sp_below_percent

    def _loot(self, view: Mapping[str, Any], target: LogicalTarget, deadline: float) -> None:
        publication_deadline = min(deadline, self.clock() + DROP_PUBLICATION_SECONDS)
        current_view = view
        items: list[LogicalGroundItem] = []
        while self.clock() < publication_deadline:
            items = [
                item
                for item in self.layer.visible_ground_items(current_view)
                if self.config.loot.accepts(item, self.config.area, target.position)
            ]
            self.sleeper(min(0.1, max(0.0, publication_deadline - self.clock())))
            current_view = self.layer.observe()
            self._require_area(current_view)
            if self._recovery_decision(current_view, deadline, "loot_observation"):
                current_view = self.layer.observe()
                self._require_area(current_view)
                break
        items = [
            item
            for item in self.layer.visible_ground_items(current_view)
            if self.config.loot.accepts(item, self.config.area, target.position)
        ]
        view = current_view
        self.visible_eligible_drops += len(items)
        player_name = str(view.get("player", {}).get("name", ""))
        inventory = view.get("inventory")
        occupied_slots = {
            item.get("slot")
            for item in inventory
            if isinstance(inventory, list)
            and isinstance(item, Mapping)
            and isinstance(item.get("slot"), int)
        } if isinstance(inventory, list) else set()
        inventory_vnums = {
            item.get("vnum")
            for item in inventory
            if isinstance(inventory, list)
            and isinstance(item, Mapping)
            and isinstance(item.get("vnum"), int)
        } if isinstance(inventory, list) else set()
        for item in items:
            if self.clock() >= deadline:
                raise ActionError("duration_expired", "autohunt duration expired while looting")
            if (
                self.config.loot.ownership_only
                and not ground_item_ownership_allows_pickup(item, player_name)
            ):
                self.skipped_unowned_items += 1
                continue
            if len(occupied_slots) >= 90 and item.vnum not in inventory_vnums:
                self.inventory_pressure_skips += 1
                continue
            self.pickup_attempts += 1
            result = self.layer.pickup(
                item,
                timeout=min(10.0, max(1.0, deadline - self.clock())),
                owner=self.job_id,
                max_detour_distance=self.config.loot.max_detour_distance,
                ownership_only=self.config.loot.ownership_only,
            )
            self._record_action_result("pickup", result)
            if result.get("ok"):
                self.pickups += 1
                self.pickup_successes += 1
                continue
            self._record_action_error(result)
            reason = str(result.get("reason", "pickup_failed"))
            if reason in {"ownership_blocked"}:
                self.skipped_unowned_items += 1
                continue
            if reason in {"item_disappeared", "item_replaced", "inventory_update_timeout"}:
                self.stale_disappeared_items += 1
                continue
            if reason in {
                "destination_blocked",
                "navigation_unavailable",
                "route_budget_exceeded",
                "route_invalidated",
                "route_not_found",
                "outside_area",
            }:
                self.skipped_unreachable_items += 1
                continue
            raise ActionError(reason, "pickup failed")

    def _recovery_decision(self, view: Mapping[str, Any], deadline: float, trigger: str) -> bool:
        """One bounded recovery decision at a hunt boundary.

        Returns ``False`` when recovery is disabled or the player is alive
        with no configured resource at its trigger, so the hunt proceeds
        exactly as before.  Returns ``True`` when a bounded recovery run
        succeeded; the caller must rescan client-visible state before any
        further attack or loot.  Raises :class:`ActionError` with a stable
        stop code when recovery is enabled and the decision is terminal.  A
        recovery result never claims a game action succeeded.
        """
        if self.recovery_executor is None:
            return False
        player = view.get("player")
        if not isinstance(player, Mapping):
            raise ActionError("session_invalid", "player state is unavailable")
        dead = bool(player.get("dead"))
        triggered: tuple[str, ...] = ()
        if not dead:
            try:
                triggered = evaluate_triggers(self.config.recovery, player)
            except RecoveryError:
                raise ActionError("session_invalid", "recovery trigger data is unavailable")
        if not dead and not triggered:
            return False
        self._execute_recovery(trigger, deadline)
        return True

    def _execute_recovery(self, trigger: str, deadline: float) -> None:
        """Run the injected executor once under the job owner and fold the
        bounded result into job metrics.  Raises :class:`ActionError` mapped
        from the recovery terminal reason; success returns normally."""
        self.recovery_attempts += 1
        try:
            result = self.recovery_executor.run(
                self.config.recovery,
                self.job_id,
                cancel=self._cancel_event.is_set,
                deadline=float(deadline),
            )
        except RecoveryError as error:
            code = getattr(error, "code", None)
            raise ActionError(
                code if isinstance(code, str) and code else "invalid_config",
                f"recovery executor rejected the run: {error}",
            ) from error
        self.recovery_item_uses += int(result.get("uses", 0))
        self.recovery_revive_attempts += int(result.get("revive_attempts", 0))
        self.recovery_observations += int(result.get("observations", 0))
        self.recovery_elapsed_seconds = round(
            self.recovery_elapsed_seconds + float(result.get("elapsed_seconds", 0.0)), 3
        )
        reason = str(result.get("terminal_reason", "action_failed"))
        row = {
            "timestamp": self.clock(),
            "trigger": trigger,
            "terminal_reason": reason,
            "ok": bool(result.get("ok")),
            "uses": int(result.get("uses", 0)),
            "revive_attempts": int(result.get("revive_attempts", 0)),
            "elapsed_seconds": result.get("elapsed_seconds"),
            "resources_targeted": list(result.get("resources_targeted") or ()),
            "transitions_truncated": bool(result.get("transitions_truncated")),
            "evidence_truncated": bool(result.get("evidence_truncated")),
        }
        self._record_action_result("recovery", result)
        if len(self.recovery_history) >= self.recovery_history.maxlen:
            self.recovery_history_truncated = True
        self.recovery_history.append(row)
        self.last_recovery = dict(row)
        if result.get("ok"):
            self.recovery_successes += 1
            return
        self.recovery_failures += 1
        raise ActionError(
            _RECOVERY_STOP_CODES.get(reason, "internal_error"),
            f"recovery ended with terminal reason {reason}",
        )

    def _recovery_summary(self) -> dict[str, Any]:
        """Bounded recovery metrics; histories carry explicit truncation flags."""
        return {
            "attempts": self.recovery_attempts,
            "successes": self.recovery_successes,
            "failures": self.recovery_failures,
            "item_uses": self.recovery_item_uses,
            "revive_attempts": self.recovery_revive_attempts,
            "observations": self.recovery_observations,
            "elapsed_seconds": round(self.recovery_elapsed_seconds, 3),
            "history_truncated": self.recovery_history_truncated,
            "last_terminal_reason": self.last_recovery["terminal_reason"] if self.last_recovery else None,
            "history": list(self.recovery_history),
        }


    def _finish_actions(self, deadline: float, *, force_stop: bool = False) -> None:
        if self.config.finish_return_to_anchor and not force_stop and self.anchor is not None:
            while self.clock() < deadline:
                view = self.layer.observe()
                player = view.get("player")
                if not isinstance(player, Mapping):
                    self._record_action_error({"ok": False, "action": "move_to", "reason": "session_invalid"})
                    break
                current = Position.from_value(player)
                distance = current.distance_to(self.anchor)
                if distance <= 120:
                    break
                destination = self.anchor
                if distance > self.layer.max_move_distance:
                    travel = float(self.layer.max_move_distance - 10)
                    fraction = travel / distance
                    destination = Position(
                        round(current.x + (self.anchor.x - current.x) * fraction),
                        round(current.y + (self.anchor.y - current.y) * fraction),
                        round(current.z + (self.anchor.z - current.z) * fraction),
                    )
                result = self.layer.move_to(
                    destination,
                    tolerance=120,
                    timeout=min(10.0, max(1.0, deadline - self.clock())),
                    owner=self.job_id,
                )
                self._record_action_result("move_to_anchor", result)
                if not result.get("ok"):
                    self._record_action_error(result)
                    break
        if self.config.finish_send_stop or force_stop:
            stop_timeout = 5.0 if force_stop else min(5.0, max(1.0, deadline - self.clock()))
            result = self.layer.stop(timeout=stop_timeout, owner=self.job_id)
            self._record_action_result("stop", result)
            if not result.get("ok"):
                self._record_action_error(result)

    def _record_action_error(self, result: Mapping[str, Any]) -> None:
        self.action_errors += 1
        self.transitions.append({"timestamp": self.clock(), "state": self.state.value, "reason": "action_error", "action_result": dict(result)})

    def _merge_combo_result(self, result: Mapping[str, Any]) -> None:
        """Fold one attack_until controller's cumulative counters into the job."""
        combo = result.get("combo")
        if isinstance(combo, Mapping):
            self.last_combo_motion_index = int(combo.get("motion_index", 0) or 0)
            victims = combo.get("victims_hit")
            if isinstance(victims, list):
                self.last_victims_hit = [int(vid) for vid in victims if isinstance(vid, int)]
        counters = (
            ("combo_stages", "combo_swings"),
            ("combo_chains", "combo_chains"),
            ("multi_victim_swings", "multi_victim_swings"),
            ("finisher_count", "finisher_count"),
            ("push_sync_count", "push_sync_count"),
        )
        for attribute, key in counters:
            value = result.get(key)
            if isinstance(value, int) and not isinstance(value, bool) and value > 0:
                setattr(self, attribute, getattr(self, attribute) + value)
    def _record_action_result(self, name: str, result: Mapping[str, Any]) -> None:
        self.action_trace.append({"timestamp": self.clock(), "action": name, "result": dict(result)})


class AutoHuntController:
    """Owns at most one AutoHunt job for a session."""

    def __init__(self, layer: SemanticActionLayer) -> None:
        self.layer = layer
        self._lock = threading.RLock()
        self._jobs: dict[str, AutoHuntJob] = {}
        self._threads: dict[str, threading.Thread] = {}
        self._active: str | None = None

    def start(self, config: Mapping[str, Any] | AutoHuntConfig, *, recovery_executor: Any = None) -> dict[str, Any]:
        parsed = config if isinstance(config, AutoHuntConfig) else AutoHuntConfig.from_mapping(config)
        with self._lock:
            if self._active is not None:
                current = self._jobs.get(self._active)
                if current is not None and current.state not in {AutoHuntState.COMPLETED, AutoHuntState.FAILED, AutoHuntState.CANCELLED}:
                    raise ActionError("session_busy", "an AutoHunt job is already active", job_id=self._active)
            terminal_states = {
                AutoHuntState.COMPLETED,
                AutoHuntState.FAILED,
                AutoHuntState.CANCELLED,
            }
            while len(self._jobs) >= MAX_RETAINED_JOBS:
                evicted = next(
                    (
                        job_id
                        for job_id, retained in self._jobs.items()
                        if job_id != self._active and retained.state in terminal_states
                    ),
                    None,
                )
                if evicted is None:
                    raise ActionError(
                        "session_busy",
                        "retained AutoHunt job history is full",
                    )
                self._jobs.pop(evicted, None)
                self._threads.pop(evicted, None)
            if recovery_executor is not None:
                job = AutoHuntJob(self.layer, parsed, recovery_executor=recovery_executor)
            else:
                job = AutoHuntJob(self.layer, parsed)
            if job.job_id in self._jobs:
                job.job_id = f"autohunt-{uuid.uuid4().hex}"
            self._jobs[job.job_id] = job
            self._active = job.job_id
            thread = threading.Thread(target=self._run_job, args=(job,), name=job.job_id, daemon=True)
            self._threads[job.job_id] = thread
            thread.start()
            return {"ok": True, "job_id": job.job_id, "state": job.state.value, "config": parsed.as_dict()}

    def _run_job(self, job: AutoHuntJob) -> None:
        try:
            job.run()
        finally:
            with self._lock:
                if self._active == job.job_id:
                    self._active = None

    def status(self, job_id: str | None = None) -> dict[str, Any]:
        with self._lock:
            selected = job_id or self._active
            if selected is None:
                return {"ok": True, "active": False}
            job = self._jobs.get(selected)
            if job is None:
                raise ActionError("job_not_found", "unknown AutoHunt job", job_id=selected)
            return {"ok": True, "active": job.state not in {AutoHuntState.COMPLETED, AutoHuntState.FAILED, AutoHuntState.CANCELLED}, **job.status()}

    def cancel(self, job_id: str | None = None) -> dict[str, Any]:
        with self._lock:
            selected = job_id or self._active
            if selected is None:
                return {"ok": True, "cancelled": False, "reason": "no_active_job"}
            job = self._jobs.get(selected)
            if job is None:
                raise ActionError("job_not_found", "unknown AutoHunt job", job_id=selected)
            accepted = job.cancel()
            return {"ok": True, "cancelled": accepted, "job_id": selected, "state": job.state.value}
    def wait(self, job_id: str | None = None, timeout: float = 3.0) -> dict[str, Any]:
        with self._lock:
            selected = job_id or self._active
            thread = self._threads.get(selected) if selected is not None else None
        if thread is not None:
            thread.join(max(0.0, timeout))
        return self.status(selected)


def target_level(target: LogicalTarget) -> int | None:
    return target.level


def _reject_extra(value: Mapping[str, Any], allowed: set[str], name: str) -> None:
    extra = set(value) - allowed
    if extra:
        raise ActionError("invalid_config", f"{name} contains unsupported fields: {', '.join(sorted(extra))}")


def _bool_field(value: Any, name: str) -> bool:
    if not isinstance(value, bool):
        raise ActionError("invalid_config", f"{name} must be a boolean")
    return value

def _bounded_int(value: Any, name: str, minimum: int, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
        raise ActionError("invalid_config", f"{name} must be an integer in [{minimum}, {maximum}]")
    return value


def _optional_bounded_int(value: Any, name: str, minimum: int, maximum: int) -> int | None:
    if value is None:
        return None
    return _bounded_int(value, name, minimum, maximum)


def _int_set(value: Any, name: str, minimum: int, maximum: int) -> set[int]:
    if not isinstance(value, (list, tuple, set, frozenset)):
        raise ActionError("invalid_config", f"{name} must be an array of integers")
    result = set()
    for item in value:
        result.add(_bounded_int(item, name, minimum, maximum))
    return result


def _string_set(value: Any, name: str) -> set[str]:
    if not isinstance(value, (list, tuple, set, frozenset)):
        raise ActionError("invalid_config", f"{name} must be an array of strings")
    result = set()
    for item in value:
        if not isinstance(item, str) or not item or len(item) > 64:
            raise ActionError("invalid_config", f"{name} contains an invalid name")
        result.add(item)
    return result


__all__ = [
    "AutoHuntConfig",
    "AutoHuntController",
    "AutoHuntJob",
    "AutoHuntState",
    "CircleArea",
    "LootPolicy",
    "TargetSelector",
    "build_recovery_executor",
]
