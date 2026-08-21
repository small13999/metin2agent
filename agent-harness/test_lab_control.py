import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

# Guarded bootstrap so both `python3 -m unittest agent-harness/test_*.py`
# (repo root) and discovery from inside agent-harness can import siblings.
TEST_DIR = Path(__file__).resolve().parent
if str(TEST_DIR) not in sys.path:
    sys.path.insert(0, str(TEST_DIR))

import lab_control as lab  # noqa: E402
import validate_capabilities  # noqa: E402


class ScriptedDatabase(lab.LabDatabase):
    """Namespace-guarded LabDatabase with scripted SQL responses."""

    def __init__(self, state=None, responses=None):
        self.runtime = "podman"
        self.container = "metin2-db"
        self.sqls = []
        self.responses = responses or {}
        self.state_value = dict(state or {})
        self.rates_value = {"drop": 100, "exp": 100, "yang": 100}
        self.removed = []

    def execute(self, sql):
        self.sqls.append(sql)
        for needle, value in self.responses.items():
            if needle in sql:
                if isinstance(value, list):
                    return value.pop(0)
                return value
        return ""  # write batches and unscripted statements succeed silently

    def state(self, _login, _character):
        return dict(self.state_value)

    def rates(self):
        return dict(self.rates_value)

    def remove_fixture(self, login, character):
        self.removed.append((login, character))


IDENTITY = {
    "login": "m2labcdef1234",
    "character": "M2LABCDEF1234",
    "password": "".join(chr(112) for _ in range(lab.PASSWORD_LENGTH)),
}


def fixture_state(**overrides):
    state = {
        "player_id": 1,
        "account_id": 2,
        "character": IDENTITY["character"],
        "level": 1,
        "exp": 0,
        "map_index": 41,
        "x": 957300,
        "y": 255200,
        "hp": lab.BASE_HP,
        "mp": lab.BASE_SP,
        "item_count": 0,
        "quest_state_count": 0,
        "account_empire": 1,
        "character_empire": 1,
    }
    state.update(overrides)
    return state


def valid_capability_ledger(harness_dir: Path) -> dict:
    """Minimal capability ledger that passes validate_capabilities.validate."""
    (harness_dir / "evidence-note.txt").write_text(
        "mechanical checkpoint note\n", encoding="utf-8"
    )
    commit = "a" * 40

    def domain(name: str) -> dict:
        return {
            "scenario_id": name,
            "implementation": {"status": "implemented"},
            "unit_tests": {"status": "passed"},
            "live_server_dispatch": {"status": "not_run"},
            "graphical_observer": {"status": "not_run"},
            "exact_reference_client_comparison": {"status": "not_run"},
            "strict_benchmark": {"eligible": False, "blockers": ["not attempted"]},
            "evidence": [
                {
                    "path": "agent-harness/evidence-note.txt",
                    "tracked": True,
                    "source_commit": commit,
                    "date": "2026-08-21",
                    "type": "implementation",
                    "dimensions": ["implementation"],
                    "scope": "current",
                    "outcome": "passed",
                }
            ],
        }

    return {
        "schema_version": 3,
        "source_commit": commit,
        "generated_at": "2026-08-21T00:00:00Z",
        "domains": {
            name: domain(name)
            for name in sorted(validate_capabilities.REQUIRED_SCENARIOS)
        },
    }


class NamespaceTests(unittest.TestCase):
    def test_generated_identity_matches_strict_namespace(self):
        identity = lab.generate_identity()
        self.assertRegex(identity["login"], lab.LAB_LOGIN_RE)
        self.assertRegex(identity["character"], lab.LAB_CHARACTER_RE)
        self.assertEqual(len(identity["password"]), lab.PASSWORD_LENGTH)
        lab.validate_namespace(identity["login"], identity["character"])

    def test_benchmark_and_foreign_identities_rejected(self):
        for login, character in (
            ("m2b1234abcd", "M2B1234ABCD"),  # benchmark namespace
            ("admin", "ADMIN"),
            ("m2labc", "M2LABC"),  # too short
            ("m2labcdef12345", "M2LABCDEF12345"),  # too long
            ("m2lzzzzzzzzzz", "M2LZZZZZZZZZZ"),  # not hex
            ("m2labcdef1234", "m2labcdef1234"),  # character must be upper
            ("m2labcdef1234; DROP TABLE x", "M2LABCDEF1234"),
        ):
            with self.assertRaises(lab.LabError) as caught:
                lab.validate_namespace(login, character)
            self.assertEqual(caught.exception.code, "namespace_rejected")


