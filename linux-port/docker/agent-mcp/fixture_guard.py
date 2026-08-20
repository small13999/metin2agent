"""Isolated fixture guard for live Metin2 agent tests.

The guard exists so that automated sessions can never touch a personal account
again:

- identity assertions fail before login whenever a configured run targets a
  non-dedicated login or character;
- a per-account host run-state lock serializes live sessions;
- a lost session is classified as ``duplicate_login_session_preempted`` only
  when the game-core syslog proves a second login entered the same character
  during the run (the preemption case), never as parser or keepalive drift.

Credentials live in a private mode-0600 file under the ignored
``docker/.agent-private`` directory.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
import tempfile

LINUX_PORT = Path(__file__).resolve().parents[2]
if str(LINUX_PORT) not in __import__("sys").path:
    __import__("sys").path.insert(0, str(LINUX_PORT))
from container_runtime import RuntimeUnavailable, resolve_container_runtime
from typing import Any, Mapping

FIXTURE_BOT_ACCOUNT = "agentcombotest"
FIXTURE_BOT_CHARACTER = "AgentComboBot"
FIXTURE_OBSERVER_ACCOUNT = "comboobserver"
FIXTURE_OBSERVER_CHARACTER = "ComboObserver"
FIXTURE_EMPIRE = 3
FIXTURE_MAP_INDEX = 41
# Exact Jinno creation point from server/game/src/start_position.cpp.
FIXTURE_X = 957300
FIXTURE_Y = 255200
FIXTURE_SPAWN_RADIUS = 5000
FIXTURE_LEVEL = 1
MOUNTED_FIXTURE_LEVEL = 35
PICKUP_FIXTURE_LEVEL = 10
PICKUP_FIXTURE_X = 952500
PICKUP_FIXTURE_Y = 252500
MOVEMENT_FIXTURE_X = 955400
MOVEMENT_FIXTURE_Y = 253000
MOUNTED_FIXTURE_HORSE_LEVEL = 30
MOUNTED_FIXTURE_HORSE_HP = 50
MOUNTED_FIXTURE_HORSE_STAMINA = 200

DEFAULT_CREDENTIALS_PATH = Path(__file__).parent.parent / ".agent-private" / "live-fixture-credentials.json"
DEFAULT_BENCHMARK_FIXTURE_PATH = Path(__file__).parent.parent / ".agent-private" / "live-validation-fixture.json"


class FixtureGuardError(RuntimeError):
    pass


@dataclass(frozen=True)
class FixtureCredentials:
    bot_login: str
    bot_password: str
    bot_character: str
    observer_login: str
    observer_password: str
    observer_character: str

    def as_dict(self) -> dict[str, str]:
        return {
            "bot_login": self.bot_login,
            "bot_password": self.bot_password,
            "bot_character": self.bot_character,
            "observer_login": self.observer_login,
            "observer_password": self.observer_password,
            "observer_character": self.observer_character,
        }

    @classmethod
    def from_dict(cls, value: Any) -> "FixtureCredentials":
        fields = {
            "bot_login", "bot_password", "bot_character",
            "observer_login", "observer_password", "observer_character",
        }
        if not isinstance(value, dict) or set(value) != fields:
            raise FixtureGuardError("fixture credentials have an invalid schema")
        normalized: dict[str, str] = {}
        for key in fields:
            item = value[key]
            if not isinstance(item, str) or not item or any(char in item for char in "\t\r\n"):
                raise FixtureGuardError(f"fixture credential field {key} is invalid")
            normalized[key] = item
        for key in ("bot_login", "observer_login"):
            if len(normalized[key]) > 30:
                raise FixtureGuardError(f"fixture credential field {key} is too long")
        for key in ("bot_password", "observer_password"):
            if len(normalized[key]) > 16:
                raise FixtureGuardError(f"fixture credential field {key} is too long")
        for key in ("bot_character", "observer_character"):
            if len(normalized[key]) > 24:
                raise FixtureGuardError(f"fixture credential field {key} is too long")
        return cls(**normalized)


def load_credentials(path: str | Path = DEFAULT_CREDENTIALS_PATH) -> FixtureCredentials:
    credentials_path = Path(path)
    try:
        file_stat = credentials_path.stat()
        if file_stat.st_mode & 0o777 != 0o600:
            raise FixtureGuardError("fixture credentials file must have mode 0600")
        if file_stat.st_uid != os.geteuid():
            raise FixtureGuardError("fixture credentials file must be owned by the current user")
        with credentials_path.open(encoding="utf-8") as handle:
            return FixtureCredentials.from_dict(json.load(handle))
    except FileNotFoundError as error:
        raise FixtureGuardError(f"fixture credentials file is missing: {credentials_path}") from error
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise FixtureGuardError(f"cannot read fixture credentials: {type(error).__name__}") from error


def write_credentials(value: FixtureCredentials, path: str | Path = DEFAULT_CREDENTIALS_PATH) -> Path:
    credentials_path = Path(path)
    credentials_path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=".fixture-", dir=credentials_path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(value.as_dict(), handle, indent=2)
            handle.write("\n")
        os.chmod(temporary, 0o600)
        os.replace(temporary, credentials_path)
    except BaseException:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise
    return credentials_path


def write_benchmark_fixture(
    credentials: FixtureCredentials,
    path: str | Path = DEFAULT_BENCHMARK_FIXTURE_PATH,
) -> Path:
    """Write the benchmark server's minimal private startup fixture."""
    fixture_path = Path(path)
    fixture_path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=".benchmark-fixture-", dir=fixture_path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(
                {
                    "login": credentials.bot_login,
                    "password": credentials.bot_password,
                    "character": credentials.bot_character,
                },
                handle,
                separators=(",", ":"),
            )
            handle.write("\n")
        os.chmod(temporary, 0o600)
        os.replace(temporary, fixture_path)
    except BaseException:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise
    return fixture_path


