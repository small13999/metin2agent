"""Transport-independent semantic player actions and client-visible identity tracking.

This module deliberately knows nothing about MCP, the game-core request spool, or
server-side state.  A driver supplies one authenticated client's packet-derived
PlayerView and normal client-protocol actions.
"""

from __future__ import annotations

import math
import os
import threading
import time
import uuid
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Callable, Iterator, Mapping, Protocol

from combo_controller import (
    CLIENT_MELEE_DISTANCE_MAX,
    CLIENT_SWING_VICTIM_LIMIT,
    ComboAttackController,
    ComboError,
    SwingResult,
    UnsupportedCombatProfile,
    rotation_degrees_to_wire,
    rotation_to_degrees,
)
from navigation import (
    ArtifactNavigationProvider,
    DEFAULT_CLEARANCE,
    NavigationError,
    NavigationPosition,
    NavigationProvider,
    RouteBounds,
)
from motion_data import MotionSet, load_motion_set

CLIENT_RUN_MOTION_SPEED = 450.0
CLIENT_MOVE_NOTIFY_SECONDS = 0.3
CLIENT_MOVE_PACKET_LEAD = 1000.0
AUTO_ATTACK_FOLLOW_DISTANCE = min(CLIENT_MELEE_DISTANCE_MAX, 250.0)
MAX_ROUTE_REPLANS = 2
MAX_ROUTE_DEVIATION = 250.0
ROUTE_WAYPOINT_TOLERANCE = 50
GROUND_MONEY_VNUM = 1


class ActionDriver(Protocol):
    """The narrow transport contract consumed by :class:`SemanticActionLayer`."""

    def observe(self) -> dict[str, Any]: ...

    def attack_status(self) -> dict[str, Any]: ...

    def send_action(self, command: str, arguments: list[int]) -> dict[str, Any]: ...


class ActionError(RuntimeError):
    def __init__(self, code: str, message: str | None = None, **details: Any) -> None:
        self.code = code
        self.details = details
        super().__init__(message or code)


class SessionBusyError(ActionError):
    def __init__(self, owner: str | None = None) -> None:
        super().__init__("session_busy", "client session is controlled by another action", owner=owner)


@dataclass(frozen=True)
class Position:
    x: int
    y: int
    z: int = 0

    @classmethod
    def from_value(cls, value: Any, *, name: str = "position") -> "Position":
        if isinstance(value, Position):
            return value
        if isinstance(value, Mapping):
            values = (value.get("x"), value.get("y"), value.get("z", 0))
        elif isinstance(value, (tuple, list)) and len(value) in (2, 3):
            values = tuple(value) if len(value) == 3 else (value[0], value[1], 0)
        else:
            raise ActionError("invalid_destination", f"{name} must contain integer x and y")
        if any(isinstance(item, bool) or not isinstance(item, int) for item in values):
            raise ActionError("invalid_destination", f"{name} must contain integer x and y")
        return cls(int(values[0]), int(values[1]), int(values[2]))

    def distance_to(self, other: "Position") -> float:
        return math.hypot(self.x - other.x, self.y - other.y)

    def as_dict(self) -> dict[str, int]:
        return {"x": self.x, "y": self.y, "z": self.z}


@dataclass(frozen=True)
class LogicalTarget:
    vid: int
    race: int
    name: str
    position: Position
    entity_type: str
    alive: bool
    attackable: bool
    generation: int
    first_seen_revision: int
    view_revision: int
    level: int | None = None
    hp_percent: int | None = None

    def as_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "vid": self.vid,
            "race": self.race,
            "name": self.name,
            "position": self.position.as_dict(),
            "entity_type": self.entity_type,
            "alive": self.alive,
            "attackable": self.attackable,
            "generation": self.generation,
            "first_seen_revision": self.first_seen_revision,
            "view_revision": self.view_revision,
        }
        if self.level is not None:
            result["level"] = self.level
        if self.hp_percent is not None:
            result["hp_percent"] = self.hp_percent
        return result

    @classmethod
    def from_value(cls, value: Any) -> "LogicalTarget":
        if isinstance(value, LogicalTarget):
            return value
        if not isinstance(value, Mapping):
            raise ActionError("invalid_target", "target handle must be an object")
        position = value.get("position")
        if position is None:
            position = {"x": value.get("x"), "y": value.get("y"), "z": value.get("z", 0)}
        required = ("vid", "race", "generation", "first_seen_revision", "view_revision")
        for field_name in required:
            field_value = value.get(field_name)
            if isinstance(field_value, bool) or not isinstance(field_value, int):
                raise ActionError("invalid_target", f"target {field_name} must be an integer")
        vid = value["vid"]
        race = value["race"]
        if vid <= 0 or race < 0:
            raise ActionError("invalid_target", "target VID and race must be non-negative")
        level = value.get("level")
        if isinstance(level, bool) or (level is not None and not isinstance(level, int)):
            raise ActionError("invalid_target", "target level must be an integer")
        return cls(
            vid=vid,
            race=race,
            name=str(value.get("name", "")),
            position=Position.from_value(position, name="target position"),
            entity_type=str(value.get("entity_type", value.get("kind", "monster"))),
            alive=bool(value.get("alive", not bool(value.get("dead", False)))),
            attackable=bool(value.get("attackable", True)),
            generation=value["generation"],
            first_seen_revision=value["first_seen_revision"],
            view_revision=value["view_revision"],
            level=level,
            hp_percent=value.get("hp_percent") if isinstance(value.get("hp_percent"), int) else None,
        )

@dataclass(frozen=True)
class LogicalGroundItem:
    vid: int
    vnum: int
    count: int
    position: Position
    owner: str
    generation: int
    first_seen_revision: int
    view_revision: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "vid": self.vid,
            "vnum": self.vnum,
            "count": self.count,
            "position": self.position.as_dict(),
            "owner": self.owner,
            "generation": self.generation,
            "first_seen_revision": self.first_seen_revision,
            "view_revision": self.view_revision,
        }

    @classmethod
    def from_value(cls, value: Any) -> "LogicalGroundItem":
        if isinstance(value, LogicalGroundItem):
            return value
        if not isinstance(value, Mapping):
            raise ActionError("invalid_ground_item", "ground-item handle must be an object")
        position = value.get("position")
        if position is None:
            position = {"x": value.get("x"), "y": value.get("y"), "z": value.get("z", 0)}
        values = {name: value.get(name) for name in ("vid", "vnum", "count", "generation", "first_seen_revision", "view_revision")}
        if any(isinstance(item, bool) or not isinstance(item, int) for item in values.values()):
            raise ActionError("invalid_ground_item", "ground-item handle fields must be integers")
        if values["vid"] <= 0 or values["vnum"] < 0 or values["count"] <= 0:
            raise ActionError("invalid_ground_item", "ground-item identifiers are invalid")
        return cls(
            vid=values["vid"],
            vnum=values["vnum"],
            count=values["count"],
            position=Position.from_value(position, name="ground-item position"),
            owner=str(value.get("owner", "")),
            generation=values["generation"],
            first_seen_revision=values["first_seen_revision"],
            view_revision=values["view_revision"],
        )

def ground_item_ownership_allows_pickup(item: LogicalGroundItem, player_name: str) -> bool:
    """Allow exact ownership, plus source-defined ownerless Yang (VNUM_MONEY)."""
    return item.owner == player_name or (item.vnum == GROUND_MONEY_VNUM and not item.owner)


@dataclass
class ActionTransition:
    timestamp: float
    action: str
    state: str
    reason: str
    view_revision: int | None = None
    target: dict[str, Any] | None = None
    position: dict[str, int] | None = None
    details: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        result = {
            "timestamp": self.timestamp,
            "action": self.action,
            "state": self.state,
            "reason": self.reason,
        }
        if self.view_revision is not None:
            result["view_revision"] = self.view_revision
        if self.target is not None:
            result["target"] = self.target
        if self.position is not None:
            result["position"] = self.position
        if self.details:
            result["details"] = self.details
        return result


