#!/usr/bin/env python3
"""Transitional client-protocol MCP facade for the local Metin2 server."""

from __future__ import annotations

import argparse
import json
import os
import secrets
import select
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

SERVER_VERSION = "0.5.0"
MODERN_PROTOCOL = "2026-07-28"
LEGACY_PROTOCOL = "2025-11-25"
LEGACY_PROTOCOLS = {"2024-11-05", "2025-03-26", "2025-06-18", LEGACY_PROTOCOL}
SUPPORTED_PROTOCOLS = [MODERN_PROTOCOL, LEGACY_PROTOCOL]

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

PASSWORD_SCHEMA = {
    "type": "string",
    "minLength": 1,
    "maxLength": 16,
    "description": "Metin2 account password. It is not persisted.",
}

TOOLS = [
    {
        "name": "metin_client_create",
        "description": (
            "Create an encrypted headless Metin2 client, authenticate it, connect to the "
            "configured channel, and return its character list. Replaces any current session."
        ),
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
        "description": (
            "Select one listed character, route to its game core, enter the world, and keep "
            "the encrypted client session alive so gameplay tools can control it."
        ),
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
        "description": "Disconnect and discard the current headless Metin2 client session.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
    },
    {
        "name": "metin_state",
        "description": (
            "Return authoritative player state, occupied inventory slots, ground items, "
            "and entities currently in the character's client-visible set."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"character": CHARACTER_SCHEMA},
            "required": ["character"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "openWorldHint": True},
    },
    {
        "name": "metin_move_to",
        "description": (
            "Send a normal HEADER_CG_MOVE packet toward an absolute map coordinate. Each call "
            "is limited to the normal 2500-unit client packet distance."
        ),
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
        "description": (
            "Send normal target, attack-animation, and basic-attack client packets for one "
            "client-visible character VID. The server may still reject the attempted attack."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "character": CHARACTER_SCHEMA,
                "target_vid": {"type": "integer", "minimum": 1},
            },
            "required": ["character", "target_vid"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": True, "openWorldHint": True},
    },
    {
        "name": "metin_pickup",
        "description": "Send a normal client pickup packet for one visible ground-item VID.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "character": CHARACTER_SCHEMA,
                "item_vid": {"type": "integer", "minimum": 1},
            },
            "required": ["character", "item_vid"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": True},
    },
    {
        "name": "metin_use_item",
        "description": "Send a normal client item-use packet for an occupied inventory slot.",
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
        "description": (
            "Send the normal restart_here client chat command for a dead character. Server "
            "death delay and penalty rules decide whether it succeeds."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"character": CHARACTER_SCHEMA},
            "required": ["character"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": True, "openWorldHint": True},
    },
    {
        "name": "metin_grind",
        "description": (
            "Run a bounded transitional combat loop using normal client action packets and "
            "read-only server audit state. The action transport enters through CInputMain, but "
            "the state source and packet equivalence are not yet strict-benchmark verified."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "character": CHARACTER_SCHEMA,
                "target_level": {"type": "integer", "minimum": 1, "maximum": 120},
                "max_seconds": {"type": "integer", "minimum": 5, "maximum": 300, "default": 180},
                "max_monster_level": {"type": "integer", "minimum": 1, "maximum": 120, "default": 1},
            },
            "required": ["character", "target_level"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": True, "openWorldHint": True},
    },
    {
        "name": "metin_stop",
        "description": "Send the normal client stop movement packet.",
        "inputSchema": {
            "type": "object",
            "properties": {"character": CHARACTER_SCHEMA},
            "required": ["character"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": True},
    },
]

TOOL_COMMANDS = {
    "metin_state": ("state", ()),
    "metin_move_to": ("move_to", ("x", "y")),
    "metin_attack": ("attack", ("target_vid",)),
    "metin_pickup": ("pickup", ("item_vid",)),
    "metin_use_item": ("use_item", ("slot",)),
    "metin_revive": ("revive", ()),
    "metin_stop": ("stop", ()),
}

CLIENT_TOOL_NAMES = {
    "metin_client_create",
    "metin_list_characters",
    "metin_login_with_character",
    "metin_client_close",
}

COMPOSITE_TOOL_NAMES = {"metin_grind"}

INSTRUCTIONS = (
    "Control only the selected online character. Gameplay mutations are emitted as normal "
    "client-protocol packets; state still comes from read-only server audit telemetry. "
    "Treat this transport as unverified until observer and packet-equivalence checks pass."
)


class BridgeError(RuntimeError):
    pass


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


def compact_player(state: dict[str, Any]) -> dict[str, Any]:
    player = state.get("player")
    if not isinstance(player, dict):
        raise BridgeError("game core state did not contain a player")
    fields = ("name", "level", "exp", "next_exp", "hp", "max_hp", "sp", "max_sp", "map_index", "x", "y", "dead")
    return {field: player.get(field) for field in fields}


def combat_targets(state: dict[str, Any], max_monster_level: int) -> list[dict[str, Any]]:
    entities = state.get("entities")
    if not isinstance(entities, list):
        return []
    monsters = [
        entity
        for entity in entities
        if isinstance(entity, dict)
        and entity.get("kind") == "monster"
        and entity.get("dead") is False
        and isinstance(entity.get("vid"), int)
        and isinstance(entity.get("level"), int)
        and entity["level"] <= max_monster_level
        and isinstance(entity.get("distance"), int)
        and isinstance(entity.get("x"), int)
        and isinstance(entity.get("y"), int)
    ]
    return sorted(monsters, key=lambda target: (target["distance"], target.get("hp", 0), target["vid"]))


def red_potion_slot(state: dict[str, Any]) -> int | None:
    inventory = state.get("inventory")
    if not isinstance(inventory, list):
        return None
    for item in inventory:
        if not isinstance(item, dict):
            continue
        vnum = item.get("vnum")
        slot = item.get("slot")
        count = item.get("count")
        if (
            isinstance(vnum, int)
            and vnum in {27001, 27002, 27003, 27051}
            and isinstance(slot, int)
            and isinstance(count, int)
            and count > 0
        ):
            return slot
    return None


def red_potion_count(state: dict[str, Any]) -> int:
    inventory = state.get("inventory")
    if not isinstance(inventory, list):
        return 0
    return sum(
        item["count"]
        for item in inventory
        if isinstance(item, dict)
        and item.get("vnum") in {27001, 27002, 27003, 27051}
        and isinstance(item.get("count"), int)
        and item["count"] > 0
    )

def speed_potion_slots(state: dict[str, Any]) -> list[int]:
    inventory = state.get("inventory")
    if not isinstance(inventory, list):
        return []
    by_vnum = {
        item.get("vnum"): item.get("slot")
        for item in inventory
        if isinstance(item, dict)
        and isinstance(item.get("vnum"), int)
        and isinstance(item.get("slot"), int)
    }
    return [by_vnum[vnum] for vnum in (27053, 27054) if vnum in by_vnum]


def validate_bounded_integer(name: str, value: Any, minimum: int, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
        raise BridgeError(f"{name} must be an integer from {minimum} to {maximum}")
    return value


class M2Client:
    """Persistent Mineflayer-like facade over the native encrypted client."""

    def __init__(self, bridge: SpoolClient) -> None:
        self.bridge = bridge
        self.process: subprocess.Popen[str] | None = None
        self._characters: list[dict[str, Any]] = []
        self._selected: str | None = None

    def create(self, login: str, password: str) -> dict[str, Any]:
        self.close()
        self._validate_field("login", login, 30)
        self._validate_field("password", password, 16)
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
        result = self._command("create", host, auth_port, game_port, login, password, timeout=30)
        characters = result.get("characters")
        if not isinstance(characters, list):
            self.close()
            raise BridgeError("native client returned an invalid character list")
        self._characters = [
            character
            for character in characters
            if isinstance(character, dict) and isinstance(character.get("id"), int) and character["id"] > 0
        ]
        self._selected = None
        return {"ok": True, "characters": self._characters}

    def list_characters(self) -> dict[str, Any]:
        if self.process is None:
            raise BridgeError("call metin_client_create before listing characters")
        result = self._command("list")
        characters = result.get("characters")
        if not isinstance(characters, list):
            raise BridgeError("native client returned an invalid character list")
        self._characters = [
            character
            for character in characters
            if isinstance(character, dict) and isinstance(character.get("id"), int) and character["id"] > 0
        ]
        return {"ok": True, "characters": self._characters}

    def login_with_character(self, character_name: str) -> dict[str, Any]:
        self._validate_field("character", character_name, 24)
        if self.process is None:
            raise BridgeError("call metin_client_create before selecting a character")
        if self._selected is not None:
            raise BridgeError(f"headless client is already in the world as {self._selected!r}")
        matches = [
            character
            for character in self._characters
            if character.get("name") == character_name
        ]
        if not matches:
            folded = [
                character
                for character in self._characters
                if str(character.get("name", "")).casefold() == character_name.casefold()
            ]
            matches = folded if len(folded) == 1 else []
        if not matches:
            raise BridgeError(f"character {character_name!r} is not in the authenticated account")

        selected = matches[0]
        index = selected.get("index")
        if isinstance(index, bool) or not isinstance(index, int) or not 0 <= index < 4:
            raise BridgeError("native client returned an invalid character index")
        result = self._command("select", str(index + 1), timeout=20)
        selected_name = result.get("character")
        if not isinstance(selected_name, str) or not selected_name:
            raise BridgeError("native client did not confirm character selection")
        state = self.bridge.call(selected_name, "state", [])
        if not state.get("ok"):
            raise BridgeError("game core rejected the newly entered character")
        self._selected = selected_name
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
            "move_to": "move",
            "attack": "attack",
            "pickup": "pickup",
            "use_item": "use_item",
            "revive": "revive",
            "stop": "stop",
        }
        try:
            native_command = native_commands[command]
        except KeyError as error:
            raise BridgeError(f"unsupported native client action: {command}") from error
        if state is None:
            state = self.bridge.call(character, "state", [])
        player = state.get("player") if isinstance(state, dict) else None
        if not isinstance(player, dict) or player.get("name") != character:
            raise BridgeError("authoritative player state is unavailable")
        x = player.get("x")
        y = player.get("y")
        if any(
            isinstance(value, bool) or not isinstance(value, int) for value in (x, y)
        ):
            raise BridgeError("authoritative player position is unavailable")
        self._command("sync", str(x), str(y))

        fields = list(arguments)
        if command == "attack":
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

    def grind(
        self,
        character: str,
        target_level: int,
        max_seconds: int = 180,
        max_monster_level: int = 1,
    ) -> dict[str, Any]:
        self._validate_field("character", character, 24)
        if self._selected != character:
            raise BridgeError(f"headless client is not in the world as {character!r}")
        target_level = validate_bounded_integer("target_level", target_level, 1, 120)
        max_seconds = validate_bounded_integer("max_seconds", max_seconds, 5, 300)
        max_monster_level = validate_bounded_integer("max_monster_level", max_monster_level, 1, 120)

        started = time.monotonic()
        deadline = started + max_seconds
        counts = {
            "state_reads": 0,
            "moves_sent": 0,
            "attacks_sent": 0,
            "potions_sent": 0,
            "potions_consumed": 0,
            "revives_sent": 0,
            "targets_defeated": 0,
            "deaths_observed": 0,
            "speed_potions_sent": 0,
        }
        state = self.bridge.call(character, "state", [])
        counts["state_reads"] += 1
        if not state.get("ok"):
            raise BridgeError("game core rejected the initial grind state")
        start_player = compact_player(state)
        if not bool(start_player.get("dead")):
            for slot in speed_potion_slots(state):
                response = self.action(character, "use_item", [slot], state)
                if (response.get("action") or {}).get("sent") is True:
                    counts["speed_potions_sent"] += 1
        initial_potion_count = red_potion_count(state)
        potion_packets_remaining = initial_potion_count
        counts["red_potions_start"] = initial_potion_count
        pending_potion_count: int | None = None
        current_vid: int | None = None
        target_start_progress: tuple[int, int] | None = None
        last_move: tuple[int, int, int] | None = None
        last_move_at = 0.0
        last_potion_at = 0.0
        was_dead = bool(start_player.get("dead"))
        outcome = "timeout"

        while time.monotonic() < deadline:
            player = compact_player(state)
            now = time.monotonic()
            current_potion_count = red_potion_count(state)
            if pending_potion_count is not None:
                if current_potion_count < pending_potion_count:
                    counts["potions_consumed"] += (
                        pending_potion_count - current_potion_count
                    )
                    pending_potion_count = None
                elif now - last_potion_at >= 5.0:
                    pending_potion_count = None
            level = player.get("level")
            exp = player.get("exp")
            if isinstance(level, int) and level >= target_level:
                outcome = "target_level_reached"
                break

            dead = bool(player.get("dead")) or (
                isinstance(player.get("hp"), int) and player["hp"] <= 0
            )
            if dead:
                if not was_dead:
                    counts["deaths_observed"] += 1
                was_dead = True
                response = self.action(character, "revive", [], state)
                if (response.get("action") or {}).get("sent") is True:
                    counts["revives_sent"] += 1
                was_dead = False
                current_vid = None
                target_start_progress = None
                last_move = None
                time.sleep(1.0)
            else:
                was_dead = False
                hp = player.get("hp")
                max_hp = player.get("max_hp")
                if (
                    isinstance(hp, int)
                    and isinstance(max_hp, int)
                    and max_hp > 0
                    and hp * 100 <= max_hp * 50
                    and pending_potion_count is None
                    and potion_packets_remaining > 0
                    and now - last_potion_at >= 5.0
                ):
                    slot = red_potion_slot(state)
                    if slot is not None:
                        response = self.action(character, "use_item", [slot], state)
                        last_potion_at = now
                        if (response.get("action") or {}).get("sent") is True:
                            counts["potions_sent"] += 1
                            potion_packets_remaining -= 1
                            pending_potion_count = current_potion_count

                targets = combat_targets(state, max_monster_level)
                target = next((item for item in targets if item["vid"] == current_vid), None)
                if target is None:
                    if current_vid is not None and target_start_progress is not None:
                        progress = (
                            level if isinstance(level, int) else 0,
                            exp if isinstance(exp, int) else 0,
                        )
                        if progress > target_start_progress:
                            counts["targets_defeated"] += 1
                    if not targets:
                        outcome = "no_eligible_targets"
                        break
                    target = targets[0]
                    current_vid = target["vid"]
                    target_start_progress = (
                        level if isinstance(level, int) else 0,
                        exp if isinstance(exp, int) else 0,
                    )
                    last_move = None

                distance = target["distance"]
                if distance > 220:
                    target_x = target["x"]
                    target_y = target["y"]
                    player_x = player.get("x")
                    player_y = player.get("y")
                    if not isinstance(player_x, int) or not isinstance(player_y, int):
                        raise BridgeError("game core state contained invalid player coordinates")
                    if distance > 2400:
                        ratio = 2200.0 / distance
                        target_x = int(player_x + (target_x - player_x) * ratio)
                        target_y = int(player_y + (target_y - player_y) * ratio)
                    move = (current_vid, target_x, target_y)
                    if move != last_move or now - last_move_at >= 1.0:
                        response = self.action(character, "move_to", [target_x, target_y], state)
                        last_move = move
                        last_move_at = now
                        if (response.get("action") or {}).get("sent") is True:
                            counts["moves_sent"] += 1
                    time.sleep(0.2)
                else:
                    response = self.action(character, "attack", [current_vid], state)
                    if (response.get("action") or {}).get("sent") is True:
                        counts["attacks_sent"] += 1
                    time.sleep(0.65)

            state = self.bridge.call(character, "state", [])
            counts["state_reads"] += 1
            if not state.get("ok"):
                raise BridgeError("game core rejected a grind state request")

        final_potion_count = red_potion_count(state)
        if pending_potion_count is not None and final_potion_count < pending_potion_count:
            counts["potions_consumed"] += pending_potion_count - final_potion_count
        counts["red_potions_end"] = final_potion_count
        counts["red_potions_net_change"] = (
            final_potion_count - initial_potion_count
        )

        player = compact_player(state)
        if (
            outcome == "timeout"
            and isinstance(player.get("level"), int)
            and player["level"] >= target_level
        ):
            outcome = "target_level_reached"
        return {
            "ok": True,
            "outcome": outcome,
            "target_level": target_level,
            "elapsed_seconds": round(time.monotonic() - started, 3),
            "start_player": start_player,
            "player": player,
            "actions": counts,
        }

    def close(self) -> dict[str, Any]:
        process = self.process
        if process is None:
            self._characters = []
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
        except (OSError, subprocess.TimeoutExpired):
            process.kill()
            process.wait()
        finally:
            self.process = None
            self._characters = []
            self._selected = None
        return {"ok": True, "closed": True}

    def _command(self, command: str, *fields: str, timeout: float = 15) -> dict[str, Any]:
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


def require_arguments(arguments: Any, names: tuple[str, ...]) -> tuple[str, list[int]]:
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
        if isinstance(value, bool) or not isinstance(value, int):
            raise BridgeError(f"{name} must be an integer")
        values.append(value)
    return character, values


def tool_call(
    client: SpoolClient,
    name: str,
    arguments: Any,
    m2_client: M2Client | None = None,
) -> dict[str, Any]:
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
        if name == "metin_login_with_character":
            if set(arguments) != {"character"}:
                raise BridgeError("metin_login_with_character requires only character")
            return m2_client.login_with_character(arguments.get("character"))
        if arguments:
            raise BridgeError("metin_client_close takes no arguments")
        return m2_client.close()

    if name in COMPOSITE_TOOL_NAMES:
        if m2_client is None:
            raise BridgeError("headless client lifecycle is unavailable in this runtime")
        if not isinstance(arguments, dict):
            raise BridgeError("tool arguments must be an object")
        allowed = {"character", "target_level", "max_seconds", "max_monster_level"}
        extra = set(arguments) - allowed
        if extra:
            raise BridgeError(f"unexpected arguments: {', '.join(sorted(extra))}")
        if not {"character", "target_level"} <= set(arguments):
            raise BridgeError("metin_grind requires character and target_level")
        return m2_client.grind(
            arguments.get("character"),
            arguments.get("target_level"),
            arguments.get("max_seconds", 180),
            arguments.get("max_monster_level", 1),
        )

    if name not in TOOL_COMMANDS:
        raise BridgeError(f"unknown tool: {name}")
    command, names = TOOL_COMMANDS[name]
    character, values = require_arguments(arguments, names)
    if command == "state":
        return client.call(character, command, values)
    if m2_client is None:
        raise BridgeError("native client actions are unavailable in this runtime")
    state = client.call(character, "state", [])
    return m2_client.action(character, command, values, state)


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
                "serverInfo": {"name": "metin2-agent", "version": SERVER_VERSION},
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
            result = {"tools": TOOLS}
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
    except BridgeError as error:
        if method == "tools/call":
            result = {"ok": False, "error": {"code": "bridge_error", "message": str(error)}}
            result = tool_result(result)
            if modern:
                result["resultType"] = "complete"
            return {"jsonrpc": "2.0", "id": request_id, "result": result}
        return jsonrpc_error(request_id, -32602, str(error))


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
    root.add_argument("--call", choices=sorted((*TOOL_COMMANDS, *CLIENT_TOOL_NAMES, *COMPOSITE_TOOL_NAMES)))
    root.add_argument("--arguments", default="{}", help="JSON object for --call")
    return root


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    client = SpoolClient(args.spool, args.timeout)
    m2_client = M2Client(client)
    if args.call:
        try:
            result = tool_call(client, args.call, json.loads(args.arguments), m2_client)
        except (BridgeError, json.JSONDecodeError) as error:
            print(f"metin2-agent: {error}", file=sys.stderr)
            return 1
        finally:
            m2_client.close()
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0 if result.get("ok") else 1
    return serve(client, m2_client)


if __name__ == "__main__":
    raise SystemExit(main())
