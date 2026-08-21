#!/usr/bin/env python3
"""Host-side privileged Development Lab control plane.

The Lab provisions disposable fixtures, prepares naturally attainable character
state, seeds exact inventory/equipment content, configures deterministic drop
rates, resets Yang/HP/SP, takes verifier-only snapshots, and runs an
environment doctor that never emits secrets. Database access reuses the
benchmark control-plane transport (container exec + mariadb stdin); no public
player channel is duplicated.

Fixture identities live in a strict generated namespace (``m2l<10 hex>`` /
``M2L<10 HEX>``). Every privileged operation is recorded with timestamp, phase,
fixture namespace, and ``administrative_setup`` or ``verifier_only`` provenance.

This module belongs to the host-side Development Lab. The player MCP server
MUST NOT import it (DEVELOPMENT-TOOLKIT.md, trust architecture).
"""

from __future__ import annotations

import argparse
from collections import deque
import datetime as dt
import json
import os
import re
import secrets
import string
import sys
from pathlib import Path
from typing import Any

LINUX_PORT = Path(__file__).resolve().parents[1] / "linux-port"
if str(LINUX_PORT) not in sys.path:
    sys.path.insert(0, str(LINUX_PORT))
from container_runtime import resolve_container_runtime

from benchmark_control import (
    Database as BenchmarkDatabase,
    isoformat,
    server_fingerprint,
    sql_string,
)
import validate_capabilities

ROOT = Path(__file__).resolve().parents[1]

# --- Strict generated fixture namespace -------------------------------------
LAB_LOGIN_RE = re.compile(r"^m2l[0-9a-f]{10}$")
LAB_CHARACTER_RE = re.compile(r"^M2L[0-9A-F]{10}$")
IDENTITY_ALPHABET = string.ascii_letters + string.digits
PASSWORD_LENGTH = 12

# --- Naturally attainable state bounds --------------------------------------
NATURAL_MAX_LEVEL = 120
BASE_STATS = {"st": 5, "ht": 3, "dx": 3, "iq": 5}
STAT_MIN, STAT_MAX = 1, 125
JOB_MIN, JOB_MAX = 0, 8
EMPIRE_MIN, EMPIRE_MAX = 1, 3
VITAL_MAX = 2_147_483_647
YANG_MAX = 2_000_000_000
EXP_MAX = 9_223_372_036_854_775_807
POINT_MAX = 1_000_000
MAP_INDEX_MAX = 65_535
COORD_MAX = VITAL_MAX
#: Fixture baseline vitals (mirrors the benchmark level-one creation row).
BASE_HP = 770
BASE_SP = 300
BASE_STAMINA = 800

INVENTORY_CELLS = 90
EQUIPMENT_CELLS = 32
#: ``player.item.pos`` is window-relative. Equipment rows store wear cells
#: 0..31; only the live client/wire representation adds the 90-cell inventory
#: base.
STACK_MAX = 200
SOCKET_COUNT = 3
ATTRIBUTE_SLOTS = 7
SOCKET_MIN, SOCKET_MAX = -(2**31), 2**31 - 1
ATTRIBUTE_TYPE_MAX = 255
ATTRIBUTE_VALUE_MIN, ATTRIBUTE_VALUE_MAX = -32768, 32767
SEMANTIC_WINDOWS = ("inventory", "equipment")
RATES = ("drop", "exp", "yang")
RATE_MAX = 20_000

PROVENANCE_ADMINISTRATIVE = "administrative_setup"
PROVENANCE_VERIFIER = "verifier_only"
PROVENANCE_LABELS = (PROVENANCE_ADMINISTRATIVE, PROVENANCE_VERIFIER)
#: Allowlisted affect seed fields: the exact client-visible GC-126 wire
#: fields (consumable_scenarios._AFFECT_FIELDS).  Nothing else may be seeded
#: administratively.  Mapped onto the exact player.affect columns
#: (dwPID, bType, bApplyOn, lApplyValue, dwFlag, lDuration, lSPCost).
AFFECT_SEED_FIELDS = (
    "type",
    "apply_on",
    "apply_value",
    "flag",
    "duration",
    "sp_cost",
)
_AFFECT_COLUMNS = {
    "type": "bType",
    "apply_on": "bApplyOn",
    "apply_value": "lApplyValue",
    "flag": "dwFlag",
    "duration": "lDuration",
    "sp_cost": "lSPCost",
}

#: Bounded in-memory provenance history per scenario run; doctrine requires
#: bounded state, so the oldest entry is evicted once the cap is reached.
PROVENANCE_HISTORY_LIMIT = 256

REQUIRED_TABLES = (
    "account.account",
    "player.player",
    "player.player_index",
    "player.item",
    "player.quest",
    "player.affect",
    "player.web_admin_rates",
)


