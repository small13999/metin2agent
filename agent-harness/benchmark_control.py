#!/usr/bin/env python3
"""Control-plane tooling for the level-one to level-two benchmark.

The playing agent never calls this module. An external runner uses it to create a
fresh fixture, record timestamps and usage, and verify the durable result.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import math
import os
import re
import secrets
import shutil
import string
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

LINUX_PORT = Path(__file__).resolve().parents[1] / "linux-port"
if str(LINUX_PORT) not in sys.path:
    sys.path.insert(0, str(LINUX_PORT))
from container_runtime import resolve_container_runtime

SCHEMA_VERSION = 3
LEGACY_SCHEMA_VERSION = 2
BENCHMARK_ID = "level1_to_level2"
BENCHMARK_VERSION = 4
RUN_ID_RE = re.compile(r"^l2-\d{8}T\d{6}Z-[0-9a-f]{8}$")
EVENT_NAMES = {
    "fixture_created",
    "runner_started",
    "client_ready",
    "world_entered",
    "world_reentered",
    "level2_observed",
    "persistence_verified",
    "runner_finished",
    "fixture_discarded",
}
FAILURE_KINDS = (
    "timeout",
    "agent_error",
    "client_error",
    "server_error",
    "infrastructure_error",
    "verification_error",
    "policy_failure",
)
ROOT = Path(__file__).resolve().parents[1]
DEFAULT_RUNS_DIR = Path(__file__).resolve().parent / "runs"
BENCHMARK_MODEL_ROLE = "smol"
BENCHMARK_MODEL = "openai-codex/gpt-5.6-luna"
BENCHMARK_THINKING_EFFORT = "max"
BENCHMARK_CHANNEL = 1
BENCHMARK_EMPIRE = 3
BENCHMARK_EMPIRE_NAME = "Jinno"
BENCHMARK_MAP_INDEX = 41
BENCHMARK_SPAWN_X = 957300
BENCHMARK_SPAWN_Y = 255200
WORLD_PHASE = 5
HARNESS_CAPABILITIES = {
    "browser-ui": "ui",
    "browser-telemetry": "client-telemetry",
    "completion-mcp-primitives": "agent-mcp",
    "completion-mcp-composite": "agent-mcp",
    "omp-http-composite": "agent-mcp",
    "omp-mcp-primitives": "agent-mcp",
    "omp-mcp-composite": "agent-mcp",
    "protocol-bot": "protocol-bot",
}
HARNESS_ACTION_TRANSPORTS = {
    "browser-ui": "native-client-input",
    "browser-telemetry": "native-client-input",
    "completion-mcp-primitives": "client-protocol-unverified",
    "completion-mcp-composite": "client-protocol-unverified",
    "omp-http-composite": "server-direct-diagnostic",
    "omp-mcp-primitives": "client-protocol-unverified",
    "omp-mcp-composite": "client-protocol-unverified",
    "protocol-bot": "client-protocol-unverified",
}
def benchmark_contract(harness: str) -> dict[str, Any]:
    try:
        capability = HARNESS_CAPABILITIES[harness]
        action_transport = HARNESS_ACTION_TRANSPORTS[harness]
    except KeyError as error:
        raise ValueError(f"unsupported harness: {harness}") from error
    return {
        "artifact_contract": "benchmark-v4-explicit-observation",
        "harness": harness,
        "capability_tier": capability,
        "action_transport": action_transport,
        "strict_player_equivalent": False,
        "strict_blockers": [
            "live graphical observation is not current for every required capability",
            "exact reference-client comparison has not been run",
        ],
        "model_role": BENCHMARK_MODEL_ROLE,
        "model": BENCHMARK_MODEL,
        "thinking_effort": BENCHMARK_THINKING_EFFORT,
        "world": {
            "channel": BENCHMARK_CHANNEL,
            "empire": {"id": BENCHMARK_EMPIRE, "name": BENCHMARK_EMPIRE_NAME},
            "map_index": BENCHMARK_MAP_INDEX,
        },
    }




def utc_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def isoformat(value: dt.datetime | None = None) -> str:
    return (value or utc_now()).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def parse_time(value: str) -> dt.datetime:
    return dt.datetime.fromisoformat(value.replace("Z", "+00:00"))


def atomic_json(path: Path, value: dict[str, Any], mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(value, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


def append_event(run_dir: Path, name: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
    if name not in EVENT_NAMES:
        raise ValueError(f"unsupported event: {name}")
    event = {"at": isoformat(), "name": name, "data": data or {}}
    path = run_dir / "events.jsonl"
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(event, separators=(",", ":"), sort_keys=True) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    return event


def read_events(run_dir: Path) -> list[dict[str, Any]]:
    path = run_dir / "events.jsonl"
    if not path.exists():
        return []
    events = []
    with path.open(encoding="utf-8") as handle:
        for number, line in enumerate(handle, 1):
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError as error:
                raise ValueError(f"invalid event at {path}:{number}: {error}") from error
    return events


def first_event(events: list[dict[str, Any]], name: str) -> dict[str, Any] | None:
    return next((event for event in events if event.get("name") == name), None)

def record_milestone(run_dir: Path, name: str) -> dict[str, Any]:
    events = read_events(run_dir)
    if first_event(events, name) is not None:
        raise ValueError(f"milestone already recorded: {name}")
    prerequisite = {
        "runner_started": "fixture_created",
        "client_ready": "runner_started",
        "world_entered": "runner_started",
        "world_reentered": "level2_observed",
    }[name]
    if first_event(events, prerequisite) is None:
        raise ValueError(f"{name} requires {prerequisite}")
    return append_event(run_dir, name)

def normalize_client_observation(observed: Any, manifest: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(observed, dict) or observed.get("view_source") != "client_packets":
        raise ValueError("observed state must come from client_packets")
    phase = observed.get("phase")
    sequence = observed.get("sequence")
    generation = observed.get("map_generation")
    if isinstance(phase, bool) or not isinstance(phase, int) or phase != WORLD_PHASE:
        raise ValueError("observed client must be in the game world phase")
    if isinstance(sequence, bool) or not isinstance(sequence, int) or sequence < 1:
        raise ValueError("observed sequence must be a positive integer")
    if isinstance(generation, bool) or not isinstance(generation, int) or generation < 0:
        raise ValueError("observed map_generation must be a non-negative integer")

    player = observed.get("player")
    if not isinstance(player, dict):
        raise ValueError("observed state must contain a player object")
    expected_character = manifest["fixture"]["character"]
    if player.get("name") != expected_character:
        raise ValueError(f"observed player must be {expected_character}")
    level = player.get("level")
    if isinstance(level, bool) or not isinstance(level, int) or level < 2:
        raise ValueError("observed player level must be at least 2")
    for field in ("exp", "x", "y"):
        value = player.get(field)
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"observed player {field} must be an integer")

    identity = observed.get("map_identity")
    if not isinstance(identity, dict) or identity.get("source") != "client_map_resolver":
        raise ValueError("level-two observation requires a known client map resolver identity")
    map_index = identity.get("map_index")
    if isinstance(map_index, bool) or not isinstance(map_index, int) or map_index != BENCHMARK_MAP_INDEX:
        raise ValueError(f"observed map identity must be map {BENCHMARK_MAP_INDEX}")
    if identity.get("coordinate_source") != "exact_r40250_client_atlas":
        raise ValueError("map identity must identify exact client atlas coordinates")
    if identity.get("index_binding_source") != "runner_static_configuration":
        raise ValueError("map identity must identify the runner map-index binding")
    resolver_fingerprint = identity.get("resolver_fingerprint")
    if not isinstance(resolver_fingerprint, str) or not resolver_fingerprint.strip():
        raise ValueError("map identity resolver_fingerprint is required")

    provenance = observed.get("observation")
    if not isinstance(provenance, dict) or provenance.get("source") != "client_packets":
        raise ValueError("observation provenance must identify client_packets")
    instance_id = provenance.get("client_instance_id")
    if not isinstance(instance_id, str) or not instance_id.strip() or len(instance_id) > 128:
        raise ValueError("observation client_instance_id is required")
    if provenance.get("view_revision") != sequence or provenance.get("map_generation") != generation:
        raise ValueError("observation provenance revision does not match PlayerView")
    captured_at = provenance.get("captured_at")
    monotonic_ms = provenance.get("monotonic_ms")
    if not isinstance(captured_at, str):
        raise ValueError("observation captured_at is required")
    try:
        parse_time(captured_at)
    except (TypeError, ValueError) as error:
        raise ValueError("observation captured_at must be RFC3339") from error
    if isinstance(monotonic_ms, bool) or not isinstance(monotonic_ms, int) or monotonic_ms < 0:
        raise ValueError("observation monotonic_ms must be a non-negative integer")
    fingerprint = provenance.get("protocol_build_fingerprint")
    if fingerprint is not None and (not isinstance(fingerprint, str) or not fingerprint.strip()):
        raise ValueError("protocol_build_fingerprint must be null or a non-empty string")

    allowed = ("name", "level", "exp", "next_exp", "hp", "max_hp", "sp", "max_sp", "x", "y", "dead")
    state = {field: player[field] for field in allowed if field in player}
    return {
        "state": state,
        "map_identity": dict(identity),
        "provenance": dict(provenance),
        "phase": phase,
        "sequence": sequence,
        "map_generation": generation,
    }


def observe_level2(run_dir: Path, state_path: Path) -> dict[str, Any]:
    manifest = load_manifest(run_dir, mutable=True)
    events = read_events(run_dir)
    if first_event(events, "level2_observed") is not None:
        raise ValueError("milestone already recorded: level2_observed")
    if first_event(events, "world_entered") is None:
        raise ValueError("level2_observed requires world_entered")
    with state_path.open(encoding="utf-8") as handle:
        observed = json.load(handle)
    return append_event(run_dir, "level2_observed", normalize_client_observation(observed, manifest))


def validate_recorded_observation(event: Any, manifest: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(event, dict) or event.get("name") != "level2_observed":
        raise ValueError("a recorded level2_observed event is required")
    data = event.get("data")
    expected_fields = {"state", "map_identity", "provenance", "phase", "sequence", "map_generation"}
    if not isinstance(data, dict) or set(data) != expected_fields:
        raise ValueError("recorded observation data is malformed")
    reconstructed = {
        "view_source": "client_packets",
        "phase": data["phase"],
        "sequence": data["sequence"],
        "map_generation": data["map_generation"],
        "player": data["state"],
        "map_identity": data["map_identity"],
        "observation": data["provenance"],
    }
    normalized = normalize_client_observation(reconstructed, manifest)
    try:
        parse_time(event["at"])
    except (KeyError, TypeError, ValueError) as error:
        raise ValueError("recorded observation timestamp is invalid") from error
    if normalized != data:
        raise ValueError("recorded observation data is not canonical")
    return data


def generate_run_id() -> str:
    stamp = utc_now().strftime("%Y%m%dT%H%M%SZ")
    return f"l2-{stamp}-{secrets.token_hex(4)}"


def run_directory(runs_dir: Path, run_id: str) -> Path:
    if not RUN_ID_RE.fullmatch(run_id):
        raise ValueError(f"invalid run id: {run_id}")
    return runs_dir / run_id


def load_manifest(run_dir: Path, *, mutable: bool = False) -> dict[str, Any]:
    try:
        with (run_dir / "manifest.json").open(encoding="utf-8") as handle:
            manifest = json.load(handle)
    except FileNotFoundError as error:
        raise ValueError(f"unknown run: {run_dir.name}") from error
    schema = manifest.get("schema_version")
    if schema not in {LEGACY_SCHEMA_VERSION, SCHEMA_VERSION}:
        raise ValueError(f"unsupported manifest schema: {schema}")
    if mutable and schema != SCHEMA_VERSION:
        raise ValueError("legacy benchmark-v3 artifacts are read-only; create a benchmark-v4 episode")
    return manifest


def sql_string(value: str) -> str:
    return "'" + value.replace("\\", "\\\\").replace("'", "''") + "'"


class Database:
    def __init__(self, runtime: str | None = None, container: str = "metin2-db") -> None:
        self.runtime = resolve_container_runtime(runtime)
        self.container = os.environ.get("M2_BENCH_DB_CONTAINER", container)

    def execute(self, sql: str) -> str:
        command = [
            self.runtime,
            "exec",
            "-i",
            self.container,
            "sh",
            "-c",
            'exec mariadb --batch --raw --skip-column-names -uroot -p"$MARIADB_ROOT_PASSWORD"',
        ]
        process = subprocess.run(
            command,
            input=sql,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=30,
            check=False,
        )
        if process.returncode:
            message = process.stderr.strip() or process.stdout.strip() or "database command failed"
            raise RuntimeError(message)
        return process.stdout

    def state(self, login: str, character: str) -> dict[str, Any]:
        query = f"""
