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
from navigation import (  # noqa: E402
    ArtifactNavigationProvider,
    NavigationError,
    NavigationPosition,
    RouteBounds,
)
from semantic_actions import (  # noqa: E402
    ActionError,
    LogicalGroundItem,
    ground_item_ownership_allows_pickup,
)

REPO_ROOT = pathlib.Path(__file__).parent.parent
PROJECT_ROOT = pathlib.Path(__file__).resolve().parents[3]
PRIVATE_FIXTURE_CONTAINER_PATH = "/run/m2agent-private/fixture.json"
PRIVATE_NAVIGATION_CONTAINER_PATH = "/run/m2agent-private/client-navigation.json"
DEFAULT_NAVIGATION_PATH = PROJECT_ROOT / ".agent-private" / "client-navigation.json"
RUNTIME_NAVIGATION_PATH = REPO_ROOT / ".agent-private" / "runtime-client-navigation.json"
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

def server_trace_size(
    resources: RuntimeResources,
    *,
    runner: Any = subprocess.run,
) -> int:
    result = runner(
        [
            resources.runtime,
            "exec",
            resources.game_container,
            "stat",
            "-c",
            "%s",
            SERVER_TRACE_BASE,
        ],
        capture_output=True,
        text=True,
        timeout=20,
    )
    if result.returncode != 0:
        return 0
    try:
        size = int(result.stdout.strip())
    except ValueError as error:
        raise RequestFailed("server trace size was not an integer") from error
    if size < 0:
        raise RequestFailed("server trace size was negative")
    return size