class LabError(RuntimeError):
    """Stable Lab failure with a machine-readable code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _int_field(value: Any, name: str, minimum: int, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise LabError("value_invalid", f"{name} must be an integer")
    if not minimum <= value <= maximum:
        raise LabError(
            "value_invalid", f"{name} must be between {minimum} and {maximum}"
        )
    return value


def generate_identity(rng: Any = secrets) -> dict[str, str]:
    """Generate one disposable Lab identity inside the strict namespace."""
    suffix = rng.token_hex(5)
    password = "".join(rng.choice(IDENTITY_ALPHABET) for _ in range(PASSWORD_LENGTH))
    return {
        "login": f"m2l{suffix}",
        "character": f"M2L{suffix.upper()}",
        "password": password,
    }


def validate_namespace(login: str, character: str) -> None:
    """Reject anything outside the generated disposable Lab namespace."""
    if not isinstance(login, str) or not LAB_LOGIN_RE.fullmatch(login):
        raise LabError(
            "namespace_rejected",
            f"login outside generated Lab namespace: {_short(login)!r}",
        )
    if not isinstance(character, str) or not LAB_CHARACTER_RE.fullmatch(character):
        raise LabError(
            "namespace_rejected",
            f"character outside generated Lab namespace: {_short(character)!r}",
        )


def _short(value: Any, limit: int = 64) -> str:
    text = value if isinstance(value, str) else repr(value)
    return text if len(text) <= limit else text[:limit] + "..."


def validate_position(map_index: int, x: int, y: int) -> None:
    _int_field(map_index, "map_index", 0, MAP_INDEX_MAX)
    _int_field(x, "x", 0, COORD_MAX)
    _int_field(y, "y", 0, COORD_MAX)


def validate_stats(
    *,
    level: int | None = None,
    st: int | None = None,
    ht: int | None = None,
    dx: int | None = None,
    iq: int | None = None,
    exp: int | None = None,
    stat_point: int | None = None,
    skill_point: int | None = None,
) -> dict[str, int]:
    checked: dict[str, int] = {}
    if level is not None:
        checked["level"] = _int_field(level, "level", 1, NATURAL_MAX_LEVEL)
    for name, value in (("st", st), ("ht", ht), ("dx", dx), ("iq", iq)):
        if value is not None:
            checked[name] = _int_field(value, name, STAT_MIN, STAT_MAX)
    if exp is not None:
        checked["exp"] = _int_field(exp, "exp", 0, EXP_MAX)
    for name, value in (("stat_point", stat_point), ("skill_point", skill_point)):
        if value is not None:
            checked[name] = _int_field(value, name, 0, POINT_MAX)
    return checked


def validate_seed_spec(spec: Any) -> dict[str, Any]:
    """Normalize and validate one allowlisted item seeding specification."""
    if not isinstance(spec, dict):
        raise LabError("value_invalid", "item spec must be an object")
    window = spec.get("window")
    if window not in SEMANTIC_WINDOWS:
        raise LabError(
            "value_invalid",
            f"item spec window must be one of {SEMANTIC_WINDOWS}, got {window!r}",
        )
    cell_limit = INVENTORY_CELLS if window == "inventory" else EQUIPMENT_CELLS
    cell = _int_field(spec.get("cell"), "item spec cell", 0, cell_limit - 1)
    vnum = _int_field(spec.get("vnum"), "item spec vnum", 1, VITAL_MAX)
    count = _int_field(spec.get("count", 1), "item spec count", 1, STACK_MAX)
    sockets = spec.get("sockets")
    if sockets is None:
        sockets = [0] * SOCKET_COUNT
    if not isinstance(sockets, list) or len(sockets) != SOCKET_COUNT:
        raise LabError(
            "value_invalid", f"item spec sockets must list exactly {SOCKET_COUNT} values"
        )
    sockets = [
        _int_field(value, f"socket[{index}]", SOCKET_MIN, SOCKET_MAX)
        for index, value in enumerate(sockets)
    ]
    raw_attributes = spec.get("attributes")
    attributes: list[dict[str, int]] = []
    if raw_attributes is not None:
        if not isinstance(raw_attributes, list) or len(raw_attributes) > ATTRIBUTE_SLOTS:
            raise LabError(
                "value_invalid",
                f"item spec attributes must list at most {ATTRIBUTE_SLOTS} entries",
            )
        for index, entry in enumerate(raw_attributes):
            if not isinstance(entry, dict):
                raise LabError("value_invalid", f"attribute[{index}] must be an object")
            attributes.append(
                {
                    "type": _int_field(
                        entry.get("type"), f"attribute[{index}].type", 0, ATTRIBUTE_TYPE_MAX
                    ),
                    "value": _int_field(
                        entry.get("value"),
                        f"attribute[{index}].value",
                        ATTRIBUTE_VALUE_MIN,
                        ATTRIBUTE_VALUE_MAX,
                    ),
                }
            )
    return {
        "window": window,
        "cell": cell,
        "vnum": vnum,
        "count": count,
        "sockets": sockets,
        "attributes": attributes,
    }


class ProvenanceLog:
    """Bounded in-memory record of privileged operations."""

    def __init__(self, limit: int = PROVENANCE_HISTORY_LIMIT) -> None:
        self.limit = _int_field(limit, "limit", 1, 1_000_000)
        self.entries: deque[dict[str, Any]] = deque(maxlen=self.limit)

    def record(
        self,
        operation: str,
        namespace: dict[str, str],
        provenance: str,
        phase: str,
        detail: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if provenance not in PROVENANCE_LABELS:
            raise LabError(
                "value_invalid",
                f"provenance must be one of {PROVENANCE_LABELS}, got {provenance!r}",
            )
        entry = {
            "at": isoformat(),
            "phase": phase,
            "operation": operation,
            "namespace": {
                "login": namespace.get("login", "?"),
                "character": namespace.get("character", "?"),
            },
            "provenance": provenance,
        }
        if detail:
            entry["detail"] = detail
        self.entries.append(entry)
        return entry

    def counts(self) -> dict[str, int]:
        result: dict[str, int] = {}
        for entry in self.entries:
            result[entry["provenance"]] = result.get(entry["provenance"], 0) + 1
        return result


def _scrub(text: str, limit: int = 240) -> str:
    """Remove credential-looking fragments from diagnostic text."""
    scrubbed = re.sub(r"(?i)-p(?=\S)\S*", "-p[scrubbed]", text)
    scrubbed = re.sub(
        r"(?i)(password|passwd|secret|token|api_key)(\s*[=:]\s*)\S+",
        r"\1\2[scrubbed]",
        scrubbed,
    )
    scrubbed = re.sub(r"(?i)PASSWORD\(\s*'[^']*'\s*\)", "PASSWORD([scrubbed])", scrubbed)
    scrubbed = " ".join(scrubbed.split())
    return scrubbed[:limit]


class LabDatabase(BenchmarkDatabase):
    """Privileged fixture database access for the Lab.

    Reuses the benchmark control-plane transport unchanged; only allowlisted,
    namespace-guarded fixture operations are added.
    """

    def _guard(self, login: str, character: str) -> None:
        validate_namespace(login, character)

    def _query_row(self, sql: str) -> list[str]:
        output = self.execute(sql).strip()
        return output.split("\t") if output else []

    def _query_column(self, sql: str) -> list[str]:
        return [line for line in self.execute(sql).splitlines() if line]

    @staticmethod
    def _player_ref(login: str, character: str) -> str:
        login_sql = sql_string(login)
        character_sql = sql_string(character)
        return (
            "(SELECT p.id FROM player.player p JOIN account.account a "
            f"ON a.id=p.account_id WHERE a.login={login_sql} AND p.name={character_sql} LIMIT 1)"
        )

    # -- fixture lifecycle ---------------------------------------------------

    def create_fixture(
        self,
        identity: dict[str, str],
        *,
        map_index: int,
        x: int,
        y: int,
        empire: int = 1,
        job: int = 0,
        level: int = 1,
        stats: dict[str, int] | None = None,
        hp: int = BASE_HP,
        sp: int = BASE_SP,
        yang: int = 0,
    ) -> dict[str, Any]:
        login = identity.get("login", "")
        character = identity.get("character", "")
        password = identity.get("password", "")
        self._guard(login, character)
        validate_position(map_index, x, y)
        _int_field(empire, "empire", EMPIRE_MIN, EMPIRE_MAX)
        _int_field(job, "job", JOB_MIN, JOB_MAX)
        merged = dict(BASE_STATS)
        merged.update(stats or {})
        stat_values = validate_stats(level=level, **{k: merged[k] for k in BASE_STATS})
        _int_field(hp, "hp", 1, VITAL_MAX)
        _int_field(sp, "sp", 1, VITAL_MAX)
        _int_field(yang, "yang", 0, YANG_MAX)
        existing = self.execute(
            f"""SELECT
  EXISTS(SELECT 1 FROM account.account WHERE login={sql_string(login)}),
  EXISTS(SELECT 1 FROM player.player WHERE name={sql_string(character)});
