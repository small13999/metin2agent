"""Resolve client global coordinates through an optional exact-client map manifest.

The manifest is runner-supplied and untracked. No database, bridge, or server
telemetry is consulted. Ambiguous or unavailable data fails closed to unknown.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping


class MapManifestError(ValueError):
    pass


class MapIdentityResolver:
    def __init__(
        self,
        manifest: Mapping[str, Any] | None = None,
        *,
        unavailable_reason: str = "resolver_unconfigured",
    ) -> None:
        self._maps: tuple[dict[str, Any], ...] = ()
        self._fingerprint: str | None = None
        self._unavailable_reason = unavailable_reason
        if manifest is not None:
            self._load(manifest)

    @classmethod
    def from_path(cls, path: str | Path | None) -> "MapIdentityResolver":
        if not path:
            return cls()
        try:
            with Path(path).open(encoding="utf-8") as handle:
                value = json.load(handle)
            if not isinstance(value, dict):
                raise MapManifestError("map manifest must be an object")
            return cls(value)
        except (OSError, UnicodeError, json.JSONDecodeError, MapManifestError):
            return cls(unavailable_reason="resolver_invalid")

    def _load(self, manifest: Mapping[str, Any]) -> None:
        if manifest.get("schema_version") != 1:
            raise MapManifestError("unsupported map manifest schema")
        if manifest.get("coordinate_source") != "exact_r40250_client_atlas":
            raise MapManifestError("map manifest coordinate_source must be exact_r40250_client_atlas")
        if manifest.get("index_binding_source") != "runner_static_configuration":
            raise MapManifestError("map manifest index_binding_source must be runner_static_configuration")
        fingerprint = manifest.get("source_fingerprint")
        maps = manifest.get("maps")
        if not isinstance(fingerprint, str) or not fingerprint.strip():
            raise MapManifestError("map manifest source_fingerprint is required")
        if not isinstance(maps, list):
            raise MapManifestError("map manifest maps must be an array")
        normalized: list[dict[str, Any]] = []
        for item in maps:
            if not isinstance(item, dict) or set(item) != {
                "map_index", "name", "base_x", "base_y", "end_x", "end_y"
            }:
                raise MapManifestError("map entries have an invalid schema")
            values = [item[key] for key in ("map_index", "base_x", "base_y", "end_x", "end_y")]
            if any(isinstance(value, bool) or not isinstance(value, int) for value in values):
                raise MapManifestError("map entry coordinates and index must be integers")
            if not isinstance(item["name"], str) or not item["name"]:
                raise MapManifestError("map entry name is required")
            if item["map_index"] < 0 or item["end_x"] <= item["base_x"] or item["end_y"] <= item["base_y"]:
                raise MapManifestError("map entry bounds are invalid")
            normalized.append(dict(item))
        self._maps = tuple(normalized)
        self._fingerprint = fingerprint

    def resolve(self, x: Any, y: Any) -> dict[str, Any]:
        unknown = {"source": "unknown", "map_index": None, "map_name": None}
        if isinstance(x, bool) or not isinstance(x, int) or isinstance(y, bool) or not isinstance(y, int):
            return {**unknown, "reason": "position_unavailable"}
        if not self._maps:
            return {**unknown, "reason": self._unavailable_reason}
        matches = [
            item for item in self._maps
            if item["base_x"] <= x < item["end_x"] and item["base_y"] <= y < item["end_y"]
        ]
        if len(matches) != 1:
            return {**unknown, "reason": "coordinate_ambiguous" if matches else "coordinate_unmapped"}
        match = matches[0]
        return {
            "source": "client_map_resolver",
            "map_index": match["map_index"],
            "map_name": match["name"],
            "coordinate_source": "exact_r40250_client_atlas",
            "index_binding_source": "runner_static_configuration",
            "resolver_fingerprint": self._fingerprint,
        }