def export_trace_bundle(
    resources: RuntimeResources,
    *,
    client_trace_name: str,
    server_start_bytes: int,
    output_dir: pathlib.Path,
    runner: Any = subprocess.run,
) -> dict[str, Any]:
    if pathlib.Path(client_trace_name).name != client_trace_name:
        raise RequestFailed("client trace name must be a basename")
    destination = output_dir.expanduser().resolve()
    destination.mkdir(parents=True, exist_ok=True, mode=0o700)
    client_path = destination / client_trace_name
    server_full_path = destination / "server-full.jsonl"
    server_path = destination / "server-run.jsonl"
    report_path = destination / "comparison.json"
    client_copy = runner(
        [
            resources.runtime,
            "run",
            "--rm",
            "--user",
            "0:0",
            "-v",
            f"{resources.volume}:/spool:ro",
            "-v",
            f"{destination}:/export",
            "--entrypoint",
            "cp",
            resources.image,
            f"/spool/{client_trace_name}",
            f"/export/{client_trace_name}",
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if client_copy.returncode != 0:
        raise RequestFailed("could not export the private client trace")
    server_copy = runner(
        [
            resources.runtime,
            "cp",
            f"{resources.game_container}:{SERVER_TRACE_BASE}",
            str(server_full_path),
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if server_copy.returncode != 0:
        raise RequestFailed("could not export the redacted server trace")
    server_data = server_full_path.read_bytes()
    server_trace_reset = server_start_bytes > len(server_data)
    server_path.write_bytes(
        b"" if server_trace_reset else server_data[server_start_bytes:]
    )
    server_full_path.unlink()
    if not server_path.stat().st_size:
        comparison = {
            "status": "blocked",
            "blockers": [
                "server_trace_truncated_or_reset"
                if server_trace_reset
                else "server_trace_did_not_advance"
            ],
        }
        report_path.write_text(
            json.dumps(comparison, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        return {
            "client": str(client_path),
            "server": str(server_path),
            "comparison": str(report_path),
            "status": "blocked",
            "blockers": comparison["blockers"],
        }
    compared = runner(
        [
            sys.executable,
            str(PROJECT_ROOT / "linux-port" / "compare-agent-traces.py"),
            "--client-trace",
            str(client_path),
            "--server-trace",
            str(server_path),
            "--output",
            str(report_path),
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    if compared.returncode not in {0, 3, 4} or not report_path.is_file():
        raise RequestFailed("redacted trace comparison failed to produce a report")
    comparison = json.loads(report_path.read_text(encoding="utf-8"))
    return {
        "client": str(client_path),
        "server": str(server_path),
        "comparison": str(report_path),
        "status": comparison.get("status"),
        "blockers": comparison.get("blockers", []),
    }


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
def prepare_private_navigation(
    navigation_path: pathlib.Path,
    resources: RuntimeResources,
    *,
    runner: Any = subprocess.run,
) -> pathlib.Path:
    source = navigation_path.resolve()
    if not source.is_file() or source.stat().st_mode & 0o777 != 0o600:
        raise RequestFailed("private navigation manifest must be an existing mode-0600 file")
    runtime_path = RUNTIME_NAVIGATION_PATH.resolve()
    runtime_path.parent.mkdir(parents=True, exist_ok=True)
    command = [
        resources.runtime,
        "run",
        "--rm",
        "--user",
        "0:0",
        "-v",
        f"{source.parent}:/source:ro",
        "-v",
        f"{runtime_path.parent}:/private",
        "--entrypoint",
        "sh",
        resources.image,
        "-ec",
        (
            'cp "/source/$1" "/private/$2" && '
            'chown 2001:2050 "/private/$2" && chmod 0600 "/private/$2"'
        ),
        "navigation-owner",
        source.name,
        runtime_path.name,
    ]
    try:
        result = runner(command, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as error:
        raise RequestFailed(
            f"private navigation ownership preparation failed: {type(error).__name__}"
        ) from error
    if result.returncode != 0:
        raise RequestFailed("private navigation ownership preparation failed")
    return runtime_path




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

    #: Environment keys a host runner may add on top of the frozen benchmark
    #: environment.  Only the private static-knowledge configuration is
    #: allowlisted; anything else is rejected before the container starts.
    ALLOWED_EXTRA_ENV = frozenset(
        {"M2_STATIC_KNOWLEDGE_PATH", "M2_STATIC_KNOWLEDGE_FINGERPRINT"}
    )

    def start(
        self,
        *,
        trace_name: str,
        fixture_path: pathlib.Path,
        navigation_path: pathlib.Path | None = None,
        extra_env: Mapping[str, str] | None = None,
    ) -> None:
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
        navigation = navigation_path.resolve() if navigation_path is not None else None
        if navigation is not None and (
            not navigation.is_file() or navigation.stat().st_mode & 0o777 != 0o600
        ):
            raise RequestFailed("private navigation manifest must be an existing mode-0600 file")
        environment = {
            "M2_AGENT_MODE": "benchmark-v1",
            "M2_AGENT_FIXTURE_FILE": PRIVATE_FIXTURE_CONTAINER_PATH,
            "M2_CLIENT_NAVIGATION_MANIFEST": (
                PRIVATE_NAVIGATION_CONTAINER_PATH if navigation is not None else ""
            ),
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
        if extra_env:
            unknown = sorted(set(extra_env) - self.ALLOWED_EXTRA_ENV)
            if unknown:
                raise RequestFailed(f"extra environment keys are not allowlisted: {', '.join(unknown)}")
            values = {}
            for key in sorted(extra_env):
                value = extra_env[key]
                if not isinstance(value, str) or not value or len(value) > 512:
                    raise RequestFailed(f"extra environment value is invalid: {key}")
                values[key] = value
            environment.update(values)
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
        if navigation is not None:
            command.extend(["-v", f"{navigation}:{PRIVATE_NAVIGATION_CONTAINER_PATH}:ro"])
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

    def request(
        self,
        tool: str,
        arguments: dict[str, Any],
        timeout: float = 120.0,
        *,
        allow_failure: bool = False,
    ) -> dict[str, Any]:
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
        if not value.get("ok", True) and not allow_failure:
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
    """Approach a visible target in bounded collision-planned segments.

    Each public move is still bounded to one route, while the semantic layer
    plans every segment against the private exact-client navigation artifact.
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
        travel = min(float(segment_distance), distance - contact_distance)
        unit_x = delta_x / distance
        unit_y = delta_y / distance
        moved = False
        attempted_destinations: set[tuple[int, int]] = set()
        for backoff in (0.0, 400.0, 800.0):
            candidate_travel = max(200.0, travel - backoff)
            for lateral in (0.0, 300.0, -300.0, 600.0, -600.0):
                destination = {
                    "x": round(int(player["x"]) + unit_x * candidate_travel - unit_y * lateral),
                    "y": round(int(player["y"]) + unit_y * candidate_travel + unit_x * lateral),
                }
                coordinates = (destination["x"], destination["y"])
                if coordinates in attempted_destinations:
                    continue
                attempted_destinations.add(coordinates)
                result = session.request(
                    "metin_move_to",
                    {"character": character, **destination},
                    allow_failure=True,
                )
                segments.append(result)
                if result.get("ok"):
                    moved = True
                    break
                if result.get("reason") not in {
                    "destination_blocked",
                    "no_route",
                    "route_budget_exceeded",
                    "search_budget_exceeded",
                }:
                    raise RequestFailed(
                        f"segmented collision-safe approach failed: {result.get('reason')}"
                    )
            if moved:
                break
        if not moved:
            raise RequestFailed("no collision-safe endpoint advanced the segmented approach")
    raise RequestFailed("segmented target approach exceeded its bounded step count")


def autohunt_config(
    state: Mapping[str, Any],
    monsters: list[Mapping[str, Any]],
    *,
    duration: int,
    kills: int,
    loot: bool,
    allowed_races: list[int] | None = None,
    level_appropriate: bool = False,
) -> dict[str, Any]:
    player = state["player"]
    races = allowed_races or sorted(
        {
            int(entity["race"])
            for entity in monsters
            if isinstance(entity.get("race"), int) and not isinstance(entity.get("race"), bool)
        }
    )
    target_policy: dict[str, Any] = {
        "allowed_races": races,
        "priority": "nearest",
        "max_target_distance": 7000 if level_appropriate else 5000,
    }
    if level_appropriate:
        target_policy.update(
            {
                "max_level": int(player["level"]),
                "priority": "lowest_level",
                "max_target_distance": 7000,
            }
        )
    return {
        "area": {
            "type": "circle",
            "center": {"x": player["x"], "y": player["y"], "z": 0},
            "radius": 7000 if level_appropriate else 5000,
        },
        "target": target_policy,
        "loot": {
            "enabled": loot,
            "ownership_only": True,
            "max_detour_distance": 1500,
        },
        "duration_seconds": duration,
        "max_kills": kills,
        "stop_conditions": {
            "max_target_failures": 12,
            "max_consecutive_action_errors": 6,
            "no_target_seconds": 30 if level_appropriate else 12,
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
    "route_ids",
    "replans",
    "searched_cells",
    "navigation_fingerprint",
    "navigation_generation",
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
        "visible_eligible_drops",
        "pickup_attempts",
        "pickup_successes",
        "skipped_unowned_items",
        "skipped_unreachable_items",
        "stale_disappeared_items",
        "inventory_pressure_skips",
        "skipped_unreachable_targets",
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


def planned_movement_legs(
    navigation_path: pathlib.Path,
    state: Mapping[str, Any],
    destination: tuple[int, int],
    *,
    max_leg_distance: int = 2400,
) -> tuple[list[tuple[int, int]], dict[str, Any]]:
    provider = ArtifactNavigationProvider.from_path(navigation_path)
    try:
        navigation_map = provider.resolve_map(state)
        player = state["player"]
        start = NavigationPosition(int(player["x"]), int(player["y"]), int(player.get("z", 0)))
        route = navigation_map.plan(
            start,
            NavigationPosition(destination[0], destination[1], start.z),
            RouteBounds(max_route_distance=15_000),
        )
    except (KeyError, TypeError, ValueError, NavigationError) as error:
        reason = getattr(error, "code", "navigation_invalid")
        raise RequestFailed(f"cannot prepare collision-safe checkpoint route: {reason}") from error

    legs: list[tuple[int, int]] = []
    current = start
    for waypoint in route.waypoints:
        distance = math.hypot(waypoint.x - current.x, waypoint.y - current.y)
        parts = max(1, math.ceil(distance / max_leg_distance))
        for part in range(1, parts + 1):
            fraction = part / parts
            legs.append(
                (
                    round(current.x + (waypoint.x - current.x) * fraction),
                    round(current.y + (waypoint.y - current.y) * fraction),
                )
            )
        current = waypoint
    return legs, {
        "route_id": route.route_id,
        "direct_distance": route.direct_distance,
        "planned_distance": route.planned_distance,
        "searched_cells": route.searched_cells,
        "waypoint_count": len(route.waypoints),
        "leg_count": len(legs),
        "navigation_fingerprint": route.navigation_fingerprint[:16],
        "navigation_generation": route.navigation_generation[:16],
    }


def run_movement_scenario(
    session: LiveSession,
    character: str,
    scenario: str,
    *,
    navigation_path: pathlib.Path = DEFAULT_NAVIGATION_PATH,
) -> dict[str, Any]:
    destinations = {
        "movement-barrier": (955500, 253100),
        "movement-bridge": (955400, 253000),
        "movement-open": (957600, 255200),
    }
    destination = destinations[scenario]
    before = session.request("metin_state", {"character": character})
    route_diagnostics = None
    if scenario == "movement-bridge":
        legs, route_diagnostics = planned_movement_legs(
            navigation_path,
            before,
            destination,
        )
    else:
        legs = [destination]
    movements = []
    for x, y in legs:
        result = session.request(
            "metin_move_to",
            {"character": character, "x": x, "y": y},
            allow_failure=scenario == "movement-barrier",
        )
        movements.append(result)
        if scenario != "movement-barrier" and not result.get("ok"):
            raise RequestFailed(
                f"collision-safe movement leg failed: {result.get('reason')}"
            )
    movement = movements[-1]
    stopped = session.request("metin_stop", {"character": character})
    after = session.request("metin_state", {"character": character})
    final_player = after.get("player", {})
    if scenario == "movement-barrier":
        if movement.get("ok") or movement.get("reason") != "destination_blocked":
            raise RequestFailed(
                "recorded barrier destination did not fail closed as blocked: "
                f"ok={movement.get('ok')!r} reason={movement.get('reason')!r}"
            )
    else:
        distance = math.hypot(
            int(final_player.get("x", 0)) - destination[0],
            int(final_player.get("y", 0)) - destination[1],
        )
        if not movement.get("ok") or distance > 100:
            raise RequestFailed("collision-safe movement did not reach its destination")
    return {
        "scenario": scenario,
        "destination": {"x": destination[0], "y": destination[1]},
        "initial_position": {
            "x": before.get("player", {}).get("x"),
            "y": before.get("player", {}).get("y"),
        },
        "route": route_diagnostics,
        "movement_legs": [
            compact_semantic_result(result) for result in movements
        ],
        "movement": compact_semantic_result(movement),
        "stop": compact_semantic_result(stopped),
        "final_position": {"x": final_player.get("x"), "y": final_player.get("y")},
    }


def _level_appropriate_targets(state: Mapping[str, Any]) -> list[dict[str, Any]]:
    player_level = state.get("player", {}).get("level")
    if isinstance(player_level, bool) or not isinstance(player_level, int):
        return []
    candidates = [
        entity
        for entity in visible_monsters(state)
        # Server mob_proto: Wild Dog/Hungry Wild Dog are level 1;
        # Wolf/Hungry Wolf are level 3. All are below the level-10 fixture.
        if entity.get("race") in {101, 102, 171, 172}
        and isinstance(entity.get("level"), int)
        and not isinstance(entity.get("level"), bool)
        and int(entity["level"]) <= player_level
        and isinstance(entity.get("distance"), (int, float))
        and not isinstance(entity.get("distance"), bool)
        and float(entity["distance"]) <= 7000
    ]
    candidates.sort(
        key=lambda entity: (
            int(entity["level"]),
            int(entity["race"]),
            float(entity.get("distance", 10**9)),
            int(entity.get("vid", 10**9)),
        )
    )
    return candidates


def _inventory_counts(state: Mapping[str, Any]) -> dict[int, int]:
    result: dict[int, int] = {}
    for item in state.get("inventory", []):
        if not isinstance(item, Mapping):
            continue
        vnum, count = item.get("vnum"), item.get("count")
        if isinstance(vnum, int) and isinstance(count, int):
            result[vnum] = result.get(vnum, 0) + count
    return result

def _owned_ground_items(state: Mapping[str, Any]) -> list[LogicalGroundItem]:
    player_name = str(state.get("player", {}).get("name", ""))
    owned: list[LogicalGroundItem] = []
    for value in state.get("ground_items", []):
        try:
            item = LogicalGroundItem.from_value(value)
        except ActionError:
            continue
        if ground_item_ownership_allows_pickup(item, player_name):
            owned.append(item)
    return owned


def wait_for_pack_job(
    session: LiveSession,
    character: str,
    job_id: str,
    timeout: float,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    deadline = time.monotonic() + timeout
    samples: list[dict[str, Any]] = []
    status: dict[str, Any] = {"active": True}
    while time.monotonic() < deadline:
        time.sleep(1)
        state = session.request("metin_state", {"character": character})
        status = session.request(
            "metin_autohunt_status",
            {"character": character, "job_id": job_id},
        )
        sample = {
            "state": status.get("state"),
            "kills": status.get("kills"),
            "pickups": status.get("pickup_successes"),
            "visible_monsters": len(visible_monsters(state)),
            "owned_ground_items": len(_owned_ground_items(state)),
            "inventory": _inventory_counts(state),
            "gold": state.get("player", {}).get("gold"),
        }
        signature = {
            key: value for key, value in sample.items() if key != "visible_monsters"
        }
        prior_signature = (
            {
                key: value
                for key, value in samples[-1].items()
                if key != "visible_monsters"
            }
            if samples
            else None
        )
        if signature != prior_signature:
            samples.append(sample)
        if not status.get("active", True):
            return status, samples
    cancelled = session.request(
        "metin_autohunt_cancel",
        {"character": character, "job_id": job_id},
    )
    status = session.request(
        "metin_autohunt_status",
        {"character": character, "job_id": job_id},
    )
    status["runner_cancel"] = cancelled
    return status, samples


def _inventory_delta(before: Mapping[int, int], after: Mapping[int, int]) -> dict[int, int]:
    return {
        vnum: after.get(vnum, 0) - before.get(vnum, 0)
        for vnum in sorted(set(before) | set(after))
        if after.get(vnum, 0) != before.get(vnum, 0)
    }


def _pickup_evidence(status: Mapping[str, Any]) -> list[str]:
    evidence: list[str] = []
    for entry in status.get("action_trace", []):
        if not isinstance(entry, Mapping) or entry.get("action") != "pickup":
            continue
        result = entry.get("result")
        if (
            isinstance(result, Mapping)
            and result.get("ok")
            and isinstance(result.get("evidence"), str)
        ):
            evidence.append(result["evidence"])
    return evidence


def _assert_pack_pickup_outcome(
    status: Mapping[str, Any],
    before_state: Mapping[str, Any],
    after_state: Mapping[str, Any],
) -> dict[str, Any]:
    before_inventory = _inventory_counts(before_state)
    after_inventory = _inventory_counts(after_state)
    inventory_delta = _inventory_delta(before_inventory, after_inventory)
    before_gold = before_state.get("player", {}).get("gold")
    after_gold = after_state.get("player", {}).get("gold")
    gold_delta = (
        after_gold - before_gold
        if isinstance(before_gold, int) and isinstance(after_gold, int)
        else None
    )
    before_handles = {
        (item.vid, item.generation) for item in _owned_ground_items(before_state)
    }
    uncollected = [
        item.as_dict()
        for item in _owned_ground_items(after_state)
        if (item.vid, item.generation) not in before_handles
    ]
    pickup_successes = int(status.get("pickup_successes", 0))
    pickup_attempts = int(status.get("pickup_attempts", 0))
    evidence = _pickup_evidence(status)
    if status.get("final_state") != "completed":
        raise RequestFailed(
            "pack AutoHunt did not complete: "
            f"state={status.get('final_state')}, reason={status.get('stop_reason')}"
        )
    if int(status.get("pack_targets_remaining", 0)) != 0:
        raise RequestFailed("pack AutoHunt stopped before clearing its selected pack")
    if uncollected:
        raise RequestFailed(
            "pack left newly published owned loot on the ground: "
            f"{[(item['vid'], item['vnum'], item['count']) for item in uncollected]}"
        )
    if pickup_attempts != pickup_successes:
        raise RequestFailed(
            "pack pickup dispatch did not complete deterministically: "
            f"attempts={pickup_attempts}, successes={pickup_successes}, "
            f"unreachable={status.get('skipped_unreachable_items')}"
        )
    positive_inventory_delta = any(delta > 0 for delta in inventory_delta.values())
    if (
        pickup_successes
        and not positive_inventory_delta
        and not (isinstance(gold_delta, int) and gold_delta > 0)
    ):
        raise RequestFailed(
            "pack reported pickup success without inventory or Yang increase"
        )
    outcome = "picked" if pickup_successes else "no_drop"
    return {
        "outcome": outcome,
        "inventory_delta": inventory_delta,
        "gold_delta": gold_delta,
        "pickup_evidence": evidence,
        "owned_ground_items_remaining": uncollected,
    }




def run_pickup_scenario(
    session: LiveSession,
    character: str,
    *,
    max_kills: int,
    duration: int,
) -> dict[str, Any]:
    started_at = time.monotonic()
    deadline = started_at + duration
    packs: list[dict[str, Any]] = []
    total_kills = 0
    total_pickups = 0
    while total_kills < max_kills:
        remaining = deadline - time.monotonic()
        if remaining < 1:
            raise RequestFailed(
                f"persistent pickup probe expired after {total_kills} kills"
            )
        before_state = session.request("metin_state", {"character": character})
        eligible = _level_appropriate_targets(before_state)
        if not eligible:
            time.sleep(min(1.0, remaining))
            continue
        config = autohunt_config(
            before_state,
            visible_monsters(before_state),
            duration=max(1, min(120, int(remaining))),
            kills=1,
            loot=True,
            allowed_races=[101, 102, 171, 172],
            level_appropriate=True,
        )
        config["finish"]["return_to_anchor"] = False
        started = session.request(
            "metin_autohunt_start",
            {"character": character, "config": config},
        )
        status, samples = wait_for_pack_job(
            session,
            character,
            started["job_id"],
            min(remaining, config["duration_seconds"] + 30),
        )
        after_state = session.request("metin_state", {"character": character})
        outcome = _assert_pack_pickup_outcome(status, before_state, after_state)
        pack_kills = int(status.get("kills", 0))
        if pack_kills < 1:
            raise RequestFailed("pack AutoHunt completed without killing a target")
        total_kills += pack_kills
        total_pickups += int(status.get("pickup_successes", 0))
        packs.append(
            {
                "pack": len(packs) + 1,
                "status": compact_autohunt_status(status),
                "observations": samples,
                **outcome,
            }
        )
    final_state = session.request("metin_state", {"character": character})
    return {
        "mode": "persistent_pack_probe",
        "requested_minimum_kills": max_kills,
        "kills": total_kills,
        "pickup_successes": total_pickups,
        "packs": packs,
        "final_player": final_state.get("player", {}),
        "final_owned_ground_items": [
            item.as_dict() for item in _owned_ground_items(final_state)
        ],
        "elapsed_seconds": round(time.monotonic() - started_at, 3),
    }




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
    eligible = _level_appropriate_targets(state)
    if not eligible:
        raise RequestFailed("no deterministic low-level target is within 7000 units")
    eligible_races = [101, 102, 171, 172]
    config = autohunt_config(
        state,
        monsters,
        duration=duration,
        kills=kills,
        loot=True,
        allowed_races=eligible_races,
        level_appropriate=True,
    )
    started = session.request(
        "metin_autohunt_start",
        {"character": character, "config": config},
    )
    status = wait_for_job(session, character, started["job_id"], duration + 30)
    final_state = session.request("metin_state", {"character": character})
    final_player = final_state.get("player", {})
    anchor = config["area"]["center"]
    anchor_distance = math.hypot(
        int(final_player.get("x", 0)) - int(anchor["x"]),
        int(final_player.get("y", 0)) - int(anchor["y"]),
    )
    if status.get("final_state") != "completed":
        failed_actions = [
            entry.get("result")
            for entry in status.get("action_trace", [])
            if isinstance(entry, Mapping)
            and isinstance(entry.get("result"), Mapping)
            and not entry["result"].get("ok")
        ]
        raise RequestFailed(
            "automatic pickup scenario did not reach a bounded completion: "
            f"state={status.get('final_state')}, reason={status.get('stop_reason')}, "
            f"kills={status.get('kills')}, pickups={status.get('pickup_successes')}, "
            f"anchor_distance={anchor_distance:.3f}, "
            f"last_action_error={failed_actions[-1] if failed_actions else None}"
        )
    if int(status.get("pickup_successes", 0)) < 1:
        raise RequestFailed("automatic pickup scenario completed without a verified pickup")
    if anchor_distance > 120:
        raise RequestFailed(
            "automatic pickup scenario did not return to its collision-safe anchor: "
            f"anchor_distance={anchor_distance:.3f}"
        )
    return {
        "setup_approach": [],
        "status": compact_autohunt_status(status),
        "anchor": anchor,
        "anchor_distance": round(anchor_distance, 3),
        "final_player": final_player,
    }


def run_combat_return_scenario(
    session: LiveSession,
    character: str,
    state: dict[str, Any],
    monsters: list[dict[str, Any]],
    *,
    duration: int,
) -> dict[str, Any]:
    eligible = _level_appropriate_targets(state)
    if not eligible:
        raise RequestFailed("no level-appropriate target is available for combat-return movement")
    approach = segmented_approach(
        session,
        character,
        eligible[0],
        contact_distance=2000,
    )
    state = session.request("metin_state", {"character": character})
    monsters = visible_monsters(state)
    eligible = _level_appropriate_targets(state)
    if not eligible:
        raise RequestFailed("no level-appropriate target remained after collision-safe setup")
    config = autohunt_config(
        state,
        monsters,
        duration=duration,
        kills=1,
        loot=False,
        allowed_races=sorted({int(entity["race"]) for entity in eligible}),
        level_appropriate=True,
    )
    started = session.request(
        "metin_autohunt_start",
        {"character": character, "config": config},
    )
    status = wait_for_job(session, character, started["job_id"], duration + 30)
    final_state = session.request("metin_state", {"character": character})
    final_player = final_state.get("player", {})
    anchor = config["area"]["center"]
    anchor_distance = math.hypot(
        int(final_player.get("x", 0)) - int(anchor["x"]),
        int(final_player.get("y", 0)) - int(anchor["y"]),
    )
    if status.get("final_state") != "completed" or status.get("kills") != 1:
        raise RequestFailed("combat-return scenario did not complete one bounded kill")
    if anchor_distance > 120:
        raise RequestFailed("combat-return scenario did not return to its collision-safe anchor")
    return {
        "setup_approach": [compact_semantic_result(segment) for segment in approach],
        "status": compact_autohunt_status(status),
        "anchor": anchor,
        "anchor_distance": round(anchor_distance, 3),
        "final_player": final_player,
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
    root.add_argument(
        "--scenario",
        choices=(
            "combo",
            "autohunt",
            "pickup",
            "movement-barrier",
            "movement-bridge",
            "movement-open",
            "movement-combat-return",
            "revival",
            "soak",
        ),
        default="combo",
    )
    root.add_argument(
        "--profile",
        choices=("foot", "mounted", "movement", "pickup"),
        default="foot",
    )
    root.add_argument("--trace", default=f"client-live-combo-{int(time.time())}.jsonl")
    root.add_argument(
        "--trace-bundle",
        type=pathlib.Path,
        help="export the run-scoped redacted trace lanes and compare them",
    )
    root.add_argument("--kills", type=int, default=5)
    root.add_argument("--duration", type=int, default=90)
    root.add_argument("--soak-seconds", type=int, default=300)
    root.add_argument(
        "--observer-hold-seconds",
        type=float,
        default=0,
        help="hold the connected character before and after a graphical checkpoint",
    )
    root.add_argument("--runtime", choices=("podman", "docker"))
    root.add_argument("--credentials-file", type=pathlib.Path, default=DEFAULT_CREDENTIALS_PATH)
    root.add_argument("--fixture-file", type=pathlib.Path, default=DEFAULT_BENCHMARK_FIXTURE_PATH)
    root.add_argument(
        "--navigation-manifest",
        type=pathlib.Path,
        default=DEFAULT_NAVIGATION_PATH,
    )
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
    fixture_profile = args.profile
    run_id = f"combo-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}"
    marker = create_run_marker(run_id, credentials)
    lock = acquire_account_lock(run_id, credentials)
    try:
        fixture_path = prepare_benchmark_fixture(
            credentials, args.fixture_file, resources
        )
        navigation_path = prepare_private_navigation(args.navigation_manifest, resources)
        if not args.no_provision:
            provisioning = provision_fixture(
                credentials,
                profile=args.profile,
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
    server_start_bytes = (
        server_trace_size(resources) if args.trace_bundle is not None else 0
    )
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
            session.start(
                trace_name=args.trace,
                fixture_path=fixture_path,
                navigation_path=navigation_path,
            )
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
            movement_only = {
                "movement-barrier",
                "movement-bridge",
                "movement-open",
            }
            if args.scenario in movement_only:
                monsters = []
                report["visible_monsters"] = None
                report["nearest_monsters"] = []
            else:
                state, monsters = wait_for_monsters(session, credentials.bot_character)
                report["visible_monsters"] = len(monsters)
                report["nearest_monsters"] = [
                    {
                        "x": entity.get("x"),
                        "y": entity.get("y"),
                        "vid": entity.get("vid"),
                        "race": entity.get("race"),
                        "name": entity.get("name"),
                        "level": entity.get("level"),
                        "distance": entity.get("distance"),
                    }
                    for entity in monsters[:5]
                ]
            if args.observer_hold_seconds < 0:
                raise RequestFailed("observer hold must be non-negative")
            if args.observer_hold_seconds:
                time.sleep(args.observer_hold_seconds)
            if args.scenario in movement_only:
                report["result"] = run_movement_scenario(
                    session,
                    credentials.bot_character,
                    args.scenario,
                    navigation_path=args.navigation_manifest,
                )
            elif args.scenario == "movement-combat-return":
                report["result"] = run_combat_return_scenario(
                    session,
                    credentials.bot_character,
                    state,
                    monsters,
                    duration=args.duration,
                )
            elif args.scenario == "pickup":
                report["result"] = run_pickup_scenario(
                    session,
                    credentials.bot_character,
                    max_kills=args.kills,
                    duration=args.duration,
                )
            elif args.scenario == "combo":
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
            if args.observer_hold_seconds:
                time.sleep(args.observer_hold_seconds)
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
        if args.trace_bundle is not None:
            try:
                report["trace_bundle"] = export_trace_bundle(
                    resources,
                    client_trace_name=args.trace,
                    server_start_bytes=server_start_bytes,
                    output_dir=args.trace_bundle,
                )
            except RequestFailed as error:
                report["trace_bundle"] = {
                    "status": "invalid",
                    "error": redactor.text(str(error)),
                }
                return_code = 2
        print(json.dumps(redactor.value(report), indent=2, default=str))
        return return_code
    finally:
        release_account_lock(run_id, credentials)


if __name__ == "__main__":
    raise SystemExit(main())
