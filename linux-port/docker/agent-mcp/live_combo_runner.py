#!/usr/bin/env python3
"""Isolated live combo-protocol runner (host side).

The runner:

1. loads the private fixture credentials and asserts the dedicated identity;
2. creates a run marker and exclusively locks the fixture account;
3. starts the agent-mcp container against the running game stack with the
   fixture runtime environment (including runtime-configured attack CRC and a
   fresh client trace lane);
4. drives the JSON-RPC MCP session: create -> login as the dedicated bot ->
   state -> bounded held-combo attack / AutoHunt / soak -> stop -> close;
5. classifies an unexpected session drop as ``duplicate_login_session_preempted``
   via the game-core syslog when the run's own entergame count is exceeded;
6. reports machine evidence from the client and server trace lanes.
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import re
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2]))
from container_runtime import resolve_container_runtime  # noqa: E402
from fixture_guard import (  # noqa: E402
    FixtureCredentials,
    acquire_account_lock,
    assert_fixture_identity,
    assert_fixture_world,
    classify_preemption,
    create_run_marker,
    load_credentials,
    release_account_lock,
)

REPO_ROOT = pathlib.Path(__file__).parent.parent
GAME_CONTAINER = "metin2-game"
NETWORK = "metin2_agent-client"
AGENT_IMAGE = os.environ.get("M2_AGENT_IMAGE")
AGENT_VOLUME = "metin2_agent-spool"
SERVER_TRACE_BASE = "/opt/m2agent/server-fixture-combo.jsonl"
CRC_PROC = "0xe91da06b"
CRC_FILE = "0xd64fce26"


class RequestFailed(RuntimeError):
    pass


class LiveSession:
    def __init__(self, run_id: str, runtime: str):
        self.run_id = run_id
        self.runtime = runtime
        self.process: subprocess.Popen[str] | None = None
        self.next_id_seq = 1
        self.responses: list[dict] = []

    def start(self, *, trace_name: str, extra_env: dict[str, str] | None = None) -> None:
        environment = {
            "M2_GAME_HOST": "game",
            "M2_AUTH_PORT": "11000",
            "M2_GAME_PORT": "13000",
            "M2_AGENT_CLIENT_TRACE_FILE": f"/opt/m2agent/{trace_name}",
            "M2_AGENT_CLIENT_TRACE_MAX_EVENTS": "60000",
            "M2_AGENT_CLIENT_TRACE_MAX_BYTES": "16777216",
            "M2_ATTACK_CRC_PROC": CRC_PROC,
            "M2_ATTACK_CRC_FILE": CRC_FILE,
            "M2_MOTION_DATA_DIR": "/opt/metin2/share",
            "M2_SESSION_LOCK_DIR": "/opt/m2agent/sessions",
            "M2_RUN_ID": self.run_id,
        }
        if extra_env:
            environment.update(extra_env)
        command = [
            self.runtime,
            "run",
            "--rm",
            "-i",
            "--init",
            "--name",
            f"m2-combo-{self.run_id[:16]}",
            "--network",
            NETWORK,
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
            f"{AGENT_VOLUME}:/opt/m2agent",
            "-v",
            f"{pathlib.Path(__file__).parent}:/opt/m2agent-mcp:ro",
        ]
        for key, value in environment.items():
            command.extend(["-e", f"{key}={value}"])
        image = AGENT_IMAGE or (
            "localhost/metin2/agent-mcp:40250"
            if self.runtime == "podman"
            else "metin2/agent-mcp:40250"
        )
        command.extend(["--entrypoint", "python3", image, "/opt/m2agent-mcp/server.py", "--spool", "/opt/m2agent"])
        self.process = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        time.sleep(2)
        assert self.process.poll() is None, f"agent container exited early: {self._stderr_tail()}"

    def _stderr_tail(self) -> str:
        if self.process is None or self.process.stderr is None:
            return ""
        return self.process.stderr.read()[-300:]

    def request(self, tool: str, arguments: dict, timeout: float = 120.0) -> dict:
        if self.process is None or self.process.stdin is None or self.process.stdout is None:
            raise RequestFailed("session process is not running")
        payload = {
            "jsonrpc": "2.0",
            "id": self.next_id(),
            "method": "tools/call",
            "params": {"name": tool, "arguments": arguments},
        }
        self.process.stdin.write(json.dumps(payload) + "\n")
        self.process.stdin.flush()
        deadline = time.monotonic() + timeout
        line = ""
        while time.monotonic() < deadline:
            import select

            readable, _, _ = select.select([self.process.stdout], [], [], min(5.0, deadline - time.monotonic()))
            if not readable:
                continue
            line = self.process.stdout.readline()
            if line and not line.lstrip().startswith("{"):
                continue
            if line:
                break
        if not line:
            raise RequestFailed(f"no response for {tool} ({self._stderr_tail()})")
        try:
            response = json.loads(line)
        except json.JSONDecodeError as error:
            raise RequestFailed(f"malformed MCP response: {line[:200]}") from error
        self.responses.append(response)
        result = response.get("result") or {}
        if response.get("error"):
            raise RequestFailed(f"{tool} rpc error: {response['error']}")
        structured = result.get("structuredContent")
        if isinstance(structured, dict):
            if not structured.get("ok", True):
                raise RequestFailed(f"{tool} failed: {json.dumps(structured)[:400]}")
            return structured
        content = result.get("content") or []
        if content and isinstance(content[0], dict):
            try:
                value = json.loads(content[0].get("text", "{}"))
            except json.JSONDecodeError:
                value = {}
            if not value.get("ok", True):
                raise RequestFailed(f"{tool} failed: {json.dumps(value)[:400]}")
            return value
        raise RequestFailed(f"{tool} returned no usable content")

    def next_id(self) -> int:
        value = self.next_id_seq
        self.next_id_seq += 1
        return value

    def close(self) -> None:
        container_name = f"m2-combo-{self.run_id[:16]}"
        if self.process is not None:
            try:
                if self.process.stdin is not None:
                    self.process.stdin.close()
            except OSError:
                pass
            try:
                self.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                if self.process.poll() is None:
                    subprocess.run([self.runtime, "kill", container_name], capture_output=True, timeout=20)
                    try:
                        self.process.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        self.process.kill()
            self.process = None
        subprocess.run([self.runtime, "rm", "-f", container_name], capture_output=True, timeout=20)


def list_characters(session, credentials):
    create = session.request(
        "metin_client_create",
        {"login": credentials.bot_login, "password": credentials.bot_password},
    )
    names = [character.get("name") for character in create.get("characters", [])]
    if credentials.bot_character not in names:
        raise RequestFailed(
            f"fixture character {credentials.bot_character!r} missing from the account: {names!r}"
        )
    return names

def recover_fixture_for_run(session, credentials, state):
    """Use ordinary restart/potion actions so visual iteration needs no DB reset."""
    def refresh():
        return session.request(
            "metin_state",
            {"character": credentials.bot_character},
        )

    def revive_if_dead(current):
        if not current.get("player", {}).get("dead"):
            return current
        session.request(
            "metin_revive",
            {"character": credentials.bot_character},
        )
        time.sleep(0.5)
        return refresh()

    state = revive_if_dead(state)
    for _ in range(8):
        player = state.get("player", {})
        hp = player.get("hp")
        max_hp = player.get("max_hp")
        if not isinstance(hp, int) or not isinstance(max_hp, int) or hp * 100 >= max_hp * 80:
            break
        try:
            session.request(
                "metin_use_item",
                {"character": credentials.bot_character, "slot": 0},
            )
        except RequestFailed:
            state = revive_if_dead(refresh())
            if not state.get("player", {}).get("dead"):
                continue
            raise
        time.sleep(0.1)
        state = revive_if_dead(refresh())
    return refresh()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trace", default=f"client-live-combo-{int(time.time())}.jsonl")
    parser.add_argument("--kills", type=int, default=3, help="AutoHunt kill bound for the combo run")
    parser.add_argument("--duration", type=int, default=45, help="AutoHunt duration seconds")
    parser.add_argument("--no-autohunt", action="store_true", help="only login, state, direct swing")
    parser.add_argument("--hold-kills", type=int, default=2, help="kill bound for the held-combo direct run")
    parser.add_argument("--mounted", action="store_true", help="mount the military-horse fixture before combat")
    parser.add_argument("--runtime", choices=("podman", "docker"))
    args = parser.parse_args()

    credentials = load_credentials()
    assert_fixture_identity(credentials, login=credentials.bot_login, character=credentials.bot_character)
    run_id = f"combo-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}"
    marker = create_run_marker(run_id, credentials)
    lock = acquire_account_lock(run_id, credentials)
    session = LiveSession(run_id, resolve_container_runtime(args.runtime))
    report: dict = {"run_id": run_id, "marker": str(marker), "lock": str(lock)}
    try:
        try:
            session.start(trace_name=args.trace)
            report["characters"] = list_characters(session, credentials)
            entered = session.request(
                "metin_login_with_character",
                {"character": credentials.bot_character},
            )
            report["entered"] = entered.get("character")
            state = {"player": entered.get("player")}
            assert_fixture_world(state)
            state = recover_fixture_for_run(session, credentials, state)
            if args.mounted:
                report["mounted"] = session.request(
                    "metin_set_riding",
                    {"character": credentials.bot_character, "riding": True},
                )
                state = session.request("metin_state", {"character": credentials.bot_character})
            report["initial_player"] = {
                key: state.get("player", {}).get(key)
                for key in ("name", "race", "empire", "x", "y", "level", "hp", "max_hp", "sp", "dead", "mount_vnum")
            }
            monsters = sorted(
                [
                    entity
                    for entity in state.get("entities", [])
                    if entity.get("kind") == "monster" and not entity.get("dead")
                ],
                key=lambda entity: entity.get("distance", 10**9),
            )
            for _ in range(6):
                report["visible_monsters"] = len(monsters)
                report["nearest_monsters"] = [
                    {"vid": entity.get("vid"), "race": entity.get("race"), "distance": entity.get("distance")}
                    for entity in monsters[:5]
                ]
                if monsters:
                    break
                time.sleep(3)
                state = session.request("metin_state", {"character": credentials.bot_character})
                monsters = sorted(
                    [
                        entity
                        for entity in state.get("entities", [])
                        if entity.get("kind") == "monster" and not entity.get("dead")
                    ],
                    key=lambda entity: entity.get("distance", 10**9),
                )
            if not monsters:
                raise RequestFailed("no monsters are visible to the fixture character")
            if args.no_autohunt:
                # Approach the nearest monster to contact range with normal
                # movement, then perform a held-combo run of attack swings.
                target_entity = monsters[0]
                session.request(
                    "metin_move_to",
                    {
                        "character": credentials.bot_character,
                        "x": target_entity["x"],
                        "y": target_entity["y"],
                    },
                )
                swings: list[dict] = []
                for attempt in range(args.hold_kills * 6):
                    state = session.request("metin_state", {"character": credentials.bot_character})
                    player_pos = state.get("player", {})
                    refreshed = next(
                        (
                            entity
                            for entity in state.get("entities", [])
                            if entity.get("vid") == target_entity["vid"] and not entity.get("dead")
                        ),
                        None,
                    )
                    if refreshed is None:
                        alive = [
                            entity
                            for entity in state.get("entities", [])
                            if entity.get("kind") == "monster" and not entity.get("dead")
                        ]
                        if not alive:
                            break
                        alive.sort(key=lambda entity: entity.get("distance", 10**9))
                        refreshed = alive[0]
                        target_entity = refreshed
                    try:
                        attack = session.request(
                            "metin_attack",
                            {"character": credentials.bot_character, "target_vid": refreshed["vid"]},
                        )
                    except RequestFailed as error:
                        if "out_of_range" not in str(error):
                            raise
                        session.request(
                            "metin_move_to",
                            {
                                "character": credentials.bot_character,
                                "x": refreshed["x"],
                                "y": refreshed["y"],
                            },
                        )
                        continue
                    swings.append(attack)
                    if attack.get("evidence") == "target_dead":
                        break
                report["direct_attack"] = swings
                report["direct_attack_count"] = len(swings)
                state = session.request("metin_state", {"character": credentials.bot_character})
                report["after_player"] = {
                    "x": state.get("player", {}).get("x"),
                    "y": state.get("player", {}).get("y"),
                    "hp": state.get("player", {}).get("hp"),
                    "dead": state.get("player", {}).get("dead"),
                }
            else:
                allowed_races = sorted(
                    {entity.get("race") for entity in state.get("entities", []) if entity.get("kind") == "monster"}
                )
                start = session.request(
                    "metin_autohunt_start",
                    {
                        "character": credentials.bot_character,
                        "config": {
                            "area": {
                                "type": "circle",
                                "center": {"x": state["player"]["x"], "y": state["player"]["y"], "z": 0},
                                "radius": 5000,
                            },
                            "target": {"allowed_races": allowed_races, "priority": "nearest", "max_target_distance": 5000},
                            "loot": {"enabled": False},
                            "duration_seconds": args.duration,
                            "max_kills": args.kills,
                            "stop_conditions": {
                                "max_target_failures": 12,
                                "max_consecutive_action_errors": 6,
                                "no_target_seconds": 12,
                                "hp_below_percent": 20,
                                "poll_seconds": 0.1,
                            },
                            "finish": {"send_stop": True, "return_to_anchor": True},
                        },
                    },
                )
                report["job_id"] = start.get("job_id")
                deadline = time.monotonic() + args.duration + 60
                status = {"active": True}
                while time.monotonic() < deadline:
                    time.sleep(10)
                    status = session.request(
                        "metin_autohunt_status",
                        {"character": credentials.bot_character, "job_id": report["job_id"]},
                    )
                    if not status.get("active", True):
                        time.sleep(0.25)
                        status = session.request(
                            "metin_autohunt_status",
                            {"character": credentials.bot_character, "job_id": report["job_id"]},
                        )
                        break
                report["autohunt"] = {
                    key: status.get(key)
                    for key in (
                        "state",
                        "reason",
                        "stop_reason",
                        "elapsed_seconds",
                        "selected_targets",
                        "attacks",
                        "kills",
                        "pickups",
                        "target_failures",
                        "action_errors",
                        "combo_chains",
                        "combo_stages",
                        "multi_victim_swings",
                        "finisher_count",
                        "push_sync_count",
                        "last_combo_motion_index",
                        "last_victims_hit",
                    )
                }
                report["autohunt"]["recent_transitions"] = status.get("transitions", [])[-12:]
                report["autohunt"]["recent_actions"] = status.get("action_trace", [])[-12:]
        except RequestFailed as error:
            report["error"] = str(error)
            report["preemption"] = classify_preemption(run_id, credentials)
            print(json.dumps(report, indent=2))
            return 2
        finally:
            if report.get("entered"):
                try:
                    report["closed"] = session.request("metin_client_close", {}, timeout=30).get("closed")
                except RequestFailed as error:
                    report["close_error"] = str(error)
            session.close()
        preemption = classify_preemption(run_id, credentials)
        report["preemption"] = preemption
        if preemption["status"] == "duplicate_login_proved":
            report["session"] = preemption["reason"]
        report["trace_paths"] = {
            "client": f"volume://{AGENT_VOLUME}/{args.trace}",
            "server": SERVER_TRACE_BASE,
        }
        print(json.dumps(report, indent=2, default=str))
        return 0
    finally:
        release_account_lock(run_id, credentials)


if __name__ == "__main__":
    raise SystemExit(main())
