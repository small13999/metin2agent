#!/usr/bin/env python3
"""Run bounded current-branch combat validation through a private benchmark fixture.

The host runner may provision only the dedicated fixture rows. The playing MCP
surface starts in ``benchmark-v1`` with an authenticated native client, never
receives credentials, and exposes no credential-taking lifecycle tools. Every
gameplay mutation remains a semantic action over the normal encrypted client
protocol.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import pathlib
import re
import select
import subprocess
import sys
import time
from dataclasses import dataclass
from typing import Any, Mapping

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2]))
from container_runtime import resolve_container_runtime  # noqa: E402
from fixture_guard import (  # noqa: E402
    DEFAULT_BENCHMARK_FIXTURE_PATH,
    DEFAULT_CREDENTIALS_PATH,
    FixtureCredentials,
    acquire_account_lock,
    assert_fixture_identity,
    assert_fixture_world,
    classify_preemption,
    create_run_marker,
    load_credentials,
    provision_fixture,
    release_account_lock,
    write_benchmark_fixture,
)

REPO_ROOT = pathlib.Path(__file__).parent.parent
PRIVATE_FIXTURE_CONTAINER_PATH = "/run/m2agent-private/fixture.json"
SERVER_TRACE_BASE = "/opt/m2agent/server-fixture-combo.jsonl"
CRC_PROC = "0xe91da06b"
CRC_FILE = "0xd64fce26"
VALIDATION_FORBIDDEN_TOOLS = frozenset(
    {
        "metin_client_create",
        "metin_list_characters",
        "metin_login_with_character",
        "metin_client_close",
        "metin_attack_status",
    }
)


class RequestFailed(RuntimeError):
    pass


@dataclass(frozen=True)
class RuntimeResources:
    runtime: str
    project: str
    game_host: str
    game_container: str
    database_container: str
    network: str
    image: str
    volume: str

    @classmethod
    def resolve(
        cls,
        runtime: str,
        *,
        environ: Mapping[str, str] | None = None,
        game_host: str | None = None,
        network: str | None = None,
        image: str | None = None,
        volume: str | None = None,
        project: str | None = None,
    ) -> "RuntimeResources":
        env = os.environ if environ is None else environ
        effective_project = project or env.get("M2_AGENT_PROJECT") or env.get("COMPOSE_PROJECT_NAME") or "metin2"
        game_container = env.get("M2_GAME_CONTAINER") or "metin2-game"
        effective_host = game_host or env.get("M2_GAME_HOST") or game_container
        effective_network = network or env.get("M2_AGENT_NETWORK") or f"{effective_project}_agent-client"
        effective_volume = volume or env.get("M2_AGENT_VOLUME") or f"{effective_project}_agent-spool"
        effective_image = image or env.get("M2_AGENT_IMAGE")
        if not effective_image:
            effective_image = (
                "localhost/metin2/agent-mcp:40250"
                if runtime == "podman"
                else "metin2/agent-mcp:40250"
            )
        return cls(
            runtime=runtime,
            project=effective_project,
            game_host=effective_host,
            game_container=game_container,
            database_container=env.get("M2_DATABASE_CONTAINER") or "metin2-db",
            network=effective_network,
            image=effective_image,
            volume=effective_volume,
        )


class SecretRedactor:
    def __init__(self, *values: str) -> None:
        self.values = tuple(value for value in values if value)

    def text(self, value: str) -> str:
        result = value
        for secret in self.values:
            result = result.replace(secret, "[redacted]")
        return result

    def value(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, list):
            return [self.value(item) for item in value]
        if isinstance(value, tuple):
            return tuple(self.value(item) for item in value)
        if isinstance(value, dict):
            return {key: self.value(item) for key, item in value.items()}
        return value


def prepare_benchmark_fixture(
    credentials: FixtureCredentials,
    fixture_path: pathlib.Path,
    resources: RuntimeResources,
    *,
    runner: Any = subprocess.run,
) -> pathlib.Path:
    """Create the minimal mode-0600 file and make it readable only by UID 2001."""
    path = write_benchmark_fixture(credentials, fixture_path).resolve()
    command = [
        resources.runtime,
        "run",
        "--rm",
        "--user",
        "0:0",
        "-v",
        f"{path.parent}:/private",
        "--entrypoint",
        "sh",
        resources.image,
        "-ec",
        'chown 2001:2050 "/private/$1" && chmod 0600 "/private/$1"',
        "fixture-owner",
        path.name,
    ]
    try:
        result = runner(command, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as error:
        raise RequestFailed(f"private fixture ownership preparation failed: {type(error).__name__}") from error
    if result.returncode != 0:
        raise RequestFailed("private fixture ownership preparation failed")
    if path.stat().st_mode & 0o777 != 0o600:
        raise RequestFailed("private fixture file is not mode 0600")
    return path


class LiveSession:
    def __init__(
        self,
        run_id: str,
        resources: RuntimeResources,
        *,
        redactor: SecretRedactor | None = None,
        popen: Any = subprocess.Popen,
        runner: Any = subprocess.run,
    ) -> None:
        self.run_id = run_id
        self.resources = resources
        self.redactor = redactor or SecretRedactor()
        self._popen = popen
        self._runner = runner
        self.process: subprocess.Popen[str] | None = None
        self.next_id_seq = 1
        self.responses: list[dict[str, Any]] = []
        self.command: list[str] = []
        self.shutdown_result: dict[str, Any] | None = None

    @property
    def container_name(self) -> str:
        return f"m2-combo-{self.run_id[:16]}"

    def start(self, *, trace_name: str, fixture_path: pathlib.Path) -> None:
        network_check = self._runner(
            [self.resources.runtime, "network", "inspect", self.resources.network],
            capture_output=True,
            text=True,
            timeout=20,
        )
        if network_check.returncode != 0:
            raise RequestFailed(f"required agent network is unavailable: {self.resources.network}")
        path = fixture_path.resolve()
        if not path.is_file() or path.stat().st_mode & 0o777 != 0o600:
            raise RequestFailed("benchmark fixture must be an existing mode-0600 file")
        environment = {
            "M2_AGENT_MODE": "benchmark-v1",
            "M2_AGENT_FIXTURE_FILE": PRIVATE_FIXTURE_CONTAINER_PATH,
            "M2_GAME_HOST": self.resources.game_host,
            "M2_AUTH_PORT": "11000",
            "M2_GAME_PORT": "13000",
            "M2_AGENT_CLIENT_TRACE_FILE": f"/opt/m2agent/{trace_name}",
            "M2_AGENT_CLIENT_TRACE_MAX_EVENTS": "60000",
            "M2_AGENT_CLIENT_TRACE_MAX_BYTES": "16777216",
            "M2_ATTACK_CRC_PROC": CRC_PROC,
            "M2_ATTACK_CRC_FILE": CRC_FILE,
            "M2_MOTION_DATA_DIR": "/opt/metin2/share",
            "M2_SESSION_LOCK_DIR": "/tmp/m2agent-sessions",
            "M2_RUN_ID": self.run_id,
        }
        command = [
            self.resources.runtime,
            "run",
            "--rm",
            "-i",
            "--init",
            "--name",
            self.container_name,
            "--network",
            self.resources.network,
            "--user",
            "2001:2050",
            "--read-only",
            "--security-opt",
            "no-new-privileges",
            "--cap-drop",
            "ALL",
            "--tmpfs",
            "/tmp:rw,noexec,nosuid,size=16m",
            "-v",
            f"{self.resources.volume}:/opt/m2agent",
            "-v",
            f"{path}:{PRIVATE_FIXTURE_CONTAINER_PATH}:ro",
            "-v",
            f"{pathlib.Path(__file__).parent}:/opt/m2agent-mcp:ro",
        ]
        for key, value in environment.items():
            command.extend(["-e", f"{key}={value}"])
        command.extend(
            [
                "--entrypoint",
                "python3",
                self.resources.image,
                "/opt/m2agent-mcp/server.py",
                "--spool",
                "/opt/m2agent",
                "--mode",
                "benchmark-v1",
            ]
        )
        self.command = command
        self.process = self._popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        time.sleep(0.5)
        if self.process.poll() is not None:
            detail = self._stderr_tail()
            self.shutdown()
            raise RequestFailed(f"agent container exited early{': ' + detail if detail else ''}")

    def _stderr_tail(self) -> str:
        process = self.process
        if process is None or process.stderr is None or process.poll() is None:
            return ""
        try:
            return self.redactor.text(process.stderr.read()[-300:])
        except OSError:
            return ""

    def _exchange(self, method: str, params: dict[str, Any], timeout: float) -> dict[str, Any]:
        process = self.process
        if process is None or process.stdin is None or process.stdout is None:
            raise RequestFailed("session process is not running")
        if process.poll() is not None:
            raise RequestFailed(f"session process exited early: {self._stderr_tail()}")
        payload = {
            "jsonrpc": "2.0",
            "id": self.next_id(),
            "method": method,
            "params": params,
        }
        process.stdin.write(json.dumps(payload, separators=(",", ":")) + "\n")
        process.stdin.flush()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise RequestFailed(f"session process exited while waiting for {method}: {self._stderr_tail()}")
            readable, _, _ = select.select(
                [process.stdout], [], [], min(1.0, max(0.0, deadline - time.monotonic()))
            )
            if not readable:
                continue
            line = process.stdout.readline()
            if not line:
                if process.poll() is not None:
                    break
                continue
            if not line.lstrip().startswith("{"):
                continue
            try:
                response = json.loads(line)
            except json.JSONDecodeError as error:
                raise RequestFailed("malformed MCP response") from error
            sanitized = self.redactor.value(response)
            self.responses.append(sanitized)
            if response.get("error"):
                raise RequestFailed(self.redactor.text(f"{method} rpc error: {response['error']}"))
            result = response.get("result")
            if not isinstance(result, dict):
                raise RequestFailed(f"{method} returned no result")
            return result
        raise RequestFailed(f"no response for {method}{': ' + self._stderr_tail() if self._stderr_tail() else ''}")

    def rpc(self, method: str, params: dict[str, Any] | None = None, timeout: float = 120.0) -> dict[str, Any]:
        return self._exchange(method, dict(params or {}), timeout)

    def request(self, tool: str, arguments: dict[str, Any], timeout: float = 120.0) -> dict[str, Any]:
        if tool in VALIDATION_FORBIDDEN_TOOLS:
            raise RequestFailed(f"validation runner cannot call hidden lifecycle tool: {tool}")
        result = self._exchange(
            "tools/call",
            {"name": tool, "arguments": arguments},
            timeout,
        )
        structured = result.get("structuredContent")
        if isinstance(structured, dict):
            value = structured
        else:
            content = result.get("content") or []
            if not content or not isinstance(content[0], dict):
                raise RequestFailed(f"{tool} returned no usable content")
            try:
                value = json.loads(content[0].get("text", "{}"))
            except json.JSONDecodeError as error:
                raise RequestFailed(f"{tool} returned malformed content") from error
        if not isinstance(value, dict):
            raise RequestFailed(f"{tool} returned an invalid object")
        if not value.get("ok", True):
            raise RequestFailed(self.redactor.text(f"{tool} failed: {json.dumps(value)[:400]}"))
        return self.redactor.value(value)

    def next_id(self) -> int:
        value = self.next_id_seq
        self.next_id_seq += 1
        return value

    def shutdown(self) -> dict[str, Any]:
        if self.shutdown_result is not None:
            return dict(self.shutdown_result)
        process = self.process
        forced = False
        returncode: int | None = None
        if process is not None:
            try:
                if process.stdin is not None:
                    process.stdin.close()
            except OSError:
                pass
            try:
                returncode = process.wait(timeout=20)
            except subprocess.TimeoutExpired:
                forced = True
                self._runner(
                    [self.resources.runtime, "stop", "--time", "10", self.container_name],
                    capture_output=True,
                    text=True,
                    timeout=20,
                )
                try:
                    returncode = process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    returncode = process.wait(timeout=10)
            self.process = None
        self._runner(
            [self.resources.runtime, "rm", "-f", self.container_name],
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.shutdown_result = {
            "closed": returncode in {None, 0},
            "forced": forced,
            "returncode": returncode,
        }
        return dict(self.shutdown_result)

    def close(self) -> None:
        self.shutdown()


def validate_tool_surface(listed: Mapping[str, Any]) -> list[str]:
    tools = listed.get("tools")
    if not isinstance(tools, list):
        raise RequestFailed("benchmark tools/list returned no tools")
    names = [tool.get("name") for tool in tools if isinstance(tool, Mapping)]
    leaked = sorted(name for name in names if name in VALIDATION_FORBIDDEN_TOOLS)
    if leaked:
        raise RequestFailed(f"benchmark tool surface exposed lifecycle tools: {', '.join(leaked)}")
    required = {
        "metin_state",
        "metin_move_to",
        "metin_attack",
        "metin_pickup",
        "metin_use_item",
        "metin_revive",
        "metin_set_riding",
        "metin_stop",
        "metin_autohunt_start",
        "metin_autohunt_status",
        "metin_autohunt_cancel",
    }
    missing = sorted(required - set(names))
    if missing:
        raise RequestFailed(f"benchmark tool surface is incomplete: {', '.join(missing)}")
    return [str(name) for name in names]


def recover_fixture_for_run(session: LiveSession, character: str, state: dict[str, Any]) -> dict[str, Any]:
    def refresh() -> dict[str, Any]:
        return session.request("metin_state", {"character": character})

    if state.get("player", {}).get("dead"):
        session.request("metin_revive", {"character": character})
        time.sleep(0.5)
        state = refresh()
    for _ in range(8):
        player = state.get("player", {})
        hp = player.get("hp")
        max_hp = player.get("max_hp")
        if not isinstance(hp, int) or not isinstance(max_hp, int) or hp * 100 >= max_hp * 80:
            break
        inventory = state.get("inventory")
        potion = next(
            (
                item
                for item in inventory or []
                if isinstance(item, Mapping) and item.get("vnum") in {27001, 27002, 27003}
            ),
            None,
        )
        if not isinstance(potion, Mapping) or not isinstance(potion.get("slot"), int):
            break
        session.request("metin_use_item", {"character": character, "slot": potion["slot"]})
        time.sleep(0.1)
        state = refresh()
        if state.get("player", {}).get("dead"):
            session.request("metin_revive", {"character": character})
            time.sleep(0.5)
            state = refresh()
    return refresh()


def visible_monsters(state: Mapping[str, Any]) -> list[dict[str, Any]]:
    monsters = [
        dict(entity)
        for entity in state.get("entities", [])
        if isinstance(entity, Mapping) and entity.get("kind") == "monster" and not entity.get("dead")
    ]
    monsters.sort(key=lambda entity: (entity.get("distance", 10**9), entity.get("vid", 10**9)))
    return monsters


def wait_for_monsters(session: LiveSession, character: str, attempts: int = 6) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    state: dict[str, Any] = {}
    for _ in range(attempts):
        state = session.request("metin_state", {"character": character})
        monsters = visible_monsters(state)
        if monsters:
            return state, monsters
        time.sleep(3)
    raise RequestFailed("no monsters are visible to the fixture character")


def segmented_approach(
    session: LiveSession,
    character: str,
    target: Mapping[str, Any],
    *,
    contact_distance: int = 220,
    segment_distance: int = 2400,
) -> list[dict[str, Any]]:
    """Approach a visible target in bounded straight segments.

    This is a validation-runner transport bound, not obstacle-aware navigation.
    It must not be used as evidence that a route respects map collision.
    """
    target_vid = target.get("vid")
    if not isinstance(target_vid, int) or isinstance(target_vid, bool):
        raise RequestFailed("selected target has no valid visible VID")
    segments: list[dict[str, Any]] = []
    for _ in range(8):
        state = session.request("metin_state", {"character": character})
        current = next(
            (entity for entity in visible_monsters(state) if entity.get("vid") == target_vid),
            None,
        )
        if current is None:
            raise RequestFailed("selected target disappeared during segmented approach")
        player = state.get("player")
        if not isinstance(player, Mapping):
            raise RequestFailed("player state disappeared during segmented approach")
        delta_x = int(current["x"]) - int(player["x"])
        delta_y = int(current["y"]) - int(player["y"])
        distance = math.hypot(delta_x, delta_y)
        if distance <= contact_distance:
            return segments
        travel = min(float(segment_distance), distance)
        fraction = travel / distance
        destination = {
            "x": round(int(player["x"]) + delta_x * fraction),
            "y": round(int(player["y"]) + delta_y * fraction),
        }
        segments.append(
            session.request(
                "metin_move_to",
                {"character": character, **destination},
            )
        )
    raise RequestFailed("segmented target approach exceeded its bounded step count")


def autohunt_config(
    state: Mapping[str, Any],
    monsters: list[Mapping[str, Any]],
    *,
    duration: int,
    kills: int,
    loot: bool,
    allowed_races: list[int] | None = None,
) -> dict[str, Any]:
    player = state["player"]
    races = allowed_races or sorted(
        {
            int(entity["race"])
            for entity in monsters
            if isinstance(entity.get("race"), int) and not isinstance(entity.get("race"), bool)
        }
    )
    return {
        "area": {
            "type": "circle",
            "center": {"x": player["x"], "y": player["y"], "z": 0},
            "radius": 5000,
        },
        "target": {
            "allowed_races": races,
            "priority": "nearest",
            "max_target_distance": 5000,
        },
        "loot": {
            "enabled": loot,
            "ownership_only": True,
            "max_detour_distance": 600,
        },
        "duration_seconds": duration,
        "max_kills": kills,
        "stop_conditions": {
            "max_target_failures": 12,
            "max_consecutive_action_errors": 6,
            "no_target_seconds": 12,
            "hp_below_percent": 20,
            "poll_seconds": 0.1,
        },
        "finish": {"send_stop": True, "return_to_anchor": True},
    }


def wait_for_job(
    session: LiveSession,
    character: str,
    job_id: str,
    timeout: float,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    status: dict[str, Any] = {"active": True}
    while time.monotonic() < deadline:
        time.sleep(1)
        status = session.request(
            "metin_autohunt_status",
            {"character": character, "job_id": job_id},
        )
        if not status.get("active", True):
            return status
    cancelled = session.request(
        "metin_autohunt_cancel",
        {"character": character, "job_id": job_id},
    )
    time.sleep(0.5)
    status = session.request(
        "metin_autohunt_status",
        {"character": character, "job_id": job_id},
    )
    status["runner_cancel"] = cancelled
    return status

SEMANTIC_SUMMARY_KEYS = (
    "ok",
    "action",
    "reason",
    "completed",
    "evidence",
    "elapsed_seconds",
    "attempts",
    "follow_steps",
    "combo_chains",
    "combo_stages",
    "multi_victim_swings",
    "finisher_count",
    "push_sync_count",
    "last_combo_motion_index",
    "last_victims_hit",
    "position",
    "target",
    "view_revision",
)


def compact_semantic_result(result: Mapping[str, Any]) -> dict[str, Any]:
    summary = {key: result[key] for key in SEMANTIC_SUMMARY_KEYS if key in result}
    reason_counts: dict[str, int] = {}
    stages: list[dict[str, Any]] = []
    victim_counts: list[int] = []
    push_counts: list[int] = []
    for transition in result.get("transitions", []):
        if not isinstance(transition, Mapping):
            continue
        reason = transition.get("reason")
        if isinstance(reason, str):
            reason_counts[reason] = reason_counts.get(reason, 0) + 1
        details = transition.get("details")
        if not isinstance(details, Mapping):
            continue
        if reason == "combo_stage_selected":
            stages.append(
                {
                    key: details[key]
                    for key in ("stage_index", "motion_index")
                    if key in details
                }
            )
        elif reason == "attack_packets_sent" and isinstance(details.get("victims"), list):
            victim_counts.append(len(details["victims"]))
        elif reason == "sync_position_sent" and isinstance(details.get("elements"), list):
            push_counts.append(len(details["elements"]))
    if reason_counts:
        summary["transition_reason_counts"] = reason_counts
    if stages:
        summary["stage_dispatch"] = stages
    if victim_counts:
        summary["victim_counts"] = victim_counts
    if push_counts:
        summary["push_sync_elements"] = push_counts
    return summary


def compact_autohunt_status(status: Mapping[str, Any]) -> dict[str, Any]:
    keys = (
        "job_id",
        "state",
        "reason",
        "kills",
        "attacks",
        "target_failures",
        "action_errors",
        "pickups",
        "selected_targets",
        "combo_chains",
        "combo_stages",
        "multi_victim_swings",
        "finisher_count",
        "push_sync_count",
        "last_combo_motion_index",
        "last_victims_hit",
        "pack_targets_remaining",
        "elapsed_seconds",
        "remaining_seconds",
        "final_state",
        "stop_reason",
        "start_position",
        "final_position",
        "config",
        "runner_cancel",
    )
    compact = {key: status[key] for key in keys if key in status}
    compact["transitions"] = [
        {
            key: transition[key]
            for key in ("state", "reason")
            if key in transition
        }
        for transition in status.get("transitions", [])
        if isinstance(transition, Mapping)
    ]
    compact["action_trace"] = [
        {
            "action": action.get("action"),
            "result": compact_semantic_result(action["result"]),
        }
        for action in status.get("action_trace", [])
        if isinstance(action, Mapping) and isinstance(action.get("result"), Mapping)
    ]
    return compact


def run_combo_scenario(
    session: LiveSession,
    character: str,
    state: dict[str, Any],
    monsters: list[dict[str, Any]],
    *,
    duration: int,
) -> dict[str, Any]:
    durable = max(
        monsters,
        key=lambda entity: (
            int(entity.get("race", 0) or 0),
            -int(entity.get("distance", 0) or 0),
        ),
    )
    approach = segmented_approach(session, character, durable)
    refreshed = session.request("metin_state", {"character": character})
    current = next(
        (entity for entity in visible_monsters(refreshed) if entity.get("vid") == durable.get("vid")),
        None,
    )
    if current is None:
        raise RequestFailed("selected combo target disappeared before primitive attack")
    primitive = session.request(
        "metin_attack",
        {"character": character, "target_vid": current["vid"]},
    )
    refreshed = session.request("metin_state", {"character": character})
    config = autohunt_config(
        refreshed,
        visible_monsters(refreshed),
        duration=duration,
        kills=1,
        loot=False,
        allowed_races=[int(durable["race"])],
    )
    started = session.request(
        "metin_autohunt_start",
        {"character": character, "config": config},
    )
    status = wait_for_job(session, character, started["job_id"], duration + 30)
    stopped = session.request("metin_stop", {"character": character})
    stages: list[int] = []
    motions: list[int] = []
    for action in status.get("action_trace", []):
        if not isinstance(action, Mapping) or action.get("action") != "attack_until":
            continue
        result = action.get("result")
        if not isinstance(result, Mapping):
            continue
        for transition in result.get("transitions", []):
            if not isinstance(transition, Mapping) or transition.get("reason") != "combo_stage_selected":
                continue
            details = transition.get("details")
            if not isinstance(details, Mapping):
                continue
            if isinstance(details.get("stage_index"), int):
                stages.append(details["stage_index"])
            if isinstance(details.get("motion_index"), int):
                motions.append(details["motion_index"])
    return {
        "approach_segments": [
            compact_semantic_result(segment) for segment in approach
        ],
        "primitive": compact_semantic_result(primitive),
        "autohunt": compact_autohunt_status(status),
        "combo_stage_sequence": stages,
        "combo_motion_sequence": motions,
        "stop": compact_semantic_result(stopped),
    }


def run_autohunt_scenario(
    session: LiveSession,
    character: str,
    state: dict[str, Any],
    monsters: list[dict[str, Any]],
    *,
    duration: int,
    kills: int,
) -> dict[str, Any]:
    in_area_races = [
        int(entity["race"])
        for entity in monsters
        if isinstance(entity.get("race"), int)
        and not isinstance(entity.get("race"), bool)
        and isinstance(entity.get("distance"), (int, float))
        and not isinstance(entity.get("distance"), bool)
        and float(entity["distance"]) <= 5000
    ]
    if not in_area_races:
        raise RequestFailed("no monsters are within the configured AutoHunt radius")
    routine_visible_race = min(in_area_races)
    config = autohunt_config(
        state,
        monsters,
        duration=duration,
        kills=kills,
        loot=True,
        allowed_races=[routine_visible_race],
    )
    started = session.request(
        "metin_autohunt_start",
        {"character": character, "config": config},
    )
    status = wait_for_job(session, character, started["job_id"], duration + 30)
    final_state = session.request("metin_state", {"character": character})
    return {
        "status": compact_autohunt_status(status),
        "final_player": final_state.get("player"),
    }


def run_revival_scenario(
    session: LiveSession,
    character: str,
    state: dict[str, Any],
    monsters: list[dict[str, Any]],
    *,
    duration: int,
) -> dict[str, Any]:
    """Enter the strongest in-area hostile pack, observe death, then restart."""
    in_area = [
        entity
        for entity in monsters
        if isinstance(entity.get("distance"), (int, float))
        and not isinstance(entity.get("distance"), bool)
        and float(entity["distance"]) <= 5000
    ]
    dangerous = max(
        in_area,
        key=lambda entity: (
            int(entity.get("race", 0) or 0),
            -float(entity.get("distance", 0) or 0),
        ),
    )
    approach = segmented_approach(session, character, dangerous)
    contact_state = session.request("metin_state", {"character": character})
    contact = next(
        (
            entity
            for entity in visible_monsters(contact_state)
            if entity.get("vid") == dangerous.get("vid")
        ),
        None,
    )
    if contact is None:
        raise RequestFailed("hostile contact target disappeared before provocation")
    provoked = session.request(
        "metin_attack",
        {"character": character, "target_vid": contact["vid"]},
    )
    stopped = session.request("metin_stop", {"character": character})
    deadline = time.monotonic() + duration
    observations = 0
    dead_state = session.request("metin_state", {"character": character})
    while time.monotonic() < deadline and not dead_state.get("player", {}).get("dead"):
        observations += 1
        if observations % 5 == 0:
            session.request("metin_stop", {"character": character})
        time.sleep(1)
        dead_state = session.request("metin_state", {"character": character})
    if not dead_state.get("player", {}).get("dead"):
        return {
            "approach_segments": [
                compact_semantic_result(segment) for segment in approach
            ],
            "provocation": compact_semantic_result(provoked),
            "stop": compact_semantic_result(stopped),
            "death_observations": observations,
            "dead_observed": False,
            "reason": "fixture_survived_bounded_hostile_contact",
        }
    # The game rejects restart-here while the death-event countdown is above
    # 170 seconds; a new death event starts at 180.
    time.sleep(11)
    revived = session.request("metin_revive", {"character": character})
    alive_state = session.request("metin_state", {"character": character})
    usable = session.request("metin_stop", {"character": character})
    return {
        "approach_segments": [
            compact_semantic_result(segment) for segment in approach
        ],
        "provocation": compact_semantic_result(provoked),
        "stop": compact_semantic_result(stopped),
        "death_observations": observations,
        "dead_observed": True,
        "dead_player": {
            key: dead_state.get("player", {}).get(key)
            for key in ("hp", "max_hp", "dead", "x", "y")
        },
        "revive": compact_semantic_result(revived),
        "alive_observed": not bool(alive_state.get("player", {}).get("dead")),
        "post_revival_player": {
            key: alive_state.get("player", {}).get(key)
            for key in ("hp", "max_hp", "dead", "x", "y")
        },
        "post_revival_stop": compact_semantic_result(usable),
    }


def run_soak_scenario(
    session: LiveSession,
    character: str,
    *,
    duration: int,
) -> dict[str, Any]:
    started = time.monotonic()
    reads = 0
    revisions: list[int] = []
    while time.monotonic() - started < duration:
        state = session.request("metin_state", {"character": character}, timeout=30)
        reads += 1
        sequence = state.get("sequence")
        if isinstance(sequence, int) and not isinstance(sequence, bool):
            revisions.append(sequence)
        time.sleep(min(5.0, max(0.0, duration - (time.monotonic() - started))))
    return {
        "duration_seconds": round(time.monotonic() - started, 3),
        "state_reads": reads,
        "first_revision": revisions[0] if revisions else None,
        "last_revision": revisions[-1] if revisions else None,
    }


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(description=__doc__)
    root.add_argument("--scenario", choices=("combo", "autohunt", "revival", "soak"), default="combo")
    root.add_argument("--profile", choices=("foot", "mounted"), default="foot")
    root.add_argument("--trace", default=f"client-live-combo-{int(time.time())}.jsonl")
    root.add_argument("--kills", type=int, default=5)
    root.add_argument("--duration", type=int, default=90)
    root.add_argument("--soak-seconds", type=int, default=300)
    root.add_argument("--runtime", choices=("podman", "docker"))
    root.add_argument("--credentials-file", type=pathlib.Path, default=DEFAULT_CREDENTIALS_PATH)
    root.add_argument("--fixture-file", type=pathlib.Path, default=DEFAULT_BENCHMARK_FIXTURE_PATH)
    root.add_argument("--no-provision", action="store_true")
    root.add_argument("--game-host")
    root.add_argument("--network")
    root.add_argument("--image")
    root.add_argument("--volume")
    root.add_argument("--project")
    return root


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    credentials = load_credentials(args.credentials_file)
    assert_fixture_identity(
        credentials,
        login=credentials.bot_login,
        character=credentials.bot_character,
    )
    runtime = resolve_container_runtime(args.runtime)
    resources = RuntimeResources.resolve(
        runtime,
        game_host=args.game_host,
        network=args.network,
        image=args.image,
        volume=args.volume,
        project=args.project,
    )
    redactor = SecretRedactor(credentials.bot_password, credentials.observer_password)
    fixture_profile = "mounted" if args.profile == "mounted" else "foot"
    run_id = f"combo-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}"
    marker = create_run_marker(run_id, credentials)
    lock = acquire_account_lock(run_id, credentials)
    try:
        fixture_path = prepare_benchmark_fixture(
            credentials, args.fixture_file, resources
        )
        if not args.no_provision:
            provisioning = provision_fixture(
                credentials,
                mounted_bot=args.profile == "mounted",
                runtime=runtime,
                database_container=resources.database_container,
            )
        else:
            provisioning = {
                "profile": fixture_profile,
                "databases": [],
                "skipped": True,
            }
    except BaseException:
        release_account_lock(run_id, credentials)
        raise
    session = LiveSession(run_id, resources, redactor=redactor)
    report: dict[str, Any] = {
        "run_id": run_id,
        "scenario": args.scenario,
        "fixture_profile": fixture_profile,
        "fixture_configuration": provisioning,
        "marker": str(marker),
        "lock": str(lock),
    }
    try:
        try:
            session.start(trace_name=args.trace, fixture_path=fixture_path)
            report["tools"] = validate_tool_surface(session.rpc("tools/list", {}, timeout=120))
            state = session.request("metin_state", {"character": credentials.bot_character})
            assert_fixture_world(state)
            state = recover_fixture_for_run(session, credentials.bot_character, state)
            if args.profile == "mounted":
                report["mount"] = session.request(
                    "metin_set_riding",
                    {"character": credentials.bot_character, "riding": True},
                )
                state = session.request("metin_state", {"character": credentials.bot_character})
            report["initial_player"] = {
                key: state.get("player", {}).get(key)
                for key in (
                    "race",
                    "empire",
                    "x",
                    "y",
                    "level",
                    "hp",
                    "max_hp",
                    "sp",
                    "dead",
                    "mount_vnum",
                )
            }
            state, monsters = wait_for_monsters(session, credentials.bot_character)
            report["visible_monsters"] = len(monsters)
            report["nearest_monsters"] = [
                {
                    "vid": entity.get("vid"),
                    "race": entity.get("race"),
                    "distance": entity.get("distance"),
                }
                for entity in monsters[:5]
            ]
            if args.scenario == "combo":
                report["result"] = run_combo_scenario(
                    session,
                    credentials.bot_character,
                    state,
                    monsters,
                    duration=args.duration,
                )
            elif args.scenario == "autohunt":
                report["result"] = run_autohunt_scenario(
                    session,
                    credentials.bot_character,
                    state,
                    monsters,
                    duration=args.duration,
                    kills=args.kills,
                )
            elif args.scenario == "revival":
                report["result"] = run_revival_scenario(
                    session,
                    credentials.bot_character,
                    state,
                    monsters,
                    duration=args.duration,
                )
            else:
                report["result"] = run_soak_scenario(
                    session,
                    credentials.bot_character,
                    duration=args.soak_seconds,
                )
        except RequestFailed as error:
            report["error"] = redactor.text(str(error))
            report["preemption"] = classify_preemption(
                run_id,
                credentials,
                game_container=resources.game_container,
                runtime=runtime,
            )
            return_code = 2
        else:
            return_code = 0
        finally:
            report["shutdown"] = session.shutdown()
        preemption = classify_preemption(
            run_id,
            credentials,
            game_container=resources.game_container,
            runtime=runtime,
        )
        report["preemption"] = preemption
        report["trace_paths"] = {
            "client": f"volume://{resources.volume}/{args.trace}",
            "server": SERVER_TRACE_BASE,
        }
        print(json.dumps(redactor.value(report), indent=2, default=str))
        return return_code
    finally:
        release_account_lock(run_id, credentials)


if __name__ == "__main__":
    raise SystemExit(main())
