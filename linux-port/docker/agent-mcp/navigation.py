"""Client-static collision maps and bounded collision-safe route planning.

The runtime consumes only a generated, read-only navigation artifact derived from
matching client ``attr.atr`` files.  It never consults game-core, database, spawn,
or live-actor state.
"""

from __future__ import annotations

import base64
import hashlib
import heapq
import json
import math
import time
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol

NAVIGATION_SCHEMA_VERSION = 1
NAVIGATION_ARTIFACT_TYPE = "m2agent-client-navigation"
GRID_ENCODING = "zlib-base64-u8"
DEFAULT_CLEARANCE = 70


class NavigationError(RuntimeError):
    def __init__(self, code: str, message: str | None = None) -> None:
        self.code = code
        super().__init__(message or code)


@dataclass(frozen=True)
class NavigationPosition:
    x: int
    y: int
    z: int = 0


@dataclass(frozen=True)
class RouteBounds:
    max_searched_cells: int = 50_000
    max_route_distance: int = 15_000
    max_planning_seconds: float = 0.50
    max_waypoints: int = 128


@dataclass(frozen=True)
class Route:
    route_id: str
    waypoints: tuple[NavigationPosition, ...]
    direct_distance: float
    planned_distance: float
    searched_cells: int
    navigation_fingerprint: str
    navigation_generation: str


class NavigationProvider(Protocol):
    @property
    def available(self) -> bool: ...

    @property
    def unavailable_reason(self) -> str: ...

    def resolve_map(self, view: Mapping[str, Any]) -> "NavigationMap": ...