class ValueValidationTests(unittest.TestCase):
    def test_position_bounds(self):
        lab.validate_position(41, 957300, 255200)
        for map_index, x, y in ((65536, 0, 0), (-1, 0, 0), (41, -5, 0), (41, 0, True)):
            with self.assertRaises(lab.LabError) as caught:
                lab.validate_position(map_index, x, y)
            self.assertEqual(caught.exception.code, "value_invalid")

    def test_natural_stat_bounds(self):
        checked = lab.validate_stats(level=50, st=90, ht=40, dx=40, iq=90, exp=1000)
        self.assertEqual(checked["level"], 50)
        for kwargs in (
            {"level": 0},
            {"level": lab.NATURAL_MAX_LEVEL + 1},
            {"st": lab.STAT_MAX + 1},
            {"ht": 0},
            {"exp": -1},
            {"stat_point": True},
        ):
            with self.assertRaises(lab.LabError):
                lab.validate_stats(**kwargs)

    def test_seed_spec_normalization(self):
        spec = lab.validate_seed_spec({
            "window": "inventory",
            "cell": 12,
            "vnum": 1234,
            "count": 20,
            "attributes": [{"type": 1, "value": 1500}],
        })
        self.assertEqual(spec["sockets"], [0, 0, 0])
        self.assertEqual(spec["attributes"], [{"type": 1, "value": 1500}])

    def test_seed_spec_rejections(self):
        base = {"window": "inventory", "cell": 0, "vnum": 10}
        cases = [
            {"window": "ground", "cell": 0, "vnum": 10},
            {**base, "cell": 90},  # inventory has 90 cells (0..89)
            {**base, "window": "equipment", "cell": 32},
            {**base, "vnum": 0},
            {**base, "count": 0},
            {**base, "count": 201},  # stack maximum is 200
            {**base, "sockets": [0, 0]},
            {**base, "sockets": [0, 0, 2**31]},
            {**base, "attributes": [{"type": 1, "value": 0}] * 8},
            {**base, "attributes": [{"type": 256, "value": 0}]},
            {**base, "attributes": [{"type": 1, "value": 32768}]},
            {**base, "cell": "3"},
        ]
        for spec in cases:
            with self.assertRaises(lab.LabError) as caught:
                lab.validate_seed_spec(spec)
            self.assertEqual(caught.exception.code, "value_invalid", str(spec))