@dataclass
class ActionOutcome:
    ok: bool
    action: str
    reason: str
    completed: bool
    evidence: str
    started_at: float
    ended_at: float
    transitions: list[ActionTransition] = field(default_factory=list)
    data: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "action": self.action,
            "reason": self.reason,
            "completed": self.completed,
            "evidence": self.evidence,
            "elapsed_seconds": round(max(0.0, self.ended_at - self.started_at), 3),
            "transitions": [transition.as_dict() for transition in self.transitions],
            **self.data,
        }


class ControlLease:
    """One re-entrant owner lease for all mutating actions on one session."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._owner: str | None = None
        self._depth = 0

    @property
    def owner(self) -> str | None:
        with self._lock:
            return self._owner

    @contextmanager
    def hold(self, owner: str) -> Iterator[None]:
        if not isinstance(owner, str) or not owner:
            raise ActionError("invalid_owner", "action owner must be non-empty")
        with self._lock:
            if self._owner is not None and self._owner != owner:
                raise SessionBusyError(self._owner)
            self._owner = owner
            self._depth += 1
        try:
            yield
        finally:
            with self._lock:
                if self._owner == owner:
                    self._depth -= 1
                    if self._depth <= 0:
                        self._owner = None
                        self._depth = 0


class VisibleIdentityTracker:
    """Tracks generation-safe handles from successive client-visible views."""

    def __init__(self) -> None:
        self._generations: dict[int, int] = {}
        self._signatures: dict[int, tuple[Any, ...]] = {}
        self._active: dict[int, LogicalTarget] = {}
        self._map_generation: Any = None

    def update(self, view: Mapping[str, Any]) -> dict[int, LogicalTarget]:
        revision = _revision(view)
        map_generation = view.get("map_generation")
        if map_generation != self._map_generation:
            self._active.clear()
            self._signatures.clear()
            self._map_generation = map_generation
        entities = view.get("entities")
        if not isinstance(entities, list):
            entities = []
        active: dict[int, LogicalTarget] = {}
        for raw in entities:
            if not isinstance(raw, Mapping):
                continue
            vid = raw.get("vid")
            race = raw.get("race", 0)
            if isinstance(vid, bool) or not isinstance(vid, int) or vid <= 0:
                continue
            if isinstance(race, bool) or not isinstance(race, int) or race < 0:
                race = 0
            kind = str(raw.get("kind", raw.get("entity_type", "character")))
            name = str(raw.get("name", ""))
            signature = (race, kind, name)
            if vid not in self._active or self._signatures.get(vid) != signature:
                self._generations[vid] = self._generations.get(vid, 0) + 1
                self._signatures[vid] = signature
                first_seen = revision
            else:
                previous = self._active[vid]
                first_seen = previous.first_seen_revision
            try:
                position = Position.from_value(
                    {"x": raw.get("x"), "y": raw.get("y"), "z": raw.get("z", 0)},
                    name="actor position",
                )
            except ActionError:
                continue
            dead = bool(raw.get("dead", False))
            attackable = kind == "monster" and not dead
            level = raw.get("level")
            if isinstance(level, bool) or (level is not None and not isinstance(level, int)):
                level = None
            active[vid] = LogicalTarget(
                vid=vid,
                race=race,
                name=name,
                position=position,
                entity_type=kind,
                alive=not dead,
                attackable=attackable,
                generation=self._generations[vid],
                first_seen_revision=first_seen,
                view_revision=revision,
                level=level,
                hp_percent=raw.get("hp_percent") if isinstance(raw.get("hp_percent"), int) else None,
            )
        self._active = active
        return dict(active)

    def resolve(self, handle: LogicalTarget, view: Mapping[str, Any]) -> LogicalTarget:
        active = self.update(view)
        current = active.get(handle.vid)
        if current is None:
            raise ActionError("target_lost", "target is no longer visible")
        if current.generation != handle.generation:
            raise ActionError("target_replaced", "target VID was reused for another actor")
        if current.race != handle.race or current.entity_type != handle.entity_type:
            raise ActionError("target_replaced", "target identity changed")
        if not current.alive:
            raise ActionError("target_dead", "target is dead")
        if not current.attackable:
            raise ActionError("target_not_attackable", "target is not an attackable monster")
        return current

    def handles(self) -> list[LogicalTarget]:
        return list(self._active.values())


class GroundItemTracker:
    def __init__(self) -> None:
        self._generations: dict[int, int] = {}
        self._signatures: dict[int, tuple[Any, ...]] = {}
        self._active: dict[int, LogicalGroundItem] = {}
        self._map_generation: Any = None

    def update(self, view: Mapping[str, Any]) -> dict[int, LogicalGroundItem]:
        revision = _revision(view)
        map_generation = view.get("map_generation")
        if map_generation != self._map_generation:
            self._active.clear()
            self._signatures.clear()
            self._map_generation = map_generation
        items = view.get("ground_items")
        if not isinstance(items, list):
            items = []
        active: dict[int, LogicalGroundItem] = {}
        for raw in items:
            if not isinstance(raw, Mapping):
                continue
            vid = raw.get("vid")
            vnum = raw.get("vnum", 0)
            count = raw.get("count", 1)
            owner = str(raw.get("owner", ""))
            signature = (vnum, owner)
            if any(isinstance(value, bool) or not isinstance(value, int) for value in (vid, vnum, count)):
                continue
            if vid <= 0 or vnum < 0 or count <= 0:
                continue
            if vid not in self._active or self._signatures.get(vid) != signature:
                self._generations[vid] = self._generations.get(vid, 0) + 1
                self._signatures[vid] = signature
                first_seen = revision
            else:
                previous = self._active[vid]
                first_seen = previous.first_seen_revision
            try:
                position = Position.from_value(
                    {"x": raw.get("x"), "y": raw.get("y"), "z": raw.get("z", 0)},
                    name="ground-item position",
                )
            except ActionError:
                continue
            active[vid] = LogicalGroundItem(
                vid=vid,
                vnum=vnum,
                count=count,
                position=position,
                owner=owner,
                generation=self._generations[vid],
                first_seen_revision=first_seen,
                view_revision=revision,
            )
        self._active = active
        return dict(active)

    def resolve(self, handle: LogicalGroundItem, view: Mapping[str, Any]) -> LogicalGroundItem:
        active = self.update(view)
        current = active.get(handle.vid)
        if current is None:
            raise ActionError("item_disappeared", "ground item is no longer visible")
        if current.generation != handle.generation:
            raise ActionError("item_replaced", "ground-item VID was reused")
        return current


class SemanticActionLayer:
    """Bounded, cancellable semantic actions over one authenticated session."""

    def __init__(
        self,
        driver: ActionDriver,
        *,
        session_id: str | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleeper: Callable[[float], None] = time.sleep,
        poll_interval: float = 0.10,
        max_attack_range: int = 220,
        max_move_distance: int = 2500,
        transition_sink: Callable[[dict[str, Any]], None] | None = None,
        combat_data_root: str | None = None,
        combat_weapon_subtype: str = "sword",
        combat_attack_speed_ratio: float = 1.0,
        combo_attack_radius: float | None = None,
        navigation: NavigationProvider | None = None,
    ) -> None:
        self.driver = driver
        self.session_id = session_id or uuid.uuid4().hex
        self.clock = clock
        self.sleeper = sleeper
        self.poll_interval = max(0.01, min(float(poll_interval), 1.0))
        self.max_attack_range = max_attack_range
        self.max_move_distance = max_move_distance
        self.transition_sink = transition_sink
        self.combat_data_root = combat_data_root
        self.combat_weapon_subtype = combat_weapon_subtype
        self.combat_attack_speed_ratio = max(0.1, float(combat_attack_speed_ratio))
        self._combo_motion_sets: dict[tuple[int, bool], MotionSet] = {}
        self.lease = ControlLease()
        self.targets = VisibleIdentityTracker()
        self.ground_items = GroundItemTracker()
        self.navigation = navigation or ArtifactNavigationProvider()
        self._cancelled: set[str] = set()
        self._cancel_lock = threading.Lock()

    def observe(self) -> dict[str, Any]:
        view = self.driver.observe()
        self._validate_view(view)
        self.targets.update(view)
        self.ground_items.update(view)
        return view

    def cancel(self, owner: str) -> bool:
        with self._cancel_lock:
            self._cancelled.add(owner)
        return self.lease.owner == owner

    def clear_cancel(self, owner: str) -> None:
        with self._cancel_lock:
            self._cancelled.discard(owner)

    def status(self) -> dict[str, Any]:
        return {"session_id": self.session_id, "busy": self.lease.owner is not None, "owner": self.lease.owner}

    def visible_targets(self, view: Mapping[str, Any] | None = None) -> list[LogicalTarget]:
        current = self.observe() if view is None else view
        return list(self.targets.update(current).values())

    def visible_ground_items(self, view: Mapping[str, Any] | None = None) -> list[LogicalGroundItem]:
        current = self.observe() if view is None else view
        return list(self.ground_items.update(current).values())
    def route_probe(
        self,
        destination: Position | Mapping[str, Any] | tuple[int, int],
        *,
        view: Mapping[str, Any] | None = None,
        tolerance: int = 0,
    ) -> dict[str, Any]:
        target = Position.from_value(destination)
        current_view = self.observe() if view is None else view
        current = Position.from_value(current_view.get("player"))
        distance = current.distance_to(target)
        if distance <= tolerance:
            return {"reachable": True, "reason": "within_tolerance", "distance": round(distance, 3)}
        probe_target = target
        if distance > self.max_move_distance:
            travel = float(self.max_move_distance - 10)
            fraction = travel / distance
            probe_target = Position(
                round(current.x + (target.x - current.x) * fraction),
                round(current.y + (target.y - current.y) * fraction),
                current.z,
            )
        try:
            navigation_map = self.navigation.resolve_map(current_view)
            route = navigation_map.plan(
                NavigationPosition(current.x, current.y, current.z),
                NavigationPosition(probe_target.x, probe_target.y, probe_target.z),
                RouteBounds(max_route_distance=self.max_move_distance),
                clearance=DEFAULT_CLEARANCE,
            )
        except NavigationError as error:
            return {"reachable": False, "reason": error.code, "distance": round(distance, 3)}
        return {
            "reachable": True,
            "reason": "collision_safe_route",
            "distance": round(distance, 3),
            "route_id": route.route_id,
            "waypoint_count": len(route.waypoints),
        }



    def select_target(self, target: LogicalTarget | Mapping[str, Any], *, timeout: float = 3.0, owner: str | None = None) -> dict[str, Any]:
        handle = LogicalTarget.from_value(target)
        return self._run("select_target", owner, timeout, lambda transitions, action_owner: self._select_target(handle, transitions, action_owner))

    def move_to(self, destination: Position | Mapping[str, Any] | tuple[int, int], tolerance: int = 100, timeout: float = 10.0, *, owner: str | None = None) -> dict[str, Any]:
        position = Position.from_value(destination)
        if tolerance < 0 or tolerance > self.max_move_distance:
            return self._failure_dict("move_to", "invalid_tolerance", "tolerance is outside the bounded range")
        if timeout <= 0 or timeout > 600:
            return self._failure_dict("move_to", "invalid_timeout", "timeout is outside the bounded range")
        return self._run("move_to", owner, timeout, lambda transitions, action_owner: self._move_to(position, tolerance, transitions, action_owner, timeout))

    def stop(self, timeout: float = 5.0, *, owner: str | None = None) -> dict[str, Any]:
        return self._run("stop", owner, timeout, lambda transitions, action_owner: self._stop(transitions, action_owner, timeout))
    def revive(self, timeout: float = 15.0, *, owner: str | None = None) -> dict[str, Any]:
        return self._run("revive", owner, timeout, lambda transitions, action_owner: self._revive(transitions, action_owner, timeout))

    def set_riding(self, riding: bool, timeout: float = 5.0, *, owner: str | None = None) -> dict[str, Any]:
        if not isinstance(riding, bool):
            return self._failure_dict("set_riding", "invalid_state", "riding must be a boolean")
        return self._run(
            "set_riding",
            owner,
            timeout,
            lambda transitions, action_owner: self._set_riding(riding, transitions, action_owner, timeout),
        )


    def attack_once(self, target: LogicalTarget | Mapping[str, Any], timeout: float = 5.0, *, owner: str | None = None) -> dict[str, Any]:
        handle = LogicalTarget.from_value(target)
        return self._run("attack_once", owner, timeout, lambda transitions, action_owner: self._attack_once(handle, transitions, action_owner, timeout))

    def attack_until(self, target: LogicalTarget | Mapping[str, Any], stop_conditions: Mapping[str, Any] | None = None, timeout: float = 30.0, *, owner: str | None = None) -> dict[str, Any]:
        handle = LogicalTarget.from_value(target)
        conditions = dict(stop_conditions or {})
        return self._run("attack_until", owner, timeout, lambda transitions, action_owner: self._attack_until(handle, conditions, transitions, action_owner, timeout))

    def pickup(self, item: LogicalGroundItem | Mapping[str, Any], timeout: float = 10.0, *, owner: str | None = None, max_detour_distance: int = 600, ownership_only: bool = True) -> dict[str, Any]:
        handle = LogicalGroundItem.from_value(item)
        if max_detour_distance < 0:
            return self._failure_dict("pickup", "invalid_detour", "max detour cannot be negative")
        return self._run("pickup", owner, timeout, lambda transitions, action_owner: self._pickup(handle, transitions, action_owner, timeout, max_detour_distance, ownership_only))

    def use_item(self, slot_or_vnum: int, timeout: float = 5.0, *, owner: str | None = None) -> dict[str, Any]:
        if isinstance(slot_or_vnum, bool) or not isinstance(slot_or_vnum, int) or slot_or_vnum < 0:
            return self._failure_dict("use_item", "invalid_slot", "slot or vnum must be a non-negative integer")
        return self._run("use_item", owner, timeout, lambda transitions, action_owner: self._use_item(slot_or_vnum, transitions, action_owner, timeout))

    def _run(self, action: str, owner: str | None, timeout: float, operation: Callable[[list[ActionTransition], str], dict[str, Any]]) -> dict[str, Any]:
        if timeout <= 0 or timeout > 600:
            return self._failure_dict(action, "invalid_timeout", "timeout is outside the bounded range")
        action_owner = owner or f"action-{uuid.uuid4().hex}"
        started = self.clock()
        transitions: list[ActionTransition] = []
        try:
            with self.lease.hold(action_owner):
                self._transition(transitions, action, "started", "intent_accepted")
                result = operation(transitions, action_owner)
                return self._finish(action, started, transitions, result)
        except ActionError as error:
            self._transition(transitions, action, "failed", error.code, details=error.details)
            return self._finish(
                action,
                started,
                transitions,
                {"ok": False, "reason": error.code, "completed": False, "evidence": "none", **error.details},
            )
        except Exception as error:
            self._transition(transitions, action, "failed", "internal_error", details={"message": str(error)[:200]})
            return self._finish(
                action,
                started,
                transitions,
                {"ok": False, "reason": "internal_error", "completed": False, "evidence": "none"},
            )
        finally:
            self.clear_cancel(action_owner)

    def _finish(self, action: str, started: float, transitions: list[ActionTransition], result: Mapping[str, Any]) -> dict[str, Any]:
        ended = self.clock()
        outcome = ActionOutcome(
            ok=bool(result.get("ok")),
            action=action,
            reason=str(result.get("reason", "completed")),
            completed=bool(result.get("completed", result.get("ok", False))),
            evidence=str(result.get("evidence", "none")),
            started_at=started,
            ended_at=ended,
            transitions=transitions,
            data={key: value for key, value in result.items() if key not in {"ok", "reason", "completed", "evidence"}},
        )
        return outcome.as_dict()

    def _failure_dict(self, action: str, reason: str, message: str) -> dict[str, Any]:
        now = self.clock()
        return ActionOutcome(False, action, reason, False, "none", now, now, data={"message": message}).as_dict()

    def _transition(self, transitions: list[ActionTransition], action: str, state: str, reason: str, *, view: Mapping[str, Any] | None = None, target: LogicalTarget | None = None, details: Mapping[str, Any] | None = None) -> None:
        player = view.get("player") if isinstance(view, Mapping) else None
        position = None
        if isinstance(player, Mapping) and isinstance(player.get("x"), int) and isinstance(player.get("y"), int):
            position = {"x": player["x"], "y": player["y"], "z": int(player.get("z", 0))}
        transition = ActionTransition(
            timestamp=self.clock(),
            action=action,
            state=state,
            reason=reason,
            view_revision=_revision(view) if view is not None else None,
            target=target.as_dict() if target is not None else None,
            position=position,
            details=dict(details or {}),
        )
        transitions.append(transition)
        if self.transition_sink is not None:
            self.transition_sink(transition.as_dict())

    def _is_cancelled(self, owner: str) -> bool:
        with self._cancel_lock:
            return owner in self._cancelled


    def _check_cancelled(self, owner: str) -> None:
        if self._is_cancelled(owner):
            raise ActionError("cancelled", "action was cancelled")

    def _validate_view(self, view: Any) -> None:
        if not isinstance(view, Mapping) or view.get("ok") is False:
            raise ActionError("session_invalid", "client PlayerView is unavailable")
        player = view.get("player")
        if not isinstance(player, Mapping):
            raise ActionError("session_invalid", "client PlayerView has no player")
        if not isinstance(player.get("x"), int) or not isinstance(player.get("y"), int):
            raise ActionError("session_invalid", "client PlayerView has no position")
        phase = view.get("phase")
        if phase in (None, 0):
            raise ActionError("session_invalid", "client session is not in the world")

    def _read(self, owner: str) -> dict[str, Any]:
        self._check_cancelled(owner)
        view = self.observe()
        self._check_cancelled(owner)
        return view

    def _send(self, command: str, arguments: list[int], view: Mapping[str, Any], transitions: list[ActionTransition], owner: str) -> dict[str, Any]:
        self._check_cancelled(owner)
        response = self.driver.send_action(command, arguments)
        if not isinstance(response, Mapping) or response.get("ok") is False:
            raise ActionError("action_rejected", f"client rejected {command}")
        self._transition(transitions, command, "sent", "client_packet_emitted", view=view, details={"arguments": arguments})
        return dict(response)

    def _wait(self, action: str, owner: str, timeout: float, transitions: list[ActionTransition], predicate: Callable[[dict[str, Any], dict[str, Any] | None], tuple[bool, str, dict[str, Any]]], *, target: LogicalTarget | None = None) -> tuple[dict[str, Any], str, dict[str, Any]]:
        deadline = self.clock() + timeout
        previous: dict[str, Any] | None = None
        while self.clock() <= deadline:
            view = self._read(owner)
            done, evidence, data = predicate(view, previous)
            if done:
                self._transition(transitions, action, "completed", evidence, view=view, target=target, details=data)
                return view, evidence, data
            previous = view
            remaining = deadline - self.clock()
            if remaining <= 0:
                break
            self.sleeper(min(self.poll_interval, remaining))
        raise ActionError("timeout", f"{action} did not produce expected client-visible state")

    def _move_to(
        self,
        destination: Position,
        tolerance: int,
        transitions: list[ActionTransition],
        owner: str,
        timeout: float,
    ) -> dict[str, Any]:
        started = self.clock()
        initial = self._read(owner)
        current = Position.from_value(initial["player"])
        direct_distance = current.distance_to(destination)
        baseline_map_generation = initial.get("map_generation")
        if direct_distance <= tolerance:
            self._transition(transitions, "move_to", "completed", "already_at_destination", view=initial)
            return {
                "ok": True,
                "reason": "already_at_destination",
                "completed": True,
                "evidence": "client_visible_position",
                "position": current.as_dict(),
            }
        if direct_distance > self.max_move_distance:
            raise ActionError("out_of_range", "destination exceeds one bounded movement route")
        try:
            navigation_map = self.navigation.resolve_map(initial)
        except NavigationError as error:
            raise ActionError(error.code, str(error)) from None

        current_view = initial
        replans = 0
        route_ids: list[str] = []
        searched_cells = 0
        while True:
            self._check_cancelled(owner)
            remaining_time = timeout - (self.clock() - started)
            if remaining_time <= 0:
                raise ActionError("timeout", "movement did not reach its destination")
            current = Position.from_value(current_view["player"])
            if current.distance_to(destination) <= tolerance:
                break
            try:
                route = navigation_map.plan(
                    NavigationPosition(current.x, current.y, current.z),
                    NavigationPosition(destination.x, destination.y, destination.z),
                    RouteBounds(
                        max_route_distance=self.max_move_distance,
                        max_planning_seconds=min(0.5, remaining_time),
                    ),
                    clearance=DEFAULT_CLEARANCE,
                    cancelled=lambda: self._is_cancelled(owner),
                    clock=self.clock,
                )
            except NavigationError as error:
                raise ActionError(error.code, str(error)) from None
            route_ids.append(route.route_id)
            searched_cells += route.searched_cells
            self._transition(
                transitions,
                "move_to",
                "planned",
                "collision_safe_route",
                view=current_view,
                details={
                    "route_id": route.route_id,
                    "waypoint_count": len(route.waypoints),
                    "direct_distance": route.direct_distance,
                    "planned_distance": route.planned_distance,
                    "searched_cells": route.searched_cells,
                    "navigation_fingerprint": route.navigation_fingerprint[:16],
                    "navigation_generation": route.navigation_generation[:16],
                    "replan": replans,
                },
            )
            deviation = False
            for waypoint_index, raw_waypoint in enumerate(route.waypoints):
                if current_view.get("map_generation") != baseline_map_generation:
                    raise ActionError("map_changed", "client-visible map changed during movement")
                if navigation_map.generation != route.navigation_generation:
                    raise ActionError("route_invalidated", "navigation generation changed during movement")
                waypoint = Position(raw_waypoint.x, raw_waypoint.y, raw_waypoint.z)
                final_waypoint = waypoint_index == len(route.waypoints) - 1
                waypoint_tolerance = tolerance if final_waypoint else ROUTE_WAYPOINT_TOLERANCE
                remaining_time = timeout - (self.clock() - started)
                if remaining_time <= 0:
                    raise ActionError("timeout", "movement did not reach its destination")
                current_view, reached = self._walk_route_segment(
                    navigation_map,
                    waypoint,
                    waypoint_tolerance,
                    current_view,
                    baseline_map_generation,
                    transitions,
                    owner,
                    remaining_time,
                )
                if not reached:
                    deviation = True
                    break
            if not deviation and Position.from_value(current_view["player"]).distance_to(destination) <= tolerance:
                break
            replans += 1
            if replans > MAX_ROUTE_REPLANS:
                raise ActionError("movement_stalled", "client-visible movement did not follow the bounded route")

        self._send("stop", [], current_view, transitions, owner)
        final_view = self._read(owner)
        if final_view.get("map_generation") != baseline_map_generation:
            raise ActionError("map_changed", "client-visible map changed while stopping")
        position = Position.from_value(final_view["player"])
        if position.distance_to(destination) > tolerance:
            raise ActionError("movement_stalled", "final client-visible position is outside destination tolerance")
        if not navigation_map.is_walkable(
            NavigationPosition(position.x, position.y, position.z),
            DEFAULT_CLEARANCE,
        ):
            raise ActionError("route_invalidated", "final client-visible position is not collision-safe")
        return {
            "ok": True,
            "reason": "completed",
            "completed": True,
            "evidence": "client_visible_collision_safe_position",
            "position": position.as_dict(),
            "view_revision": _revision(final_view),
            "route_ids": route_ids,
            "replans": replans,
            "searched_cells": searched_cells,
            "navigation_fingerprint": navigation_map.fingerprint[:16],
            "navigation_generation": navigation_map.generation[:16],
        }

    def _walk_route_segment(
        self,
        navigation_map: Any,
        waypoint: Position,
        tolerance: int,
        initial_view: Mapping[str, Any],
        baseline_map_generation: Any,
        transitions: list[ActionTransition],
        owner: str,
        timeout: float,
    ) -> tuple[dict[str, Any], bool]:
        started = self.clock()
        current_view = dict(initial_view)
        current = Position.from_value(current_view["player"])
        distance = current.distance_to(waypoint)
        if distance <= tolerance:
            return current_view, True
        start_position = NavigationPosition(current.x, current.y, current.z)
        end_position = NavigationPosition(waypoint.x, waypoint.y, waypoint.z)
        if not navigation_map.line_is_walkable(start_position, end_position, DEFAULT_CLEARANCE):
            raise ActionError("route_invalidated", "planned route segment is no longer collision-safe")
        move_speed = current_view["player"].get("move_speed", 100)
        if isinstance(move_speed, bool) or not isinstance(move_speed, (int, float)) or move_speed <= 0:
            move_speed = 100
        pixels_per_second = CLIENT_RUN_MOTION_SPEED * float(move_speed) / 100.0
        previous_remaining = distance
        stalled_ticks = 0
        while current.distance_to(waypoint) > tolerance:
            self._check_cancelled(owner)
            remaining_time = timeout - (self.clock() - started)
            if remaining_time <= 0:
                return current_view, False
            distance = current.distance_to(waypoint)
            unit_x = (waypoint.x - current.x) / distance
            unit_y = (waypoint.y - current.y) / distance
            tick = min(CLIENT_MOVE_NOTIFY_SECONDS, remaining_time, distance / pixels_per_second)
            self.sleeper(tick)
            travel = min(distance, pixels_per_second * tick)
            modeled = Position(
                round(current.x + unit_x * travel),
                round(current.y + unit_y * travel),
                current.z,
            )
            if travel >= distance - 0.5:
                modeled = waypoint
            modeled_navigation = NavigationPosition(modeled.x, modeled.y, modeled.z)
            if not navigation_map.is_walkable(modeled_navigation, DEFAULT_CLEARANCE):
                raise ActionError("route_invalidated", "modeled movement position is not collision-safe")
            modeled_remaining = modeled.distance_to(waypoint)
            lead = min(CLIENT_MOVE_PACKET_LEAD, modeled_remaining)
            if modeled_remaining:
                lead_x = (waypoint.x - modeled.x) / modeled_remaining
                lead_y = (waypoint.y - modeled.y) / modeled_remaining
                packet = Position(
                    round(modeled.x + lead_x * lead),
                    round(modeled.y + lead_y * lead),
                    modeled.z,
                )
            else:
                packet = modeled
            packet_navigation = NavigationPosition(packet.x, packet.y, packet.z)
            if not navigation_map.line_is_walkable(modeled_navigation, packet_navigation, DEFAULT_CLEARANCE):
                raise ActionError("route_invalidated", "movement packet lead is not collision-safe")
            facing = rotation_to_degrees(current.x, current.y, waypoint.x, waypoint.y)
            self._send(
                "move_state",
                [packet.x, packet.y, modeled.x, modeled.y, rotation_degrees_to_wire(facing)],
                current_view,
                transitions,
                owner,
            )
            observed_view = self._read(owner)
            if observed_view.get("map_generation") != baseline_map_generation:
                raise ActionError("map_changed", "client-visible map changed during movement")
            observed = Position.from_value(observed_view["player"])
            if not navigation_map.is_walkable(
                NavigationPosition(observed.x, observed.y, observed.z),
                DEFAULT_CLEARANCE,
            ):
                raise ActionError("route_invalidated", "client-visible position left collision-safe space")
            if observed.distance_to(modeled) > MAX_ROUTE_DEVIATION:
                return observed_view, False
            remaining = observed.distance_to(waypoint)
            if remaining >= previous_remaining - 1:
                stalled_ticks += 1
            else:
                stalled_ticks = 0
            if stalled_ticks >= 3:
                return observed_view, False
            previous_remaining = remaining
            current = observed
            current_view = observed_view
        return current_view, True

    def _stop(self, transitions: list[ActionTransition], owner: str, timeout: float) -> dict[str, Any]:
        initial = self._read(owner)
        self._send("stop", [], initial, transitions, owner)
        stable = 0

        def stopped(view: dict[str, Any], previous: dict[str, Any] | None) -> tuple[bool, str, dict[str, Any]]:
            nonlocal stable
            current = Position.from_value(view["player"])
            before = Position.from_value(previous["player"]) if previous and isinstance(previous.get("player"), Mapping) else None
            stable = stable + 1 if before == current else 0
            return stable >= 1, "client_position_stable", {"position": current.as_dict()}
        view, evidence, data = self._wait("stop", owner, timeout, transitions, stopped)
        return {"ok": True, "reason": "completed", "completed": True, "evidence": evidence, **data, "view_revision": _revision(view)}

    def _revive(self, transitions: list[ActionTransition], owner: str, timeout: float) -> dict[str, Any]:
        initial = self._read(owner)
        player = initial["player"]
        if not bool(player.get("dead")):
            self._transition(transitions, "revive", "completed", "already_alive", view=initial)
            return {"ok": True, "reason": "already_alive", "completed": True, "evidence": "client_visible_alive"}
        self._send("revive", [], initial, transitions, owner)

        def revived(view: dict[str, Any], previous: dict[str, Any] | None) -> tuple[bool, str, dict[str, Any]]:
            current = view.get("player")
            if isinstance(current, Mapping) and not bool(current.get("dead")):
                return True, "client_visible_alive", {}
            return False, "waiting_for_revive_state", {}

        view, evidence, data = self._wait("revive", owner, timeout, transitions, revived)
        return {"ok": True, "reason": "completed", "completed": True, "evidence": evidence, **data, "view_revision": _revision(view)}

    def _set_riding(
        self,
        riding: bool,
        transitions: list[ActionTransition],
        owner: str,
        timeout: float,
    ) -> dict[str, Any]:
        started = self.clock()
        initial = self._read(owner)
        player = initial["player"]
        current = bool(player.get("mount_vnum"))
        if current == riding:
            self._transition(transitions, "set_riding", "completed", "already_in_state", view=initial)
            return {
                "ok": True,
                "reason": "already_in_state",
                "completed": True,
                "evidence": "client_visible_mount",
                "mount_vnum": int(player.get("mount_vnum") or 0),
            }

        if riding:
            def mounted(view: dict[str, Any], previous: dict[str, Any] | None) -> tuple[bool, str, dict[str, Any]]:
                current_player = view.get("player")
                mount_vnum = current_player.get("mount_vnum") if isinstance(current_player, Mapping) else 0
                return bool(mount_vnum), "client_visible_mount", {"mount_vnum": int(mount_vnum or 0)}

            settle_timeout = min(0.25, max(0.0, timeout - (self.clock() - started)))
            if settle_timeout > 0:
                try:
                    initial, evidence, data = self._wait(
                        "set_riding",
                        owner,
                        settle_timeout,
                        transitions,
                        mounted,
                    )
                    return {
                        "ok": True,
                        "reason": "completed",
                        "completed": True,
                        "evidence": evidence,
                        **data,
                        "view_revision": _revision(initial),
                    }
                except ActionError as error:
                    if error.code != "timeout":
                        raise
                    initial = self._read(owner)

            player = initial["player"]
            if bool(player.get("mount_vnum")):
                mount_vnum = int(player["mount_vnum"])
                return {
                    "ok": True,
                    "reason": "completed",
                    "completed": True,
                    "evidence": "client_visible_mount",
                    "mount_vnum": mount_vnum,
                    "view_revision": _revision(initial),
                }

            player_name = str(player.get("name", ""))

            def visible_horses(view: Mapping[str, Any], baseline: set[int] | None = None) -> set[int]:
                horses: set[int] = set()
                entities = view.get("entities")
                if not isinstance(entities, list):
                    return horses
                for entity in entities:
                    if not isinstance(entity, Mapping) or entity.get("kind") != "horse":
                        continue
                    vid = entity.get("vid")
                    if isinstance(vid, bool) or not isinstance(vid, int) or vid <= 0:
                        continue
                    name = str(entity.get("name", ""))
                    distance = entity.get("distance")
                    newly_visible = baseline is not None and vid not in baseline
                    nearby = isinstance(distance, (int, float)) and not isinstance(distance, bool) and distance <= 500
                    if name.startswith(player_name) or (newly_visible and nearby):
                        horses.add(vid)
                return horses

            if not visible_horses(initial):
                inventory = initial.get("inventory")
                if not isinstance(inventory, list):
                    raise ActionError("session_invalid", "inventory is unavailable")
                book = next(
                    (
                        item
                        for vnum in (50053, 50052, 50051)
                        for item in inventory
                        if isinstance(item, Mapping) and item.get("vnum") == vnum
                    ),
                    None,
                )
                slot = book.get("slot") if isinstance(book, Mapping) else None
                if isinstance(slot, bool) or not isinstance(slot, int):
                    raise ActionError("horse_unsummoned", "no client-visible horse or horse book is available")
                baseline = {
                    int(entity["vid"])
                    for entity in initial.get("entities", [])
                    if isinstance(entity, Mapping)
                    and entity.get("kind") == "horse"
                    and isinstance(entity.get("vid"), int)
                    and not isinstance(entity.get("vid"), bool)
                }
                def summoned(view: dict[str, Any], previous: dict[str, Any] | None) -> tuple[bool, str, dict[str, Any]]:
                    done, evidence, data = mounted(view, previous)
                    if done:
                        return done, evidence, data
                    horses = visible_horses(view, baseline)
                    return bool(horses), "client_visible_horse", {"horse_vid": min(horses)} if horses else {}

                for attempt in range(2):
                    self._send("use_item", [slot], initial, transitions, owner)
                    remaining = max(0.01, timeout - (self.clock() - started))
                    try:
                        initial, _, _ = self._wait(
                            "set_riding",
                            owner,
                            min(2.0, remaining),
                            transitions,
                            summoned,
                        )
                        break
                    except ActionError as error:
                        if error.code != "timeout" or attempt == 1:
                            raise
                        initial = self._read(owner)
                if bool(initial.get("player", {}).get("mount_vnum")):
                    mount_vnum = int(initial["player"]["mount_vnum"])
                    return {
                        "ok": True,
                        "reason": "completed",
                        "completed": True,
                        "evidence": "client_visible_mount",
                        "mount_vnum": mount_vnum,
                        "view_revision": _revision(initial),
                    }

        self._send("ride", [], initial, transitions, owner)

        def changed(view: dict[str, Any], previous: dict[str, Any] | None) -> tuple[bool, str, dict[str, Any]]:
            current_player = view.get("player")
            mount_vnum = current_player.get("mount_vnum") if isinstance(current_player, Mapping) else None
            matches = bool(mount_vnum) == riding
            return matches, "client_visible_mount", {"mount_vnum": int(mount_vnum or 0)} if matches else {}

        remaining = max(0.01, timeout - (self.clock() - started))
        view, evidence, data = self._wait("set_riding", owner, remaining, transitions, changed)
        return {
            "ok": True,
            "reason": "completed",
            "completed": True,
            "evidence": evidence,
            **data,
            "view_revision": _revision(view),
        }


    def _select_target(self, handle: LogicalTarget, transitions: list[ActionTransition], owner: str) -> dict[str, Any]:
        view = self._read(owner)
        current = self.targets.resolve(handle, view)
        self._send("select_target", [current.vid], view, transitions, owner)
        followup = self._read(owner)
        selected = self.targets.resolve(handle, followup)
        self._transition(transitions, "select_target", "completed", "visible_target", view=followup, target=selected)
        return {"ok": True, "reason": "completed", "completed": True, "evidence": "visible_target", "target": selected.as_dict(), "view_revision": _revision(followup)}

    def _pickup(self, handle: LogicalGroundItem, transitions: list[ActionTransition], owner: str, timeout: float, max_detour_distance: int, ownership_only: bool) -> dict[str, Any]:
        started = self.clock()
        view = self._read(owner)
        current = self.ground_items.resolve(handle, view)
        player_name = str(view["player"].get("name", ""))
        if ownership_only and not ground_item_ownership_allows_pickup(current, player_name):
            raise ActionError("ownership_blocked", "ground item is not owned by this character")
        player_position = Position.from_value(view["player"])
        distance = player_position.distance_to(current.position)
        if distance > max_detour_distance and distance > self.max_attack_range:
            raise ActionError("outside_area", "pickup detour exceeds its configured bound", distance=int(distance))
        if distance > self.max_attack_range:
            self._move_to(
                current.position,
                self.max_attack_range,
                transitions,
                owner,
                max(0.1, timeout - (self.clock() - started)),
            )
            view = self._read(owner)
            current = self.ground_items.resolve(handle, view)
            if ownership_only and not ground_item_ownership_allows_pickup(current, player_name):
                raise ActionError("ownership_blocked", "ground item ownership changed during pickup approach")
            player_position = Position.from_value(view["player"])
            distance = player_position.distance_to(current.position)
            if distance > self.max_attack_range:
                raise ActionError("outside_area", "pickup target remains outside legal pickup range", distance=int(distance))
        baseline = _inventory_counts(view)
        baseline_gold = view["player"].get("gold")
        baseline_map_generation = view.get("map_generation")
        self._send("pickup", [current.vid], view, transitions, owner)

        def picked(view_after: dict[str, Any], previous: dict[str, Any] | None) -> tuple[bool, str, dict[str, Any]]:
            if view_after.get("map_generation") != baseline_map_generation:
                raise ActionError("map_changed", "client-visible map changed during pickup")
            items = self.ground_items.update(view_after)
            disappeared = current.vid not in items
            counts = _inventory_counts(view_after)
            inventory_increased = counts[current.vnum] > baseline[current.vnum]
            current_gold = view_after["player"].get("gold")
            gold_increased = (
                isinstance(baseline_gold, int)
                and not isinstance(baseline_gold, bool)
                and isinstance(current_gold, int)
                and not isinstance(current_gold, bool)
                and current_gold > baseline_gold
            )
            details = {
                "item": current.as_dict(),
                "inventory": counts,
                "ground_item_disappeared": disappeared,
                "inventory_increased": inventory_increased,
                "yang_increased": gold_increased,
            }
            if disappeared and inventory_increased:
                return True, "ground_item_and_inventory", details
            if disappeared and gold_increased:
                return True, "ground_item_and_yang", details
            return False, "waiting_for_pickup_state", {}

        try:
            view_after, evidence, data = self._wait(
                "pickup",
                owner,
                max(0.1, timeout - (self.clock() - started)),
                transitions,
                picked,
            )
        except ActionError as error:
            if error.code == "timeout":
                raise ActionError(
                    "inventory_update_timeout",
                    "pickup requires ground-item disappearance plus inventory or Yang increase",
                    item=current.as_dict(),
                ) from error
            raise
        return {"ok": True, "reason": "completed", "completed": True, "evidence": evidence, **data, "view_revision": _revision(view_after)}

    def _use_item(self, slot_or_vnum: int, transitions: list[ActionTransition], owner: str, timeout: float) -> dict[str, Any]:
        view = self._read(owner)
        inventory = view.get("inventory")
        if not isinstance(inventory, list):
            raise ActionError("session_invalid", "inventory is unavailable")
        # Plain "slot" rows resolve first for backward compatibility. Raw
        # client views are cell-keyed instead: m2_headless_client.cpp
        # emit_item_record emits window, cell, vnum, count, sockets,
        # attributes, flags, equipped, and provenance -- never a "slot" key --
        # so fall back to the cell column like observatory.py's canonical item
        # records. Zero or multiple distinct matches fail closed.
        candidates: list[int] = []
        for item in inventory:
            if not isinstance(item, Mapping):
                continue
            item_slot = item.get("slot")
            if isinstance(item_slot, int) and not isinstance(item_slot, bool):
                if item_slot == slot_or_vnum or item.get("vnum") == slot_or_vnum:
                    candidates.append(item_slot)
                continue
            if "slot" in item:
                continue
            cell = item.get("cell")
            if isinstance(cell, int) and not isinstance(cell, bool) and (
                cell == slot_or_vnum or item.get("vnum") == slot_or_vnum
            ):
                candidates.append(cell)
        resolved = sorted(set(candidates))
        if len(resolved) != 1:
            raise ActionError("item_unavailable", "requested item slot or vnum is not visible")
        slot = resolved[0]
        baseline = (_revision(view), _inventory_counts(view), _points(view))
        self._send("use_item", [slot], view, transitions, owner)

        def used(view_after: dict[str, Any], previous: dict[str, Any] | None) -> tuple[bool, str, dict[str, Any]]:
            changed = (
                _revision(view_after) > baseline[0]
                and (_inventory_counts(view_after) != baseline[1] or _points(view_after) != baseline[2])
            )
            return changed, "client_inventory_or_points", {} if not changed else {"slot": slot}

        view_after, evidence, data = self._wait("use_item", owner, timeout, transitions, used)
        return {"ok": True, "reason": "completed", "completed": True, "evidence": evidence, **data, "view_revision": _revision(view_after)}

    def _combat_motion_set(self, view: Mapping[str, Any]) -> MotionSet:
        """The exact motion set for the character's profile, cached per profile."""
        player = view.get("player")
        if not isinstance(player, Mapping):
            raise ActionError("session_invalid", "client PlayerView has no player")
        race = player.get("race")
        if isinstance(race, bool) or not isinstance(race, int) or race not in range(8):
            raise ActionError(
                "unsupported_combat_profile",
                f"player race {race!r} has no source-derived combo profile",
            )
        mount_vnum = player.get("mount_vnum", 0)
        if isinstance(mount_vnum, bool) or not isinstance(mount_vnum, int) or mount_vnum < 0:
            raise ActionError("session_invalid", "client PlayerView has invalid mount state")
        riding = mount_vnum > 0
        key = (race, riding)
        cached = self._combo_motion_sets.get(key)
        if cached is not None:
            return cached
        data_root = self.combat_data_root
        if not data_root:
            data_root = os.environ.get("M2_MOTION_DATA_DIR", "")
        if not data_root:
            repo_share = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "game", "src", "serverfiles", "share")
            data_root = "/opt/metin2/share" if os.path.isdir("/opt/metin2/share") else repo_share
        try:
            motion_set = load_motion_set(
                data_root,
                race_index=race,
                weapon_subtype=self.combat_weapon_subtype,
                riding=riding,
                combo_skill_level=0,
            )
        except MotionDataError as error:
            raise ActionError("unsupported_combat_profile", str(error)) from error
        self._combo_motion_sets[key] = motion_set
        return motion_set

    def _combo_controller(
        self,
        transitions: list[ActionTransition],
        owner: str,
        motion_set: MotionSet,
    ) -> ComboAttackController:
        """A controller whose transitions merge into the owner's action trace."""

        def is_cancelled() -> bool:
            with self._cancel_lock:
                return owner in self._cancelled

        def send(command: str, arguments: list[int]) -> dict[str, Any]:
            self._check_cancelled(owner)
            response = self.driver.send_action(command, arguments)
            if not isinstance(response, Mapping) or response.get("ok") is False:
                raise ActionError("action_rejected", f"client rejected {command}")
            return dict(response)

        def read_view() -> dict[str, Any]:
            return self._read(owner)

        def sink(state: str, reason: str, details: Mapping[str, Any] | None = None) -> None:
            self._transition(transitions, "combo", state, reason, details=details)

        class _LayerComboTransport:
            def combo_state(self, motion_index: int, rotation: int) -> dict[str, Any]:
                return send("combo_state", [motion_index, rotation])

            def attack_packets(self, victim_vids: list[int]) -> dict[str, Any]:
                return send("attack_victims", list(victim_vids))

            def sync_victims(self, elements: list[tuple[int, int, int]]) -> dict[str, Any]:
                flattened: list[int] = []
                for vid, x, y in elements:
                    flattened.extend((vid, x, y))
                return send("sync_victims", flattened)

            def observe(self) -> dict[str, Any]:
                return read_view()

            def cancelled(self) -> bool:
                return is_cancelled()

            def record_transition(
                self,
                state: str,
                reason: str,
                details: Mapping[str, Any] | None = None,
            ) -> None:
                sink(state, reason, details)

        transport = _LayerComboTransport()
        return ComboAttackController(
            transport,
            motion_set,
            attack_speed_ratio=self.combat_attack_speed_ratio,
            clock=self.clock,
            sleeper=self.sleeper,
        )

    def combat_contact_range(self) -> int:
        """The distance band within which a normal melee swing can land.

        The source motion scripts give the one-hand sword a reach of about
        210 units plus the client attack radius and victim collision envelope.
        The controller swings only when the primary target is inside that
        band, with a margin for the mob's own movement.
        """
        return max(100, min(self.max_attack_range, 130))

    def _attack_once(self, handle: LogicalTarget, transitions: list[ActionTransition], owner: str, timeout: float) -> dict[str, Any]:
        view = self._read(owner)
        current = self.targets.resolve(handle, view)
        player = Position.from_value(view["player"])
        distance = player.distance_to(current.position)
        if distance > self.combat_contact_range():
            raise ActionError("out_of_range", "target is outside legal basic-attack contact range", distance=int(distance))
        crc = self.driver.attack_status()
        status = crc.get("attack_crc", {}).get("status") if isinstance(crc, Mapping) else None
        if status == "blocked":
            raise ActionError("crc_unavailable", "attack CRC is not runtime-configured")
        motion_set = self._combat_motion_set(view)
        controller = self._combo_controller(transitions, owner, motion_set)
        return self._attack_once_with_controller(handle, transitions, owner, timeout, controller)

    def _attack_once_with_controller(self, handle: LogicalTarget, transitions: list[ActionTransition], owner: str, timeout: float, controller: ComboAttackController) -> dict[str, Any]:
        view = self._read(owner)
        current = self.targets.resolve(handle, view)
        baseline_hp = current.hp_percent
        try:
            swing = controller.swing(view, current.vid, current.position.x, current.position.y, timeout)
        except ComboError as error:
            raise ActionError(error.code, str(error.details) if error.details else error.code, **error.details) from error
        combo = {
            "stage_index": swing.stage_index,
            "motion_index": swing.motion_index,
            "victims_hit": list(swing.victims),
            "victim_count": len(swing.victims),
            "push_elements": [list(element) for element in swing.push_elements],
        }

        def result(view_after: dict[str, Any], previous: dict[str, Any] | None) -> tuple[bool, str, dict[str, Any]]:
            player_after = view_after.get("player")
            if isinstance(player_after, Mapping) and bool(player_after.get("dead")):
                raise ActionError("player_dead", "player died while waiting for attack result")
            try:
                actor = self.targets.resolve(handle, view_after)
            except ActionError as error:
                if error.code == "target_dead":
                    return True, "target_dead", {"target": handle.as_dict()}
                if error.code == "target_lost":
                    raise
                raise
            if actor.hp_percent is not None and (baseline_hp is None or actor.hp_percent < baseline_hp):
                return True, "target_hp_changed", {"target": actor.as_dict(), "hp_percent": actor.hp_percent}
            return False, "waiting_for_target_result", {}

        elapsed = max(0.0, self.clock() - float(swing.schedule.get("swing_started_s", 0.0) or 0.0))
        if current.vid not in swing.victims:
            view_after = self._read(owner)
            return {
                "ok": True,
                "reason": "completed",
                "completed": True,
                "evidence": "combo_stage_completed",
                "combo": combo,
                "view_revision": _revision(view_after),
            }
        observation_timeout = min(0.2, max(0.01, timeout - elapsed))
        try:
            view_after, evidence, data = self._wait(
                "attack_once",
                owner,
                observation_timeout,
                transitions,
                result,
                target=current,
            )
        except ActionError as error:
            if error.code != "timeout":
                raise
            view_after = self._read(owner)
            evidence = "combo_stage_completed"
            data = {}
        return {"ok": True, "reason": "completed", "completed": True, "evidence": evidence, **data, "combo": combo, "view_revision": _revision(view_after)}

    def _attack_until(self, handle: LogicalTarget, conditions: Mapping[str, Any], transitions: list[ActionTransition], owner: str, timeout: float) -> dict[str, Any]:
        """Mirror the client's target-locked automatic basic attack."""
        started = self.clock()
        attempts = 0
        max_attempts = conditions.get("max_attempts", 64)
        if isinstance(max_attempts, bool) or not isinstance(max_attempts, int) or not 1 <= max_attempts <= 64:
            raise ActionError("invalid_stop_conditions", "max_attempts must be between 1 and 64")
        view = self._read(owner)
        self.targets.resolve(handle, view)
        motion_set = self._combat_motion_set(view)
        controllers: list[ComboAttackController] = []
        controller: ComboAttackController | None = None
        target_selected = False
        follow_steps = 0
        primary_progress_in_chain = False
        force_follow = False
        last: dict[str, Any] = {}

        def combo_totals() -> dict[str, int]:
            return {
                "combo_chains": sum(item.chains_completed for item in controllers),
                "combo_swings": sum(item.swing_count for item in controllers),
                "multi_victim_swings": sum(item.multi_victim_swings for item in controllers),
                "finisher_count": sum(item.finisher_count for item in controllers),
                "push_sync_count": sum(item.push_sync_count for item in controllers),
            }

        while self.clock() - started <= timeout and attempts < max_attempts:
            self._check_cancelled(owner)
            try:
                view = self._read(owner)
                current = self.targets.resolve(handle, view)
            except ActionError as error:
                if error.code == "target_dead":
                    return {
                        "ok": True,
                        "reason": "target_dead",
                        "completed": True,
                        "evidence": "client_visible_target_state",
                        "attempts": attempts,
                        "follow_steps": follow_steps,
                        **combo_totals(),
                        **last,
                    }
                if error.code == "target_lost":
                    return {
                        "ok": False,
                        "reason": "target_lost",
                        "completed": False,
                        "evidence": "client_visible_target_absent",
                        "attempts": attempts,
                        "follow_steps": follow_steps,
                        **combo_totals(),
                        **last,
                    }
                raise
            player = view.get("player")
            if isinstance(player, Mapping) and _threshold_reached(player.get("hp"), player.get("max_hp"), conditions.get("hp_below_percent")):
                raise ActionError("hp_threshold", "player HP stop condition reached")
            if isinstance(player, Mapping) and _threshold_reached(player.get("sp"), player.get("max_sp"), conditions.get("sp_below_percent")):
                raise ActionError("sp_threshold", "player SP stop condition reached")

            player_position = Position.from_value(view["player"])
            distance = player_position.distance_to(current.position)
            chain_in_progress = (
                controller is not None
                and controller.combo_index != 0
                and not motion_set.riding
            )
            should_follow = (
                distance > AUTO_ATTACK_FOLLOW_DISTANCE and not chain_in_progress
            ) or force_follow
            if should_follow:
                if distance > 40:
                    travel = min(float(self.max_move_distance - 10), distance - 40.0)
                    fraction = travel / distance
                    destination = Position(
                        round(player_position.x + (current.position.x - player_position.x) * fraction),
                        round(player_position.y + (current.position.y - player_position.y) * fraction),
                        player_position.z,
                    )
                    remaining_time = timeout - (self.clock() - started)
                    if remaining_time <= 0:
                        break
                    self._move_to(
                        destination,
                        0,
                        transitions,
                        owner,
                        remaining_time,
                    )
                controller = None
                primary_progress_in_chain = False
                force_follow = False
                follow_steps += 1
                continue

            if not target_selected:
                self._select_target(current, transitions, owner)
                target_selected = True
            if controller is None:
                controller = self._combo_controller(transitions, owner, motion_set)
                controllers.append(controller)

            remaining_time = timeout - (self.clock() - started)
            if remaining_time <= 0:
                break
            outcome = self._attack_once_with_controller(
                handle,
                transitions,
                owner,
                min(5.0, remaining_time),
                controller,
            )
            if not outcome.get("ok"):
                raise ActionError(str(outcome.get("reason", "attack_failed")), "attack_once failed")
            attempts += 1
            combo = outcome.get("combo") if isinstance(outcome.get("combo"), Mapping) else {}
            last = {
                "last_attack": outcome,
                "combo": combo,
            }
            if outcome.get("evidence") in {"target_hp_changed", "target_dead"}:
                primary_progress_in_chain = True
            if int(combo.get("stage_index", 0) or 0) == motion_set.stage_count():
                force_follow = not primary_progress_in_chain
                primary_progress_in_chain = False
            if outcome.get("evidence") == "target_dead":
                return {
                    "ok": True,
                    "reason": "target_dead",
                    "completed": True,
                    "evidence": outcome["evidence"],
                    "attempts": attempts,
                    "follow_steps": follow_steps,
                    **combo_totals(),
                    **last,
                }
            self.sleeper(min(0.05, max(0.0, timeout - (self.clock() - started))))
        raise ActionError(
            "attack_timeout",
            "target did not produce a bounded automatic-attack result",
            attempts=attempts,
            follow_steps=follow_steps,
            **combo_totals(),
            **last,
        )


