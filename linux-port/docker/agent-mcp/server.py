#!/usr/bin/env python3
"""Transitional client-protocol MCP facade for the local Metin2 server."""

from __future__ import annotations

import argparse
import json
import re
import os
import datetime as dt
import secrets
import select
import uuid
import subprocess
import sys
import time
import threading
from pathlib import Path
from typing import Any, Callable, Mapping
try:
    from .autohunt import AutoHuntController
    from .map_identity import MapIdentityResolver
    from .navigation import ArtifactNavigationProvider
    from .observatory import (
        CONDITION_KINDS,
        DEFAULT_CHANGE_LIMIT,
        DEFAULT_POLL_INTERVAL_MS,
        ITEM_WINDOWS,
        MAX_CHANGE_LIMIT,
        MAX_ID_LENGTH,
        MAX_POLL_INTERVAL_MS,
        MAX_QUIET_MS,
        MAX_WAIT_TIMEOUT_MS,
        MIN_POLL_INTERVAL_MS,
        ObservationError,
        Observatory,
        SCHEMA_VERSION,
        SIGNATURE_LENGTH,
        SNAPSHOT_DOMAINS,
        STACK_MAX,
        THRESHOLD_POINTS,
        WINDOW_CELL_BOUNDS,
    )
    from .semantic_actions import ActionError, SemanticActionLayer
    from .semantic_items import MAX_TIMEOUT_MS, OPERATIONS, SemanticItemActions
    from .semantic_consumables import MAX_SETTLE_TIMEOUT_MS as CONSUMABLE_MAX_SETTLE_TIMEOUT_MS
    from .knowledge import (
        DEFAULT_SEARCH_LIMIT,
        KnowledgeError,
        KnowledgeStore,
    )
    from .recovery import (
        MAX_BUDGET_SECONDS,
        MAX_NO_PROGRESS_LIMIT,
        MAX_PER_ACTION_TIMEOUT_SECONDS,
        MAX_REVIVE_ATTEMPTS,
        MAX_USES_LIMIT,
        RecoveryConfig,
        RecoveryExecutor,
        RecoveryError,
    )
    from .semantic_consumables import SemanticConsumables
except ImportError:
    # The server is also launched as a standalone script from this directory.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from autohunt import AutoHuntController
    from map_identity import MapIdentityResolver
    from navigation import ArtifactNavigationProvider
    from observatory import (
        CONDITION_KINDS,
        DEFAULT_CHANGE_LIMIT,
        DEFAULT_POLL_INTERVAL_MS,
        ITEM_WINDOWS,
        MAX_CHANGE_LIMIT,
        MAX_ID_LENGTH,
        MAX_POLL_INTERVAL_MS,
        MAX_QUIET_MS,
        MAX_WAIT_TIMEOUT_MS,
        MIN_POLL_INTERVAL_MS,
        ObservationError,
        Observatory,
        SCHEMA_VERSION,
        SIGNATURE_LENGTH,
        SNAPSHOT_DOMAINS,
        STACK_MAX,
        THRESHOLD_POINTS,
        WINDOW_CELL_BOUNDS,
    )
    from semantic_actions import ActionError, SemanticActionLayer
    from semantic_items import MAX_TIMEOUT_MS, OPERATIONS, SemanticItemActions
    from semantic_consumables import MAX_SETTLE_TIMEOUT_MS as CONSUMABLE_MAX_SETTLE_TIMEOUT_MS
    from knowledge import (
        DEFAULT_SEARCH_LIMIT,
        KnowledgeError,
        KnowledgeStore,
    )
    from recovery import (
        MAX_BUDGET_SECONDS,
        MAX_NO_PROGRESS_LIMIT,
        MAX_PER_ACTION_TIMEOUT_SECONDS,
        MAX_REVIVE_ATTEMPTS,
        MAX_USES_LIMIT,
        RecoveryConfig,
        RecoveryExecutor,
        RecoveryError,
    )
    from semantic_consumables import SemanticConsumables


SERVER_VERSION = "0.7.0"
MODERN_PROTOCOL = "2026-07-28"
LEGACY_PROTOCOL = "2025-11-25"
LEGACY_PROTOCOLS = {"2024-11-05", "2025-03-26", "2025-06-18", LEGACY_PROTOCOL}
SUPPORTED_PROTOCOLS = [MODERN_PROTOCOL, LEGACY_PROTOCOL]
OPERATOR_MODE = "operator-v1"
BENCHMARK_MODE = "benchmark-v1"
SERVER_MODES = (OPERATOR_MODE, BENCHMARK_MODE)

CHARACTER_SCHEMA = {
    "type": "string",
    "minLength": 1,
    "maxLength": 24,
    "description": "Character name allowed by M2_AGENT_CHARACTER_PREFIX; gameplay calls require it online.",
}

LOGIN_SCHEMA = {
    "type": "string",
    "minLength": 1,
    "maxLength": 30,
    "description": "Metin2 account login. Used only for the private native session.",
}
AUTOHUNT_CONFIG_SCHEMA = {
    "type": "object",
    "properties": {
        "area": {
            "type": "object",
            "properties": {
                "type": {"const": "circle"},
                "map_index": {"type": "integer", "minimum": 0},
                "center": {
                    "type": "object",
                    "properties": {"x": {"type": "integer"}, "y": {"type": "integer"}, "z": {"type": "integer"}},
                    "required": ["x", "y"],
                    "additionalProperties": False,
                },
                "radius": {"type": "integer", "minimum": 1, "maximum": 10000},
            },
            "required": ["center", "radius"],
            "additionalProperties": False,
        },
        "target": {
            "type": "object",
            "properties": {
                "allowed_races": {"type": "array", "items": {"type": "integer", "minimum": 0}},
                "allowed_race_vnums": {"type": "array", "items": {"type": "integer", "minimum": 0}},
                "excluded_races": {"type": "array", "items": {"type": "integer", "minimum": 0}},
                "allowed_names": {"type": "array", "items": {"type": "string", "minLength": 1, "maxLength": 64}},
                "min_level": {"type": "integer", "minimum": 0, "maximum": 255},
                "max_level": {"type": "integer", "minimum": 0, "maximum": 255},
                "priority": {"enum": ["nearest", "lowest_level", "highest_level", "lowest_hp"]},
                "max_shape_distance": {"type": "integer", "minimum": 1},
                "max_target_distance": {"type": "integer", "minimum": 1, "maximum": 10000},
            },
            "not": {"required": ["allowed_races", "allowed_race_vnums"]},
            "additionalProperties": False,
        },
        "loot": {
            "type": "object",
            "properties": {
                "enabled": {"type": "boolean"},
                "allowed_item_vnums": {"type": "array", "items": {"type": "integer", "minimum": 0}},
                "excluded_item_vnums": {"type": "array", "items": {"type": "integer", "minimum": 0}},
                "ownership_only": {"type": "boolean"},
                "max_detour_distance": {"type": "integer", "minimum": 0, "maximum": 2500},
            },
            "additionalProperties": False,
        },
        "duration_seconds": {"type": "integer", "minimum": 1, "maximum": 600},
        "max_kills": {"type": "integer", "minimum": 1, "maximum": 10000},
        "stop_conditions": {
            "type": "object",
            "properties": {
                "max_target_failures": {"type": "integer", "minimum": 1, "maximum": 32},
                "max_consecutive_action_errors": {"type": "integer", "minimum": 1, "maximum": 32},
                "no_target_seconds": {"type": "integer", "minimum": 1, "maximum": 600},
                "hp_below_percent": {"type": "integer", "minimum": 1, "maximum": 100},
                "sp_below_percent": {"type": "integer", "minimum": 1, "maximum": 100},
                "poll_seconds": {"type": "number", "minimum": 0.05, "maximum": 2},
            },
            "additionalProperties": False,
        },
        "finish": {
            "type": "object",
            "properties": {"send_stop": {"type": "boolean"}, "return_to_anchor": {"type": "boolean"}},
            "additionalProperties": False,
        },
    },
    "required": ["area"],
    "additionalProperties": False,
}

VISIBLE_TARGET_SCHEMA = {
    "type": "object",
    "properties": {
        "vid": {"type": "integer", "minimum": 1},
        "race": {"type": "integer", "minimum": 0},
        "name": {"type": "string", "maxLength": 64},
        "position": {
            "type": "object",
            "properties": {"x": {"type": "integer"}, "y": {"type": "integer"}, "z": {"type": "integer"}},
            "required": ["x", "y"],
            "additionalProperties": False,
        },
        "entity_type": {"const": "monster"},
        "generation": {"type": "integer", "minimum": 1},
        "first_seen_revision": {"type": "integer", "minimum": 0},
        "view_revision": {"type": "integer", "minimum": 0},
        "level": {"type": "integer", "minimum": 0, "maximum": 255},
        "alive": {"const": True},
        "attackable": {"const": True},
        "hp_percent": {"type": "integer", "minimum": 0, "maximum": 100},
    },
    "required": ["vid", "race", "position", "generation", "first_seen_revision", "view_revision"],
    "additionalProperties": False,
}

GROUND_ITEM_SCHEMA = {
    "type": "object",
    "properties": {
        "vid": {"type": "integer", "minimum": 1},
        "vnum": {"type": "integer", "minimum": 0},
        "count": {"type": "integer", "minimum": 1},
        "position": {
            "type": "object",
            "properties": {"x": {"type": "integer"}, "y": {"type": "integer"}, "z": {"type": "integer"}},
            "required": ["x", "y"],
            "additionalProperties": False,
        },
        "owner": {"type": "string", "maxLength": 64},
        "generation": {"type": "integer", "minimum": 1},
        "first_seen_revision": {"type": "integer", "minimum": 0},
        "view_revision": {"type": "integer", "minimum": 0},
    },
    "required": ["vid", "vnum", "count", "position", "generation", "first_seen_revision", "view_revision"],
    "additionalProperties": False,
}

PASSWORD_SCHEMA = {
    "type": "string",
    "minLength": 1,
    "maxLength": 16,
    "description": "Metin2 account password. It is not persisted.",
}

PUBLIC_STATE_DOMAINS = (
    "player",
    "world_actors",
    "ground_items",
    "inventory",
    "equipment",
    "affects",
    "recent_changes",
)
CHANGE_DOMAINS = PUBLIC_STATE_DOMAINS[:-1]
DOMAINS_SCHEMA = {
    "type": "array",
    "items": {"enum": list(PUBLIC_STATE_DOMAINS)},
    "minItems": 1,
    "maxItems": len(PUBLIC_STATE_DOMAINS),
    "uniqueItems": True,
}

CURSOR_SCHEMA = {
    "type": "object",
    "properties": {
        "schema_version": {"const": SCHEMA_VERSION},
        "client_instance_id": {"type": "string", "minLength": 1, "maxLength": MAX_ID_LENGTH},
        "session_generation": {"type": "integer", "minimum": 0},
        "map_generation": {"type": "integer", "minimum": 0},
        "last_event_id": {"type": "integer", "minimum": 0},
    },
    "required": [
        "schema_version",
        "client_instance_id",
        "session_generation",
        "map_generation",
        "last_event_id",
    ],
    "additionalProperties": False,
}

STATE_SCHEMA = {
    "type": "object",
    "properties": {"character": CHARACTER_SCHEMA, "domains": DOMAINS_SCHEMA},
    "required": ["character"],
    "additionalProperties": False,
}

CHANGES_SCHEMA = {
    "type": "object",
    "properties": {
        "character": CHARACTER_SCHEMA,
        "cursor": CURSOR_SCHEMA,
        "domains": {**DOMAINS_SCHEMA, "items": {"enum": list(CHANGE_DOMAINS)}},
        "limit": {"type": "integer", "minimum": 1, "maximum": MAX_CHANGE_LIMIT},
        "require_map_generation": {"type": "boolean"},
    },
    "required": ["character"],
    "additionalProperties": False,
}