SELECT p.id, p.account_id, p.name, p.level, p.exp, p.playtime,
       p.map_index, p.x, p.y, p.hp, p.mp, p.last_play,
       (SELECT COUNT(*) FROM player.item i WHERE i.owner_id=p.id),
       (SELECT COUNT(*) FROM player.quest q WHERE q.dwPID=p.id),
       a.empire, pi.empire
FROM player.player p
JOIN account.account a ON a.id=p.account_id
JOIN player.player_index pi ON pi.id=a.id
WHERE a.login={sql_string(login)} AND p.name={sql_string(character)};
"""
        rows = [line.split("\t") for line in self.execute(query).splitlines() if line]
        if len(rows) != 1:
            raise RuntimeError(f"expected one benchmark character, found {len(rows)}")
        row = rows[0]
        integer_fields = (0, 1, 3, 4, 5, 6, 7, 8, 9, 10, 12, 13, 14, 15)
        for index in integer_fields:
            row[index] = int(row[index])
        return {
            "player_id": row[0],
            "account_id": row[1],
            "character": row[2],
            "level": row[3],
            "exp": row[4],
            "playtime_minutes": row[5],
            "map_index": row[6],
            "x": row[7],
            "y": row[8],
            "hp": row[9],
            "mp": row[10],
            "last_play": row[11],
            "item_count": row[12],
            "quest_state_count": row[13],
            "account_empire": row[14],
            "character_empire": row[15],
        }

    def rates(self) -> dict[str, int]:
        rows = [line.split("\t") for line in self.execute(
            "SELECT name, value FROM player.web_admin_rates ORDER BY name;"
        ).splitlines() if line]
        rates = {name: int(value) for name, value in rows}
        if set(rates) != {"drop", "exp", "yang"}:
            raise RuntimeError(f"unexpected server rates: {rates}")
        return rates

    def create_fixture(self, login: str, password: str, character: str) -> dict[str, Any]:
        login_sql = sql_string(login)
        password_sql = sql_string(password)
        character_sql = sql_string(character)
        existing = self.execute(
            f"""SELECT
  EXISTS(SELECT 1 FROM account.account WHERE login={login_sql}),
  EXISTS(SELECT 1 FROM player.player WHERE name={character_sql});