def assert_fixture_identity(credentials: FixtureCredentials, *, login: str | None = None, character: str | None = None) -> None:
    """Fail closed when a live test targets anything other than the fixture."""
    if login is not None and login != credentials.bot_login:
        raise FixtureGuardError(
            f"not_isolated_fixture: login {login!r} is not the dedicated fixture account {credentials.bot_login!r}"
        )
    if character is not None and character != credentials.bot_character:
        raise FixtureGuardError(
            f"not_isolated_fixture: character {character!r} is not the dedicated fixture character {credentials.bot_character!r}"
        )

def assert_fixture_world(view: Mapping[str, Any]) -> None:
    """Fail closed unless the selected fixture is in an approved Jinno test area."""
    player = view.get("player")
    if not isinstance(player, Mapping):
        raise FixtureGuardError("fixture_world_unavailable: client PlayerView has no player")
    empire = player.get("empire")
    if empire != FIXTURE_EMPIRE:
        raise FixtureGuardError(
            f"not_jinno_fixture: empire {empire!r} is not Jinno ({FIXTURE_EMPIRE})"
        )
    x = player.get("x")
    y = player.get("y")
    if isinstance(x, bool) or not isinstance(x, int) or isinstance(y, bool) or not isinstance(y, int):
        raise FixtureGuardError("fixture_world_unavailable: client PlayerView has no position")
    allowed_centers = (
        (FIXTURE_X, FIXTURE_Y, FIXTURE_SPAWN_RADIUS),
        (PICKUP_FIXTURE_X, PICKUP_FIXTURE_Y, 1200),
        (MOVEMENT_FIXTURE_X, MOVEMENT_FIXTURE_Y, 1200),
    )
    if not any((x - center_x) ** 2 + (y - center_y) ** 2 <= radius**2
               for center_x, center_y, radius in allowed_centers):
        raise FixtureGuardError(
            f"not_jinno_spawn: position ({x}, {y}) is outside the approved Jinno fixture areas"
        )


def _spool_root() -> Path:
    configured = os.environ.get("M2_AGENT_SPOOL_DIR")
    path = (
        Path(configured).expanduser()
        if configured
        else Path.home() / ".local" / "state" / "metin2-agent"
    )
    try:
        path.mkdir(parents=True, exist_ok=True)
        os.chmod(path, 0o700)
    except OSError as error:
        raise FixtureGuardError(f"agent run-state directory is unavailable: {error}") from error
    return path


def run_marker() -> Path:
    path = _spool_root() / "runs"
    path.mkdir(parents=True, exist_ok=True)
    return path


def create_run_marker(run_id: str, credentials: FixtureCredentials) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", run_id):
        raise FixtureGuardError("run id must match [A-Za-z0-9][A-Za-z0-9._-]{0,63}")
    marker = run_marker() / f"{run_id}.json"
    marker.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "run_id": run_id,
                "created_at": datetime.now(timezone.utc).isoformat(),
                "fixture_login": credentials.bot_login,
                "fixture_character": credentials.bot_character,
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    os.chmod(marker, 0o600)
    return marker