class FixtureSqlTests(unittest.TestCase):
    def test_create_fixture_success_sql_shape(self):
        db = ScriptedDatabase(
            state=fixture_state(),
            responses={"EXISTS(SELECT 1": "0\t0"},
        )
        state = db.create_fixture(IDENTITY, map_index=41, x=957300, y=255200)
        self.assertEqual(state["level"], 1)
        joined = "\n".join(db.sqls)
        self.assertIn("INSERT INTO account.account", joined)
        self.assertIn("PASSWORD(", joined)
        self.assertIn("INSERT INTO player.player_index", joined)
        self.assertEqual(joined.count(IDENTITY["password"]), 1)

    def test_create_fixture_rolls_back_on_postcondition_failure(self):
        db = ScriptedDatabase(
            state=fixture_state(level=7),
            responses={"EXISTS(SELECT 1": "0\t0"},
        )
        with self.assertRaises(lab.LabError) as caught:
            db.create_fixture(IDENTITY, map_index=41, x=957300, y=255200)
        self.assertEqual(caught.exception.code, "postcondition_failed")
        self.assertEqual(db.removed, [(IDENTITY["login"], IDENTITY["character"])])

    def test_create_fixture_rejects_existing(self):
        db = ScriptedDatabase(responses={"EXISTS(SELECT 1": "1\t0"})
        with self.assertRaises(lab.LabError) as caught:
            db.create_fixture(IDENTITY, map_index=41, x=957300, y=255200)
        self.assertEqual(caught.exception.code, "fixture_exists")

    def test_remove_fixture_guard_is_independent_of_caller(self):
        db = ScriptedDatabase()
        with self.assertRaises(lab.LabError) as caught:
            lab.LabDatabase.remove_fixture(db, "m2b1234abcd", "M2B1234ABCD")
        self.assertEqual(caught.exception.code, "namespace_rejected")

    def test_seed_items_builds_full_column_insert(self):
        db = ScriptedDatabase(responses={"SELECT COUNT(*) FROM player.item": ["0", "2"]})
        seeded = db.seed_items(IDENTITY["login"], IDENTITY["character"], [
            {"window": "inventory", "cell": 12, "vnum": 1234, "count": 20,
             "attributes": [{"type": 1, "value": 1500}]},
            {"window": "equipment", "cell": 4, "vnum": 10, "count": 1,
             "sockets": [0, 0, 1]},
        ])
        self.assertEqual(seeded, 2)
        insert = next(sql for sql in db.sqls if sql.startswith("INSERT INTO player.item"))
        self.assertIn("socket0, socket1, socket2", insert)
        self.assertIn("attrtype0", insert)
        self.assertIn("attrvalue6", insert)
        self.assertIn("'INVENTORY'", insert)
        self.assertIn("'EQUIPMENT'", insert)
        self.assertIn("1500,0,0,0,0,0,0)", insert.replace("\n", " "))

    def test_equipment_seeds_store_window_relative_positions(self):
        db = ScriptedDatabase(responses={"SELECT COUNT(*) FROM player.item": ["0", "3"]})
        db.seed_items(IDENTITY["login"], IDENTITY["character"], [
            {"window": "inventory", "cell": 12, "vnum": 1234},
            {"window": "equipment", "cell": 0, "vnum": 10},
            {"window": "equipment", "cell": 31, "vnum": 10},
        ])
        insert = next(sql for sql in db.sqls if sql.startswith("INSERT INTO player.item"))
        flat = insert.replace("\n", " ")
        self.assertIn("'INVENTORY', 12,", flat)
        self.assertIn("'EQUIPMENT', 0,", flat)
        self.assertIn("'EQUIPMENT', 31,", flat)
        self.assertNotIn("'EQUIPMENT', 90,", flat)
        self.assertNotIn("'EQUIPMENT', 121,", flat)

    def test_seed_items_rejects_duplicate_cells(self):
        db = ScriptedDatabase()
        with self.assertRaises(lab.LabError) as caught:
            db.seed_items(IDENTITY["login"], IDENTITY["character"], [
                {"window": "inventory", "cell": 3, "vnum": 10},
                {"window": "inventory", "cell": 3, "vnum": 11},
            ])
        self.assertEqual(caught.exception.code, "value_invalid")

    def test_seed_items_postcondition_counts_rows(self):
        db = ScriptedDatabase(responses={"SELECT COUNT(*) FROM player.item": ["0", "1"]})
        with self.assertRaises(lab.LabError) as caught:
            db.seed_items(IDENTITY["login"], IDENTITY["character"], [
                {"window": "inventory", "cell": 0, "vnum": 10},
                {"window": "inventory", "cell": 1, "vnum": 10},
            ])
        self.assertEqual(caught.exception.code, "postcondition_failed")

    def test_fill_inventory_targets_only_free_cells(self):
        occupied = "\n".join(str(cell) for cell in range(3))
        db = ScriptedDatabase(
            responses={
                "ORDER BY pos": occupied,
                "SELECT COUNT(*) FROM player.item": ["3", "90"],
            }
        )
        free = db.fill_inventory(IDENTITY["login"], IDENTITY["character"], vnum=27001, count=10)
        self.assertEqual(free[0], 3)
        self.assertEqual(len(free), lab.INVENTORY_CELLS - 3)
        insert = next(sql for sql in db.sqls if sql.startswith("INSERT INTO player.item"))
        self.assertIn(", 'INVENTORY', 89,", insert.replace("\n", " ").replace("  ", " "))
        self.assertNotIn(", 'INVENTORY', 0,", insert)

    def test_fill_inventory_reports_full(self):
        occupied = "\n".join(str(cell) for cell in range(lab.INVENTORY_CELLS))
        db = ScriptedDatabase(responses={"ORDER BY pos": occupied})
        with self.assertRaises(lab.LabError) as caught:
            db.fill_inventory(IDENTITY["login"], IDENTITY["character"], vnum=27001)
        self.assertEqual(caught.exception.code, "inventory_full")

    def test_reset_yang_hp_sp_updates_and_verifies(self):
        db = ScriptedDatabase(
            state=fixture_state(hp=100, mp=60), responses={"SELECT gold": "500"}
        )
        db.reset_yang_hp_sp(IDENTITY["login"], IDENTITY["character"], yang=500, hp=100, sp=60)
        update = next(sql for sql in db.sqls if sql.startswith("UPDATE player.player SET gold="))
        self.assertIn("gold=500", update)
        self.assertIn("hp=100", update)
        self.assertIn("mp=60", update)

    def test_reset_yang_hp_sp_postcondition_failure(self):
        db = ScriptedDatabase(state=fixture_state(), responses={"SELECT gold": "999"})
        with self.assertRaises(lab.LabError) as caught:
            db.reset_yang_hp_sp(IDENTITY["login"], IDENTITY["character"])
        self.assertEqual(caught.exception.code, "postcondition_failed")

    def test_set_rates_allowlist_and_bounds(self):
        db = ScriptedDatabase()
        db.rates_value = {"drop": 200, "exp": 100, "yang": 100}
        applied = db.set_rates(drop=200)
        self.assertEqual(applied, {"drop": 200})
        update = next(sql for sql in db.sqls if "web_admin_rates" in sql)
        self.assertIn("name='drop'", update)
        for kwargs in ({"gold": 100}, {"drop": lab.RATE_MAX + 1}, {}):
            with self.assertRaises(lab.LabError):
                db.set_rates(**kwargs)

    def test_set_stats_validates_and_updates(self):
        db = ScriptedDatabase(state=fixture_state(level=50, st=90))
        checked = db.set_stats(IDENTITY["login"], IDENTITY["character"], level=50, st=90)
        self.assertEqual(checked, {"level": 50, "st": 90})
        update = next(sql for sql in db.sqls if sql.startswith("UPDATE player.player SET level="))
        self.assertIn("level=50", update)
        with self.assertRaises(lab.LabError):
            db.set_stats(IDENTITY["login"], IDENTITY["character"], gold=100)
        with self.assertRaises(lab.LabError):
            db.set_stats(IDENTITY["login"], IDENTITY["character"], level=lab.NATURAL_MAX_LEVEL + 1)

    def test_clear_items_requires_empty_after(self):
        db = ScriptedDatabase(state=fixture_state(item_count=0))
        db.clear_items(IDENTITY["login"], IDENTITY["character"])
        delete = next(sql for sql in db.sqls if sql.startswith("DELETE FROM player.item"))
        self.assertIn("owner_id=", delete)

    def test_verifier_snapshot_labels_provenance(self):
        db = ScriptedDatabase(state=fixture_state())
        snapshot = db.verifier_snapshot(IDENTITY["login"], IDENTITY["character"])
        self.assertEqual(snapshot["schema_version"], 1)
        self.assertEqual(snapshot["provenance"], lab.PROVENANCE_VERIFIER)
        self.assertEqual(snapshot["state"]["level"], 1)