"""
        ).strip()
        if existing != "0\t0":
            raise RuntimeError("benchmark login or character already exists")
        sql = f"""
SET @login={login_sql};
SET @character={character_sql};
INSERT INTO account.account
    (login, password, social_id, email, create_time, status, empire, name_checked)
VALUES
    (@login, PASSWORD({password_sql}), '0000000', '', UTC_TIMESTAMP(), 'OK', {BENCHMARK_EMPIRE}, 1);
SET @account_id=LAST_INSERT_ID();
INSERT INTO player.player
    (account_id, name, job, voice, dir, x, y, z, map_index,
     exit_x, exit_y, exit_map_index, hp, mp, stamina, random_hp, random_sp,
     playtime, level, level_step, st, ht, dx, iq, exp, gold, stat_point,
     skill_point, quickslot, ip, part_main, part_base, part_hair, skill_group,
     skill_level, alignment, last_play)
VALUES
    (@account_id, @character, 2, 0, 0, {BENCHMARK_SPAWN_X}, {BENCHMARK_SPAWN_Y}, 0, {BENCHMARK_MAP_INDEX},
     {BENCHMARK_SPAWN_X}, {BENCHMARK_SPAWN_Y}, {BENCHMARK_MAP_INDEX}, 770, 300, 800, 0, 0,
     0, 1, 0, 5, 3, 3, 5, 0, 0, 0,
     0, UNHEX(REPEAT('00', 72)), '0.0.0.0', 0, 0, 0, 0,
     UNHEX(REPEAT('00', 1530)), 0, '0000-00-00 00:00:00');