_WINDOW_ENUM = sorted(ITEM_WINDOWS)
_MAX_WINDOW_CELL = max(high for _low, high in WINDOW_CELL_BOUNDS.values())
_WINDOW_FIELD = {"enum": _WINDOW_ENUM}
_CELL_FIELD = {"type": "integer", "minimum": 0, "maximum": _MAX_WINDOW_CELL}
_SIGNATURE_FIELD = {"type": "string", "minLength": 1, "maxLength": SIGNATURE_LENGTH * 4}


def _condition_branch(
    kind: str,
    fields: dict[str, Any],
    required: tuple[str, ...],
    any_of: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    properties: dict[str, Any] = {"kind": {"const": kind}}
    properties.update(fields)
    branch: dict[str, Any] = {
        "type": "object",
        "properties": properties,
        "required": ["kind", *required],
        "additionalProperties": False,
    }
    if any_of is not None:
        branch["anyOf"] = any_of
    return branch


WAIT_CONDITION_SCHEMA = {
    "oneOf": [
        _condition_branch(
            "item_exists",
            {
                "window": _WINDOW_FIELD,
                "cell": _CELL_FIELD,
                "generation": {"type": "integer", "minimum": 1},
                "signature": _SIGNATURE_FIELD,
                "vnum": {"type": "integer", "minimum": 0},
                "count_min": {"type": "integer", "minimum": 1, "maximum": STACK_MAX},
            },
            ("window", "cell", "generation", "signature"),
        ),
        _condition_branch(
            "item_count_changed",
            {
                "window": _WINDOW_FIELD,
                "cell": _CELL_FIELD,
                "from_count": {"type": "integer", "minimum": 0, "maximum": STACK_MAX},
                "to_count": {"type": "integer", "minimum": 0, "maximum": STACK_MAX},
            },
            ("window", "cell"),
            any_of=[{"required": ["from_count"]}, {"required": ["to_count"]}],
        ),
        _condition_branch(
            "item_moved",
            {
                "window": _WINDOW_FIELD,
                "cell": _CELL_FIELD,
                "generation": {"type": "integer", "minimum": 1},
                "signature": _SIGNATURE_FIELD,
                "to_window": _WINDOW_FIELD,
                "to_cell": _CELL_FIELD,
            },
            ("window", "cell"),
        ),
        _condition_branch(
            "equipment_slot_changed",
            {"slot": {"type": "integer", "minimum": 0, "maximum": 31}},
            (),
        ),
        _condition_branch(
            "ground_item_disappeared",
            {
                "vid": {"type": "integer", "minimum": 1},
                "vnum": {"type": "integer", "minimum": 0},
            },
            (),
            any_of=[{"required": ["vid"]}, {"required": ["vnum"]}],
        ),
        _condition_branch(
            "yang_changed",
            {
                "from_gold": {"type": "integer", "minimum": 0},
                "to_gold": {"type": "integer", "minimum": 0},
            },
            (),
        ),
        _condition_branch(
            "actor_disappeared_or_dead",
            {"vid": {"type": "integer", "minimum": 1}},
            ("vid",),
        ),
        _condition_branch(
            "affect_present",
            {
                "type": {"type": "integer", "minimum": 0, "maximum": 0xFFFFFFFF},
                "apply_on": {"type": "integer", "minimum": 0, "maximum": 255},
                "generation": {"type": "integer", "minimum": 1},
            },
            ("type", "apply_on"),
        ),
        _condition_branch(
            "affect_removed",
            {
                "type": {"type": "integer", "minimum": 0, "maximum": 0xFFFFFFFF},
                "apply_on": {"type": "integer", "minimum": 0, "maximum": 255},
            },
            ("type", "apply_on"),
        ),
        _condition_branch(
            "player_point_threshold",
            {
                "point": {"enum": list(THRESHOLD_POINTS)},
                "threshold_percent": {"type": "number", "minimum": 0, "maximum": 100},
                "at_most": {"type": "integer", "minimum": 0},
                "at_least": {"type": "integer", "minimum": 0},
            },
            ("point",),
            any_of=[
                {"required": ["threshold_percent"]},
                {"required": ["at_most"]},
                {"required": ["at_least"]},
            ],
        ),
        _condition_branch(
            "map_generation_changed",
            {"from_map_generation": {"type": "integer", "minimum": 0}},
            (),
        ),
        _condition_branch(
            "no_relevant_state_changed",
            {
                "quiet_ms": {"type": "integer", "minimum": 1, "maximum": MAX_QUIET_MS},
                "domains": DOMAINS_SCHEMA,
            },
            ("quiet_ms",),
        ),
    ],
}

WAIT_SCHEMA = {
    "type": "object",
    "properties": {
        "character": CHARACTER_SCHEMA,
        "condition": WAIT_CONDITION_SCHEMA,
        "timeout_ms": {"type": "integer", "minimum": 1, "maximum": MAX_WAIT_TIMEOUT_MS},
        "poll_interval_ms": {
            "type": "integer",
            "minimum": MIN_POLL_INTERVAL_MS,
            "maximum": MAX_POLL_INTERVAL_MS,
        },
    },
    "required": ["character", "condition", "timeout_ms"],
    "additionalProperties": False,
}

ITEM_HANDLE_SCHEMA = {
    "type": "object",
    "properties": {
        "window": {"enum": ["inventory", "equipment"]},
        "cell": {"type": "integer", "minimum": 0},
        "generation": {"type": "integer", "minimum": 1},
        "first_seen_revision": {"type": "integer", "minimum": 0},
        "view_revision": {"type": "integer", "minimum": 0},
        "session_generation": {"type": "integer", "minimum": 0},
        "signature": {"type": "string", "minLength": 1, "maxLength": 128},
    },
    "required": [
        "window",
        "cell",
        "generation",
        "first_seen_revision",
        "view_revision",
        "session_generation",
        "signature",
    ],
    "additionalProperties": False,
}

ITEM_DESTINATION_SCHEMA = {
    "type": "object",
    "properties": {
        "window": {"enum": ["inventory", "equipment"]},
        "cell": {"type": "integer", "minimum": 0},
    },
    "required": ["window", "cell"],
    "additionalProperties": False,
}

ITEM_ACTION_SCHEMA = {
    "type": "object",
    "properties": {
        "character": CHARACTER_SCHEMA,
        "operation": {"enum": sorted(OPERATIONS)},
        "handle": ITEM_HANDLE_SCHEMA,
        "destination": ITEM_DESTINATION_SCHEMA,
        "slot": {"type": "integer", "minimum": 0, "maximum": 31},
        "quantity": {"type": "integer", "minimum": 1, "maximum": STACK_MAX},
        "destination_cell": {"type": "integer", "minimum": 0, "maximum": 89},
        "timeout_ms": {"type": "integer", "minimum": 1, "maximum": MAX_TIMEOUT_MS},
    },
    "required": ["character", "operation", "handle"],
    "additionalProperties": False,
    "allOf": [
        {
            "if": {"properties": {"operation": {"const": "move"}}, "required": ["operation"]},
            "then": {"required": ["destination"]},
        },
        {
            "if": {"properties": {"operation": {"const": "equip"}}, "required": ["operation"]},
            "then": {"required": ["slot"]},
        },
    ],
}

USAGE_CLASS_ARRAY_FIELD = {
    "type": "array",
    "items": {"type": "string", "minLength": 1, "maxLength": 64},
    "minItems": 1,
    "maxItems": 8,
    "uniqueItems": True,
}

KNOWLEDGE_IDENTIFIER_SCHEMA = {
    "oneOf": [
        {"type": "integer", "minimum": 0, "maximum": 0xFFFFFFFF},
        {"type": "string", "minLength": 1, "maxLength": 64},
    ],
}
KNOWLEDGE_METADATA_SCHEMA = {
    "type": "object",
    "properties": {},
    "additionalProperties": False,
}
KNOWLEDGE_ITEM_SCHEMA = {
    "type": "object",
    "properties": {"character": CHARACTER_SCHEMA, "vnum": {"type": "integer", "minimum": 0, "maximum": 0xFFFFFFFF}},
    "additionalProperties": False,
}
KNOWLEDGE_SEARCH_SCHEMA = {
    "type": "object",
    "properties": {
        "character": CHARACTER_SCHEMA,
        "usage_class": {"type": "string", "minLength": 1, "maxLength": 64},
        "query": {"type": "string", "minLength": 1, "maxLength": 128},
        "limit": {"type": "integer", "minimum": 1, "maximum": 100},
    },
    "required": ["character"],
    "additionalProperties": False,
    "anyOf": [{"required": ["usage_class"]}, {"required": ["query"]}],
}
KNOWLEDGE_POINT_SCHEMA = {
    "type": "object",
    "properties": {"character": CHARACTER_SCHEMA, "point": KNOWLEDGE_IDENTIFIER_SCHEMA},
    "required": ["character", "point"],
    "additionalProperties": False,
}
KNOWLEDGE_AFFECT_SCHEMA = {
    "type": "object",
    "properties": {"character": CHARACTER_SCHEMA, "affect": KNOWLEDGE_IDENTIFIER_SCHEMA},
    "additionalProperties": False,
}
CONSUMABLE_USE_SCHEMA = {
    "type": "object",
    "properties": {
        "character": CHARACTER_SCHEMA,
        "slot": {"type": "integer", "minimum": 0, "maximum": 89},
        "handle": ITEM_HANDLE_SCHEMA,
        "timeout_ms": {"type": "integer", "minimum": 1, "maximum": MAX_TIMEOUT_MS},
        "settle_timeout_ms": {
            "type": "integer",
            "minimum": 0,
            "maximum": CONSUMABLE_MAX_SETTLE_TIMEOUT_MS,
        },
    },
    "required": ["character"],
    "additionalProperties": False,
    "oneOf": [{"required": ["slot"]}, {"required": ["handle"]}],
}
RECOVERY_CONFIG_SCHEMA = {
    "type": "object",
    "properties": {
        "hp_trigger_percent": {"type": "integer", "minimum": 1, "maximum": 100},
        "sp_trigger_percent": {"type": "integer", "minimum": 1, "maximum": 100},
        "hp_preference": USAGE_CLASS_ARRAY_FIELD,
        "sp_preference": USAGE_CLASS_ARRAY_FIELD,
        "hp_reserve_count": {"type": "integer", "minimum": 0, "maximum": STACK_MAX},
        "sp_reserve_count": {"type": "integer", "minimum": 0, "maximum": STACK_MAX},
        "max_uses": {"type": "integer", "minimum": 1, "maximum": MAX_USES_LIMIT},
        "max_elapsed_seconds": {"type": "number", "exclusiveMinimum": 0, "maximum": MAX_BUDGET_SECONDS},
        "no_progress_limit": {"type": "integer", "minimum": 1, "maximum": MAX_NO_PROGRESS_LIMIT},
        "allow_revive": {"type": "boolean"},
        "max_revive_attempts": {"type": "integer", "minimum": 1, "maximum": MAX_REVIVE_ATTEMPTS},
        "per_action_timeout_seconds": {
            "type": "number",
            "exclusiveMinimum": 0,
            "maximum": MAX_PER_ACTION_TIMEOUT_SECONDS,
        },
    },
    "additionalProperties": False,
    "anyOf": [{"required": ["hp_trigger_percent"]}, {"required": ["sp_trigger_percent"]}],
}
RECOVERY_RUN_SCHEMA = {
    "type": "object",
    "properties": {"character": CHARACTER_SCHEMA, "config": RECOVERY_CONFIG_SCHEMA},
    "required": ["character", "config"],
    "additionalProperties": False,
}


TOOLS = [
    {
        "name": "metin_client_create",
        "description": "Create an encrypted headless client, authenticate, and return its character list.",
        "inputSchema": {
            "type": "object",
            "properties": {"login": LOGIN_SCHEMA, "password": PASSWORD_SCHEMA},
            "required": ["login", "password"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": True},
    },
    {
        "name": "metin_list_characters",
        "description": "Return the authenticated headless client's available characters.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
    {
        "name": "metin_login_with_character",
        "description": "Enter the world as one listed character and keep the encrypted client session alive.",
        "inputSchema": {
            "type": "object",
            "properties": {"character": CHARACTER_SCHEMA},
            "required": ["character"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": True},
    },
    {
        "name": "metin_client_close",
        "description": "Disconnect and discard the current headless client session.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
    },
    {
        "name": "metin_state",
        "description": "Return the selected character's canonical packet-derived Observatory snapshot, optionally filtered to domains.",
        "inputSchema": STATE_SCHEMA,
        "annotations": {"readOnlyHint": True, "openWorldHint": True},
    },
    {
        "name": "metin_changes",
        "description": "Return bounded typed state changes since a structured cursor plus the next cursor.",
        "inputSchema": CHANGES_SCHEMA,
        "annotations": {"readOnlyHint": True, "openWorldHint": True},
    },
    {
        "name": "metin_wait_for",
        "description": "Poll the authenticated client view until a whitelisted condition holds or a bound hits.",
        "inputSchema": WAIT_SCHEMA,
        "annotations": {"readOnlyHint": True, "openWorldHint": True},
    },
    {
        "name": "metin_item_action",
        "description": "Perform one generation-safe inventory or equipment action (move, equip, unequip, split, merge) through the native move_item intention.",
        "inputSchema": ITEM_ACTION_SCHEMA,
        "annotations": {"readOnlyHint": False, "destructiveHint": True, "openWorldHint": True},
    },
    {
        "name": "metin_move_to",
        "description": "Send one bounded normal client movement packet and wait for visible position evidence.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "character": CHARACTER_SCHEMA,
                "x": {"type": "integer"},
                "y": {"type": "integer"},
            },
            "required": ["character", "x", "y"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": True},
    },
    {
        "name": "metin_attack",
        "description": "Perform one bounded basic attack from a generation-safe visible target handle.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "character": CHARACTER_SCHEMA,
                "target": VISIBLE_TARGET_SCHEMA,
                "target_vid": {"type": "integer", "minimum": 1},
            },
            "required": ["character"],
            "oneOf": [{"required": ["target"]}, {"required": ["target_vid"]}],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": True, "openWorldHint": True},
    },
    {
        "name": "metin_npc_click",
        "description": "Click one visible NPC (opens shops, dialogs, and refine menus through normal server handling).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "character": CHARACTER_SCHEMA,
                "vid": {"type": "integer", "minimum": 1},
            },
            "required": ["character", "vid"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": True},
    },
    {
        "name": "metin_attack_status",
        "description": "Report whether source-modeled attack CRC values are runtime-configured; values are never exposed.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
    {
        "name": "metin_pickup",
        "description": "Confirm and pick up one generation-safe visible ground item.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "character": CHARACTER_SCHEMA,
                "item": GROUND_ITEM_SCHEMA,
                "item_vid": {"type": "integer", "minimum": 1},
            },
            "required": ["character"],
            "oneOf": [{"required": ["item"]}, {"required": ["item_vid"]}],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": True},
    },
    {
        "name": "metin_use_item",
        "description": "Use one occupied inventory slot and wait for client-visible inventory or point evidence.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "character": CHARACTER_SCHEMA,
                "slot": {"type": "integer", "minimum": 0, "maximum": 89},
            },
            "required": ["character", "slot"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": True, "openWorldHint": True},
    },
    {
        "name": "metin_revive",
        "description": "Send the normal restart_here client chat command for a dead character.",
        "inputSchema": {
            "type": "object",
            "properties": {"character": CHARACTER_SCHEMA},
            "required": ["character"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": True, "openWorldHint": True},
    },
    {
        "name": "metin_set_riding",
        "description": "Mount or dismount through the normal ride chat command and wait for client-visible mount state.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "character": CHARACTER_SCHEMA,
                "riding": {"type": "boolean"},
            },
            "required": ["character", "riding"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": True},
    },
    {
        "name": "metin_autohunt_start",
        "description": "Start a bounded AutoHunt job over client-visible targets and drops.",
        "inputSchema": {
            "type": "object",
            "properties": {"character": CHARACTER_SCHEMA, "config": AUTOHUNT_CONFIG_SCHEMA},
            "required": ["character", "config"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": True, "openWorldHint": True},
    },
    {
        "name": "metin_autohunt_status",
        "description": "Return AutoHunt state, bounded counters, transitions, and stop reason.",
        "inputSchema": {
            "type": "object",
            "properties": {"character": CHARACTER_SCHEMA, "job_id": {"type": "string", "minLength": 1, "maxLength": 80}},
            "required": ["character"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "openWorldHint": True},
    },
    {
        "name": "metin_autohunt_cancel",
        "description": "Cancel AutoHunt and emit a normal client stop packet.",
        "inputSchema": {
            "type": "object",
            "properties": {"character": CHARACTER_SCHEMA, "job_id": {"type": "string", "minLength": 1, "maxLength": 80}},
            "required": ["character"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": True, "openWorldHint": True},
    },
    {
        "name": "metin_control_status",
        "description": "Return the primitive-action lease and active AutoHunt job status.",
        "inputSchema": {
            "type": "object",
            "properties": {"character": CHARACTER_SCHEMA},
            "required": ["character"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
    {
        "name": "metin_stop",
        "description": "Send a normal client stop packet and wait for stable visible position.",
        "inputSchema": {
            "type": "object",
            "properties": {"character": CHARACTER_SCHEMA},
            "required": ["character"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": True},
    },
    {
        "name": "metin_knowledge_metadata",
        "description": "Return bounded metadata and provenance summary for the configured static-knowledge artifact; typed unavailable when missing or mismatched.",
        "inputSchema": KNOWLEDGE_METADATA_SCHEMA,
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
    {
        "name": "metin_knowledge_item",
        "description": "Exact normalized item-fact lookup by vnum from the configured static-knowledge artifact.",
        "inputSchema": KNOWLEDGE_ITEM_SCHEMA,
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
    {
        "name": "metin_knowledge_search_items",
        "description": "Bounded deterministic item search by semantic usage class and/or name substring; never an unbounded dump.",
        "inputSchema": KNOWLEDGE_SEARCH_SCHEMA,
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
    {
        "name": "metin_knowledge_point",
        "description": "Exact point definition lookup by numeric identifier or symbolic name.",
        "inputSchema": KNOWLEDGE_POINT_SCHEMA,
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
    {
        "name": "metin_knowledge_affect",
        "description": "Exact affect lookup across the separate type and bit namespaces by numeric identifier or symbolic name.",
        "inputSchema": KNOWLEDGE_AFFECT_SCHEMA,
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
    {
        "name": "metin_use_consumable",
        "description": "Use one inventory consumable through the semantic action and wait for the paired client-visible transition.",
        "inputSchema": CONSUMABLE_USE_SCHEMA,
        "annotations": {"readOnlyHint": False, "destructiveHint": True, "openWorldHint": True},
    },
    {
        "name": "metin_recovery_run",
        "description": "Run one bounded manual recovery attempt over HP/SP triggers using semantic consumables and normal revive under the shared control lease.",
        "inputSchema": RECOVERY_RUN_SCHEMA,
        "annotations": {"readOnlyHint": False, "destructiveHint": True, "openWorldHint": True},
    },
]
TOOL_COMMANDS = {
    "metin_move_to": ("move_to", ("x", "y")),
    "metin_attack": ("attack", ("target_vid",)),
    "metin_pickup": ("pickup", ("item_vid",)),
    "metin_use_item": ("use_item", ("slot",)),
    "metin_revive": ("revive", ()),
    "metin_set_riding": ("set_riding", ("riding",)),
    "metin_stop": ("stop", ()),
}

CLIENT_TOOL_NAMES = {
    "metin_client_create",
    "metin_list_characters",
    "metin_login_with_character",
    "metin_client_close",
    "metin_attack_status",
}

AUTOMATION_TOOL_NAMES = {"metin_autohunt_start", "metin_autohunt_status", "metin_autohunt_cancel", "metin_control_status"}

OBSERVATION_TOOL_NAMES = {"metin_state", "metin_changes", "metin_wait_for"}
ITEM_ACTION_TOOL_NAME = "metin_item_action"

# Read-only normalized static-knowledge queries; bounded results, no dumps.
KNOWLEDGE_TOOL_NAMES = {
    "metin_knowledge_metadata",
    "metin_knowledge_item",
    "metin_knowledge_search_items",
    "metin_knowledge_point",
    "metin_knowledge_affect",
}
CONSUMABLE_TOOL_NAME = "metin_use_consumable"
RECOVERY_TOOL_NAMES = {"metin_recovery_run"}

# operation -> (required argument fields, rejected argument fields)
_ITEM_OPERATION_FIELDS = {
    "move": ({"destination"}, {"slot", "destination_cell"}),
    "equip": ({"slot"}, {"destination", "quantity", "destination_cell"}),
    "unequip": (set(), {"destination", "slot", "quantity"}),
    "split": ({"quantity", "destination"}, {"slot", "destination_cell"}),
    "merge": ({"destination"}, {"slot", "destination_cell"}),
}

def tools_for_mode(mode: str) -> list[dict[str, Any]]:
    if mode == OPERATOR_MODE:
        return TOOLS
    if mode == BENCHMARK_MODE:
        return [tool for tool in TOOLS if tool["name"] not in CLIENT_TOOL_NAMES]
    raise BridgeError(f"unsupported agent mode: {mode}")

INSTRUCTIONS = (
    "Control only the selected online character. Gameplay mutations are emitted as normal "
    "client-protocol packets; observation comes only from the authenticated client's "
    "packet-derived PlayerView, published as the canonical Observatory snapshot. "
    "metin_changes and metin_wait_for expose typed deltas and bounded waits over "
    "structured cursors. Bounded AutoHunt is only a composition of these actions "
    "and stops on client-visible map changes. The transport and packet equivalence remain experimental."
)


class BridgeError(RuntimeError):
    pass



def observation_failure(error: ObservationError) -> BridgeError:
    """Convert a structured observation failure into a BridgeError whose text leads with the stable code."""
    details = " ".join(f"{key}={value}" for key, value in error.details.items())
    message = f"{error.code}: {error}"
    if details:
        message = f"{message} ({details})"
    return BridgeError(_public_error_text(message))


_PATHISH = re.compile(
    r"(?:[A-Za-z]:\\[^\s\"']*|/(?:usr|opt|home|root|var|tmp|etc|mnt|srv|proc|dev)(?:/[^\s\"']*)?|\.{1,2}/[^\s\"']*)"
)


def _public_error_text(text: str) -> str:
    """Strip host paths and native transport details from public error text.

    Full diagnostics stay in private logs; player-facing messages carry only
    stable codes and bounded, path-free context.
    """
    if not isinstance(text, str):
        return "bridge_error"
    cleaned = _PATHISH.sub("[redacted]", text)
    for marker in ("m2-headless-client", "fixture.json", ".json", ".py"):
        cleaned = cleaned.replace(marker, "[redacted]")
    return cleaned


def _public_error_details(details: Mapping[str, Any]) -> dict[str, Any]:
    """Sanitize structured error details before they cross the boundary."""
    safe: dict[str, Any] = {}
    for key, value in details.items():
        if isinstance(value, str):
            safe[key] = _public_error_text(value)
        elif isinstance(value, (int, bool)) or value is None:
            safe[key] = value
        else:
            safe[key] = _public_error_text(str(value))
    return safe


class KnowledgeQueryError(BridgeError):
    """Bridge error carrying the stable knowledge failure code and details."""

    def __init__(self, message: str, code: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(f"{code}: {_public_error_text(message)}")
        self.knowledge_code = code
        self.details = _public_error_details(details or {})


class RecoveryConfigError(BridgeError):
    """Bridge error carrying the stable recovery failure code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {_public_error_text(message)}")
        self.recovery_code = code


def _validate_domains(domains: Any) -> Any:
    if domains is None:
        return None
    if not isinstance(domains, list) or not domains or any(
        not isinstance(domain, str) for domain in domains
    ):
        raise BridgeError("domains must be a non-empty array of domain names")
    return domains

def _state_domains(domains: Any) -> tuple[list[str] | None, bool]:
    domains = _validate_domains(domains)
    if domains is None:
        return None, True
    unknown = sorted(set(domains) - set(PUBLIC_STATE_DOMAINS))
    if unknown:
        raise BridgeError(f"unknown state domains: {', '.join(unknown)}")
    return [domain for domain in domains if domain != "recent_changes"], "recent_changes" in domains



class SpoolClient:
    def __init__(self, spool: Path, timeout: float = 3.0) -> None:
        self.spool = spool
        self.requests = spool / "requests"
        self.responses = spool / "responses"
        self.timeout = timeout

    def call(self, character: str, command: str, arguments: list[int]) -> dict[str, Any]:
        if not isinstance(character, str) or not character or len(character) > 24:
            raise BridgeError("character must be a non-empty string of at most 24 characters")
        if any(c in character for c in "\t\r\n"):
            raise BridgeError("character contains a forbidden control character")
        if not self.requests.is_dir() or not self.responses.is_dir():
            raise BridgeError("agent bridge is unavailable; enable it and restart the game container")

        request_id = secrets.token_hex(16)
        request_path = self.requests / f"{request_id}.req"
        temporary_path = self.requests / f".{request_id}.{os.getpid()}.tmp"
        response_path = self.responses / f"{request_id}.json"
        fields = [request_id, character, command, *(str(value) for value in arguments)]
        payload = "\t".join(fields) + "\n"

        descriptor = os.open(temporary_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o660)
        try:
            with os.fdopen(descriptor, "w", encoding="ascii", newline="") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary_path, request_path)
        except BaseException:
            try:
                temporary_path.unlink()
            except FileNotFoundError:
                pass
            raise

        deadline = time.monotonic() + self.timeout
        try:
            while time.monotonic() < deadline:
                try:
                    with response_path.open(encoding="utf-8") as handle:
                        result = json.load(handle)
                    response_path.unlink(missing_ok=True)
                    if not isinstance(result, dict) or "ok" not in result:
                        raise BridgeError("game core returned an invalid response")
                    return result
                except FileNotFoundError:
                    time.sleep(0.02)
            raise BridgeError(f"timed out waiting for online character {character!r}")
        finally:
            request_path.unlink(missing_ok=True)
            response_path.unlink(missing_ok=True)


class _UnavailableKnowledge:
    """Typed knowledge stub: every query fails closed with a stable code."""

    def __init__(self, reason: str) -> None:
        self._reason = reason or "knowledge_unconfigured"

    def item(self, vnum: int) -> dict[str, Any]:
        raise KnowledgeError("artifact_unavailable", "static knowledge is unavailable", reason=self._reason)

    def point(self, id_or_name: Any) -> dict[str, Any]:
        raise KnowledgeError("artifact_unavailable", "static knowledge is unavailable", reason=self._reason)


def _public_character(character: Mapping[str, Any]) -> dict[str, Any] | None:
    """Allowlisted public DTO for one native character row.

    Native rows carry the database identity (``id``/dwID) and routed
    connection details (``port``); those stay private.  The player plane
    sees only the selection contract: public name and slot index.
    """
    if not isinstance(character, Mapping):
        return None
    name = character.get("name")
    index = character.get("index")
    if not isinstance(name, str) or not name or len(name) > 24:
        return None
    if isinstance(index, bool) or not isinstance(index, int) or not 0 <= index < 4:
        return None
    return {"name": name, "slot": index}


def _public_characters(characters: Any) -> list[dict[str, Any]]:
    """Project raw native rows onto allowlisted public DTOs, order-stable."""
    if not isinstance(characters, list):
        raise BridgeError("native client returned an invalid character list")
    projected = [
        dto
        for dto in (_public_character(row) for row in characters)
        if dto is not None
    ]
    if not projected:
        raise BridgeError("native client returned an invalid character list")
    return projected


class M2Client:
    """Persistent Mineflayer-like facade over the native encrypted client."""

    def __init__(self, bridge: SpoolClient, mode: str = OPERATOR_MODE) -> None:
        if mode not in SERVER_MODES:
            raise BridgeError(f"unsupported agent mode: {mode}")
        self.bridge = bridge
        self.mode = mode
        self.process: subprocess.Popen[str] | None = None
        self._characters: list[dict[str, Any]] = []
        self._selected: str | None = None
        self._configured_login: str | None = None
        self._configured_character: str | None = None
        self._client_instance_id = f"m2c-{secrets.token_hex(12)}"
        self._map_resolver = MapIdentityResolver.from_path(os.environ.get("M2_CLIENT_MAP_MANIFEST"))
        self._navigation = ArtifactNavigationProvider.from_path(
            os.environ.get("M2_CLIENT_NAVIGATION_MANIFEST"),
            expected_fingerprint=os.environ.get("M2_CLIENT_NAVIGATION_FINGERPRINT"),
        )
        self._characters: list[dict[str, Any]] = []
        self._characters_raw: list[Any] = []
        self._knowledge_store: KnowledgeStore | None = None
        self._knowledge_unavailable_reason = "knowledge_unconfigured"
        self._load_knowledge_store()
        self._command_lock = threading.RLock()
        self.semantic: SemanticActionLayer | None = None
        self.autohunt: AutoHuntController | None = None
        self._session_generation = 0
        self.observatory: Observatory | None = None
        self.item_actions: SemanticItemActions | None = None
        self.consumables: SemanticConsumables | None = None
        self.recovery_executor: RecoveryExecutor | None = None
        self._recovery_cancelled = threading.Event()
        self.startup_status: dict[str, Any] = {"configured": False, "state": "disabled"}

    def _load_knowledge_store(self) -> None:
        """Load the private static-knowledge artifact from explicit configuration.

        Missing or mismatched configuration is a typed unavailable state;
        there is never a guessed fallback artifact.
        """
        path = os.environ.get("M2_STATIC_KNOWLEDGE_PATH", "")
        if not path:
            self._knowledge_store = None
            self._knowledge_unavailable_reason = "knowledge_unconfigured"
            return
        try:
            self._knowledge_store = KnowledgeStore.load(
                path,
                expected_fingerprint=os.environ.get("M2_STATIC_KNOWLEDGE_FINGERPRINT"),
            )
            self._knowledge_unavailable_reason = ""
        except KnowledgeError as error:
            self._knowledge_store = None
            self._knowledge_unavailable_reason = error.code

    def _require_knowledge_store(self) -> KnowledgeStore:
        """Typed unavailable state; there is never a fallback artifact."""
        if self._knowledge_store is None:
            raise KnowledgeQueryError(
                "static knowledge is unavailable",
                "artifact_unavailable",
                {"reason": self._knowledge_unavailable_reason},
            )
        return self._knowledge_store

    def _fixture_identity(self) -> tuple[str, str]:
        return (
            self._configured_login or os.environ.get("M2_FIXTURE_ACCOUNT", ""),
            self._configured_character or os.environ.get("M2_FIXTURE_CHARACTER", ""),
        )

    def _assert_fixture(self, *, login: str | None = None, character: str | None = None) -> None:
        """Fail closed before any live action that is not the dedicated fixture."""
        expected_login, expected_character = self._fixture_identity()
        if not expected_login and not expected_character:
            return
        if login is not None and expected_login and login != expected_login:
            raise BridgeError("not_isolated_fixture: login is not the dedicated fixture account")
        if character is not None and expected_character and character != expected_character:
            raise BridgeError("not_isolated_fixture: character is not the dedicated fixture character")

    def _acquire_session_lock(self) -> None:
        expected_login, _ = self._fixture_identity()
        if not expected_login:
            return
        lock_dir = os.environ.get("M2_SESSION_LOCK_DIR", "/opt/m2agent/sessions")
        os.makedirs(lock_dir, exist_ok=True)
        lock_path = os.path.join(lock_dir, f"{expected_login}.lock")
        run_id = os.environ.get("M2_RUN_ID", "unknown")
        try:
            descriptor = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError as error:
            raise BridgeError(
                f"session_lock_busy: fixture account lock {lock_path} is held by another run"
            ) from error
        with os.fdopen(descriptor, "w") as handle:
            handle.write(run_id + "\n")

    def _release_session_lock(self) -> None:
        expected_login, _ = self._fixture_identity()
        if not expected_login:
            return
        lock_path = os.path.join(os.environ.get("M2_SESSION_LOCK_DIR", "/opt/m2agent/sessions"), f"{expected_login}.lock")
        try:
            os.unlink(lock_path)
        except FileNotFoundError:
            pass

    def classify_session_invalid(self) -> str | None:
        """Classify an unexplained session drop while the fixture is configured.

        Returns ``duplicate_login_session_preempted`` when the native lane
        ended without any protocol error, meaning the ordinary explanation set
        (parser drift, keepalive failure, malformed packet) is empty.  The host
        fixture guard additionally confirms the foreign login in the game-core
        syslog before this code is used in a report.
        """
        expected_login, _ = self._fixture_identity()
        if not expected_login:
            return None
        if self.process is not None and self.process.poll() is None:
            return None
        trace_file = os.environ.get("M2_AGENT_CLIENT_TRACE_FILE", "")
        if trace_file and os.path.isfile(trace_file):
            try:
                with open(trace_file, encoding="utf-8", errors="replace") as handle:
                    tail = handle.readlines()[-50:]
                if any('"event":"protocol_error"' in line for line in tail):
                    return None
            except OSError:
                return None
        if self._selected is None:
            return None
        return "duplicate_login_session_preempted"


    def create(self, login: str, password: str) -> dict[str, Any]:
        self.close()
        self._assert_fixture(login=login)
        self._validate_field("login", login, 30)
        self._validate_field("password", password, 16)
        self._client_instance_id = f"m2c-{secrets.token_hex(12)}"
        binary = os.environ.get("M2_HEADLESS_CLIENT", "/usr/local/bin/m2-headless-client")
        try:
            self.process = subprocess.Popen(
                [binary],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                bufsize=1,
            )
        except OSError as error:
            raise BridgeError(f"cannot start native Metin2 client: {error}") from error

        host = os.environ.get("M2_GAME_HOST", "game")
        auth_port = os.environ.get("M2_AUTH_PORT", "11000")
        game_port = os.environ.get("M2_GAME_PORT", "13000")
        try:
            result = self._command("create", host, auth_port, game_port, login, password, timeout=30)
            characters = result.get("characters")
            # Raw native rows (dwID id, routed port) stay private; the
            # session keeps them for selection while callers get DTOs.
            self._characters_raw = characters
            self._characters = _public_characters(characters)
            self._selected = None
            return {"ok": True, "characters": self._characters}
        except BaseException:
            self.close()
            raise

    def list_characters(self) -> dict[str, Any]:
        if self.process is None:
            raise BridgeError("call metin_client_create before listing characters")
        result = self._command("list")
        self._characters_raw = result.get("characters")
        self._characters = _public_characters(self._characters_raw)
        return {"ok": True, "characters": self._characters}

    def attack_status(self) -> dict[str, Any]:
        if self.process is None:
            raise BridgeError("call metin_client_create before querying attack CRC status")
        return self._command("attack_status")

    def session_status(self) -> dict[str, Any]:
        process = self.process
        return {
            "running": process is not None and process.poll() is None,
            "character": self._selected,
            "startup": dict(self.startup_status),
            "mode": self.mode,
        }

    def raw_view(self, character: str) -> dict[str, Any]:
        """Private packet-derived view annotated with map identity and session generation."""
        self._validate_field("character", character, 24)
        self._assert_fixture(character=character)
        if self._selected != character:
            raise BridgeError(f"headless client is not in the world as {character!r}")
        result = self._command("view")
        player = result.get("player")
        if not isinstance(player, dict) or player.get("name") != character:
            raise BridgeError("native client returned an incomplete client PlayerView")
        result["map_identity"] = self._map_resolver.resolve(player.get("x"), player.get("y"))
        result["session_generation"] = self._session_generation
        return result

    def observe_raw(self) -> dict[str, Any]:
        """Driver contract for the observation and semantic item layers."""
        if self._selected is None:
            return {"ok": False, "error": "headless client is not in the world"}
        try:
            return self.raw_view(self._selected)
        except BridgeError as error:
            return {"ok": False, "error": str(error)}

    # The semantic action driver protocol consumes the same private raw view.
    observe = observe_raw

    def send_item_move(
        self,
        source_window: str,
        source_cell: int,
        destination_window: str,
        destination_cell: int,
        quantity: int,
    ) -> dict[str, Any]:
        """Emit one native move_item intention for the semantic item layer."""
        if self._selected is None:
            raise BridgeError("headless client is not in the world")
        return self._command(
            "move_item",
            str(source_window),
            str(source_cell),
            str(destination_window),
            str(destination_cell),
            str(quantity),
        )

    def send_use_item(self, slot: int) -> dict[str, Any]:
        """Emit one normal native use_item intention for the semantic
        consumable layer (the ConsumableDriver transport contract)."""
        if self._selected is None:
            raise BridgeError("headless client is not in the world")
        if isinstance(slot, bool) or not isinstance(slot, int) or not 0 <= slot <= 89:
            raise BridgeError("slot must be an integer in [0, 89]")
        return self._command("use_item", str(slot))

    def observatory_for(self, character: str) -> Observatory:
        self._validate_field("character", character, 24)
        if self._selected != character or self.observatory is None:
            raise BridgeError(f"headless client is not in the world as {character!r}")
        return self.observatory

    def item_actions_for(self, character: str) -> SemanticItemActions:
        self._validate_field("character", character, 24)
        if self._selected != character or self.item_actions is None:
            raise BridgeError(f"headless client is not in the world as {character!r}")
        return self.item_actions

    def semantic_lease(self) -> Any:
        """The session's single normal-action control lease (shared with AutoHunt)."""
        if self.semantic is None:
            raise BridgeError("headless client is not in the world")
        return self.semantic.lease

    def _knowledge_for_consumables(self) -> KnowledgeStore | None:
        """Consumables degrade to typed ``knowledge_unavailable`` results when
        no artifact is configured; the semantic layer owns that failure code."""
        return self._knowledge_store

    def consumables_for(self, character: str) -> SemanticConsumables:
        self._validate_field("character", character, 24)
        if self._selected != character or self.consumables is None:
            raise BridgeError(f"headless client is not in the world as {character!r}")
        return self.consumables

    def recovery_executor_for(self, character: str) -> RecoveryExecutor:
        self._validate_field("character", character, 24)
        if self._selected != character or self.recovery_executor is None:
            raise BridgeError(f"headless client is not in the world as {character!r}")
        return self.recovery_executor

    def knowledge_status(self) -> dict[str, Any]:
        """Bounded availability status for the configured static-knowledge artifact."""
        if self._knowledge_store is None:
            return {
                "ok": True,
                "available": False,
                "reason": self._knowledge_unavailable_reason,
                "artifact": None,
            }
        summary = self._knowledge_store.metadata()
        # The private artifact host path never crosses the player boundary.
        summary["source"] = None
        return {"ok": True, "available": True, "reason": None, "artifact": summary}

    def use_consumable(
        self,
        character: str,
        target: Any,
        *,
        timeout_ms: int | None = None,
        settle_timeout_ms: int | None = None,
        cancel: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        actions = self.consumables_for(character)
        options: dict[str, Any] = {}
        if timeout_ms is not None:
            options["timeout_ms"] = timeout_ms
        if settle_timeout_ms is not None:
            options["settle_timeout_ms"] = settle_timeout_ms
        return actions.use(target, cancel=cancel, **options)

    def run_recovery(
        self,
        character: str,
        config: RecoveryConfig,
        *,
        owner: str,
        cancel: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        executor = self.recovery_executor_for(character)
        # The executor always receives a cancel callable: the shared
        # session flag (set by close()) merged with any caller-supplied one.
        session_cancel = self._recovery_cancelled.is_set
        if cancel is not None:
            merged_cancel = lambda: cancel() or session_cancel()  # noqa: E731
        else:
            merged_cancel = session_cancel
        return executor.run(config, owner=owner, cancel=merged_cancel)

    def reset_recovery_cancellation(self) -> None:
        self._recovery_cancelled.clear()

    def state(self, character: str, domains: Any = None) -> dict[str, Any]:
        """Capture one raw view and return the canonical public snapshot."""
        observatory = self.observatory_for(character)
        selected_domains, include_changes = _state_domains(domains)
        before_cursor = observatory.cursor()
        try:
            public = observatory.capture(self.raw_view(character))
            if selected_domains is not None:
                public = observatory.snapshot(selected_domains)
            if include_changes:
                public["recent_changes"] = observatory.changes(
                    before_cursor,
                    limit=DEFAULT_CHANGE_LIMIT,
                )["events"]
            public["cursor"] = observatory.cursor()
        except ObservationError as error:
            raise observation_failure(error) from None
        public["sequence"] = public["view_revision"]
        public["ok"] = True
        return public

    def changes(
        self,
        character: str,
        cursor: Any = None,
        domains: Any = None,
        limit: int | None = None,
        require_map_generation: bool = False,
    ) -> dict[str, Any]:
        """Ordered typed events after ``cursor`` plus the next structured cursor."""
        observatory = self.observatory_for(character)
        try:
            observatory.capture(self.raw_view(character))
        except ObservationError as error:
            raise observation_failure(error) from None
        options: dict[str, Any] = {"require_map_generation": require_map_generation}
        if limit is not None:
            options["limit"] = limit
        try:
            result = observatory.changes(
                cursor=cursor,
                domains=_validate_domains(domains),
                **options,
            )
        except ObservationError as error:
            raise observation_failure(error) from None
        result["ok"] = True
        return result

    def wait_for(
        self,
        character: str,
        condition: Any,
        timeout_ms: int,
        poll_interval_ms: int | None = None,
    ) -> dict[str, Any]:
        """Bounded poll of the private raw view until a whitelisted condition holds."""
        observatory = self.observatory_for(character)
        options: dict[str, Any] = {}
        if poll_interval_ms is not None:
            options["poll_interval_ms"] = poll_interval_ms
        try:
            return observatory.wait_for(condition, self.observe_raw, timeout_ms, **options)
        except ObservationError as error:
            raise observation_failure(error) from None

    def item_action(
        self,
        character: str,
        operation: str,
        handle: Any,
        *,
        destination: Any = None,
        slot: int | None = None,
        quantity: int | None = None,
        destination_cell: int | None = None,
        timeout_ms: int | None = None,
    ) -> dict[str, Any]:
        """Run one generation-safe semantic item action over the live session."""
        actions = self.item_actions_for(character)
        options: dict[str, Any] = {}
        if timeout_ms is not None:
            options["timeout_ms"] = timeout_ms
        if operation == "move":
            return actions.move(handle, destination, quantity=quantity, **options)
        if operation == "equip":
            return actions.equip(handle, slot, **options)
        if operation == "unequip":
            return actions.unequip(handle, destination_cell, **options)
        if operation == "split":
            return actions.split(handle, quantity, destination, **options)
        if operation == "merge":
            return actions.merge(handle, destination, quantity=quantity, **options)
        raise BridgeError(f"unsupported item operation: {operation}")

    def send_action(self, command: str, arguments: list[int]) -> dict[str, Any]:
        if self._selected is None:
            raise BridgeError("headless client is not in the world")
        try:
            return self.action(self._selected, command, arguments)
        except BridgeError as error:
            return {"ok": False, "reason": "action_rejected", "message": str(error)}
    def semantic_for(self, character: str) -> SemanticActionLayer:
        self._validate_field("character", character, 24)
        if self._selected != character or self.semantic is None:
            raise BridgeError(f"headless client is not in the world as {character!r}")
        return self.semantic

    def login_with_character(self, character_name: str) -> dict[str, Any]:
        self._validate_field("character", character_name, 24)
        self._assert_fixture(character=character_name)
        if self.process is None:
            raise BridgeError("call metin_client_create before selecting a character")
        if self._selected is not None:
            raise BridgeError(f"headless client is already in the world as {self._selected!r}")
        self._acquire_session_lock()
        try:
            return self._login_with_character_locked(character_name)
        except BaseException:
            self._release_session_lock()
            raise


    def _login_with_character_locked(self, character_name: str) -> dict[str, Any]:
        if self._selected is not None:
            raise BridgeError(f"headless client is already in the world as {self._selected!r}")
        # Selection resolves the public name/slot contract against the
        # allowlisted DTOs, then maps back to the private native row.
        matches = [
            dto for dto in self._characters if dto.get("name") == character_name
        ]
        if not matches:
            folded = [
                dto
                for dto in self._characters
                if str(dto.get("name", "")).casefold() == character_name.casefold()
            ]
            matches = folded if len(folded) == 1 else []
        if not matches:
            raise BridgeError(f"character {character_name!r} is not in the authenticated account")

        # The public contract is name + slot; the native select command is
        # 1-based over the same slot ordering.  Raw rows stay private.
        selected_slot = matches[0]["slot"]
        try:
            result = self._command("select", str(selected_slot + 1), timeout=20)
            selected_name = result.get("character")
            if not isinstance(selected_name, str) or not selected_name:
                raise BridgeError("native client did not confirm character selection")
            self.semantic = SemanticActionLayer(
                self,
                session_id=selected_name,
                navigation=self._navigation,
            )
            self._selected = selected_name
            self._session_generation += 1
            self.observatory = Observatory(self._client_instance_id, self._session_generation)
            # A fresh session begins with recovery cancellation unset; close()
            # sets the flag so in-flight runs terminate during teardown.
            self._recovery_cancelled.clear()
            self.item_actions = SemanticItemActions(self, self.observatory)
            knowledge = (
                self._knowledge_store
                if self._knowledge_store is not None
                else _UnavailableKnowledge(self._knowledge_unavailable_reason)
            )
            self.consumables = SemanticConsumables(
                self,
                self.observatory,
                knowledge,
                lease=self.semantic_lease(),
            )
            self.recovery_executor = RecoveryExecutor(
                _SessionObservation(self),
                _RecoveryConsumableAdapter(self),
                revive=_RecoveryReviveAdapter(self),
                knowledge=self._knowledge_store,
            )
            self.autohunt = AutoHuntController(self.semantic)
            state = self.observatory.capture(self.raw_view(selected_name))
        except BaseException:
            self.close()
            raise
        return {
            "ok": True,
            "ready": True,
            "character": selected_name,
            "player": state.get("player"),
        }

    def action(
        self,
        character: str,
        command: str,
        arguments: list[int],
        state: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        self._validate_field("character", character, 24)
        if self._selected != character:
            raise BridgeError(f"headless client is not in the world as {character!r}")
        native_commands = {
            "move_state": "move_state",
            "select_target": "select_target",
            "attack": "attack",
            "combo_state": "combo_state",
            "attack_victims": "attack_victims",
            "sync_victims": "sync_victims",
            "pickup": "pickup",
            "use_item": "use_item",
            "npc_click": "npc_click",
            "revive": "revive",
            "ride": "ride",
            "stop": "stop",
        }
        try:
            native_command = native_commands[command]
        except KeyError as error:
            raise BridgeError(f"unsupported native client action: {command}") from error
        if state is None:
            state = self.raw_view(character)
        player = state.get("player") if isinstance(state, dict) else None
        if not isinstance(player, dict) or player.get("name") != character:
            raise BridgeError("client PlayerView is unavailable")
        x = player.get("x")
        y = player.get("y")
        if any(
            isinstance(value, bool) or not isinstance(value, int) for value in (x, y)
        ):
            raise BridgeError("client PlayerView position is unavailable")

        fields = list(arguments)
        if command == "select_target":
            if len(fields) != 1:
                raise BridgeError("select_target requires one target VID")
            entities = state.get("entities")
            target = next(
                (
                    entity
                    for entity in entities or []
                    if isinstance(entity, dict) and entity.get("vid") == fields[0]
                ),
                None,
            )
            if target is None:
                raise BridgeError("target is not visible to the selected character")
        elif command == "attack":
            if len(fields) != 1:
                raise BridgeError("attack requires one target VID")
            entities = state.get("entities")
            target = next(
                (
                    entity
                    for entity in entities or []
                    if isinstance(entity, dict) and entity.get("vid") == fields[0]
                ),
                None,
            )
            if (
                target is None
                or not isinstance(target.get("x"), int)
                or not isinstance(target.get("y"), int)
            ):
                raise BridgeError(
                    "attack target is not visible to the selected character"
                )
            fields.extend((target["x"], target["y"]))
        return self._command(native_command, *(str(value) for value in fields))

    def close(self) -> dict[str, Any]:
        if self.autohunt is not None:
            self.autohunt.cancel()
            self.autohunt.wait(timeout=3.0)
            self.autohunt = None
        with self._command_lock:
            self._recovery_cancelled.set()
            self.semantic = None
            self.observatory = None
            self.item_actions = None
            self.consumables = None
            self.recovery_executor = None
            self._session_generation = 0
            process = self.process
            if process is None:
                self._characters = []
                self._characters_raw = []
                self._selected = None
                return {"ok": True, "closed": True}
            try:
                if process.poll() is None:
                    try:
                        self._command("close", timeout=3)
                    except BridgeError:
                        pass
                if process.poll() is None:
                    process.terminate()
                process.wait(timeout=3)
            finally:
                for stream_name in ("stdin", "stdout", "stderr"):
                    stream = getattr(process, stream_name, None)
                    if stream is not None:
                        try:
                            stream.close()
                        except OSError:
                            pass
                self.process = None
                self._characters = []
                self._characters_raw = []
                self._selected = None
                self.semantic = None
                self.observatory = None
                self.item_actions = None
                self.consumables = None
                self.recovery_executor = None
                self._session_generation = 0
                self.autohunt = None
        self._release_session_lock()
        return {"ok": True, "closed": True}

    def _command(self, command: str, *fields: str, timeout: float = 15) -> dict[str, Any]:
        with self._command_lock:
            process = self.process
            if process is None or process.poll() is not None or process.stdin is None or process.stdout is None:
                raise BridgeError("native Metin2 client is not running")
            line = "\t".join((command, *fields))
            try:
                process.stdin.write(line + "\n")
                process.stdin.flush()
            except (BrokenPipeError, OSError) as error:
                raise BridgeError("native Metin2 client stopped unexpectedly") from error
            readable, _, _ = select.select([process.stdout], [], [], timeout)
            if not readable:
                raise BridgeError(f"native Metin2 client timed out during {command}")
            response = process.stdout.readline()
            if not response:
                raise BridgeError("native Metin2 client stopped without a response")
            try:
                result = json.loads(response)
            except json.JSONDecodeError as error:
                raise BridgeError("native Metin2 client returned malformed data") from error
            if not isinstance(result, dict) or not result.get("ok"):
                detail = result.get("error") if isinstance(result, dict) else None
                message = detail.get("message") if isinstance(detail, dict) else None
                raise BridgeError(message if isinstance(message, str) else "native Metin2 client failed")
            return result

    @staticmethod
    def _validate_field(name: str, value: Any, maximum: int) -> None:
        if not isinstance(value, str) or not value or len(value) > maximum:
            raise BridgeError(f"{name} must be a non-empty string of at most {maximum} characters")
        if any(character in value for character in "\t\r\n"):
            raise BridgeError(f"{name} contains a forbidden control character")


def start_configured_fixture(m2_client: M2Client) -> dict[str, Any]:
    configured_path = os.environ.get("M2_AGENT_FIXTURE_FILE", "")
    if not configured_path:
        return m2_client.startup_status

    path = Path(configured_path)
    status: dict[str, Any] = {"configured": True, "state": "starting"}
    m2_client.startup_status = status
    try:
        file_stat = path.stat()
        if file_stat.st_mode & 0o777 != 0o600:
            raise BridgeError("fixture credential file must have mode 0600")
        if file_stat.st_uid != os.geteuid():
            raise BridgeError("fixture credential file must be owned by the agent user")
        fixture = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(fixture, dict) or set(fixture) != {"login", "password", "character"}:
            raise BridgeError("fixture credential file has an invalid schema")
        login = fixture["login"]
        password = fixture["password"]
        character = fixture["character"]
        M2Client._validate_field("login", login, 30)
        M2Client._validate_field("password", password, 16)
        M2Client._validate_field("character", character, 24)
        m2_client._configured_login = login
        m2_client._configured_character = character
    except (OSError, UnicodeError, json.JSONDecodeError, BridgeError) as error:
        status = {"configured": True, "state": "error", "message": str(error)}
        m2_client.startup_status = status
        return status

    try:
        retries = int(os.environ.get("M2_AGENT_FIXTURE_RETRIES", "12"))
    except ValueError:
        retries = 12
    retries = min(max(retries, 1), 60)
    delay = 2.0
    last_error = "native client startup failed"
    for attempt in range(1, retries + 1):
        try:
            m2_client.create(login, password)
            entered = m2_client.login_with_character(character)
            status = {
                "configured": True,
                "state": "ready",
                "character": entered["character"],
                "attempt": attempt,
            }
            m2_client.startup_status = status
            return status
        except BridgeError as error:
            last_error = str(error)
            for secret_value in (login, password):
                last_error = last_error.replace(secret_value, "[redacted]")
            m2_client.close()
            if attempt < retries:
                time.sleep(delay)

    status = {
        "configured": True,
        "state": "error",
        "attempts": retries,
        "message": last_error,
    }
    m2_client.startup_status = status
    return status


class ConsumableUseRejected(RuntimeError):
    """Raised when a semantic consumable use cannot complete; carries a stable code."""

    def __init__(self, code: str, message: str | None = None) -> None:
        self.code = code
        super().__init__(message or code)


CONSUMABLE_RECOVERY_OK_REASONS = frozenset({"completed"})
RECOVERY_OWNER_MAX_LENGTH = 64


class _SessionObservation:
    """Recovery observation source over the login session's sole Observatory."""

    def __init__(self, m2_client: M2Client) -> None:
        self._m2_client = m2_client

    def observe(self) -> dict[str, Any]:
        character = self._m2_client._selected
        if character is None or self._m2_client.observatory is None:
            raise ObservationError("session_changed", "headless client is not in the world")
        return self._m2_client.state(character)


class _RecoveryConsumableAdapter:
    """Adapts the semantic consumable action to the recovery use protocol."""

    def __init__(self, m2_client: M2Client) -> None:
        self._m2_client = m2_client

    def use_item(self, slot: int, *, owner: str, timeout: float) -> dict[str, Any]:
        character = self._m2_client._selected
        if character is None:
            raise ConsumableUseRejected("session_changed", "headless client is not in the world")
        result = self._m2_client.use_consumable(
            character,
            slot,
            timeout_ms=max(1, min(30000, int(timeout * 1000))),
            cancel=lambda: self._m2_client._recovery_cancelled.is_set,
        )
        if result.get("terminal_reason") not in CONSUMABLE_RECOVERY_OK_REASONS:
            raise ConsumableUseRejected(
                str(result.get("terminal_reason") or "state_not_converged"),
                "semantic consumable use did not complete",
            )
        return {"ok": True, "reason": "completed", **result}


class _RecoveryReviveAdapter:
    """Adapts the normal semantic revive action to the recovery revive protocol."""

    def __init__(self, m2_client: M2Client) -> None:
        self._m2_client = m2_client

    def revive(self, *, owner: str, timeout: float) -> dict[str, Any]:
        character = self._m2_client._selected
        if character is None:
            return {"ok": False, "reason": "session_changed"}
        layer = self._m2_client.semantic_for(character)
        return layer.revive(timeout=timeout, owner=owner)


def require_arguments(arguments: Any, names: tuple[str, ...]) -> tuple[str, list[Any]]:
    if not isinstance(arguments, dict):
        raise BridgeError("tool arguments must be an object")
    allowed = {"character", *names}
    extra = set(arguments) - allowed
    if extra:
        raise BridgeError(f"unexpected arguments: {', '.join(sorted(extra))}")
    character = arguments.get("character")
    if not isinstance(character, str):
        raise BridgeError("character is required")
    values = []
    for name in names:
        value = arguments.get(name)
        if name == "riding":
            if not isinstance(value, bool):
                raise BridgeError("riding must be a boolean")
        elif isinstance(value, bool) or not isinstance(value, int):
            raise BridgeError(f"{name} must be an integer")
        values.append(value)
    return character, values


def tool_call(
    client: SpoolClient,
    name: str,
    arguments: Any,
    m2_client: M2Client | None = None,
) -> dict[str, Any]:
    if m2_client is not None and getattr(m2_client, "mode", OPERATOR_MODE) == BENCHMARK_MODE and name in CLIENT_TOOL_NAMES:
        raise BridgeError("headless client lifecycle tools are unavailable in benchmark mode")
    if name in CLIENT_TOOL_NAMES:
        if m2_client is None:
            raise BridgeError("headless client lifecycle is unavailable in this runtime")
        if not isinstance(arguments, dict):
            raise BridgeError("tool arguments must be an object")
        if name == "metin_client_create":
            if set(arguments) != {"login", "password"}:
                raise BridgeError("metin_client_create requires only login and password")
            return m2_client.create(arguments.get("login"), arguments.get("password"))
        if name == "metin_list_characters":
            if arguments:
                raise BridgeError("metin_list_characters takes no arguments")
            return m2_client.list_characters()
        if name == "metin_attack_status":
            if arguments:
                raise BridgeError("metin_attack_status takes no arguments")
            return m2_client.attack_status()
        if name == "metin_login_with_character":
            if set(arguments) != {"character"}:
                raise BridgeError("metin_login_with_character requires only character")
            return m2_client.login_with_character(arguments.get("character"))
        if arguments:
            raise BridgeError("metin_client_close takes no arguments")
        return m2_client.close()
    if name in KNOWLEDGE_TOOL_NAMES:
        if not isinstance(arguments, dict):
            raise BridgeError("tool arguments must be an object")
        unexpected = set(arguments) - {"character"}
        if name == "metin_knowledge_metadata":
            if m2_client is None:
                raise BridgeError("knowledge tools are unavailable in this runtime")
            if unexpected:
                raise BridgeError(f"unexpected arguments: {', '.join(sorted(unexpected))}")
            return m2_client.knowledge_status()
        character = arguments.get("character")
        if not isinstance(character, str):
            raise BridgeError("character is required")
        if m2_client is None:
            raise BridgeError("knowledge tools are unavailable in this runtime")
        if name == "metin_knowledge_item" and set(arguments) != {"character", "vnum"}:
            raise BridgeError("metin_knowledge_item requires character and vnum")
        if name == "metin_knowledge_point" and set(arguments) != {"character", "point"}:
            raise BridgeError("metin_knowledge_point requires character and point")
        if name == "metin_knowledge_affect" and set(arguments) != {"character", "affect"}:
            raise BridgeError("metin_knowledge_affect requires character and affect")
        if name == "metin_knowledge_search_items" and set(arguments) - {
            "character", "usage_class", "query", "limit"
        }:
            raise BridgeError("metin_knowledge_search_items accepts character, usage_class, query, and limit")
        store = m2_client._require_knowledge_store()
        try:
            if name == "metin_knowledge_item":
                vnum = arguments["vnum"]
                if isinstance(vnum, bool) or not isinstance(vnum, int):
                    raise BridgeError("vnum must be an integer")
                return {"ok": True, "item": store.item(vnum)}
            if name == "metin_knowledge_search_items":
                limit = arguments.get("limit", DEFAULT_SEARCH_LIMIT)
                if isinstance(limit, bool) or not isinstance(limit, int):
                    raise BridgeError("limit must be an integer")
                results = store.search_items(
                    usage_class=arguments.get("usage_class"),
                    query=arguments.get("query"),
                    limit=limit,
                )
                return {
                    "ok": True,
                    "items": results,
                    "truncated": len(results) >= limit,
                    "limit": limit,
                }
            if name == "metin_knowledge_point":
                return {"ok": True, "point": store.point(arguments["point"])}
            return {"ok": True, "affect": store.affect(arguments["affect"])}
        except KnowledgeError as error:
            raise KnowledgeQueryError(str(error), error.code, error.details) from None
    if name == CONSUMABLE_TOOL_NAME:
        if not isinstance(arguments, dict):
            raise BridgeError("tool arguments must be an object")
        if m2_client is None:
            raise BridgeError("native client actions are unavailable in this runtime")
        character = arguments.get("character")
        if not isinstance(character, str):
            raise BridgeError("character is required")
        unexpected = set(arguments) - {"character", "slot", "handle", "timeout_ms", "settle_timeout_ms"}
        if unexpected:
            raise BridgeError(f"unexpected arguments: {', '.join(sorted(unexpected))}")
        slot = arguments.get("slot")
        handle = arguments.get("handle")
        if (slot is None) == (handle is None):
            raise BridgeError("metin_use_consumable requires exactly one of slot or handle")
        if handle is not None and not isinstance(handle, dict):
            raise BridgeError("handle must be a generation-safe item handle object")
        timeout_ms = arguments.get("timeout_ms")
        settle_timeout_ms = arguments.get("settle_timeout_ms")
        for field, value in (("timeout_ms", timeout_ms), ("settle_timeout_ms", settle_timeout_ms)):
            if value is not None and (isinstance(value, bool) or not isinstance(value, int)):
                raise BridgeError(f"{field} must be an integer")
        target = handle if handle is not None else slot
        return m2_client.use_consumable(
            character,
            target,
            timeout_ms=timeout_ms,
            settle_timeout_ms=settle_timeout_ms,
        )
    if name in RECOVERY_TOOL_NAMES:
        if not isinstance(arguments, dict):
            raise BridgeError("tool arguments must be an object")
        if m2_client is None:
            raise BridgeError("native client actions are unavailable in this runtime")
        character = arguments.get("character")
        if not isinstance(character, str):
            raise BridgeError("character is required")
        if set(arguments) != {"character", "config"}:
            raise BridgeError("metin_recovery_run requires character and config")
        config_mapping = arguments["config"]
        if not isinstance(config_mapping, dict):
            raise BridgeError("config must be a recovery configuration object")
        try:
            config = RecoveryConfig.from_mapping(config_mapping)
        except RecoveryError as error:
            raise RecoveryConfigError(error.code, str(error)) from None
        owner = f"recovery-{uuid.uuid4().hex[:12]}"
        m2_client.reset_recovery_cancellation()
        result = m2_client.run_recovery(character, config, owner=owner)
        result["owner"] = owner
        return result

    if name in AUTOMATION_TOOL_NAMES:
        if m2_client is None:
            raise BridgeError("headless client lifecycle is unavailable in this runtime")
        if not isinstance(arguments, dict):
            raise BridgeError("tool arguments must be an object")
        character = arguments.get("character")
        if not isinstance(character, str):
            raise BridgeError("character is required")
        allowed = {"character", "config", "job_id"}
        extra = set(arguments) - allowed
        if extra:
            raise BridgeError(f"unexpected arguments: {', '.join(sorted(extra))}")
        layer = m2_client.semantic_for(character)
        controller = m2_client.autohunt
        if controller is None:
            raise BridgeError("AutoHunt controller is unavailable before character login")
        if name == "metin_autohunt_start":
            if set(arguments) != {"character", "config"}:
                raise BridgeError("metin_autohunt_start requires character and config")
            # AutoHunt recovery must reuse the session's executor (same
            # Observatory, same lease) instead of building a second one.
            recovery_executor = None
            config_mapping = arguments["config"]
            if isinstance(config_mapping, dict) and config_mapping.get("recovery") is not None:
                recovery_executor = m2_client.recovery_executor_for(character)
            return controller.start(arguments["config"], recovery_executor=recovery_executor)
        if name == "metin_autohunt_status":
            if set(arguments) not in ({"character"}, {"character", "job_id"}):
                raise BridgeError("metin_autohunt_status accepts character and optional job_id")
            return {"character": character, "control": layer.status(), **controller.status(arguments.get("job_id"))}
        if name == "metin_autohunt_cancel":
            if set(arguments) not in ({"character"}, {"character", "job_id"}):
                raise BridgeError("metin_autohunt_cancel accepts character and optional job_id")
            return controller.cancel(arguments.get("job_id"))
        if set(arguments) != {"character"}:
            raise BridgeError("metin_control_status requires only character")
        return {
            "ok": True,
            "character": character,
            "session": m2_client.session_status(),
            "control": layer.status(),
            "autohunt": controller.status(),
        }

    if name in {"metin_attack", "metin_pickup"}:
        if not isinstance(arguments, dict):
            raise BridgeError("tool arguments must be an object")
        character = arguments.get("character")
        if not isinstance(character, str):
            raise BridgeError("character is required")
        allowed = {"character", "target", "target_vid"} if name == "metin_attack" else {"character", "item", "item_vid"}
        if set(arguments) - allowed:
            raise BridgeError(f"unexpected arguments: {', '.join(sorted(set(arguments) - allowed))}")
        identifier_name = "target_vid" if name == "metin_attack" else "item_vid"
        if identifier_name in arguments:
            identifier = arguments[identifier_name]
            if isinstance(identifier, bool) or not isinstance(identifier, int) or identifier <= 0:
                raise BridgeError(f"{identifier_name} must be an integer")
        if m2_client is None:
            raise BridgeError("native client actions are unavailable in this runtime")

    if name == "metin_npc_click":
        if not isinstance(arguments, dict) or set(arguments) != {"character", "vid"}:
            raise BridgeError("metin_npc_click requires character and vid")
        character = arguments["character"]
        vid = arguments["vid"]
        if isinstance(vid, bool) or not isinstance(vid, int) or vid <= 0:
            raise BridgeError("vid must be a positive integer")
        if m2_client is None:
            raise BridgeError("native client actions are unavailable in this runtime")
        # In-world enforcement: raw_view raises unless the fixture identity
        # is selected and the client serves a complete view.
        m2_client.raw_view(character)
        return m2_client.send_action("npc_click", [vid])
        layer = m2_client.semantic_for(character)
        view = m2_client.raw_view(character)
        if name == "metin_attack":
            handle = arguments.get("target")
            if handle is None:
                vid = arguments.get("target_vid")
                if isinstance(vid, bool) or not isinstance(vid, int) or vid <= 0:
                    raise BridgeError("target or target_vid is required")
                handle = next((target.as_dict() for target in layer.visible_targets(view) if target.vid == vid), None)
            if handle is None:
                return {"ok": False, "reason": "target_lost", "evidence": "client_visible_target_absent"}
            return layer.attack_once(handle)
        handle = arguments.get("item")
        if handle is None:
            vid = arguments.get("item_vid")
            if isinstance(vid, bool) or not isinstance(vid, int) or vid <= 0:
                raise BridgeError("item or item_vid is required")
            handle = next((item.as_dict() for item in layer.visible_ground_items(view) if item.vid == vid), None)
        if handle is None:
            return {"ok": False, "reason": "item_disappeared", "evidence": "client_visible_ground_item_absent"}
        return layer.pickup(handle)

    if name == "metin_state":
        if not isinstance(arguments, dict):
            raise BridgeError("tool arguments must be an object")
        character = arguments.get("character")
        if not isinstance(character, str):
            raise BridgeError("character is required")
        unexpected = set(arguments) - {"character", "domains"}
        if unexpected:
            raise BridgeError(f"unexpected arguments: {', '.join(sorted(unexpected))}")
        if m2_client is None:
            raise BridgeError("observation tools are unavailable in this runtime")
        _state_domains(arguments.get("domains"))
        return m2_client.state(character, arguments.get("domains"))

    if name == "metin_changes":
        if not isinstance(arguments, dict):
            raise BridgeError("tool arguments must be an object")
        character = arguments.get("character")
        if not isinstance(character, str):
            raise BridgeError("character is required")
        unexpected = set(arguments) - {"character", "cursor", "domains", "limit", "require_map_generation"}
        if unexpected:
            raise BridgeError(f"unexpected arguments: {', '.join(sorted(unexpected))}")
        cursor = arguments.get("cursor")
        if cursor is not None and not isinstance(cursor, dict):
            raise BridgeError("cursor must be a structured cursor object")
        limit = arguments.get("limit")
        if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int)):
            raise BridgeError("limit must be an integer")
        require_map_generation = arguments.get("require_map_generation", False)
        if not isinstance(require_map_generation, bool):
            raise BridgeError("require_map_generation must be a boolean")
        if m2_client is None:
            raise BridgeError("observation tools are unavailable in this runtime")
        return m2_client.changes(
            character,
            cursor=cursor,
            domains=arguments.get("domains"),
            limit=limit,
            require_map_generation=require_map_generation,
        )

    if name == "metin_wait_for":
        if not isinstance(arguments, dict):
            raise BridgeError("tool arguments must be an object")
        character = arguments.get("character")
        if not isinstance(character, str):
            raise BridgeError("character is required")
        unexpected = set(arguments) - {"character", "condition", "timeout_ms", "poll_interval_ms"}
        if unexpected:
            raise BridgeError(f"unexpected arguments: {', '.join(sorted(unexpected))}")
        condition = arguments.get("condition")
        if not isinstance(condition, dict) or not isinstance(condition.get("kind"), str):
            raise BridgeError("condition must be an object with a whitelisted kind")
        timeout_ms = arguments.get("timeout_ms")
        if isinstance(timeout_ms, bool) or not isinstance(timeout_ms, int):
            raise BridgeError("timeout_ms must be an integer")
        poll_interval_ms = arguments.get("poll_interval_ms")
        if poll_interval_ms is not None and (
            isinstance(poll_interval_ms, bool) or not isinstance(poll_interval_ms, int)
        ):
            raise BridgeError("poll_interval_ms must be an integer")
        if m2_client is None:
            raise BridgeError("observation tools are unavailable in this runtime")
        return m2_client.wait_for(character, condition, timeout_ms, poll_interval_ms=poll_interval_ms)

    if name == ITEM_ACTION_TOOL_NAME:
        if not isinstance(arguments, dict):
            raise BridgeError("tool arguments must be an object")
        character = arguments.get("character")
        if not isinstance(character, str):
            raise BridgeError("character is required")
        operation = arguments.get("operation")
        if operation not in OPERATIONS:
            raise BridgeError("operation must be one of move, equip, unequip, split, merge")
        unexpected = set(arguments) - {
            "character", "operation", "handle", "destination",
            "slot", "quantity", "destination_cell", "timeout_ms",
        }
        if unexpected:
            raise BridgeError(f"unexpected arguments: {', '.join(sorted(unexpected))}")
        if not isinstance(arguments.get("handle"), dict):
            raise BridgeError("handle must be a generation-safe item handle object")
        required, rejected = _ITEM_OPERATION_FIELDS[operation]
        present = set(arguments) - {"character", "operation", "handle", "timeout_ms"}
        missing = required - present
        if missing:
            raise BridgeError(f"{operation} item action requires: {', '.join(sorted(missing))}")
        disallowed = present & rejected
        if disallowed:
            raise BridgeError(f"{operation} item action rejects: {', '.join(sorted(disallowed))}")
        timeout_ms = arguments.get("timeout_ms")
        if timeout_ms is not None and (isinstance(timeout_ms, bool) or not isinstance(timeout_ms, int)):
            raise BridgeError("timeout_ms must be an integer")
        if m2_client is None:
            raise BridgeError("native client actions are unavailable in this runtime")
        return m2_client.item_action(
            character,
            operation,
            arguments["handle"],
            destination=arguments.get("destination"),
            slot=arguments.get("slot"),
            quantity=arguments.get("quantity"),
            destination_cell=arguments.get("destination_cell"),
            timeout_ms=timeout_ms,
        )

    if name not in TOOL_COMMANDS:
        raise BridgeError(f"unknown tool: {name}")
    command, names = TOOL_COMMANDS[name]
    character, values = require_arguments(arguments, names)
    if m2_client is None:
        raise BridgeError("native client actions are unavailable in this runtime")
    layer = m2_client.semantic_for(character)
    if command == "revive":
        return layer.revive()
    if command == "set_riding":
        return layer.set_riding(values[0])
    if command == "move_to":
        return layer.move_to({"x": values[0], "y": values[1]})
    if command == "use_item":
        return layer.use_item(values[0])
    if command == "stop":
        return layer.stop()
    raise BridgeError(f"unsupported semantic action: {command}")


def tool_result(result: dict[str, Any]) -> dict[str, Any]:
    encoded = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
    response: dict[str, Any] = {
        "content": [{"type": "text", "text": encoded}],
        "structuredContent": result,
    }
    if not result.get("ok"):
        response["isError"] = True
    return response


def jsonrpc_error(
    request_id: Any, code: int, message: str, data: dict[str, Any] | None = None
) -> dict[str, Any]:
    error: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return {"jsonrpc": "2.0", "id": request_id, "error": error}


def modern_protocol(request: dict[str, Any]) -> tuple[bool, dict[str, Any] | None]:
    params = request.get("params")
    if not isinstance(params, dict):
        return False, None
    metadata = params.get("_meta")
    if not isinstance(metadata, dict):
        return False, None
    requested = metadata.get("io.modelcontextprotocol/protocolVersion")
    if requested != MODERN_PROTOCOL:
        return True, jsonrpc_error(
            request.get("id"),
            -32022,
            "Unsupported protocol version",
            {"supported": SUPPORTED_PROTOCOLS, "requested": requested},
        )
    if not isinstance(metadata.get("io.modelcontextprotocol/clientCapabilities"), dict):
        return True, jsonrpc_error(
            request.get("id"), -32602, "missing required client capabilities metadata"
        )
    return True, None


def dispatch(
    client: SpoolClient,
    request: dict[str, Any],
    m2_client: M2Client | None = None,
) -> dict[str, Any] | None:
    request_id = request.get("id")
    method = request.get("method")
    if not isinstance(method, str):
        return jsonrpc_error(request_id, -32600, "invalid request")
    if request_id is None:
        return None
    modern, protocol_error = modern_protocol(request)
    if protocol_error is not None:
        return protocol_error
    try:
        if method == "initialize":
            params = request.get("params") or {}
            requested = params.get("protocolVersion") if isinstance(params, dict) else None
            protocol = requested if requested in LEGACY_PROTOCOLS else LEGACY_PROTOCOL
            result = {
                "protocolVersion": protocol,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "metin2-agent", "version": SERVER_VERSION, "mode": getattr(m2_client, "mode", OPERATOR_MODE)},
                "instructions": INSTRUCTIONS,
            }
        elif method == "server/discover":
            if not modern:
                return jsonrpc_error(request_id, -32602, "server/discover requires modern request metadata")
            result = {
                "resultType": "complete",
                "supportedVersions": SUPPORTED_PROTOCOLS,
                "capabilities": {"tools": {"listChanged": False}},
                "_meta": {
                    "io.modelcontextprotocol/serverInfo": {
                        "name": "metin2-agent",
                        "version": SERVER_VERSION,
                    }
                },
                "instructions": INSTRUCTIONS,
                "ttlMs": 3600000,
                "cacheScope": "public",
            }
        elif method == "ping":
            result = {"resultType": "complete"} if modern else {}
        elif method == "tools/list":
            mode = getattr(m2_client, "mode", OPERATOR_MODE)
            result = {"tools": tools_for_mode(mode)}
            if modern:
                result["resultType"] = "complete"
                result["ttlMs"] = 300000
                result["cacheScope"] = "public"
        elif method == "tools/call":
            params = request.get("params")
            if not isinstance(params, dict) or not isinstance(params.get("name"), str):
                raise BridgeError("tools/call requires a tool name")
            result = tool_result(
                tool_call(client, params["name"], params.get("arguments", {}), m2_client)
            )
            if modern:
                result["resultType"] = "complete"
        else:
            return jsonrpc_error(request_id, -32601, f"method not found: {method}")
        return {"jsonrpc": "2.0", "id": request_id, "result": result}
    except KnowledgeQueryError as error:
        if method == "tools/call":
            result = {
                "ok": False,
                "error": {"code": error.knowledge_code, "message": str(error), **_public_error_details(error.details)},
            }
            result = tool_result(result)
            if modern:
                result["resultType"] = "complete"
            return {"jsonrpc": "2.0", "id": request_id, "result": result}
        return jsonrpc_error(request_id, -32602, str(error), {"code": error.knowledge_code, **_public_error_details(error.details)})
    except RecoveryConfigError as error:
        if method == "tools/call":
            result = {
                "ok": False,
                "error": {"code": error.recovery_code, "message": str(error)},
            }
            result = tool_result(result)
            if modern:
                result["resultType"] = "complete"
            return {"jsonrpc": "2.0", "id": request_id, "result": result}
        return jsonrpc_error(request_id, -32602, str(error), {"code": error.recovery_code})
    except ConsumableUseRejected as error:
        if method == "tools/call":
            result = {
                "ok": False,
                "error": {"code": error.code, "message": _public_error_text(str(error))},
            }
            result = tool_result(result)
            if modern:
                result["resultType"] = "complete"
            return {"jsonrpc": "2.0", "id": request_id, "result": result}
        return jsonrpc_error(request_id, -32602, _public_error_text(str(error)), {"code": error.code})
    except ActionError as error:
        if method == "tools/call":
            result = {
                "ok": False,
                "error": {"code": error.code, "message": _public_error_text(str(error)), **_public_error_details(error.details)},
            }
            result = tool_result(result)
            if modern:
                result["resultType"] = "complete"
            return {"jsonrpc": "2.0", "id": request_id, "result": result}
        return jsonrpc_error(request_id, -32602, _public_error_text(str(error)), {"code": error.code, **_public_error_details(error.details)})
    except ObservationError as error:
        if method == "tools/call":
            result = {
                "ok": False,
                "error": {"code": error.code, "message": _public_error_text(str(error)), **_public_error_details(error.details)},
            }
            result = tool_result(result)
            if modern:
                result["resultType"] = "complete"
            return {"jsonrpc": "2.0", "id": request_id, "result": result}
        return jsonrpc_error(request_id, -32602, _public_error_text(str(error)), {"code": error.code, **_public_error_details(error.details)})
    except BridgeError as error:
        if method == "tools/call":
            result = {"ok": False, "error": {"code": "bridge_error", "message": _public_error_text(str(error))}}
            result = tool_result(result)
            if modern:
                result["resultType"] = "complete"
            return {"jsonrpc": "2.0", "id": request_id, "result": result}
        return jsonrpc_error(request_id, -32602, _public_error_text(str(error)))


def serve(client: SpoolClient, m2_client: M2Client) -> int:
    try:
        for line in sys.stdin:
            try:
                request = json.loads(line)
                if not isinstance(request, dict) or request.get("jsonrpc") != "2.0":
                    response = jsonrpc_error(None, -32600, "invalid request")
                else:
                    response = dispatch(client, request, m2_client)
            except json.JSONDecodeError as error:
                response = jsonrpc_error(None, -32700, f"parse error: {error.msg}")
            except Exception as error:  # Keep the MCP transport alive on one bad call.
                response = jsonrpc_error(None, -32603, f"internal error: {error}")
            if response is not None:
                print(json.dumps(response, separators=(",", ":")), flush=True)
        return 0
    finally:
        m2_client.close()


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(description=__doc__)
    root.add_argument("--spool", type=Path, default=Path(os.environ.get("M2_AGENT_SPOOL", "/opt/m2agent")))
    root.add_argument("--timeout", type=float, default=3.0)
    root.add_argument("--mode", choices=SERVER_MODES, default=os.environ.get("M2_AGENT_MODE", OPERATOR_MODE))
    root.add_argument(
        "--call",
        choices=sorted((
            *TOOL_COMMANDS,
            *CLIENT_TOOL_NAMES,
            *AUTOMATION_TOOL_NAMES,
            *OBSERVATION_TOOL_NAMES,
            ITEM_ACTION_TOOL_NAME,
            *KNOWLEDGE_TOOL_NAMES,
            CONSUMABLE_TOOL_NAME,
            *RECOVERY_TOOL_NAMES,
        )),
    )
    root.add_argument("--arguments", default="{}", help="JSON object for --call")
    return root

def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    client = SpoolClient(args.spool, args.timeout)
    m2_client = M2Client(client, args.mode)
    startup = start_configured_fixture(m2_client)
    if args.mode == BENCHMARK_MODE and startup.get("state") != "ready":
        print("metin2-agent: benchmark mode requires a ready runner-configured fixture", file=sys.stderr)
        return 1
    if args.call:
        try:
            result = tool_call(client, args.call, json.loads(args.arguments), m2_client)
        except (ActionError, BridgeError, ObservationError, json.JSONDecodeError) as error:
            print(f"metin2-agent: {error}", file=sys.stderr)
            return 1
        finally:
            m2_client.close()
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0 if result.get("ok") else 1
    return serve(client, m2_client)


if __name__ == "__main__":
    raise SystemExit(main())