class PartialTablesDatabase(ScriptedDatabase):
    def execute(self, sql):
        if "player.affect" in sql:
            raise RuntimeError("no such table: player.affect")
        return "1"

    def rates(self):
        return {"drop": 100, "exp": 100, "yang": 100}

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        (self.root / "VERSION").write_text("test-suite-1\n", encoding="utf-8")
        env_dir = self.root / "linux-port" / "docker"
        env_dir.mkdir(parents=True)
        (env_dir / ".env").write_text(
            "M2_CHANNELS=2\nDB_PASSWORD=supersecret-value\n", encoding="utf-8"
        )
        harness_dir = self.root / "agent-harness"
        harness_dir.mkdir()
        (harness_dir / "browser-agent.js").write_text(
            "// graphical observer tooling\n", encoding="utf-8"
        )
        (harness_dir / "capabilities.json").write_text(
            json.dumps(valid_capability_ledger(harness_dir)), encoding="utf-8"
        )
        self._original_resolver = lab.resolve_container_runtime
        lab.resolve_container_runtime = lambda *args, **kwargs: "podman"

    def tearDown(self):
        lab.resolve_container_runtime = self._original_resolver
        self.temp.cleanup()

    def test_healthy_environment_reports_ok_without_secrets(self):
        database = ScriptedDatabase(responses={"SELECT 1": "1"})
        report = lab.doctor(database, root=self.root)
        self.assertEqual(report["schema_version"], 1)
        self.assertEqual(report["status"], "ok")
        names = [check["name"] for check in report["checks"]]
        self.assertEqual(
            names,
            [
                "container_runtime",
                "database_reachable",
                "required_tables_present",
                "server_rates_readable",
                "suite_version_file",
                "environment_keys_declared",
                "configuration_fingerprint",
                "trace_lanes_ready",
                "lab_fixtures_clean",
                "graphical_tooling_present",
                "capability_ledger_valid",
            ],
        )
        serialized = json.dumps(report)
        self.assertNotIn("supersecret-value", serialized)
        env_check = next(c for c in report["checks"] if c["name"] == "environment_keys_declared")
        self.assertIn("DB_PASSWORD", env_check["detail"])  # key name only
        self.assertNotIn("supersecret", env_check["detail"])
        fingerprint = next(
            c for c in report["checks"] if c["name"] == "configuration_fingerprint"
        )
        self.assertRegex(fingerprint["detail"], r"configuration_sha256=[0-9a-f]{64}")

    def test_degraded_report_scrubs_credentials_from_errors(self):
        class FailingDatabase:
            def execute(self, _sql):
                raise RuntimeError("mariadb: access denied for -pSekrit123@localhost")

        report = lab.doctor(FailingDatabase(), root=self.root)
        self.assertEqual(report["status"], "degraded")
        serialized = json.dumps(report)
        self.assertNotIn("Sekrit123", serialized)
        self.assertIn("[scrubbed]", serialized)
        db_check = next(c for c in report["checks"] if c["name"] == "database_reachable")
        self.assertFalse(db_check["ok"])

    def test_missing_tables_listed_by_name_only(self):
        database = PartialTablesDatabase(responses={})
        report = lab.doctor(database, root=self.root)
        tables_check = next(c for c in report["checks"] if c["name"] == "required_tables_present")
        self.assertFalse(tables_check["ok"])
        self.assertIn("player.affect", tables_check["detail"])

    def test_stale_lab_fixtures_fail_readiness(self):
        database = ScriptedDatabase(responses={"SELECT 1": "1", "LIKE 'm2l%'": "2"})
        report = lab.doctor(database, root=self.root)
        self.assertEqual(report["status"], "degraded")
        fixtures_check = next(
            c for c in report["checks"] if c["name"] == "lab_fixtures_clean"
        )
        self.assertFalse(fixtures_check["ok"])
        self.assertIn("2 leftover lab fixture", fixtures_check["detail"])

    def test_invalid_capability_ledger_fails_readiness(self):
        harness_dir = self.root / "agent-harness"
        (harness_dir / "capabilities.json").write_text(
            json.dumps({"schema_version": 2}), encoding="utf-8"
        )
        database = ScriptedDatabase(responses={"SELECT 1": "1", "LIKE 'm2l%'": "0"})
        report = lab.doctor(database, root=self.root)
        self.assertEqual(report["status"], "degraded")
        capability_check = next(
            c for c in report["checks"] if c["name"] == "capability_ledger_valid"
        )
        self.assertFalse(capability_check["ok"])
        self.assertIn("schema_version", capability_check["detail"])


class CommandLineTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        (self.root / "VERSION").write_text("test-suite-1\n", encoding="utf-8")
        env_dir = self.root / "linux-port" / "docker"
        env_dir.mkdir(parents=True)
        (env_dir / ".env").write_text("M2_CHANNELS=2\n", encoding="utf-8")
        harness_dir = self.root / "agent-harness"
        harness_dir.mkdir()
        (harness_dir / "browser-agent.js").write_text("// observer\n", encoding="utf-8")
        (harness_dir / "capabilities.json").write_text(
            json.dumps(valid_capability_ledger(harness_dir)), encoding="utf-8"
        )

    def tearDown(self):
        self.temp.cleanup()

    def test_doctor_command_writes_json_report_and_exit_zero(self):
        database = ScriptedDatabase(responses={"SELECT 1": "1", "LIKE 'm2l%'": "0"})
        with mock.patch.object(lab, "LabDatabase", lambda: database):
            buffer = io.StringIO()
            with contextlib.redirect_stdout(buffer):
                code = lab.main(["doctor", "--root", str(self.root)])
        self.assertEqual(code, 0)
        report = json.loads(buffer.getvalue())
        self.assertEqual(report["status"], "ok")
        names = [check["name"] for check in report["checks"]]
        self.assertIn("capability_ledger_valid", names)

    def test_doctor_command_exits_nonzero_when_degraded_without_secrets(self):
        class FailingDatabase:
            def execute(self, _sql):
                raise RuntimeError("mariadb: access denied for -pSekrit123@localhost")

        with mock.patch.object(lab, "LabDatabase", lambda: FailingDatabase()):
            buffer = io.StringIO()
            with contextlib.redirect_stdout(buffer):
                code = lab.main(["doctor", "--root", str(self.root)])
        self.assertEqual(code, 1)
        serialized = buffer.getvalue()
        report = json.loads(serialized)
        self.assertEqual(report["status"], "degraded")
        self.assertNotIn("Sekrit123", serialized)


