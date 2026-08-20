"""The source-derived normal-combo attack controller.

Reproduces the exact client behaviour derived from the owned ``ClientVS22``
reference source and the exact motion scripts the graphical client loads:

- ``CPythonPlayerEventHandler::OnAttack`` sends the character-state packet with
  ``CInstanceBase::FUNC_COMBO`` and the combo motion argument;
- ``CActorInstance::ComboAttack`` starts the motion and fires ``__OnAttack``
  immediately (motion start = state packet);
- ``__NormalAttackProcess`` (``ActorInstanceCollisionDetection.cpp``) resolves
  every visible victim that collides with the rotated hit spheres during the
  motion's hit window, and ``OnHit`` emits one ``HEADER_CG_ATTACK`` per victim;
- special-attacking motion events (``MotionEventType 4``) resolve victims
  against the event sphere through ``__SplashAttackProcess``;
- ``CPythonPlayerEventHandler::OnHit`` collects pushed victims and
  ``FlushVictimList`` emits ``HEADER_CG_SYNC_POSITION`` with one
  ``{vid, x, y}`` element per pushed victim, then one sequence byte;
- ``CPhysicsObject`` turns ``ExternalForce`` into the pushed displacement the
  sync positions must contain.

The controller owns no server state; every packet travels through the ordinary
``CInputMain`` handlers.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Protocol, Sequence

from motion_data import AttackEvent, MotionDataError, MotionSet, StageMotion


class ComboError(RuntimeError):
    def __init__(self, code: str, message: str | None = None, **details: Any) -> None:
        self.code = code
        self.details = details
        super().__init__(message or code)


class UnsupportedCombatProfile(MotionDataError):
    """The requested race/weapon/mount combination has no supported combo path."""


# Motion-script space is the game's 1/100-meter pixel space.
CLIENT_ATTACK_RADIUS = 20.0
# The client collides the sweeping attack sphere against the victim's own
# collision sphere (``DetectCollisionDynamicZCylinderVSDynamicZCylinder``).
# Monsters in this revision carry defending spheres well larger than the
# 20-unit weapon sphere; the headless has no per-mob collision data, so the
# monster envelope is used (matches every live melee engagement: mobs that
# grind at zero distance are still hit, which the 20-unit value forbade).
CLIENT_VICTIM_RADIUS = 50.0
CLIENT_MELEE_DISTANCE_MAX = 300.0
CLIENT_SWING_VICTIM_LIMIT = 16
SYNC_VICTIM_LIMIT = 16
PUSH_FRAME_COUNT = 100
PUSH_MASS = 1.0
PUSH_FRICTION = 0.3
PUSH_EPSILON = 0.001
HUGE_RACES = frozenset({2493})

# The normal combo controller's observable states.
COMBO_STATE_IDLE = "idle"
COMBO_STATE_VALIDATING = "validating"
COMBO_STATE_FACING = "facing"
COMBO_STATE_WINDUP = "windup"
COMBO_STATE_MOTION_SENT = "combo_motion_sent"
COMBO_STATE_HIT_WINDOW = "waiting_for_hit_window"
COMBO_STATE_EMITTING = "emitting_hits"
COMBO_STATE_PUSH = "flushing_push"
COMBO_STATE_RECOVERY = "recovery"
COMBO_STATE_ADVANCE = "advancing_combo"
COMBO_STATE_TARGET_DEAD = "target_dead"
COMBO_STATE_CANCELLED = "cancelled"
COMBO_STATE_FAILED = "failed"


@dataclass(frozen=True)
class VictimActor:
    vid: int
    x: int
    y: int
    owner_vid: int
    kind: str
    race: int


@dataclass(frozen=True)
class SwingResult:
    ok: bool
    stage_index: int
    motion_index: int
    reason: str
    victims: tuple[int, ...]
    push_elements: tuple[tuple[int, int, int], ...]
    schedule: Mapping[str, float | None]

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "stage_index": self.stage_index,
            "motion_index": self.motion_index,
            "reason": self.reason,
            "victims": list(self.victims),
            "push_elements": [list(element) for element in self.push_elements],
            "schedule": dict(self.schedule),
        }


class ComboTransport(Protocol):
    """The controller's transport and observation environment."""

    def combo_state(self, motion_index: int, rotation: int) -> dict[str, Any]: ...
    def attack_packets(self, victim_vids: list[int]) -> dict[str, Any]: ...
    def sync_victims(self, elements: list[tuple[int, int, int]]) -> dict[str, Any]: ...
    def observe(self) -> dict[str, Any]: ...
    def cancelled(self) -> bool: ...
    def record_transition(
        self, state: str, reason: str, details: Mapping[str, Any] | None = None
    ) -> None: ...