SET @player_id=LAST_INSERT_ID();
INSERT INTO player.player_index (id, pid1, pid2, pid3, pid4, empire)
VALUES (@account_id, @player_id, 0, 0, 0, {BENCHMARK_EMPIRE});
INSERT INTO player.item (owner_id, window, pos, count, vnum, socket0) VALUES
    (@player_id, 'INVENTORY', 0, 10, 27001, 0),
    (@player_id, 'INVENTORY', 1, 1, 50188, 0),
    (@player_id, 'INVENTORY', 3, 10, 27051, 0),
    (@player_id, 'INVENTORY', 4, 10, 27052, 0),
    (@player_id, 'INVENTORY', 5, 5, 27053, 0),
    (@player_id, 'INVENTORY', 6, 5, 27054, 0),
    (@player_id, 'EQUIPMENT', 4, 1, 10, 1);
INSERT INTO player.quest (dwPID, szName, szState, lValue)
VALUES (@player_id, 'give_basic_weapon', 'basic_weapon', 1);
"""
        try:
            self.execute(sql)
            state = self.state(login, character)
            expected = {
                "level": 1,
                "exp": 0,
                "playtime_minutes": 0,
                "map_index": BENCHMARK_MAP_INDEX,
                "x": BENCHMARK_SPAWN_X,
                "y": BENCHMARK_SPAWN_Y,
                "item_count": 7,
                "quest_state_count": 1,
                "account_empire": BENCHMARK_EMPIRE,
                "character_empire": BENCHMARK_EMPIRE,
            }
            mismatches = {key: (expected[key], state[key]) for key in expected if state[key] != expected[key]}
            if mismatches:
                raise RuntimeError(f"fixture postcondition failed: {mismatches}")
            return state
        except BaseException:
            self.remove_fixture(login, character)
            raise

    def remove_fixture(self, login: str, character: str) -> None:
        if not re.fullmatch(r"m2b[0-9a-f]{8}", login) or not re.fullmatch(r"M2B[0-9A-F]{8}", character):
            raise ValueError("refusing to remove a non-benchmark identity")
        sql = f"""