"""
        ).strip()
        if existing != "0\t0":
            raise LabError("fixture_exists", "lab login or character already exists")
        sql = f"""
SET @login={sql_string(login)};
SET @character={sql_string(character)};
INSERT INTO account.account
    (login, password, social_id, email, create_time, status, empire, name_checked)
VALUES
    (@login, PASSWORD({sql_string(password)}), '0000000', '', UTC_TIMESTAMP(), 'OK', {empire}, 1);
SET @account_id=LAST_INSERT_ID();
INSERT INTO player.player
    (account_id, name, job, voice, dir, x, y, z, map_index,
     exit_x, exit_y, exit_map_index, hp, mp, stamina, random_hp, random_sp,
     playtime, level, level_step, st, ht, dx, iq, exp, gold, stat_point,
     skill_point, quickslot, ip, part_main, part_base, part_hair, skill_group,
     skill_level, alignment, last_play)
VALUES
    (@account_id, @character, {job}, 0, 0, {x}, {y}, 0, {map_index},
     {x}, {y}, {map_index}, {hp}, {sp}, {BASE_STAMINA}, 0, 0,
     0, {stat_values['level']}, 0, {stat_values['st']}, {stat_values['ht']},
     {stat_values['dx']}, {stat_values['iq']}, 0, {yang}, 0,
     0, UNHEX(REPEAT('00', 72)), '0.0.0.0', 0, 0, 0, 0,
     UNHEX(REPEAT('00', 1530)), 0, '0000-00-00 00:00:00');