def rotation_to_degrees(player_x: int, player_y: int, x: int, y: int) -> int:
    """The client's heading (degrees) from the actor to a destination."""
    dx = float(x) - player_x
    dy = float(y) - player_y
    distance = math.hypot(dx, dy)
    if distance == 0.0:
        return 0
    cosine = max(-1.0, min(1.0, dy / distance))
    degrees = math.degrees(math.acos(cosine))
    if dx < 0.0:
        degrees = 360.0 - degrees
    return int(round(degrees / 5.0) % 72) * 5

def rotation_degrees_to_wire(degrees: int) -> int:
    """Quantize a heading to TPacketCGMove.bRot's 5-degree unit."""
    return int(round(degrees / 5.0)) % 72


def rotate_hit_offset(offset_x: float, offset_y: float, facing: int) -> tuple[float, float]:
    """Rotate a hit-sphere offset by the client's facing convention."""
    radians = math.radians(facing)
    cosine = math.cos(radians)
    sine = math.sin(radians)
    return (
        offset_x * cosine - offset_y * sine,
        offset_x * sine + offset_y * cosine,
    )


def rotate_splash_offset(offset_x: float, offset_y: float, facing: int) -> tuple[float, float]:
    """Rotate a special-attacking event sphere offset (client formula)."""
    radian = math.radians(270.0 + 360.0 - facing)
    sine = math.sin(radian)
    cosine = math.cos(radian)
    return (
        offset_x * sine + offset_y * cosine,
        offset_x * cosine - offset_y * sine,
    )

def point_to_segment_distance(
    point_x: float,
    point_y: float,
    start_x: float,
    start_y: float,
    end_x: float,
    end_y: float,
) -> float:
    """Distance to the dynamic weapon sphere's swept center segment."""
    segment_x = end_x - start_x
    segment_y = end_y - start_y
    length_squared = segment_x * segment_x + segment_y * segment_y
    if length_squared <= 0.0:
        return math.hypot(point_x - start_x, point_y - start_y)
    projection = (
        (point_x - start_x) * segment_x
        + (point_y - start_y) * segment_y
    ) / length_squared
    projection = max(0.0, min(1.0, projection))
    nearest_x = start_x + projection * segment_x
    nearest_y = start_y + projection * segment_y
    return math.hypot(point_x - nearest_x, point_y - nearest_y)


def is_attackable_victim(entity: Mapping[str, Any]) -> bool:
    """Client-visible attackability: alive monsters (the fixture profile)."""
    kind = str(entity.get("entity_type") or entity.get("kind") or "")
    if kind not in {"monster", "stone"}:
        return False
    if bool(entity.get("dead")):
        return False
    vid = entity.get("vid")
    return not (isinstance(vid, bool) or not isinstance(vid, int) or vid <= 0)