SET @account_id=(SELECT id FROM account.account WHERE login={sql_string(login)} LIMIT 1);
SET @player_id=(SELECT id FROM player.player WHERE account_id=@account_id AND name={sql_string(character)} LIMIT 1);
DELETE FROM player.item WHERE owner_id=@player_id;
DELETE FROM player.quest WHERE dwPID=@player_id;
DELETE FROM player.affect WHERE dwPID=@player_id;
DELETE FROM player.player_index WHERE id=@account_id;
DELETE FROM player.player WHERE id=@player_id;
DELETE FROM account.account WHERE id=@account_id;
"""
        self.execute(sql)


def server_fingerprint(database: Database) -> dict[str, Any]:
    version_path = ROOT / "VERSION"
    version = version_path.read_text(encoding="utf-8").strip() if version_path.exists() else "unknown"
    relevant = []
    env_path = ROOT / "linux-port" / "docker" / ".env"
    allowed = {"M2_CHANNELS", "M2_MAX_LEVEL", "M2_TEST_SERVER"}
    if env_path.exists():
        for line in env_path.read_text(encoding="utf-8").splitlines():
            key, separator, value = line.partition("=")
            if separator and key in allowed:
                relevant.append(f"{key}={value}")
    rates = database.rates()
    relevant.extend(f"rate.{name}={value}" for name, value in rates.items())
    digest = hashlib.sha256("\n".join(sorted(relevant)).encode()).hexdigest()
    return {
        "suite_version": version,
        "configuration_sha256": digest,
        "rates_percent": rates,
    }


def create_episode(args: argparse.Namespace, database: Database) -> dict[str, Any]:
    run_id = args.run_id or generate_run_id()
    run_dir = run_directory(args.runs_dir, run_id)
    if run_dir.exists():
        raise ValueError(f"run already exists: {run_id}")
    suffix = secrets.token_hex(4)
    login = f"m2b{suffix}"
    character = f"M2B{suffix.upper()}"
    alphabet = string.ascii_letters + string.digits
    password = "".join(secrets.choice(alphabet) for _ in range(12))
    state = database.create_fixture(login, password, character)
    manifest = {
        "schema_version": SCHEMA_VERSION,
        "benchmark": {"id": BENCHMARK_ID, "version": BENCHMARK_VERSION},
        "run_id": run_id,
        "created_at": isoformat(),
        "run_kind": args.run_kind,
        "track": args.track,
        **benchmark_contract(args.harness),
        "timeout_seconds": args.timeout,
        "fixture": {
            "login": login,
            "character": character,
            "starting_state": state,
            "channel": BENCHMARK_CHANNEL,
            "empire": {"id": BENCHMARK_EMPIRE, "name": BENCHMARK_EMPIRE_NAME},
        },
        "server": server_fingerprint(database),
    }
    secrets_record = {"schema_version": SCHEMA_VERSION, "login": login, "password": password}
    try:
        atomic_json(run_dir / "manifest.json", manifest)
        atomic_json(run_dir / "secrets.json", secrets_record, mode=0o600)
        append_event(run_dir, "fixture_created")
    except BaseException:
        database.remove_fixture(login, character)
        shutil.rmtree(run_dir, ignore_errors=True)
        raise
    return {
        "run_id": run_id,
        "run_dir": str(run_dir),
        "character": character,
        "credentials_file": str(run_dir / "secrets.json"),
    }


def episode_state(run_dir: Path, database: Database) -> dict[str, Any]:
    manifest = load_manifest(run_dir)
    fixture = manifest["fixture"]
    return database.state(fixture["login"], fixture["character"])


def durable_after_level2(events: list[dict[str, Any]], observed: dict[str, Any]) -> bool:
    reentered = first_event(events, "world_reentered")
    return reentered is not None and parse_time(reentered["at"]) > parse_time(observed["at"])

def saved_after_level2(state: dict[str, Any], observed: dict[str, Any]) -> bool:
    last_play = state.get("last_play")
    if not isinstance(last_play, str) or last_play.startswith("0000-"):
        return False
    saved_at = dt.datetime.strptime(last_play, "%Y-%m-%d %H:%M:%S").replace(tzinfo=dt.timezone.utc)
    return saved_at > parse_time(observed["at"])


def verify_episode(run_dir: Path, database: Database, require_durable: bool) -> dict[str, Any]:
    manifest = load_manifest(run_dir, mutable=True)
    state = episode_state(run_dir, database)
    events = read_events(run_dir)
    observed = first_event(events, "level2_observed")
    if observed is not None:
        validate_recorded_observation(observed, manifest)
    reached = observed is not None and state["level"] >= 2
    durable = bool(
        reached
        and saved_after_level2(state, observed)
        and durable_after_level2(events, observed)
    )
    if durable and first_event(events, "persistence_verified") is None:
        append_event(run_dir, "persistence_verified", {
            "state": state,
            "observation_event_at": observed["at"],
            "world_reentered_at": first_event(events, "world_reentered")["at"],
        })
    result = {"reached_level2": reached, "durable_persistence_verified": durable, "state": state}
    if require_durable and not durable:
        raise RuntimeError(json.dumps(result, sort_keys=True))
    if not require_durable and not reached:
        raise RuntimeError(json.dumps(result, sort_keys=True))
    return result


def number(value: Any, field: str, *, integer: bool = True) -> int | float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"usage.{field} must be numeric")
    if not math.isfinite(value):
        raise ValueError(f"usage.{field} must be finite")
    if integer and not isinstance(value, int):
        raise ValueError(f"usage.{field} must be an integer")
    if value < 0:
        raise ValueError(f"usage.{field} must not be negative")
    return value


def normalize_usage(raw: dict[str, Any]) -> dict[str, Any]:
    for field in ("provider", "pricing_version"):
        if not isinstance(raw.get(field), str) or not raw[field].strip():
            raise ValueError(f"usage.{field} must be a non-empty string")
    for field in ("input_tokens", "output_tokens"):
        if field not in raw:
            raise ValueError(f"usage.{field} is required")
    usage = {"provider": raw["provider"], "pricing_version": raw["pricing_version"]}
    token_fields = ("input_tokens", "output_tokens", "reasoning_tokens", "cached_input_tokens")
    for field in token_fields:
        usage[field] = number(raw.get(field, 0), field)
    if "cost_usd" in raw:
        usage["cost_usd"] = round(float(number(raw["cost_usd"], "cost_usd", integer=False)), 12)
        usage["cost_source"] = "provider"
        return usage
    prices = raw.get("prices_per_million")
    if not isinstance(prices, dict):
        raise ValueError("usage requires cost_usd or prices_per_million")
    mapping = {
        "input_tokens": "input",
        "output_tokens": "output",
        "reasoning_tokens": "reasoning",
        "cached_input_tokens": "cached_input",
    }
    cost = 0.0
    normalized_prices = {}
    for token_field, price_field in mapping.items():
        price = float(number(prices.get(price_field, 0), f"prices_per_million.{price_field}", integer=False))
        normalized_prices[price_field] = price
        cost += usage[token_field] * price / 1_000_000
    usage["prices_per_million"] = normalized_prices
    usage["cost_usd"] = round(cost, 12)
    usage["cost_source"] = "calculated"
    return usage

def outcome_failure(success: bool, kind: str | None, detail: str | None) -> dict[str, str] | None:
    if success:
        if kind or detail:
            raise ValueError("a successful run cannot have a failure")
        return None
    if kind not in FAILURE_KINDS:
        raise ValueError("an unsuccessful run requires --failure-kind")
    failure = {"kind": kind}
    if detail:
        failure["detail"] = detail
    return failure


def elapsed_seconds(events: list[dict[str, Any]], start: str, end: str) -> float | None:
    first = first_event(events, start)
    last = first_event(events, end)
    if not first or not last:
        return None
    return round((parse_time(last["at"]) - parse_time(first["at"])).total_seconds(), 3)


def finish_episode(
    run_dir: Path,
    database: Database,
    usage_path: Path,
    failure_kind: str | None,
    failure_detail: str | None,
) -> dict[str, Any]:
    if (run_dir / "result.json").exists():
        raise ValueError("run already finished")
    manifest = load_manifest(run_dir)
    with usage_path.open(encoding="utf-8") as handle:
        usage = normalize_usage(json.load(handle))
    state = episode_state(run_dir, database)
    events = read_events(run_dir)
    load_manifest(run_dir, mutable=True)
    required = ["runner_started", "world_entered"]
    if manifest["track"] == "cold":
        required.append("client_ready")
    missing = [name for name in required if first_event(events, name) is None]
    if missing:
        raise ValueError(f"cannot finish without milestones: {', '.join(missing)}")
    observed = first_event(events, "level2_observed")
    persistence = first_event(events, "persistence_verified")
    if observed is not None:
        validate_recorded_observation(observed, manifest)
    if persistence is not None:
        if observed is None:
            raise ValueError("persistence evidence requires a valid observation")
        reentered = first_event(events, "world_reentered")
        pdata = persistence.get("data")
        if (
            not isinstance(pdata, dict)
            or pdata.get("observation_event_at") != observed.get("at")
            or reentered is None
            or pdata.get("world_reentered_at") != reentered.get("at")
            or parse_time(reentered["at"]) <= parse_time(observed["at"])
        ):
            raise ValueError("persistence evidence does not link a later world re-entry")
    durable = persistence is not None
    success = bool(observed and durable and state["level"] >= 2)
    failure = outcome_failure(success, failure_kind, failure_detail)
    if first_event(events, "runner_finished") is None:
        append_event(run_dir, "runner_finished", {"state": state})
        events = read_events(run_dir)
    result = {
        "schema_version": SCHEMA_VERSION,
        "run_id": run_dir.name,
        "success": success,
        "failure": failure,
        "durable_persistence_verified": durable,
        "final_state": state,
        "usage": usage,
        "timing_seconds": {
            "cold_to_level2": elapsed_seconds(events, "runner_started", "level2_observed"),
            "gameplay_to_level2": elapsed_seconds(events, "world_entered", "level2_observed"),
            "verification_overhead": elapsed_seconds(events, "level2_observed", "persistence_verified"),
            "total": elapsed_seconds(events, "runner_started", "runner_finished"),
        },
    }
    atomic_json(run_dir / "result.json", result)
    return result

def discard_episode(run_dir: Path, database: Database, confirm_offline: bool) -> dict[str, Any]:
    if not confirm_offline:
        raise ValueError("discard requires --confirm-offline; deleting an active character is unsafe")
    manifest = load_manifest(run_dir)
    if first_event(read_events(run_dir), "fixture_discarded") is not None:
        raise ValueError("fixture already discarded")
    fixture = manifest["fixture"]
    database.remove_fixture(fixture["login"], fixture["character"])
    event = append_event(run_dir, "fixture_discarded")
    return {"discarded": True, "at": event["at"], "run_id": run_dir.name}



def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(description=__doc__)
    root.add_argument("--runs-dir", type=Path, default=DEFAULT_RUNS_DIR)
    root.add_argument("--runtime", choices=("podman", "docker"))
    root.add_argument("--db-container", default="metin2-db")
    commands = root.add_subparsers(dest="command", required=True)

    create = commands.add_parser("create", help="create a fresh disposable level-one episode")
    create.add_argument("--run-id")
    create.add_argument("--track", choices=("warm", "cold"), default="warm")
    create.add_argument("--harness", choices=tuple(HARNESS_CAPABILITIES), required=True)
    create.add_argument("--run-kind", choices=("benchmark", "smoke"), default="benchmark")
    create.add_argument("--timeout", type=int, default=1800)

    status = commands.add_parser("status", help="read authoritative character state")
    status.add_argument("run_id")

    event = commands.add_parser("event", help="append an externally observed timestamp")
    event.add_argument("run_id")
    event.add_argument(
        "name",
        choices=("runner_started", "client_ready", "world_entered", "world_reentered"),
    )

    observe = commands.add_parser("observe", help="record a level-two client state immediately")
    observe.add_argument("run_id")
    observe.add_argument("--state", type=Path, required=True)


    verify = commands.add_parser("verify", help="verify level two, optionally after re-login")
    verify.add_argument("run_id")
    verify.add_argument("--durable", action="store_true")

    finish = commands.add_parser("finish", help="write an immutable result using external API usage")
    finish.add_argument("run_id")
    finish.add_argument("--usage", type=Path, required=True)

    finish.add_argument("--failure-kind", choices=FAILURE_KINDS)
    finish.add_argument("--failure-detail")
    discard = commands.add_parser("discard", help="delete a disposable fixture after its client is offline")
    discard.add_argument("run_id")
    discard.add_argument("--confirm-offline", action="store_true")
    return root


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    args.runs_dir = args.runs_dir.resolve()
    try:
        database = Database(args.runtime, args.db_container)
        if args.command == "create":
            output = create_episode(args, database)
        else:
            run_dir = run_directory(args.runs_dir, args.run_id)
            if args.command == "status":
                manifest = load_manifest(run_dir)
                output = {
                    "artifact_contract": (
                        "benchmark-v4-explicit-observation"
                        if manifest["schema_version"] == SCHEMA_VERSION
                        else "benchmark-v3-legacy"
                    ),
                    "state": episode_state(run_dir, database),
                }
            elif args.command == "event":
                load_manifest(run_dir, mutable=True)
                output = record_milestone(run_dir, args.name)
            elif args.command == "observe":
                output = observe_level2(run_dir, args.state)
            elif args.command == "verify":
                output = verify_episode(run_dir, database, args.durable)
            elif args.command == "finish":
                output = finish_episode(
                    run_dir,
                    database,
                    args.usage,
                    args.failure_kind,
                    args.failure_detail,
                )
            elif args.command == "discard":
                output = discard_episode(run_dir, database, args.confirm_offline)
            else:
                raise AssertionError(args.command)
        print(json.dumps(output, indent=2, sort_keys=True))
    except (OSError, RuntimeError, ValueError, json.JSONDecodeError) as error:
        print(f"benchmark-control: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