def _process_is_running(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _lock_owner(lock_path: Path) -> tuple[str, int | None]:
    try:
        raw = lock_path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return "", None
    try:
        value = json.loads(raw)
    except json.JSONDecodeError:
        return raw, None
    if not isinstance(value, dict):
        return "", None
    run_id = value.get("run_id")
    pid = value.get("pid")
    return (
        run_id if isinstance(run_id, str) else "",
        pid if isinstance(pid, int) and not isinstance(pid, bool) else None,
    )


def acquire_account_lock(run_id: str, credentials: FixtureCredentials) -> Path:
    """Exclusively claim the fixture account, removing a proved-dead owner."""
    lock_root = _spool_root() / "locks"
    lock_root.mkdir(parents=True, exist_ok=True)
    lock_path = lock_root / f"{credentials.bot_login}.lock"
    for attempt in range(2):
        try:
            descriptor = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError as error:
            _, pid = _lock_owner(lock_path)
            if attempt == 0 and pid is not None and not _process_is_running(pid):
                try:
                    lock_path.unlink()
                except FileNotFoundError:
                    pass
                continue
            raise FixtureGuardError(
                f"session_lock_busy: fixture account lock {lock_path} is held by another run"
            ) from error
        with os.fdopen(descriptor, "w") as handle:
            json.dump({"run_id": run_id, "pid": os.getpid()}, handle, separators=(",", ":"))
            handle.write("\n")
        return lock_path
    raise FixtureGuardError("session_lock_busy: stale fixture lock could not be replaced")


def release_account_lock(run_id: str, credentials: FixtureCredentials) -> None:
    lock_path = _spool_root() / "locks" / f"{credentials.bot_login}.lock"
    owner, _ = _lock_owner(lock_path)
    if not owner and not lock_path.exists():
        return
    if owner and owner != run_id:
        raise FixtureGuardError(
            f"session_lock_mismatch: lock {lock_path} belongs to {owner!r}, not {run_id!r}"
        )
    try:
        lock_path.unlink()
    except FileNotFoundError:
        pass


def game_entergame_evidence(
    credentials: FixtureCredentials,
    game_container: str = "metin2-game",
    *,
    runtime: str | None = None,
    runner: Any = subprocess.run,
    which: Any = __import__("shutil").which,
) -> dict[str, Any]:
    """Collect complete cross-core login evidence or report it unavailable."""
    try:
        selected_runtime = resolve_container_runtime(runtime, which=which)
    except RuntimeUnavailable as error:
        return {"status": "evidence_unavailable", "errors": [str(error)]}
    pattern = re.compile(rf"ENTEREGAME\s*:\s*{re.escape(credentials.bot_character)}\s")
    total = 0
    errors: list[str] = []
    for core in ("first", "game1", "game2"):
        command = [
            selected_runtime, "exec", game_container, "cat",
            f"/opt/metin2/var/channel1/{core}/syslog",
        ]
        try:
            result = runner(command, capture_output=True, timeout=20)
        except (OSError, subprocess.SubprocessError) as error:
            errors.append(f"{core}: {type(error).__name__}")
            continue
        if result.returncode != 0:
            errors.append(f"{core}: command_failed")
            continue
        output = result.stdout
        text = output.decode("utf-8", errors="replace") if isinstance(output, bytes) else str(output)
        total += sum(1 for line in text.splitlines() if pattern.search(line))
    if errors:
        return {"status": "evidence_unavailable", "runtime": selected_runtime, "errors": errors}
    return {"status": "complete", "runtime": selected_runtime, "entergame_count": total}


def classify_preemption(
    run_id: str,
    credentials: FixtureCredentials,
    game_container: str = "metin2-game",
    *,
    own_entergames: int = 1,
    runtime: str | None = None,
    runner: Any = subprocess.run,
    which: Any = __import__("shutil").which,
) -> dict[str, Any]:
    """Classify duplicate-login evidence without treating missing logs as absence."""
    marker = run_marker() / f"{run_id}.json"
    expected = own_entergames
    if marker.is_file():
        try:
            payload = json.loads(marker.read_text(encoding="utf-8"))
            expected = max(expected, int(payload.get("entergames_expected", own_entergames)))
        except (json.JSONDecodeError, ValueError):
            pass
    evidence = game_entergame_evidence(
        credentials,
        game_container,
        runtime=runtime,
        runner=runner,
        which=which,
    )
    evidence["expected_entergame_count"] = expected
    if evidence["status"] == "evidence_unavailable":
        return evidence
    if evidence["entergame_count"] > expected:
        evidence["status"] = "duplicate_login_proved"
        evidence["reason"] = "duplicate_login_session_preempted"
    else:
        evidence["status"] = "no_duplicate_login_found"
    return evidence


def build_fixture_sql(
    credentials: FixtureCredentials,
    *,
    profile: str = "foot",
) -> tuple[str, str]:
    """SQL that (re)creates the two dedicated fixture accounts/characters.

    Returns (account_sql, player_sql); the game keeps ``account`` and
    ``player`` in separate databases.
    """
    if profile not in {"foot", "mounted", "movement", "pickup"}:
        raise FixtureGuardError(f"unsupported fixture profile: {profile}")
    account_statements: list[str] = []
    player_statements: list[str] = []

    def esc(value: str) -> str:
        return value.replace("\\", "\\\\").replace("'", "''")

    for login, password, character in (
        (credentials.bot_login, credentials.bot_password, credentials.bot_character),
        (credentials.observer_login, credentials.observer_password, credentials.observer_character),
    ):
        bot_profile = profile if login == credentials.bot_login else "foot"
        item_premium_expire = (
            "DATE_ADD(NOW(), INTERVAL 1 DAY)"
            if bot_profile == "pickup"
            else "'2000-01-01 00:00:00'"
        )
        account_statements.append(
            f"-- fixture account {esc(login)}\n"
            f"INSERT INTO account (login, password, social_id, email, create_time, is_testor, status, securitycode, empire, name_checked, gold_expire, last_play)\n"
            f"VALUES ('{esc(login)}', PASSWORD('{esc(password)}'), '0000000', '', NOW(), 1, 'OK', '', {FIXTURE_EMPIRE}, 1, {item_premium_expire}, NOW())\n"
            f"ON DUPLICATE KEY UPDATE password=VALUES(password), status='OK', empire={FIXTURE_EMPIRE}, name_checked=1, gold_expire=VALUES(gold_expire), last_play=NOW();\n"
        )
        if bot_profile == "pickup":
            spawn_x, spawn_y = PICKUP_FIXTURE_X, PICKUP_FIXTURE_Y
        elif bot_profile == "movement":
            spawn_x, spawn_y = MOVEMENT_FIXTURE_X, MOVEMENT_FIXTURE_Y
        else:
            spawn_x, spawn_y = FIXTURE_X, FIXTURE_Y
        if bot_profile == "mounted":
            # Naturally attainable level-35 state: midpoint level gains and all
            # earned stat points left unspent.
            hp, mp, stamina = 2120, 940, 950
            random_hp, random_sp = 1360, 680
            level, st, ht, dx, iq, stat_points = MOUNTED_FIXTURE_LEVEL, 6, 4, 3, 3, 102
            horse_level = MOUNTED_FIXTURE_HORSE_LEVEL
            horse_riding = 1
            horse_hp = MOUNTED_FIXTURE_HORSE_HP
            horse_stamina = MOUNTED_FIXTURE_HORSE_STAMINA
            horse_hp_droptime = "UNIX_TIMESTAMP() + 259200"
            skill_blob = "INSERT(REPEAT(CHAR(0), 1530), 788, 1, CHAR(10))"
        elif bot_profile == "pickup":
            # Naturally attainable level-10 foot warrior: midpoint HP/SP gains
            # and exactly 27 earned stat points distributed across base stats.
            hp, mp, stamina = 1120, 440, 800
            random_hp, random_sp = 360, 180
            level, st, ht, dx, iq, stat_points = PICKUP_FIXTURE_LEVEL, 15, 10, 9, 9, 0
            horse_level = horse_riding = horse_hp = horse_stamina = 0
            horse_hp_droptime = "0"
            skill_blob = "REPEAT(CHAR(0), 1530)"
        else:
            hp, mp, stamina = 760, 260, 800
            random_hp = random_sp = 0
            level, st, ht, dx, iq = FIXTURE_LEVEL, 6, 4, 3, 3
            stat_points = 0
            horse_level = horse_riding = horse_hp = horse_stamina = 0
            horse_hp_droptime = "0"
            skill_blob = "REPEAT(CHAR(0), 1530)"
        player_statements.append(
            f"-- fixture character {esc(character)}\n"
            f"SET @aid_{esc(login)} = (SELECT id FROM account.account WHERE login='{esc(login)}');\n"
            f"SET @old_pid_{esc(login)} = (SELECT id FROM player WHERE name='{esc(character)}' LIMIT 1);\n"
            f"DELETE FROM item WHERE owner_id=@old_pid_{esc(login)};\n"
            f"DELETE FROM player_index WHERE id=@aid_{esc(login)} OR pid1=@old_pid_{esc(login)} OR pid2=@old_pid_{esc(login)} OR pid3=@old_pid_{esc(login)} OR pid4=@old_pid_{esc(login)};\n"
            f"DELETE FROM player WHERE id=@old_pid_{esc(login)} OR (account_id=@aid_{esc(login)} AND name='{esc(character)}');\n"
            f"INSERT INTO player (account_id, name, job, voice, dir, x, y, z, map_index, exit_x, exit_y, exit_map_index, hp, mp, stamina, random_hp, random_sp, level, level_step, st, ht, dx, iq, exp, gold, stat_point, skill_point, skill_group, skill_level, alignment, horse_level, horse_riding, horse_hp, horse_hp_droptime, horse_stamina, last_play)\n"
            f"VALUES (@aid_{esc(login)}, '{esc(character)}', 0, 0, 0, {spawn_x}, {spawn_y}, 0, {FIXTURE_MAP_INDEX}, {spawn_x}, {spawn_y}, {FIXTURE_MAP_INDEX}, {hp}, {mp}, {stamina}, {random_hp}, {random_sp}, {level}, 0, {st}, {ht}, {dx}, {iq}, 0, 0, {stat_points}, 0, 0, {skill_blob}, 0, {horse_level}, {horse_riding}, {horse_hp}, {horse_hp_droptime}, {horse_stamina}, NOW());\n"
            f"SET @pid_{esc(login)} = LAST_INSERT_ID();\n"
            f"INSERT INTO player_index (id, pid1, empire) VALUES (@aid_{esc(login)}, @pid_{esc(login)}, {FIXTURE_EMPIRE});\n"
            f"INSERT INTO item (owner_id, window, pos, count, vnum) VALUES (@pid_{esc(login)}, 'EQUIPMENT', 4, 1, 10);\n"
            f"INSERT INTO item (owner_id, window, pos, count, vnum) VALUES (@pid_{esc(login)}, 'INVENTORY', 0, 50, 27001);\n"
            f"INSERT INTO item (owner_id, window, pos, count, vnum) VALUES (@pid_{esc(login)}, 'INVENTORY', 1, 50, 27004);\n"
        )
        if bot_profile == "pickup":
            player_statements.append(
                f"INSERT INTO item (owner_id, window, pos, count, vnum) VALUES (@pid_{esc(login)}, 'EQUIPMENT', 7, 1, 70043);\n"
            )
        if bot_profile == "mounted":
            player_statements.append(
                f"INSERT INTO item (owner_id, window, pos, count, vnum) VALUES (@pid_{esc(login)}, 'INVENTORY', 2, 1, 50053);\n"
            )
    return "\n".join(account_statements), "\n".join(player_statements)


def provision_fixture(
    credentials: FixtureCredentials,
    *,
    profile: str = "foot",
    runtime: str | None = None,
    database_container: str = "metin2-db",
    runner: Any = subprocess.run,
    which: Any = __import__("shutil").which,
) -> dict[str, Any]:
    """Reset only the dedicated fixture rows before an authenticated episode."""
    selected_runtime = resolve_container_runtime(runtime, which=which)
    account_sql, player_sql = build_fixture_sql(credentials, profile=profile)
    command_base = [
        selected_runtime,
        "exec",
        "-i",
        database_container,
        "sh",
        "-ec",
        'exec mariadb -uroot -p"$MARIADB_ROOT_PASSWORD" "$1"',
        "fixture-provision",
    ]
    for database, sql in (("account", account_sql), ("player", player_sql)):
        try:
            result = runner(
                [*command_base, database],
                input=sql,
                text=True,
                capture_output=True,
                timeout=30,
            )
        except (OSError, subprocess.SubprocessError) as error:
            raise FixtureGuardError(
                f"{database} fixture provisioning could not run: {type(error).__name__}"
            ) from error
        if result.returncode != 0:
            raise FixtureGuardError(f"{database} fixture provisioning failed")
    return {
        "profile": profile,
        "databases": ["account", "player"],
    }


_SQL_ESCAPE_OK = True