SET @player_id=LAST_INSERT_ID();
INSERT INTO player.player_index (id, pid1, pid2, pid3, pid4, empire)
VALUES (@account_id, @player_id, 0, 0, 0, {empire});
"""
        try:
            self.execute(sql)
            state = self.state(login, character)
            expected = {
                "level": stat_values["level"],
                "map_index": map_index,
                "x": x,
                "y": y,
                "hp": hp,
                "mp": sp,
                "item_count": 0,
                "quest_state_count": 0,
                "account_empire": empire,
                "character_empire": empire,
            }
            mismatches = {
                key: (expected[key], state[key])
                for key in expected
                if state.get(key) != expected[key]
            }
            if mismatches:
                raise LabError(
                    "postcondition_failed", f"fixture postcondition failed: {mismatches}"
                )
            return state
        except BaseException:
            self.remove_fixture(login, character)
            raise

    def remove_fixture(self, login: str, character: str) -> None:
        self._guard(login, character)
        login_sql = sql_string(login)
        character_sql = sql_string(character)
        sql = f"""
SET @account_id=(SELECT id FROM account.account WHERE login={login_sql} LIMIT 1);
SET @player_id=(SELECT id FROM player.player WHERE account_id=@account_id AND name={character_sql} LIMIT 1);
DELETE FROM player.item WHERE owner_id=@player_id;
DELETE FROM player.quest WHERE dwPID=@player_id;
DELETE FROM player.affect WHERE dwPID=@player_id;
DELETE FROM player.player_index WHERE id=@account_id;
DELETE FROM player.player WHERE id=@player_id;
DELETE FROM account.account WHERE id=@account_id;
"""
        self.execute(sql)

    def reset_fixture(
        self,
        login: str,
        character: str,
        *,
        map_index: int,
        x: int,
        y: int,
        hp: int = BASE_HP,
        sp: int = BASE_SP,
    ) -> dict[str, Any]:
        """Return the fixture to its fresh-created deterministic baseline."""
        self._guard(login, character)
        validate_position(map_index, x, y)
        _int_field(hp, "hp", 1, VITAL_MAX)
        _int_field(sp, "sp", 1, VITAL_MAX)
        ref = self._player_ref(login, character)
        sql = f"""
DELETE FROM player.item WHERE owner_id={ref};
DELETE FROM player.quest WHERE dwPID={ref};
DELETE FROM player.affect WHERE dwPID={ref};
UPDATE player.player SET
    level=1, level_step=0, exp=0, gold=0, stat_point=0, skill_point=0,
    hp={hp}, mp={sp}, stamina={BASE_STAMINA}, random_hp=0, random_sp=0,
    map_index={map_index}, x={x}, y={y}, z=0,
    exit_x={x}, exit_y={y}, exit_map_index={map_index},
    playtime=0, alignment=0, part_main=0, part_base=0, part_hair=0,
    skill_group=0, quickslot=UNHEX(REPEAT('00', 72)),
    skill_level=UNHEX(REPEAT('00', 1530))
