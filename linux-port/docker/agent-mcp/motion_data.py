"""Exact client motion-script (``.msa``) reader for the combo controller.

The graphical client and the game core both load ``data/pc/<race>/<weapon>/``
motion scripts from the same share tree.  This module parses the same files the
reference client parses (``UserInterface/GameType.cpp`` ``LoadAttackData`` and
``GameLib/RaceMotionData.cpp``), so the headless controller uses the exact
motion duration, combo-input window, hit window and attack-event (push) data
instead of guessed timers.

Numbers stay in the source units: times and durations are seconds, forces are
the raw ``ExternalForce`` values, and hit positions are actor-local offsets in
the game's 1/100-meter units.  The controller converts to milliseconds on use.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

class MotionDataError(RuntimeError):
    """Raised when a required motion script is missing or malformed."""


@dataclass(frozen=True)
class HitSample:
    time: float
    last: tuple[float, float, float]
    current: tuple[float, float, float]


@dataclass(frozen=True)
class HitWindow:
    start_time: float
    end_time: float
    samples: list[HitSample] = field(default_factory=list)


@dataclass(frozen=True)
class AttackEvent:
    """One ``MotionEventType 4`` (SPECIAL_ATTACKING) event."""

    start_time: float
    duration: float
    external_force: float
    radius: float
    offset: tuple[float, float, float]


@dataclass(frozen=True)
class StageMotion:
    motion_index: int
    motion_duration: float
    direct_input_time: float | None
    pre_input_time: float | None
    input_limit_time: float | None
    external_force: float
    hit_window: HitWindow | None
    events: list[AttackEvent] = field(default_factory=list)
    source_file: str = ""

    @property
    def source_sha256(self) -> str:
        return hashlib.sha256(self.source_file.encode("utf-8", "replace")).hexdigest()[:16]


@dataclass(frozen=True)
class MotionSet:
    """One combat profile's exact motion stages, in combo order."""

    race_index: int
    race_dir: str
    weapon_subtype: str
    weapon_dir: str
    riding: bool
    combo_type: int
    motion_indices: tuple[int, ...]
    stages: tuple[StageMotion, ...]

    def stage_count(self) -> int:
        return len(self.stages)

    def stage(self, stage_index: int) -> StageMotion:
        return self.stages[stage_index]

    def profile_summary(self) -> dict[str, Any]:
        return {
            "race_index": self.race_index,
            "race_dir": self.race_dir,
            "weapon_subtype": self.weapon_subtype,
            "weapon_dir": self.weapon_dir,
            "riding": self.riding,
            "combo_type": self.combo_type,
            "motion_indices": list(self.motion_indices),
            "stages": [
                {
                    "motion_index": stage.motion_index,
                    "motion_duration_s": stage.motion_duration,
                    "direct_input_s": stage.direct_input_time,
                    "hit_window_s": (
                        [stage.hit_window.start_time, stage.hit_window.end_time]
                        if stage.hit_window
                        else None
                    ),
                    "external_force": stage.external_force,
                    "events": [
                        {
                            "start_s": event.start_time,
                            "force": event.external_force,
                            "radius": event.radius,
                            "offset": list(event.offset),
                        }
                        for event in stage.events
                    ],
                    "source_sha256": stage.source_sha256,
                }
                for stage in self.stages
            ],
        }


_RACE_DIRS: dict[int, str] = {
    0: "pc/warrior",
    1: "pc/assassin",
    2: "pc/sura",
    3: "pc/shaman",
    4: "pc2/warrior",
    5: "pc2/assassin",
    6: "pc2/sura",
    7: "pc2/shaman",
}

_WEAPON_DIRS: dict[str, str] = {
    "sword": "onehand_sword",
    "dagger": "dualhand_sword",
    "bow": "bow",
    "two_handed": "twohand_sword",
    "bell": "bell",
    "fan": "fan",
}

# The server-mandated FUNC_COMBO motion arguments for the normal combo
# (``ComboSequenceBySkillLevel`` in ``game/src/input_main.cpp``), keyed by the
# character's Combo skill level.  Stage arguments 14..21 are the client's
# ``NAME_COMBO_ATTACK_1..8`` motion indices.
COMBO_VECTORS: dict[int, tuple[int, ...]] = {
    0: (14, 15, 16, 17),
    1: (14, 15, 16, 18, 20),
    2: (14, 15, 16, 18, 19, 17),
}

