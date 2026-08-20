import base64
import hashlib
import json
import tempfile
import unittest
import zlib
from pathlib import Path

from navigation import (
    ArtifactNavigationProvider,
    GRID_ENCODING,
    NAVIGATION_ARTIFACT_TYPE,
    NAVIGATION_SCHEMA_VERSION,
    NavigationError,
    NavigationMap,
    NavigationPosition,
    RouteBounds,
    navigation_generation,
    navigation_source_fingerprint,
)


FIXTURES = json.loads(
    Path(__file__).with_name("testdata").joinpath("navigation-grids.json").read_text(encoding="utf-8")
)


def map_from_rows(rows, *, generation="b" * 64):
    width = len(rows[0])
    assert all(len(row) == width for row in rows)
    return NavigationMap(
        map_index=1,
        name="synthetic-map",
        origin_x=0,
        origin_y=0,
        cell_size=100,
        width=width,
        height=len(rows),
        block_mask=1,
        cells=bytes(1 if value == "#" else 0 for row in rows for value in row),
        fingerprint="a" * 64,
        generation=generation,
    )


def center(x, y):
    return NavigationPosition(x * 100 + 50, y * 100 + 50)


def manifest(rows):
    navigation_map = map_from_rows(rows)
    source = {
        "client_source_sha256": "1" * 64,
        "client_archive_sha256": "2" * 64,
        "map_pack_sha256": "3" * 64,
    }
    source_fingerprint = navigation_source_fingerprint(source)
    grid_sha = hashlib.sha256(navigation_map.cells).hexdigest()
    metadata = {
        "map_index": 1,
        "origin_x": 0,
        "origin_y": 0,
        "cell_size": 100,
        "width": navigation_map.width,
        "height": navigation_map.height,
        "block_mask": 1,
    }
    return {
        "schema_version": NAVIGATION_SCHEMA_VERSION,
        "artifact_type": NAVIGATION_ARTIFACT_TYPE,
        "generated_at": "2026-08-19T00:00:00+00:00",
        "source": source,
        "maps": [{
            "map_index": 1,
            "name": "synthetic-map",
            "origin": {"x": 0, "y": 0},
            "cell_size": 100,
            "width": navigation_map.width,
            "height": navigation_map.height,
            "block_mask": 1,
            "grid_encoding": GRID_ENCODING,
            "grid_sha256": grid_sha,
            "grid_data": base64.b64encode(zlib.compress(navigation_map.cells)).decode("ascii"),
            "generation": navigation_generation(source_fingerprint, metadata, grid_sha),
        }],
    }


class NavigationPlannerTests(unittest.TestCase):
    def test_direct_open_route(self):
        navigation_map = map_from_rows(["." * 16] * 16)
        route = navigation_map.plan(center(3, 8), center(12, 8))
        self.assertEqual(route.waypoints, (center(12, 8),))
        self.assertEqual(route.searched_cells, 0)

    def test_wall_detour_and_safe_smoothing(self):
        navigation_map = map_from_rows(FIXTURES["wall_detour"])
        start, destination = center(3, 8), center(12, 8)
        self.assertFalse(navigation_map.line_is_walkable(start, destination))
        route = navigation_map.plan(start, destination)
        self.assertGreater(route.searched_cells, 0)
        self.assertGreater(route.planned_distance, route.direct_distance)
        previous = start
        for waypoint in route.waypoints:
            self.assertTrue(navigation_map.line_is_walkable(previous, waypoint))
            previous = waypoint

    def test_bridge_over_blocked_water_is_direct(self):
        navigation_map = map_from_rows(FIXTURES["bridge"])
        start, destination = center(3, 8), center(12, 8)
        route = navigation_map.plan(start, destination)
        self.assertEqual(route.waypoints, (destination,))
        self.assertTrue(navigation_map.line_is_walkable(start, destination))

    def test_diagonal_corner_cutting_is_prohibited(self):
        rows = [list("########") for _ in range(8)]
        rows[2][2] = "."
        rows[3][3] = "."
        navigation_map = map_from_rows(["".join(row) for row in rows])
        with self.assertRaisesRegex(NavigationError, "route_not_found"):
            navigation_map.plan(center(2, 2), center(3, 3), clearance=0)

    def test_blocked_destination_is_rejected(self):
        navigation_map = map_from_rows(FIXTURES["wall_detour"])
        with self.assertRaisesRegex(NavigationError, "destination") as raised:
            navigation_map.plan(center(3, 8), center(7, 8), clearance=0)
        self.assertEqual(raised.exception.code, "destination_blocked")

    def test_insufficient_clearance_passage_is_rejected(self):
        rows = [list(".......#........") for _ in range(16)]
        rows[8][7] = "."
        navigation_map = map_from_rows(["".join(row) for row in rows])
        start, destination = center(3, 8), center(12, 8)
        self.assertTrue(navigation_map.plan(start, destination, clearance=0).waypoints)
        with self.assertRaises(NavigationError) as raised:
            navigation_map.plan(start, destination)
        self.assertEqual(raised.exception.code, "route_not_found")

    def test_walkable_destination_at_unsafe_cell_center_uses_safe_approach(self):
        rows = [list("." * 10) for _ in range(10)]
        rows[4][4] = "#"
        rows[5][7] = "#"
        navigation_map = map_from_rows(["".join(row) for row in rows])
        start = center(1, 4)
        destination = NavigationPosition(700, 400)

        self.assertTrue(navigation_map.is_walkable(destination))
        self.assertFalse(navigation_map.cell_is_walkable(7, 4))
        self.assertFalse(navigation_map.line_is_walkable(start, destination))
        route = navigation_map.plan(start, destination)

        previous = start
        for waypoint in route.waypoints:
            self.assertTrue(navigation_map.line_is_walkable(previous, waypoint))
            previous = waypoint
        self.assertEqual(route.waypoints[-1], destination)

    def test_cancellation_stops_search(self):
        navigation_map = map_from_rows(FIXTURES["wall_detour"])
        with self.assertRaises(NavigationError) as raised:
            navigation_map.plan(center(3, 8), center(12, 8), cancelled=lambda: True)
        self.assertEqual(raised.exception.code, "cancelled")

    def test_search_budget_is_bounded(self):
        navigation_map = map_from_rows(FIXTURES["wall_detour"])
        with self.assertRaises(NavigationError) as raised:
            navigation_map.plan(
                center(3, 8),
                center(12, 8),
                RouteBounds(max_searched_cells=1),
            )
        self.assertEqual(raised.exception.code, "route_budget_exceeded")

    def test_waypoint_budget_is_bounded(self):
        navigation_map = map_from_rows(FIXTURES["wall_detour"])
        with self.assertRaises(NavigationError) as raised:
            navigation_map.plan(
                center(3, 8),
                center(12, 8),
                RouteBounds(max_waypoints=1),
            )
        self.assertEqual(raised.exception.code, "route_budget_exceeded")