def resolve_swing_victims(
    view: Mapping[str, Any],
    stage: StageMotion,
    facing: int,
    max_distance: float = CLIENT_MELEE_DISTANCE_MAX,
) -> list[VictimActor]:
    """The eligible visible victims of one swing, in client manager order."""
    player = view.get("player")
    if not isinstance(player, Mapping):
        raise ComboError("session_invalid", "client PlayerView has no player")
    attack_x = int(player.get("x", 0))
    attack_y = int(player.get("y", 0))
    player_vid = int(player.get("vid", 0))
    entities = view.get("entities")
    if not isinstance(entities, list):
        return []
    radius = CLIENT_ATTACK_RADIUS + CLIENT_VICTIM_RADIUS
    victims: list[VictimActor] = []
    for entity in entities:
        if not isinstance(entity, Mapping) or not is_attackable_victim(entity):
            continue
        vid = int(entity["vid"])
        if vid == player_vid:
            continue
        x = int(entity.get("x", 0))
        y = int(entity.get("y", 0))
        if math.hypot(float(x) - attack_x, float(y) - attack_y) > max_distance:
            continue
        candidate = VictimActor(
            vid=vid,
            x=x,
            y=y,
            owner_vid=int(entity.get("owner_vid", 0) or 0),
            kind=str(entity.get("entity_type") or entity.get("kind") or ""),
            race=int(entity.get("race", 0) or 0),
        )
        hit = False
        window = stage.hit_window
        if window is not None and window.end_time > window.start_time:
            for sample in window.samples:
                if sample.time < window.start_time or sample.time > window.end_time:
                    continue
                last_x, last_y = rotate_hit_offset(
                    sample.last[0],
                    sample.last[1],
                    facing,
                )
                current_x, current_y = rotate_hit_offset(
                    sample.current[0],
                    sample.current[1],
                    facing,
                )
                if point_to_segment_distance(
                    float(x),
                    float(y),
                    attack_x + last_x,
                    attack_y + last_y,
                    attack_x + current_x,
                    attack_y + current_y,
                ) <= radius:
                    hit = True
                    break
        if not hit:
            for event in stage.events:
                if event.radius <= 0.0:
                    continue
                offset_x, offset_y = rotate_splash_offset(event.offset[0], event.offset[1], facing)
                if (
                    math.hypot(float(x) - (attack_x + offset_x), float(y) - (attack_y + offset_y))
                    <= event.radius + CLIENT_VICTIM_RADIUS
                ):
                    hit = True
                    break
        if hit:
            victims.append(candidate)
    return victims


def compute_push_offset(force: float, direction_x: float, direction_y: float) -> tuple[float, float]:
    """Run CPhysicsObject::IncreaseExternalForce's friction integration."""
    velocity_x = direction_x * (force / PUSH_MASS)
    velocity_y = direction_y * (force / PUSH_MASS)
    movement_x = 0.0
    movement_y = 0.0
    for _ in range(PUSH_FRAME_COUNT):
        # Client Z velocity is zero, so Accumulate applies friction every frame.
        friction_force = -(PUSH_MASS * PUSH_FRICTION)
        velocity_x += direction_x * (friction_force / PUSH_MASS)
        velocity_y += direction_y * (friction_force / PUSH_MASS)
        if velocity_x * direction_x < PUSH_EPSILON:
            velocity_x = 0.0
            direction_x = 0.0
        if velocity_y * direction_y < PUSH_EPSILON:
            velocity_y = 0.0
            direction_y = 0.0
        movement_x += velocity_x
        movement_y += velocity_y
        if abs(velocity_x) < PUSH_EPSILON and abs(velocity_y) < PUSH_EPSILON:
            break
    return movement_x, movement_y


def compute_push_elements(
    victims: Sequence[VictimActor],
    stage: StageMotion,
    attack_x: int,
    attack_y: int,
    player_vid: int,
) -> list[tuple[int, int, int]]:
    """The client-predicted sync positions for pushed victims."""
    force = stage.external_force
    for event in stage.events:
        force = max(force, event.external_force)
    if force <= 0.0:
        return []
    elements: list[tuple[int, int, int]] = []
    for victim in victims:
        if victim.owner_vid == 0 or victim.owner_vid != player_vid:
            # Only actors owned by the attacker are pushable (client owner
            # link and 3-second window); unowned monsters are left in place.
            continue
        if victim.race in HUGE_RACES:
            continue
        dx = float(victim.x) - attack_x
        dy = float(victim.y) - attack_y
        distance = math.hypot(dx, dy)
        if distance <= 0.0:
            direction = (0.0, -1.0)
        else:
            direction = (dx / distance, dy / distance)
        movement_x, movement_y = compute_push_offset(force, direction[0], direction[1])
        elements.append(
            (
                victim.vid,
                int(round(victim.x + movement_x)),
                int(round(victim.y + movement_y)),
            )
        )
        if len(elements) >= SYNC_VICTIM_LIMIT:
            break
    return elements