class ProvenanceTests(unittest.TestCase):
    def test_records_phase_operation_namespace_and_label(self):
        log = lab.ProvenanceLog()
        entry = log.record(
            "seed_items",
            {"login": "m2labcdef1234", "character": "M2LABCDEF1234"},
            lab.PROVENANCE_ADMINISTRATIVE,
            "administrative_setup",
        )
        self.assertEqual(entry["operation"], "seed_items")
        self.assertEqual(entry["phase"], "administrative_setup")
        self.assertEqual(entry["provenance"], "administrative_setup")
        self.assertEqual(entry["namespace"]["login"], "m2labcdef1234")
        self.assertNotIn("password", entry)
        log.record("verifier_snapshot", {}, lab.PROVENANCE_VERIFIER, "verifier_checks")
        self.assertEqual(log.counts(), {"administrative_setup": 1, "verifier_only": 1})

    def test_unknown_provenance_label_rejected(self):
        log = lab.ProvenanceLog()
        with self.assertRaises(lab.LabError) as caught:
            log.record("op", {}, "gm_command", "administrative_setup")
        self.assertEqual(caught.exception.code, "value_invalid")

    def test_scrub_removes_credential_fragments(self):
        scrubbed = lab._scrub("error near PASSWORD('hunter2') with password=abc token: xyz")
        self.assertNotIn("hunter2", scrubbed)
        self.assertNotIn("abc", scrubbed.replace("[scrubbed]", ""))
        self.assertIn("PASSWORD([scrubbed])", scrubbed)

    def test_entries_bounded_with_eviction(self):
        log = lab.ProvenanceLog(limit=3)
        for index in range(5):
            log.record(
                f"op-{index}",
                {},
                lab.PROVENANCE_ADMINISTRATIVE,
                "administrative_setup",
            )
        self.assertEqual(len(log.entries), 3)
        self.assertEqual(
            [entry["operation"] for entry in log.entries], ["op-2", "op-3", "op-4"]
        )
        self.assertEqual(lab.ProvenanceLog().limit, lab.PROVENANCE_HISTORY_LIMIT)


class ProvenanceBoundTests(unittest.TestCase):
    def test_default_history_is_bounded_at_the_doctrine_limit(self):
        log = lab.ProvenanceLog()
        total = lab.PROVENANCE_HISTORY_LIMIT + 1
        for index in range(total):
            log.record(
                f"op-{index}",
                {},
                lab.PROVENANCE_ADMINISTRATIVE,
                "administrative_setup",
            )
        self.assertEqual(len(log.entries), lab.PROVENANCE_HISTORY_LIMIT)
        self.assertEqual(log.entries[0]["operation"], "op-1")
        self.assertEqual(log.entries[-1]["operation"], f"op-{total - 1}")


class EquipmentPositionTests(unittest.TestCase):
    def test_seed_items_writes_normalized_db_slots_for_equipment(self):
        db = ScriptedDatabase(responses={"SELECT COUNT(*) FROM player.item": ["0", "2"]})
        seeded = db.seed_items(IDENTITY["login"], IDENTITY["character"], [
            {"window": "equipment", "cell": 4, "vnum": 10},
            {"window": "equipment", "cell": 7, "vnum": 70043},
        ])
        self.assertEqual(seeded, 2)
        flat = "\n".join(db.sqls).replace("\n", " ")
        self.assertIn("'EQUIPMENT', 4,", flat)
        self.assertIn("'EQUIPMENT', 7,", flat)
        self.assertNotIn("'EQUIPMENT', 94,", flat)
        self.assertNotIn("'EQUIPMENT', 97,", flat)

    def test_wire_namespace_mapping_stays_absolute(self):
        self.assertEqual(lab.wire_pos("inventory", 12), 12)
        self.assertEqual(lab.wire_pos("equipment", 4), 94)
        self.assertEqual(lab.wire_pos("equipment", 31), 121)