class NavigationArtifactTests(unittest.TestCase):
    def test_valid_artifact_resolves_by_packet_position_and_map_index(self):
        provider = ArtifactNavigationProvider.from_manifest(manifest(FIXTURES["bridge"]))
        navigation_map = provider.resolve_map({
            "player": {"x": 350, "y": 850},
            "map_identity": {"map_index": 1},
        })
        self.assertEqual(navigation_map.name, "synthetic-map")

    def test_missing_artifact_fails_closed(self):
        provider = ArtifactNavigationProvider.from_path(None)
        self.assertFalse(provider.available)
        with self.assertRaises(NavigationError) as raised:
            provider.resolve_map({"player": {"x": 350, "y": 850}})
        self.assertEqual(raised.exception.code, "navigation_unavailable")

    def test_malformed_artifact_fails_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "navigation.json"
            path.write_text("{not-json", encoding="utf-8")
            provider = ArtifactNavigationProvider.from_path(path)
        self.assertFalse(provider.available)
        self.assertEqual(provider.unavailable_reason, "navigation_invalid")

    def test_wrong_source_fingerprint_fails_closed(self):
        value = manifest(FIXTURES["bridge"])
        provider = ArtifactNavigationProvider.from_path(None)
        with self.assertRaises(NavigationError):
            provider.from_manifest(value, expected_fingerprint="f" * 64)

    def test_wrong_version_and_generation_fail_closed(self):
        wrong_version = manifest(FIXTURES["bridge"])
        wrong_version["schema_version"] = 2
        with self.assertRaises(NavigationError):
            ArtifactNavigationProvider.from_manifest(wrong_version)
        wrong_generation = manifest(FIXTURES["bridge"])
        wrong_generation["maps"][0]["generation"] = "f" * 64
        with self.assertRaises(NavigationError):
            ArtifactNavigationProvider.from_manifest(wrong_generation)

    def test_ambiguous_position_fails_closed(self):
        value = manifest(FIXTURES["bridge"])
        duplicate = dict(value["maps"][0])
        duplicate["map_index"] = 2
        metadata = {
            "map_index": 2,
            "origin_x": 0,
            "origin_y": 0,
            "cell_size": 100,
            "width": 16,
            "height": 16,
            "block_mask": 1,
        }
        source_fingerprint = navigation_source_fingerprint(value["source"])
        duplicate["generation"] = navigation_generation(
            source_fingerprint, metadata, duplicate["grid_sha256"]
        )
        value["maps"].append(duplicate)
        provider = ArtifactNavigationProvider.from_manifest(value)
        with self.assertRaises(NavigationError):
            provider.resolve_map({"player": {"x": 350, "y": 850}})


if __name__ == "__main__":
    unittest.main()