class ComboAttackController:
    """Bounded client-side controller for the normal melee combo."""

    def __init__(
        self,
        transport: ComboTransport,
        motion_set: MotionSet,
        *,
        attack_speed_ratio: float = 1.0,
        clock: Callable[[], float],
        sleeper: Callable[[float], None],
    ) -> None:
        self.transport = transport
        self.motion_set = motion_set
        self.attack_speed_ratio = max(0.1, float(attack_speed_ratio))
        self.clock = clock
        self.sleeper = sleeper
        self.state = COMBO_STATE_IDLE
        self.combo_index = 0
        self.primary_target_vid = 0
        self.stage_count = motion_set.stage_count()
        self.chains_completed = 0
        self.swing_count = 0
        self.multi_victim_swings = 0
        self.finisher_count = 0
        self.push_sync_count = 0
        self.last_swing: SwingResult | None = None
        self.last_error = ""

    def _transition(self, state: str, reason: str, details: Mapping[str, Any] | None = None) -> None:
        self.state = state
        self.transport.record_transition(state, reason, details)

    def _stage_times(self, stage: StageMotion) -> tuple[float, float, float, float]:
        """(duration, hit start, hit end, recovery end) in real seconds."""
        duration = stage.motion_duration / self.attack_speed_ratio
        if stage.hit_window is not None and stage.hit_window.end_time > stage.hit_window.start_time:
            hit_start = stage.hit_window.start_time / self.attack_speed_ratio
            hit_end = stage.hit_window.end_time / self.attack_speed_ratio
        elif stage.events:
            event = stage.events[0]
            hit_start = event.start_time / self.attack_speed_ratio
            hit_end = hit_start + event.duration / self.attack_speed_ratio
        else:
            hit_start = duration
            hit_end = duration
        return duration, hit_start, hit_end, duration

    def swing(
        self,
        view: Mapping[str, Any],
        target_vid: int,
        target_x: int,
        target_y: int,
        timeout: float,
    ) -> SwingResult:
        """Run one full combo stage and return the swing result."""
        if self.transport.cancelled():
            self._transition(COMBO_STATE_CANCELLED, "cancelled")
            raise ComboError("cancelled", "combo controller was cancelled")
        player = view.get("player")
        if not isinstance(player, Mapping):
            raise ComboError("session_invalid", "client PlayerView has no player")
        attack_speed = player.get("attack_speed")
        if (
            isinstance(attack_speed, (int, float))
            and not isinstance(attack_speed, bool)
            and attack_speed > 0
        ):
            self.attack_speed_ratio = max(0.1, float(attack_speed) / 100.0)
        if not self.motion_set.riding:
            stage_index = (self.combo_index % self.stage_count) + 1
        elif self.combo_index == 0:
            stage_index = 1
        else:
            stage_index = 2 if self.combo_index == 1 else 3
        stage = self.motion_set.stage(stage_index - 1)
        self._transition(
            COMBO_STATE_VALIDATING,
            "combo_stage_selected",
            {"stage_index": stage_index, "motion_index": stage.motion_index},
        )
        facing = rotation_to_degrees(int(player["x"]), int(player["y"]), target_x, target_y)
        self._transition(COMBO_STATE_FACING, "facing", {"rotation": facing})
        return self._execute_stage(view, stage_index, stage, facing, target_vid, player, timeout)

    def _execute_stage(
        self,
        view: Mapping[str, Any],
        stage_index: int,
        stage: StageMotion,
        facing: int,
        target_vid: int,
        player: Mapping[str, Any],
        timeout: float,
    ) -> SwingResult:
        started = self.clock()
        deadline = started + timeout
        duration_s, hit_start_s, hit_end_s, _ = self._stage_times(stage)
        direct_input_s = (
            stage.direct_input_time / self.attack_speed_ratio
            if stage.direct_input_time
            else duration_s * 0.9
        )
        is_finisher = not self.motion_set.riding and stage_index == self.stage_count
        stage_end_s = (
            duration_s
            if is_finisher
            else max(hit_start_s, min(duration_s, direct_input_s))
        )
        scheduled = {
            "swing_started_s": started,
            "motion_duration_s": duration_s,
            "hit_window_start_s": started + hit_start_s,
            "hit_window_end_s": started + hit_end_s,
            "next_combo_s": None if is_finisher else started + stage_end_s,
            "recovery_end_s": started + stage_end_s,
            "direct_input_s": direct_input_s,
        }
        self.primary_target_vid = target_vid
        self.swing_count += 1
        self._transition(COMBO_STATE_WINDUP, "swing_started", dict(scheduled))
        self.transport.combo_state(stage.motion_index, rotation_degrees_to_wire(facing))
        self._transition(COMBO_STATE_MOTION_SENT, "combo_state_sent", {"motion_index": stage.motion_index})
        self._wait_until(started + hit_start_s, deadline)
        self._transition(COMBO_STATE_HIT_WINDOW, "hit_window_reached", {})
        fresh = self.transport.observe()
        victims = resolve_swing_victims(fresh, stage, facing)
        victim_vids = [victim.vid for victim in victims[:CLIENT_SWING_VICTIM_LIMIT]]
        fresh_player = fresh.get("player")
        attack_x = int(fresh_player.get("x", 0)) if isinstance(fresh_player, Mapping) else int(player.get("x", 0))
        attack_y = int(fresh_player.get("y", 0)) if isinstance(fresh_player, Mapping) else int(player.get("y", 0))
        owner_vid = int(fresh_player.get("vid", 0)) if isinstance(fresh_player, Mapping) else 0
        push_elements: list[tuple[int, int, int]] = []
        if victim_vids:
            self.transport.attack_packets(victim_vids)
            self._transition(COMBO_STATE_EMITTING, "attack_packets_sent", {"victims": victim_vids})
            if stage.external_force > 0.0 or any(event.external_force > 0.0 for event in stage.events):
                push_elements = compute_push_elements(
                    victims[:CLIENT_SWING_VICTIM_LIMIT],
                    stage,
                    attack_x,
                    attack_y,
                    owner_vid,
                )
                if push_elements:
                    self.transport.sync_victims(push_elements)
                    self._transition(
                        COMBO_STATE_PUSH,
                        "sync_position_sent",
                        {"elements": [list(element) for element in push_elements]},
                    )
                    self.push_sync_count += 1
            if len(victim_vids) > 1:
                self.multi_victim_swings += 1
            if is_finisher:
                self.finisher_count += 1
        self._wait_until(started + stage_end_s, deadline)
        recovery_reason = "recovery_completed" if is_finisher else "combo_input_window_reached"
        self._transition(COMBO_STATE_RECOVERY, recovery_reason, {})
        if self.motion_set.riding:
            self.combo_index = 1 if stage_index in {1, 3} else 2
            if stage_index == 3:
                self.chains_completed += 1
                self._transition(COMBO_STATE_ADVANCE, "mounted_combo_alternation", {"combo_index": 1})
        else:
            self.combo_index = stage_index % self.stage_count
            if stage_index == self.stage_count:
                self.chains_completed += 1
                self._transition(COMBO_STATE_ADVANCE, "combo_reset", {"combo_index": 0})
        result = SwingResult(
            ok=True,
            stage_index=stage_index,
            motion_index=stage.motion_index,
            reason="completed",
            victims=tuple(victim_vids),
            push_elements=tuple(push_elements),
            schedule=scheduled,
        )
        self.last_swing = result
        return result

    def _wait_until(self, until: float, deadline: float) -> None:
        while True:
            if self.transport.cancelled():
                self._transition(COMBO_STATE_CANCELLED, "cancelled")
                raise ComboError("cancelled", "combo cancellation during swing")
            now = self.clock()
            if now >= until:
                return
            if now >= deadline:
                raise ComboError("timeout", "combo swing exceeded its bounded window")
            self.sleeper(min(0.02, until - now))

    def cancel(self) -> None:
        self._transition(COMBO_STATE_CANCELLED, "cancelled")

    def status(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "combo_index": self.combo_index,
            "stage_count": self.stage_count,
            "primary_target_vid": self.primary_target_vid,
            "chains_completed": self.chains_completed,
            "swing_count": self.swing_count,
            "multi_victim_swings": self.multi_victim_swings,
            "finisher_count": self.finisher_count,
            "push_sync_count": self.push_sync_count,
            "last_swing": self.last_swing.as_dict() if self.last_swing else None,
            "last_error": self.last_error,
        }