WHERE id={ref};
"""
        self.execute(sql)
        return self._require_state(
            login,
            character,
            {"level": 1, "exp": 0, "map_index": map_index, "x": x, "y": y, "item_count": 0},
        )

    def position(
        self, login: str, character: str, *, map_index: int, x: int, y: int
    ) -> None:
        self._guard(login, character)
        validate_position(map_index, x, y)
        ref = self._player_ref(login, character)
        self.execute(
            f"UPDATE player.player SET map_index={map_index}, x={x}, y={y}, "
            f"exit_x={x}, exit_y={y}, exit_map_index={map_index} WHERE id={ref};"
        )
        self._require_state(
            login, character, {"map_index": map_index, "x": x, "y": y}
        )

    def set_stats(self, login: str, character: str, **stats: Any) -> dict[str, int]:
        self._guard(login, character)
        columns = {
            "level": "level",
            "st": "st",
            "ht": "ht",
            "dx": "dx",
            "iq": "iq",
            "exp": "exp",
            "stat_point": "stat_point",
            "skill_point": "skill_point",
        }
        unknown = set(stats) - set(columns)
        if unknown:
            raise LabError(
                "value_invalid", f"unsupported stat fields: {', '.join(sorted(unknown))}"
            )
        checked = validate_stats(**stats)
        if not checked:
            raise LabError("value_invalid", "set_stats requires at least one field")
        assignments = ", ".join(f"{columns[name]}={value}" for name, value in checked.items())
        ref = self._player_ref(login, character)
        self.execute(f"UPDATE player.player SET {assignments} WHERE id={ref};")
        self._require_state(login, character, checked)
        return checked

    # -- inventory / equipment -------------------------------------------------

    def clear_items(self, login: str, character: str) -> None:
        self._guard(login, character)
        ref = self._player_ref(login, character)
        self.execute(f"DELETE FROM player.item WHERE owner_id={ref};")
        self._require_state(login, character, {"item_count": 0})

    def seed_items(self, login: str, character: str, specs: list[dict[str, Any]]) -> int:
        """Seed exact slots/counts/sockets/attributes from allowlisted specs."""
        self._guard(login, character)
        normalized = [validate_seed_spec(spec) for spec in specs]
        if not normalized:
            raise LabError("value_invalid", "seed_items requires at least one spec")
        seen: set[tuple[str, int]] = set()
        for spec in normalized:
            key = (spec["window"], spec["cell"])
            if key in seen:
                raise LabError(
                    "value_invalid",
                    f"duplicate seed target {spec['window']}[{spec['cell']}]",
                )
            seen.add(key)
        ref = self._player_ref(login, character)
        before_row = self._query_row(f"SELECT COUNT(*) FROM player.item WHERE owner_id={ref};")
        before = int(before_row[0]) if before_row else 0
        self.execute(_seed_insert_sql(login, character, normalized))
        row = self._query_row(f"SELECT COUNT(*) FROM player.item WHERE owner_id={ref};")
        seeded = int(row[0]) if row else 0
        expected = before + len(normalized)
        if seeded != expected:
            raise LabError(
                "postcondition_failed",
                f"expected {expected} total seeded items, found {seeded}",
            )
        return len(normalized)

    def occupied_inventory_cells(self, login: str, character: str) -> set[int]:
        self._guard(login, character)
        ref = self._player_ref(login, character)
        rows = self._query_column(
            f"SELECT pos FROM player.item WHERE owner_id={ref} AND "
            "window='INVENTORY' ORDER BY pos;"
        )
        return {int(row) for row in rows}

    def fill_inventory(
        self,
        login: str,
        character: str,
        *,
        vnum: int,
        count: int = 1,
        sockets: list[int] | None = None,
        attributes: list[dict[str, int]] | None = None,
    ) -> list[int]:
        """Intentionally fill every free inventory cell; the full-inventory hook."""
        self._guard(login, character)
        occupied = self.occupied_inventory_cells(login, character)
        free = [cell for cell in range(INVENTORY_CELLS) if cell not in occupied]
        if not free:
            raise LabError("inventory_full", "no free inventory cells to fill")
        specs = [
            {
                "window": "inventory",
                "cell": cell,
                "vnum": vnum,
                "count": count,
                "sockets": sockets,
                "attributes": attributes,
            }
            for cell in free
        ]
        self.seed_items(login, character, specs)
        return free

    # -- rates / currency / vitals ----------------------------------------------

    def set_rates(self, **rates: int) -> dict[str, int]:
        unknown = set(rates) - set(RATES)
        if unknown:
            raise LabError(
                "value_invalid", f"unsupported rates: {', '.join(sorted(unknown))}"
            )
        if not rates:
            raise LabError("value_invalid", "set_rates requires at least one rate")
        checked = {
            name: _int_field(value, f"rate.{name}", 0, RATE_MAX)
            for name, value in rates.items()
        }
        statements = "; ".join(
            f"UPDATE player.web_admin_rates SET value={value} WHERE name='{name}'"
            for name, value in sorted(checked.items())
        )
        self.execute(statements + ";")
        current = self.rates()
        mismatches = {
            name: (value, current.get(name)) for name, value in checked.items()
            if current.get(name) != value
        }
        if mismatches:
            raise LabError(
                "postcondition_failed", f"rate postcondition failed: {mismatches}"
            )
        return checked

    def reset_yang_hp_sp(
        self,
        login: str,
        character: str,
        *,
        yang: int = 0,
        hp: int = BASE_HP,
        sp: int = BASE_SP,
    ) -> None:
        self._guard(login, character)
        _int_field(yang, "yang", 0, YANG_MAX)
        _int_field(hp, "hp", 1, VITAL_MAX)
        _int_field(sp, "sp", 1, VITAL_MAX)
        ref = self._player_ref(login, character)
        self.execute(
            f"UPDATE player.player SET gold={yang}, hp={hp}, mp={sp} WHERE id={ref};"
        )
        state = self.state(login, character)
        actual = {"gold": yang, "hp": hp, "mp": sp}
        observed = {"gold": self._scalar_gold(login, character), "hp": state.get("hp"), "mp": state.get("mp")}
        mismatches = {k: (v, observed[k]) for k, v in actual.items() if observed[k] != v}
        if mismatches:
            raise LabError(
                "postcondition_failed", f"reset postcondition failed: {mismatches}"
            )

    def _scalar_gold(self, login: str, character: str) -> int:
        ref = self._player_ref(login, character)
        row = self._query_row(f"SELECT gold FROM player.player WHERE id={ref};")
        if not row:
            raise LabError("fixture_missing", "fixture row disappeared")
        return int(row[0])

    def _require_state(
        self, login: str, character: str, expected: dict[str, Any]
    ) -> dict[str, Any]:
        state = self.state(login, character)
        mismatches = {
            key: (value, state.get(key)) for key, value in expected.items()
            if state.get(key) != value
        }
        if mismatches:
            raise LabError(
                "postcondition_failed", f"fixture postcondition failed: {mismatches}"
            )
        return state

    # -- verifier plane ----------------------------------------------------------

    def verifier_snapshot(self, login: str, character: str) -> dict[str, Any]:
        """Authoritative server-side snapshot, labeled ``verifier_only``."""
        self._guard(login, character)
        return {
            "schema_version": 1,
            "provenance": PROVENANCE_VERIFIER,
            "captured_at_utc": isoformat(),
            "state": self.state(login, character),
        }

    def table_presence(self) -> dict[str, bool]:
        presence: dict[str, bool] = {}
        for table in REQUIRED_TABLES:
            try:
                self.execute(f"SELECT 1 FROM {table} LIMIT 1;")
                presence[table] = True
            except RuntimeError:
                presence[table] = False
        return presence

    # -- affect fixtures ---------------------------------------------------------

    def seed_affects(
        self,
        login: str,
        character: str,
        rows: list[dict[str, Any]],
    ) -> int:
        """Seed exact affect rows from allowlisted administrative specs.

        Each row carries the six client-visible GC-126 wire fields
        (``type``, ``apply_on``, ``apply_value``, ``flag``, ``duration``,
        ``sp_cost``).  Only these
        fields are accepted; anything else is a typed rejection.  This is
        administrative/verifier-provenance fixture preparation for the
        naturally attainable affect lifecycle cases -- never a player path.
        """
        self._guard(login, character)
        if not isinstance(rows, list) or not rows:
            raise LabError("value_invalid", "seed_affects requires at least one row")
        normalized: list[tuple[int, int, int, int, int, int]] = []
        seen: set[tuple[int, int]] = set()
        for index, row in enumerate(rows):
            if not isinstance(row, dict):
                raise LabError("value_invalid", f"affect row {index} must be an object")
            unknown = set(row) - set(AFFECT_SEED_FIELDS)
            if unknown:
                raise LabError(
                    "value_invalid",
                    f"affect row {index} rejects fields: {', '.join(sorted(unknown))}",
                )
            missing = set(AFFECT_SEED_FIELDS) - set(row)
            if missing:
                raise LabError(
                    "value_invalid",
                    f"affect row {index} requires fields: {', '.join(sorted(missing))}",
                )
            values = tuple(
                _int_field(row[field], f"affect[{index}].{field}", 0, 0xFFFFFFFF)
                for field in AFFECT_SEED_FIELDS
            )
            key = (values[0], values[1])
            if key in seen:
                raise LabError(
                    "value_invalid",
                    f"duplicate affect wire key type={values[0]} apply_on={values[1]}",
                )
            seen.add(key)
            normalized.append(values)
        ref = self._player_ref(login, character)
        columns = ", ".join(_AFFECT_COLUMNS[field] for field in AFFECT_SEED_FIELDS)
        values_sql = ",\n    ".join(
            "(" + ref + ", " + ", ".join(str(row[index]) for index in range(len(AFFECT_SEED_FIELDS))) + ")"
            for row in normalized
        )
        sql = (
            f"INSERT INTO player.affect (dwPID, {columns}) VALUES\n    {values_sql};"
        )
        self.execute(sql)
        counted = self.affect_count(login, character)
        if counted != len(normalized):
            raise LabError(
                "postcondition_failed",
                f"expected {len(normalized)} seeded affect rows, found {counted}",
            )
        return len(normalized)

    def clear_affects(self, login: str, character: str) -> None:
        self._guard(login, character)
        ref = self._player_ref(login, character)
        self.execute(f"DELETE FROM player.affect WHERE dwPID={ref};")

    def affect_count(self, login: str, character: str) -> int:
        self._guard(login, character)
        ref = self._player_ref(login, character)
        row = self._query_row(f"SELECT COUNT(*) FROM player.affect WHERE dwPID={ref};")
        return int(row[0]) if row else 0

    # -- verifier counters -------------------------------------------------------

    def stack_counts(
        self,
        login: str,
        character: str,
        vnums: list[int],
    ) -> dict[str, Any]:
        """Verifier-only named counters over the fixture's own rows.

        Returns Yang, the authoritative affect-row count, and per-vnum stack
        totals restricted to the caller-supplied vnum list.  No database row
        identifier crosses this boundary; callers build allowlisted summaries.
        """
        self._guard(login, character)
        checked = [
            _int_field(vnum, "stack vnum", 1, VITAL_MAX)
            for vnum in vnums
        ]
        ref = self._player_ref(login, character)
        item_stacks: dict[str, int] = {}
        if checked:
            distinct = sorted(set(checked))
            vnum_list = ", ".join(str(vnum) for vnum in distinct)
            rows = self._query_column(
                f"SELECT vnum, SUM(count) FROM player.item "
                f"WHERE owner_id={ref} AND vnum IN ({vnum_list}) GROUP BY vnum;"
            )
            for line in rows:
                name, _, total = line.partition("\t")
                item_stacks[str(int(name))] = int(total)
        gold_row = self._query_row(f"SELECT gold FROM player.player WHERE id={ref};")
        yang = int(gold_row[0]) if gold_row else 0
        return {
            "yang": yang,
            "affects": self.affect_count(login, character),
            "item_stacks": item_stacks,
        }


#: Semantic window/cell -> window-relative position stored in
#: ``player.item.pos``.
def database_pos(window: str, cell: int) -> int:
    return cell

def wire_pos(window: str, cell: int) -> int:
    """Map a semantic slot to the client's shared inventory/equipment cell."""
    return cell if window == "inventory" else INVENTORY_CELLS + cell