def _revision(view: Mapping[str, Any] | None) -> int:
    value = view.get("sequence", 0) if isinstance(view, Mapping) else 0
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _inventory_counts(view: Mapping[str, Any]) -> Counter[int]:
    result: Counter[int] = Counter()
    items = view.get("inventory")
    if not isinstance(items, list):
        return result
    for item in items:
        if isinstance(item, Mapping) and isinstance(item.get("vnum"), int) and isinstance(item.get("count"), int):
            result[item["vnum"]] += item["count"]
    return result


def _points(view: Mapping[str, Any]) -> tuple[Any, ...]:
    player = view.get("player")
    if not isinstance(player, Mapping):
        return ()
    return tuple(player.get(key) for key in ("hp", "max_hp", "sp", "max_sp", "gold", "exp", "level"))


def _threshold_reached(value: Any, maximum: Any, threshold: Any) -> bool:
    if threshold is None:
        return False
    if isinstance(threshold, bool) or not isinstance(threshold, (int, float)):
        return False
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    if isinstance(maximum, bool) or not isinstance(maximum, (int, float)) or maximum <= 0:
        return False
    return value * 100 <= maximum * float(threshold)


__all__ = [
    "ActionDriver",
    "ActionError",
    "ActionOutcome",
    "ControlLease",
    "GroundItemTracker",
    "LogicalGroundItem",
    "LogicalTarget",
    "Position",
    "SemanticActionLayer",
    "SessionBusyError",
    "VisibleIdentityTracker",
]