@dataclass(frozen=True)
class NavigationMap:
    map_index: int
    name: str
    origin_x: int
    origin_y: int
    cell_size: int
    width: int
    height: int
    block_mask: int
    cells: bytes
    fingerprint: str
    generation: str

    @property
    def end_x(self) -> int:
        return self.origin_x + self.width * self.cell_size

    @property
    def end_y(self) -> int:
        return self.origin_y + self.height * self.cell_size

    def contains(self, position: NavigationPosition) -> bool:
        return self.origin_x <= position.x < self.end_x and self.origin_y <= position.y < self.end_y

    def _cell(self, position: NavigationPosition) -> tuple[int, int]:
        if not self.contains(position):
            raise NavigationError("navigation_unavailable", "position is outside the client navigation map")
        return (
            (position.x - self.origin_x) // self.cell_size,
            (position.y - self.origin_y) // self.cell_size,
        )

    def _blocked(self, cell_x: int, cell_y: int) -> bool:
        if not 0 <= cell_x < self.width or not 0 <= cell_y < self.height:
            return True
        return bool(self.cells[cell_y * self.width + cell_x] & self.block_mask)

    def cell_is_walkable(self, cell_x: int, cell_y: int, clearance: int = DEFAULT_CLEARANCE) -> bool:
        if self._blocked(cell_x, cell_y):
            return False
        if clearance <= 0:
            return True
        center_x = self.origin_x + (cell_x + 0.5) * self.cell_size
        center_y = self.origin_y + (cell_y + 0.5) * self.cell_size
        reach = math.ceil((clearance + self.cell_size * math.sqrt(2) / 2) / self.cell_size)
        for y in range(cell_y - reach, cell_y + reach + 1):
            for x in range(cell_x - reach, cell_x + reach + 1):
                if not self._blocked(x, y):
                    continue
                left = self.origin_x + x * self.cell_size
                top = self.origin_y + y * self.cell_size
                nearest_x = min(max(center_x, left), left + self.cell_size)
                nearest_y = min(max(center_y, top), top + self.cell_size)
                if math.hypot(center_x - nearest_x, center_y - nearest_y) < clearance:
                    return False
        return True

    def is_walkable(self, position: NavigationPosition, clearance: int = DEFAULT_CLEARANCE) -> bool:
        try:
            cell_x, cell_y = self._cell(position)
        except NavigationError:
            return False
        if self._blocked(cell_x, cell_y):
            return False
        if clearance <= 0:
            return True
        reach = math.ceil(clearance / self.cell_size) + 1
        for y in range(cell_y - reach, cell_y + reach + 1):
            for x in range(cell_x - reach, cell_x + reach + 1):
                if not self._blocked(x, y):
                    continue
                left = self.origin_x + x * self.cell_size
                top = self.origin_y + y * self.cell_size
                nearest_x = min(max(position.x, left), left + self.cell_size)
                nearest_y = min(max(position.y, top), top + self.cell_size)
                if math.hypot(position.x - nearest_x, position.y - nearest_y) < clearance:
                    return False
        return True

    def line_is_walkable(
        self,
        start: NavigationPosition,
        end: NavigationPosition,
        clearance: int = DEFAULT_CLEARANCE,
    ) -> bool:
        distance = math.hypot(end.x - start.x, end.y - start.y)
        steps = max(1, math.ceil(distance / min(10, self.cell_size / 4)))
        previous_cell: tuple[int, int] | None = None
        for index in range(steps + 1):
            fraction = index / steps
            point = NavigationPosition(
                round(start.x + (end.x - start.x) * fraction),
                round(start.y + (end.y - start.y) * fraction),
                round(start.z + (end.z - start.z) * fraction),
            )
            if not self.is_walkable(point, clearance):
                return False
            cell = self._cell(point)
            if (
                previous_cell is not None
                and cell[0] != previous_cell[0]
                and cell[1] != previous_cell[1]
                and (
                    not self.cell_is_walkable(cell[0], previous_cell[1], clearance)
                    or not self.cell_is_walkable(previous_cell[0], cell[1], clearance)
                )
            ):
                return False
            previous_cell = cell
        return True

    def plan(
        self,
        start: NavigationPosition,
        destination: NavigationPosition,
        bounds: RouteBounds = RouteBounds(),
        *,
        clearance: int = DEFAULT_CLEARANCE,
        cancelled: Callable[[], bool] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> Route:
        if not self.contains(start):
            raise NavigationError("navigation_unavailable", "route start is outside the client navigation map")
        if not self.is_walkable(start, clearance):
            raise NavigationError("route_not_found", "route start is not walkable at the required clearance")
        if not self.contains(destination) or not self.is_walkable(destination, clearance):
            raise NavigationError("destination_blocked", "destination is not walkable at the required clearance")
        direct = math.hypot(destination.x - start.x, destination.y - start.y)
        if direct > bounds.max_route_distance:
            raise NavigationError("route_budget_exceeded", "direct route distance exceeds its bound")
        if self.line_is_walkable(start, destination, clearance):
            return self._route((destination,), direct, direct, 0)

        start_cell = self._cell(start)
        destination_cell = self._cell(destination)
        candidate_radius = math.ceil(clearance / self.cell_size) + 1
        goal_cells = {
            (x, y)
            for y in range(destination_cell[1] - candidate_radius, destination_cell[1] + candidate_radius + 1)
            for x in range(destination_cell[0] - candidate_radius, destination_cell[0] + candidate_radius + 1)
            if self.cell_is_walkable(x, y, clearance)
            and self.line_is_walkable(self._cell_center(x, y, destination.z), destination, clearance)
        }
        if not goal_cells:
            raise NavigationError("route_not_found", "no collision-safe approach to the destination exists")
        selected_goal: tuple[int, int] | None = None
        started = clock()
        frontier: list[tuple[float, float, int, int]] = [(0.0, 0.0, *start_cell)]
        came_from: dict[tuple[int, int], tuple[int, int] | None] = {start_cell: None}
        costs: dict[tuple[int, int], float] = {start_cell: 0.0}
        searched = 0
        directions = (
            (-1, 0, 1.0), (1, 0, 1.0), (0, -1, 1.0), (0, 1, 1.0),
            (-1, -1, math.sqrt(2)), (-1, 1, math.sqrt(2)),
            (1, -1, math.sqrt(2)), (1, 1, math.sqrt(2)),
        )
        while frontier:
            if cancelled is not None and cancelled():
                raise NavigationError("cancelled")
            if searched >= bounds.max_searched_cells or clock() - started > bounds.max_planning_seconds:
                raise NavigationError("route_budget_exceeded", "route planning budget was exhausted")
            _, cost, x, y = heapq.heappop(frontier)
            current = (x, y)
            if cost != costs.get(current):
                continue
            searched += 1
            if current in goal_cells:
                selected_goal = current
                break
            for dx, dy, step_cost in directions:
                nxt = (x + dx, y + dy)
                if not self.cell_is_walkable(*nxt, clearance):
                    continue
                if dx and dy and (
                    not self.cell_is_walkable(x + dx, y, clearance)
                    or not self.cell_is_walkable(x, y + dy, clearance)
                ):
                    continue
                candidate = cost + step_cost
                if candidate >= costs.get(nxt, math.inf):
                    continue
                costs[nxt] = candidate
                came_from[nxt] = current
                heuristic = min(
                    math.hypot(goal_x - nxt[0], goal_y - nxt[1])
                    for goal_x, goal_y in goal_cells
                )
                heapq.heappush(frontier, (candidate + heuristic, candidate, *nxt))
        if selected_goal is None:
            raise NavigationError("route_not_found")

        cells: list[tuple[int, int]] = []
        cursor: tuple[int, int] | None = selected_goal
        while cursor is not None:
            cells.append(cursor)
            cursor = came_from[cursor]
        cells.reverse()
        points = [start]
        points.extend(self._cell_center(x, y, start.z) for x, y in cells[1:])
        points.append(destination)
        smoothed = self._smooth(points, clearance)
        if any(
            not self.line_is_walkable(left, right, clearance)
            for left, right in zip(smoothed, smoothed[1:])
        ):
            raise NavigationError("route_not_found", "route smoothing produced an unsafe segment")
        waypoints = tuple(smoothed[1:])
        if len(waypoints) > bounds.max_waypoints:
            raise NavigationError("route_budget_exceeded", "route has too many waypoints")
        planned = sum(
            math.hypot(right.x - left.x, right.y - left.y)
            for left, right in zip(smoothed, smoothed[1:])
        )
        if planned > bounds.max_route_distance:
            raise NavigationError("route_budget_exceeded", "planned route distance exceeds its bound")
        return self._route(waypoints, direct, planned, searched)

    def _cell_center(self, x: int, y: int, z: int) -> NavigationPosition:
        return NavigationPosition(
            self.origin_x + x * self.cell_size + self.cell_size // 2,
            self.origin_y + y * self.cell_size + self.cell_size // 2,
            z,
        )

    def _smooth(self, points: list[NavigationPosition], clearance: int) -> list[NavigationPosition]:
        if len(points) <= 2:
            return points
        result = [points[0]]
        index = 0
        while index < len(points) - 1:
            candidate = len(points) - 1
            while candidate > index + 1 and not self.line_is_walkable(points[index], points[candidate], clearance):
                candidate -= 1
            if candidate == index:
                raise NavigationError("route_not_found")
            result.append(points[candidate])
            index = candidate
        return result

    def _route(
        self,
        waypoints: tuple[NavigationPosition, ...],
        direct: float,
        planned: float,
        searched: int,
    ) -> Route:
        digest = hashlib.sha256()
        digest.update(self.generation.encode("ascii"))
        for point in waypoints:
            digest.update(f"{point.x},{point.y},{point.z};".encode("ascii"))
        return Route(
            route_id=digest.hexdigest()[:16],
            waypoints=waypoints,
            direct_distance=round(direct, 3),
            planned_distance=round(planned, 3),
            searched_cells=searched,
            navigation_fingerprint=self.fingerprint,
            navigation_generation=self.generation,
        )


class ArtifactNavigationProvider:
    def __init__(
        self,
        maps: tuple[NavigationMap, ...] = (),
        *,
        unavailable_reason: str = "navigation_unconfigured",
    ) -> None:
        self._maps = maps
        self._unavailable_reason = unavailable_reason

    @property
    def available(self) -> bool:
        return bool(self._maps)

    @property
    def unavailable_reason(self) -> str:
        return "" if self.available else self._unavailable_reason

    @classmethod
    def from_path(
        cls,
        path: str | Path | None,
        *,
        expected_fingerprint: str | None = None,
    ) -> "ArtifactNavigationProvider":
        if not path:
            return cls()
        try:
            value = json.loads(Path(path).read_text(encoding="utf-8"))
            return cls.from_manifest(value, expected_fingerprint=expected_fingerprint)
        except (OSError, UnicodeError, json.JSONDecodeError, NavigationError, ValueError, TypeError):
            return cls(unavailable_reason="navigation_invalid")

    @classmethod
    def from_manifest(
        cls,
        value: Mapping[str, Any],
        *,
        expected_fingerprint: str | None = None,
    ) -> "ArtifactNavigationProvider":
        if not isinstance(value, Mapping) or set(value) != {
            "schema_version", "artifact_type", "generated_at", "source", "maps"
        }:
            raise NavigationError("navigation_unavailable", "navigation manifest schema is invalid")
        if value.get("schema_version") != NAVIGATION_SCHEMA_VERSION or value.get("artifact_type") != NAVIGATION_ARTIFACT_TYPE:
            raise NavigationError("navigation_unavailable", "navigation manifest version is unsupported")
        generated_at = value.get("generated_at")
        source = value.get("source")
        maps = value.get("maps")
        if not isinstance(generated_at, str) or not generated_at or not isinstance(source, Mapping) or not isinstance(maps, list) or not maps:
            raise NavigationError("navigation_unavailable", "navigation manifest metadata is invalid")
        if set(source) != {"client_source_sha256", "client_archive_sha256", "map_pack_sha256"}:
            raise NavigationError("navigation_unavailable", "navigation source fingerprint schema is invalid")
        for digest in source.values():
            if not isinstance(digest, str) or len(digest) != 64 or any(ch not in "0123456789abcdef" for ch in digest):
                raise NavigationError("navigation_unavailable", "navigation source fingerprint is invalid")
        source_fingerprint = navigation_source_fingerprint(source)
        if expected_fingerprint and source_fingerprint != expected_fingerprint:
            raise NavigationError("navigation_unavailable", "navigation source fingerprint does not match")
        normalized: list[NavigationMap] = []
        seen_indices: set[int] = set()
        for item in maps:
            normalized.append(_parse_map(item, source_fingerprint, seen_indices))
        return cls(tuple(normalized))

    def resolve_map(self, view: Mapping[str, Any]) -> NavigationMap:
        if not self._maps:
            raise NavigationError("navigation_unavailable", self._unavailable_reason)
        player = view.get("player")
        if not isinstance(player, Mapping):
            raise NavigationError("navigation_unavailable", "packet-derived player position is unavailable")
        try:
            position = NavigationPosition(int(player["x"]), int(player["y"]), int(player.get("z", 0)))
        except (KeyError, TypeError, ValueError):
            raise NavigationError("navigation_unavailable", "packet-derived player position is malformed") from None
        identity = view.get("map_identity")
        map_index = identity.get("map_index") if isinstance(identity, Mapping) else None
        matches = [item for item in self._maps if item.contains(position)]
        if isinstance(map_index, int) and not isinstance(map_index, bool):
            matches = [item for item in matches if item.map_index == map_index]
        if len(matches) != 1:
            raise NavigationError("navigation_unavailable", "navigation map is missing or ambiguous")
        return matches[0]


def navigation_source_fingerprint(source: Mapping[str, Any]) -> str:
    return hashlib.sha256(
        "\n".join(str(source[key]) for key in sorted(source)).encode("ascii")
    ).hexdigest()


def navigation_generation(
    source_fingerprint: str,
    metadata: Mapping[str, int],
    grid_sha256: str,
) -> str:
    normalized = json.dumps(
        {
            "source_fingerprint": source_fingerprint,
            "metadata": dict(metadata),
            "grid_sha256": grid_sha256,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(normalized.encode("ascii")).hexdigest()


def _parse_map(item: Any, source_fingerprint: str, seen_indices: set[int]) -> NavigationMap:
    expected = {
        "map_index", "name", "origin", "cell_size", "width", "height", "block_mask",
        "grid_encoding", "grid_sha256", "grid_data", "generation",
    }
    if not isinstance(item, Mapping) or set(item) != expected:
        raise NavigationError("navigation_unavailable", "navigation map schema is invalid")
    origin = item.get("origin")
    if not isinstance(origin, Mapping) or set(origin) != {"x", "y"}:
        raise NavigationError("navigation_unavailable", "navigation map origin is invalid")
    integers = {
        "map_index": item.get("map_index"), "origin_x": origin.get("x"), "origin_y": origin.get("y"),
        "cell_size": item.get("cell_size"), "width": item.get("width"), "height": item.get("height"),
        "block_mask": item.get("block_mask"),
    }
    if any(isinstance(value, bool) or not isinstance(value, int) for value in integers.values()):
        raise NavigationError("navigation_unavailable", "navigation map dimensions are invalid")
    if integers["map_index"] in seen_indices or integers["map_index"] < 0:
        raise NavigationError("navigation_unavailable", "navigation map index is duplicate or invalid")
    seen_indices.add(integers["map_index"])
    if integers["cell_size"] <= 0 or integers["width"] <= 0 or integers["height"] <= 0 or not 0 < integers["block_mask"] <= 255:
        raise NavigationError("navigation_unavailable", "navigation map dimensions are outside bounds")
    if integers["width"] * integers["height"] > 16_777_216:
        raise NavigationError("navigation_unavailable", "navigation map is too large")
    if not isinstance(item.get("name"), str) or not item["name"]:
        raise NavigationError("navigation_unavailable", "navigation map name is invalid")
    if item.get("grid_encoding") != GRID_ENCODING:
        raise NavigationError("navigation_unavailable", "navigation grid encoding is unsupported")
    grid_sha = item.get("grid_sha256")
    generation = item.get("generation")
    if (
        not isinstance(grid_sha, str)
        or len(grid_sha) != 64
        or any(ch not in "0123456789abcdef" for ch in grid_sha)
        or not isinstance(generation, str)
        or len(generation) != 64
        or any(ch not in "0123456789abcdef" for ch in generation)
    ):
        raise NavigationError("navigation_unavailable", "navigation grid fingerprints are invalid")
    try:
        compressed = base64.b64decode(item.get("grid_data"), validate=True)
        cells = zlib.decompress(compressed)
    except (TypeError, ValueError, zlib.error):
        raise NavigationError("navigation_unavailable", "navigation grid data is malformed") from None
    if len(cells) != integers["width"] * integers["height"] or hashlib.sha256(cells).hexdigest() != grid_sha:
        raise NavigationError("navigation_unavailable", "navigation grid size or digest is invalid")
    expected_generation = navigation_generation(source_fingerprint, integers, grid_sha)
    if generation != expected_generation:
        raise NavigationError("navigation_unavailable", "navigation generation fingerprint is invalid")
    return NavigationMap(
        map_index=integers["map_index"], name=item["name"], origin_x=integers["origin_x"],
        origin_y=integers["origin_y"], cell_size=integers["cell_size"], width=integers["width"],
        height=integers["height"], block_mask=integers["block_mask"], cells=cells,
        fingerprint=source_fingerprint, generation=generation,
    )


__all__ = [
    "ArtifactNavigationProvider", "DEFAULT_CLEARANCE", "GRID_ENCODING", "NAVIGATION_ARTIFACT_TYPE",
    "NAVIGATION_SCHEMA_VERSION", "NavigationError", "NavigationMap", "NavigationPosition",
    "NavigationProvider", "Route", "RouteBounds", "navigation_generation",
    "navigation_source_fingerprint",
]