class AffectFixtureTests(unittest.TestCase):
    """Narrow Lab-only affect preparation and verifier counters."""
    def _db(self, responses=None):
        return ScriptedDatabase(responses=responses or {})

    def test_seed_affects_writes_exact_wire_columns(self):
        db = self._db(
            # First read: pre-count; second read: postcondition after INSERT.
            {"SELECT COUNT(*) FROM player.affect": ["1"]},
        )
        seeded = db.seed_affects(
            IDENTITY["login"],
            IDENTITY["character"],
            [
                {
                    "type": 1,
                    "apply_on": 2,
                    "apply_value": 100,
                    "flag": 0,
                    "duration": 30,
                    "sp_cost": 0,
                }
            ],
        )
        self.assertEqual(seeded, 1)
        sql = "\n".join(db.sqls)
        self.assertIn("INSERT INTO player.affect (dwPID,", sql)
        # The exact live schema column names, mapped from the wire fields.
        for column in lab._AFFECT_COLUMNS.values():
            self.assertIn(column, sql)

    def test_seed_affects_rejects_unknown_and_missing_fields(self):
        db = self._db()
        with self.assertRaises(lab.LabError) as caught:
            db.seed_affects(
                IDENTITY["login"],
                IDENTITY["character"],
                [{"type": 1, "apply_on": 2, "owner_id": 7}],
            )
        self.assertEqual(caught.exception.code, "value_invalid")
        with self.assertRaises(lab.LabError) as caught:
            db.seed_affects(
                IDENTITY["login"],
                IDENTITY["character"],
                [{"type": 1}],
            )
        self.assertEqual(caught.exception.code, "value_invalid")
        self.assertEqual(db.sqls, [])

    def test_seed_affects_rejects_duplicate_wire_keys(self):
        db = self._db()
        row = {"type": 1, "apply_on": 2, "apply_value": 1, "flag": 0,
               "duration": 30, "sp_cost": 0}
        with self.assertRaises(lab.LabError) as caught:
            db.seed_affects(IDENTITY["login"], IDENTITY["character"], [row, dict(row)])
        self.assertEqual(caught.exception.code, "value_invalid")

    def test_seed_affects_postcondition_counts_rows(self):
        db = self._db({"SELECT COUNT(*) FROM player.affect": ["0", "0"]})
        with self.assertRaises(lab.LabError) as caught:
            db.seed_affects(
                IDENTITY["login"],
                IDENTITY["character"],
                [{"type": 1, "apply_on": 2, "apply_value": 1, "flag": 0,
                  "duration": 30, "sp_cost": 0}],
            )
        self.assertEqual(caught.exception.code, "postcondition_failed")

    def test_stack_counts_returns_named_counters_without_row_ids(self):
        db = self._db(
            {
                "GROUP BY vnum": ["27001\t10\n27002\t5"],
                "SELECT gold FROM player.player": ["1000"],
                "SELECT COUNT(*) FROM player.affect": ["2"],
            }
        )
        counts = db.stack_counts(IDENTITY["login"], IDENTITY["character"], [27001, 27002])
        self.assertEqual(
            counts,
            {"yang": 1000, "affects": 2, "item_stacks": {"27001": 10, "27002": 5}},
        )
        flat = "\n".join(db.sqls)
        # Queries scope by the namespace-guarded subselect; the returned
        # counters carry names only, never a database row identifier.
        self.assertIn("GROUP BY vnum", flat)
        blob = json.dumps(counts)
        for forbidden in ("player_id", "account_id", "owner_id"):
            self.assertNotIn(forbidden, blob)
    def test_clear_affects_deletes_only_fixture_rows(self):
        db = self._db()
        db.clear_affects(IDENTITY["login"], IDENTITY["character"])
        self.assertIn("DELETE FROM player.affect WHERE dwPID=", "\n".join(db.sqls))


if __name__ == "__main__":
    unittest.main()