# While riding, the server starts at combo motion 14 and then alternates the
# second and third motions (15, 16) for held attack input. There is no mounted
# finisher; ``CInputMain::CheckComboHack`` toggles sequence 1 <-> 2.
MOUNTED_COMBO_VECTOR = (14, 15, 16)

_SPECIAL_ATTACKING_EVENT_TYPE = 4


def _number(value: Any) -> float:
    try:
        return float(str(value).strip('"'))
    except (TypeError, ValueError) as error:
        raise MotionDataError(f"invalid numeric motion value: {value!r}") from error


class _Node:
    __slots__ = ("pairs", "children", "lists")

    def __init__(self) -> None:
        self.pairs: dict[str, str] = {}
        self.children: dict[str, list["_Node"]] = {}
        self.lists: dict[str, list[str]] = {}

    def child(self, name: str) -> "_Node | None":
        values = self.children.get(name)
        return values[0] if values else None

    def children_all(self, name: str) -> list["_Node"]:
        return self.children.get(name, [])

    def children_prefix(self, prefix: str) -> list["_Node"]:
        result: list["_Node"] = []
        for key, values in self.children.items():
            if key.startswith(prefix):
                result.extend(values)
        return result

    def pair(self, name: str, default: str = "") -> str:
        return self.pairs.get(name, default)

    def number(self, name: str, default: float = 0.0) -> float:
        value = self.pairs.get(name)
        return _number(value) if value else default


class _Parser:
    """Minimal tokenizer for the motion-script text format.

    Grammar: top level = { scalar ``key value`` | ``Group NAME { body }`` },
    body = { scalar | nested ``Group`` | ``List NAME { rows }`` }.
    """

    def __init__(self, lines: list[str]) -> None:
        self.lines = lines
        self.index = 0

    def parse(self) -> _Node:
        root = _Node()
        while self.index < len(self.lines):
            line = self.lines[self.index].strip()
            if not line:
                self.index += 1
                continue
            if line.startswith("Group "):
                name = line.split(None, 2)[1].lower()
                self.index += 1
                child = self._parse_braced()
                self._merge_siblings(root, name, child)
                continue
            self.index += 1
            parts = line.split(None, 1)
            root.pairs[parts[0].lower()] = parts[1] if len(parts) == 2 else ""
        return root

    def _merge_siblings(self, root: _Node, name: str, child: _Node) -> None:
        root.children.setdefault(name, []).append(child)

    def _parse_braced(self) -> _Node:
        node = _Node()
        while self.index < len(self.lines):
            line = self.lines[self.index].strip()
            if not line:
                self.index += 1
                continue
            if line == "}":
                self.index += 1
                return node
            if line.startswith("Group "):
                name = line.split(None, 2)[1].lower()
                self.index += 1
                node.children.setdefault(name, []).append(self._parse_braced())
                continue
            lower = line.lower()
            if lower.startswith("list "):
                name = line.split(None, 2)[1].lower()
                self.index += 1
                self._skip_open_brace()
                rows: list[str] = []
                while self.index < len(self.lines):
                    row = self.lines[self.index].strip()
                    if row == "}":
                        self.index += 1
                        break
                    rows.append(row)
                    self.index += 1
                node.lists.setdefault(name, []).extend(rows)
                continue
            self.index += 1
            parts = line.split(None, 1)
            node.pairs[parts[0].lower()] = parts[1] if len(parts) == 2 else ""
        raise MotionDataError("unterminated Group block in motion script")

    def _skip_open_brace(self) -> None:
        while self.index < len(self.lines):
            stripped = self.lines[self.index].strip()
            if stripped == "{":
                self.index += 1
                return
            if stripped:
                raise MotionDataError("expected '{' after List in motion script")
            self.index += 1
        raise MotionDataError("missing '{' after List in motion script")


def _hit_samples(rows: list[str]) -> list[HitSample]:
    samples: list[HitSample] = []
    for row in rows:
        parts = row.split()
        if len(parts) != 7:
            continue
        try:
            values = [float(token) for token in parts]
        except ValueError as error:
            raise MotionDataError(f"invalid HitPosition row: {row!r}") from error
        samples.append(
            HitSample(
                time=values[0],
                last=(values[1], values[2], values[3]),
                current=(values[4], values[5], values[6]),
            )
        )
    return samples


