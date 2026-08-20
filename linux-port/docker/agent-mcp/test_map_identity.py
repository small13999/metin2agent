import json
import tempfile
import unittest
from pathlib import Path

from map_identity import MapIdentityResolver, MapManifestError

MANIFEST = {
    "schema_version": 1,
    "coordinate_source": "exact_r40250_client_atlas",
    "index_binding_source": "runner_static_configuration",
    "source_fingerprint": "test-fixture-v1",
    "maps": [
        {"map_index": 41, "name": "fixture-map", "base_x": 100, "base_y": 200, "end_x": 200, "end_y": 300}
    ],
}


class MapIdentityResolverTests(unittest.TestCase):
    def test_initial_position_resolves_from_static_client_data(self):
        self.assertEqual(MapIdentityResolver(MANIFEST).resolve(150, 250)["map_index"], 41)

    def test_map_change_resolves_new_bounds(self):
        manifest = {**MANIFEST, "maps": MANIFEST["maps"] + [
            {"map_index": 42, "name": "next-map", "base_x": 500, "base_y": 600, "end_x": 700, "end_y": 800}
        ]}
        self.assertEqual(MapIdentityResolver(manifest).resolve(550, 650)["map_index"], 42)

    def test_unknown_without_manifest(self):
        identity = MapIdentityResolver().resolve(150, 250)
        self.assertEqual(identity["source"], "unknown")
        self.assertIsNone(identity["map_index"])

    def test_ambiguous_coordinates_fail_closed(self):
        manifest = {**MANIFEST, "maps": MANIFEST["maps"] * 2}
        identity = MapIdentityResolver(manifest).resolve(150, 250)
        self.assertEqual(identity["source"], "unknown")
        self.assertEqual(identity["reason"], "coordinate_ambiguous")

    def test_invalid_coordinate_source_is_rejected(self):
        with self.assertRaises(MapManifestError):
            MapIdentityResolver({**MANIFEST, "coordinate_source": "database"})

    def test_missing_manifest_path_fails_closed(self):
        with tempfile.TemporaryDirectory() as temporary:
            resolver = MapIdentityResolver.from_path(Path(temporary) / "missing.json")
            identity = resolver.resolve(150, 250)
        self.assertEqual(identity["source"], "unknown")
        self.assertEqual(identity["reason"], "resolver_invalid")

    def test_malformed_manifest_fails_closed(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "map.json"
            path.write_text("{", encoding="utf-8")
            identity = MapIdentityResolver.from_path(path).resolve(150, 250)
        self.assertEqual(identity["source"], "unknown")
        self.assertEqual(identity["reason"], "resolver_invalid")

    def test_misconfigured_manifest_fails_closed(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "map.json"
            path.write_text(json.dumps({**MANIFEST, "coordinate_source": "database"}), encoding="utf-8")
            identity = MapIdentityResolver.from_path(path).resolve(150, 250)
        self.assertEqual(identity["source"], "unknown")
        self.assertEqual(identity["reason"], "resolver_invalid")


if __name__ == "__main__":
    unittest.main()