# The seed_items INSERT body is assembled here so every column stays explicit.
def _seed_insert_sql(login: str, character: str, normalized: list[dict[str, Any]]) -> str:
    ref = LabDatabase._player_ref(login, character)
    rows = []
    for spec in sorted(normalized, key=lambda s: (s["window"], s["cell"])):
        sockets = spec["sockets"]
        attributes = list(spec["attributes"]) + [
            {"type": 0, "value": 0} for _ in range(ATTRIBUTE_SLOTS - len(spec["attributes"]))
        ]
        attr_types = ",".join(str(a["type"]) for a in attributes)
        attr_values = ",".join(str(a["value"]) for a in attributes)
        rows.append(
            f"({ref}, '{spec['window'].upper()}', {database_pos(spec['window'], spec['cell'])}, {spec['count']}, "
            f"{spec['vnum']}, {sockets[0]}, {sockets[1]}, {sockets[2]}, "
            f"{attr_types}, {attr_values})"
        )
    columns = (
        "owner_id, window, pos, count, vnum, socket0, socket1, socket2, "
        + ", ".join(f"attrtype{i}" for i in range(ATTRIBUTE_SLOTS))
        + ", "
        + ", ".join(f"attrvalue{i}" for i in range(ATTRIBUTE_SLOTS))
    )
    return f"INSERT INTO player.item ({columns}) VALUES\n    " + ",\n    ".join(rows) + ";"