def parse_stage(text: str, motion_index: int, source_file: str = "") -> StageMotion:
    """Parse one ``combo_XX.msa`` document into a :class:`StageMotion`."""
    root = _Parser(text.splitlines()).parse()
    duration = root.number("motionduration", 1.0)
    combo = root.child("comboinputdata")
    direct = combo.number("directinputtime") if combo else None
    pre = combo.number("preinputtime") if combo else None
    limit = combo.number("inputlimittime") if combo else None

    external_force = 0.0
    hit_window: HitWindow | None = None
    for node in root.children_all("attackingdata"):
        external_force = max(external_force, node.number("externalforce"))
        for hit in node.children_prefix("hitdata"):
            external_force = max(external_force, hit.number("externalforce"))
            rows = _hit_samples(hit.lists.get("hitposition", []))
            if rows:
                hit_window = HitWindow(
                    start_time=hit.number("attackingstarttime"),
                    end_time=hit.number("attackingendtime"),
                    samples=rows,
                )
        rows = _hit_samples(node.lists.get("hitposition", []))
        if rows and hit_window is None:
            hit_window = HitWindow(
                start_time=node.number("attackingstarttime"),
                end_time=node.number("attackingendtime"),
                samples=rows,
            )

    events: list[AttackEvent] = []
    for node in root.children_all("motioneventdata"):
        for event in node.children_prefix("event"):
            if event.number("motioneventtype") != _SPECIAL_ATTACKING_EVENT_TYPE:
                continue
            radius = 0.0
            offset = (0.0, 0.0, 0.0)
            for sphere in event.children_prefix("sphered"):
                radius = sphere.number("radius", radius)
                pieces = sphere.pair("position").split()
                if len(pieces) >= 3:
                    offset = (_number(pieces[0]), _number(pieces[1]), _number(pieces[2]))
            events.append(
                AttackEvent(
                    start_time=event.number("startingtime"),
                    duration=event.number("duringtime"),
                    external_force=event.number("externalforce"),
                    radius=radius,
                    offset=offset,
                )
            )

    return StageMotion(
        motion_index=motion_index,
        motion_duration=duration,
        direct_input_time=direct,
        pre_input_time=pre,
        input_limit_time=limit,
        external_force=external_force,
        hit_window=hit_window,
        events=events,
        source_file=source_file,
    )


def load_motion_set(
    data_root: str | Path,
    race_index: int,
    weapon_subtype: str,
    riding: bool = False,
    combo_skill_level: int = 0,
) -> MotionSet:
    """Load the profile's exact combo motion set from the share tree."""
    root = Path(data_root)
    if (root / "data").is_dir():
        data_base = root / "data"
    elif (root / "pc").is_dir() or (root / "pc2").is_dir():
        data_base = root
    else:
        raise MotionDataError(f"motion data root is missing: {root}")
    try:
        race_dir = _RACE_DIRS[race_index]
    except KeyError as error:
        raise MotionDataError(f"unsupported race index {race_index}") from error
    try:
        weapon_dir = _WEAPON_DIRS[weapon_subtype]
    except KeyError as error:
        raise MotionDataError(f"unsupported weapon subtype {weapon_subtype!r}") from error
    if riding:
        motion_indices = MOUNTED_COMBO_VECTOR
    else:
        try:
            motion_indices = COMBO_VECTORS[combo_skill_level]
        except KeyError as error:
            raise MotionDataError(f"unsupported combo skill level {combo_skill_level}") from error
    stages: list[StageMotion] = []
    profile_weapon_dir = "horse_" + weapon_dir if riding else weapon_dir
    for stage_number, motion_index in enumerate(motion_indices, start=1):
        file_name = f"combo_{stage_number:02d}.msa"
        path = data_base / race_dir / profile_weapon_dir / file_name
        if not path.is_file():
            raise MotionDataError(f"profile motion script is missing: {path}")
        text = path.read_text(encoding="utf-8", errors="replace")
        stages.append(parse_stage(text, motion_index, source_file=str(path)))
    return MotionSet(
        race_index=race_index,
        race_dir=race_dir,
        weapon_subtype=weapon_subtype,
        weapon_dir=weapon_dir,
        riding=riding,
        combo_type=0,
        motion_indices=motion_indices,
        stages=tuple(stages),
    )