# --- Environment doctor -------------------------------------------------------

_ENV_LINE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def doctor(database: Any = None, *, root: Path | None = None) -> dict[str, Any]:
    """Runtime/environment readiness check that never emits secret material."""
    root = Path(root) if root is not None else ROOT
    checks: list[dict[str, Any]] = []
    lazy_db = database

    def add(name: str, probe: Any) -> None:
        try:
            detail = probe()
        except BaseException as error:  # noqa: BLE001 - doctor reports everything
            checks.append(
                {
                    "name": name,
                    "ok": False,
                    "detail": _scrub(f"{type(error).__name__}: {error}"),
                }
            )
            return
        checks.append({"name": name, "ok": True, "detail": _scrub(str(detail))})

    def db() -> Any:
        nonlocal lazy_db
        if lazy_db is None:
            lazy_db = LabDatabase()
        return lazy_db

    add("container_runtime", lambda: resolve_container_runtime())

    def check_database() -> str:
        if db().execute("SELECT 1;").strip() != "1":
            raise RuntimeError("unexpected SELECT 1 response")
        return "database reachable"

    def check_tables() -> str:
        presence = db().table_presence()
        missing = [table for table, ok in presence.items() if not ok]
        if missing:
            raise RuntimeError(f"missing tables: {', '.join(missing)}")
        return "all required tables present"

    def check_rates() -> str:
        rates = db().rates()
        if set(rates) != set(RATES):
            raise RuntimeError(f"unexpected server rates: {sorted(rates)}")
        return "rates: " + " ".join(f"{k}={rates[k]}" for k in sorted(rates))

    def check_version() -> str:
        version_path = root / "VERSION"
        version = version_path.read_text(encoding="utf-8").strip()
        if not version:
            raise RuntimeError("VERSION file is empty")
        return f"suite version {version}"

    def check_env_keys() -> str:
        env_path = root / "linux-port" / "docker" / ".env"
        if not env_path.exists():
            raise RuntimeError("linux-port/docker/.env not found")
        names = []
        for line in env_path.read_text(encoding="utf-8").splitlines():
            match = _ENV_LINE.match(line.strip())
            if match:
                names.append(match.group(1))  # key names only, never values
        if not names:
            raise RuntimeError(".env declares no keys")
        return "declared keys: " + ", ".join(sorted(names))

    add("database_reachable", check_database)
    add("required_tables_present", check_tables)
    add("server_rates_readable", check_rates)
    add("suite_version_file", check_version)
    add("environment_keys_declared", check_env_keys)

    def check_fingerprint() -> str:
        digest = server_fingerprint(db()).get("configuration_sha256", "")
        if not isinstance(digest, str) or not _SHA256_RE.fullmatch(digest):
            raise RuntimeError("server configuration fingerprint missing or malformed")
        return f"configuration_sha256={digest}"

    def check_trace_lanes() -> str:
        runs_dir = root / "agent-harness" / "runs"
        try:
            runs_dir.mkdir(parents=True, exist_ok=True)
        except OSError as error:
            raise RuntimeError(f"trace lane root unavailable: {error}") from error
        if not os.access(runs_dir, os.W_OK):
            raise RuntimeError("trace lane root is not writable")
        return "lane root ready: agent-harness/runs/<run-id>/traces"

    def check_fixtures() -> str:
        row = db()._query_row(
            "SELECT COUNT(*) FROM account.account WHERE login LIKE 'm2l%';"
        )
        leftover = int(row[0]) if row else 0
        if leftover:
            raise RuntimeError(
                f"{leftover} leftover lab fixture account(s); run cleanup"
            )
        return "no leftover lab fixtures"

    def check_graphical() -> str:
        tooling = root / "agent-harness" / "browser-agent.js"
        if not tooling.is_file():
            raise RuntimeError(
                "graphical observer tooling missing: agent-harness/browser-agent.js"
            )
        if tooling.stat().st_size <= 0:
            raise RuntimeError("graphical observer tooling is empty")
        return "graphical observer tooling present"

    def check_capabilities() -> str:
        ledger_path = root / "agent-harness" / "capabilities.json"
        if not ledger_path.is_file():
            raise RuntimeError("capability ledger missing: agent-harness/capabilities.json")
        try:
            ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            raise RuntimeError(f"capability ledger unreadable: {error}") from error
        errors = validate_capabilities.validate(ledger, root=root)
        if errors:
            raise RuntimeError(f"capability ledger invalid: {errors[0]}")
        scenarios = len(ledger.get("domains") or {})
        return f"capability ledger valid ({scenarios} scenarios)"

    add("configuration_fingerprint", check_fingerprint)
    add("trace_lanes_ready", check_trace_lanes)
    add("lab_fixtures_clean", check_fixtures)
    add("graphical_tooling_present", check_graphical)
    add("capability_ledger_valid", check_capabilities)

    ok = all(check["ok"] for check in checks)
    return {
        "schema_version": 1,
        "status": "ok" if ok else "degraded",
        "checks": checks,
        "generated_at_utc": isoformat(),
    }


# --- Command line entry point -------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="lab_control",
        description="Host-side Development Lab control plane.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    doctor_parser = subparsers.add_parser(
        "doctor",
        help="report environment readiness without emitting secret material",
    )
    doctor_parser.add_argument(
        "--root",
        type=Path,
        default=None,
        help="suite root override (default: repository root)",
    )
    arguments = parser.parse_args(argv)
    if arguments.command == "doctor":
        report = doctor(root=arguments.root)
        json.dump(report, sys.stdout, indent=2, sort_keys=True)
        sys.stdout.write("\n")
        return 0 if report["status"] == "ok" else 1
    parser.error(f"unknown command: {arguments.command}")  # pragma: no cover
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
