import importlib.util
import json
import os
import sys
import tempfile
import unittest
from types import SimpleNamespace
from pathlib import Path

MODULE_PATH = Path(__file__).with_name("fixture_guard.py")
SPEC = importlib.util.spec_from_file_location("fixture_guard", MODULE_PATH)
fixture_guard = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
sys.modules["fixture_guard"] = fixture_guard
SPEC.loader.exec_module(fixture_guard)

TEST_BOT_PASSWORD = "unit-" + "bot-only"
TEST_OBSERVER_PASSWORD = "unit-" + "observer"


CREDENTIALS = fixture_guard.FixtureCredentials(
    bot_login="agentcombotest",
    bot_password=TEST_BOT_PASSWORD,
    bot_character="AgentComboBot",
    observer_login="comboobserver",
    observer_password=TEST_OBSERVER_PASSWORD,
    observer_character="ComboObserver",
)


class FixtureGuardCredentialsTests(unittest.TestCase):
    def test_credentials_round_trip_is_private(self):
        with tempfile.TemporaryDirectory() as directory:
            path = fixture_guard.write_credentials(CREDENTIALS, Path(directory) / "creds.json")
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            loaded = fixture_guard.load_credentials(path)
        self.assertEqual(loaded, CREDENTIALS)

    def test_benchmark_fixture_contains_only_ready_session_fields(self):
        with tempfile.TemporaryDirectory() as directory:
            path = fixture_guard.write_benchmark_fixture(
                CREDENTIALS, Path(directory) / "fixture.json"
            )
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(
                json.loads(path.read_text(encoding="utf-8")),
                {
                    "login": CREDENTIALS.bot_login,
                    "password": TEST_BOT_PASSWORD,
                    "character": CREDENTIALS.bot_character,
                },
            )

    def test_credentials_file_with_broad_permissions_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = fixture_guard.write_credentials(CREDENTIALS, Path(directory) / "creds.json")
            path.chmod(0o644)
            with self.assertRaisesRegex(fixture_guard.FixtureGuardError, "mode 0600"):
                fixture_guard.load_credentials(path)

    def test_credentials_schema_rejects_extra_fields(self):
        value = CREDENTIALS.as_dict()
        value["unexpected"] = "value"
        with self.assertRaisesRegex(fixture_guard.FixtureGuardError, "invalid schema"):
            fixture_guard.FixtureCredentials.from_dict(value)

    def test_identity_assertion_accepts_fixture(self):
        fixture_guard.assert_fixture_identity(
            CREDENTIALS,
            login=CREDENTIALS.bot_login,
            character=CREDENTIALS.bot_character,
        )

    def test_identity_assertion_rejects_personal_account(self):
        with self.assertRaises(fixture_guard.FixtureGuardError) as raised:
            fixture_guard.assert_fixture_identity(CREDENTIALS, login="someones-personal", character=None)
        self.assertIn("not_isolated_fixture", str(raised.exception))

    def test_identity_assertion_rejects_foreign_character(self):
        with self.assertRaises(fixture_guard.FixtureGuardError) as raised:
            fixture_guard.assert_fixture_identity(CREDENTIALS, character="PersonalMain")
        self.assertIn("not_isolated_fixture", str(raised.exception))

    def test_missing_credentials_file_fails_closed(self):
        with self.assertRaises(fixture_guard.FixtureGuardError):
            fixture_guard.load_credentials("/nonexistent/creds.json")

    def test_world_assertion_accepts_jinno_creation_area(self):
        fixture_guard.assert_fixture_world(
            {"player": {"empire": 3, "x": 957300, "y": 255200}}
        )

    def test_world_assertion_accepts_private_pickup_area(self):
        fixture_guard.assert_fixture_world(
            {"player": {"empire": 3, "x": 952500, "y": 252500}}
        )
    def test_world_assertion_accepts_private_movement_area(self):
        fixture_guard.assert_fixture_world(
            {"player": {"empire": 3, "x": 955400, "y": 253000}}
        )


    def test_world_assertion_rejects_red_character_on_jinno_map(self):
        with self.assertRaises(fixture_guard.FixtureGuardError) as raised:
            fixture_guard.assert_fixture_world(
                {"player": {"empire": 1, "x": 957300, "y": 255200}}
            )
        self.assertIn("not_jinno_fixture", str(raised.exception))

    def test_world_assertion_rejects_teleported_jinno_character(self):
        with self.assertRaises(fixture_guard.FixtureGuardError) as raised:
            fixture_guard.assert_fixture_world(
                {"player": {"empire": 3, "x": 964143, "y": 291710}}
            )
        self.assertIn("not_jinno_spawn", str(raised.exception))


class FixtureGuardLockTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.old_spool = os.environ.get("M2_AGENT_SPOOL_DIR")
        os.environ["M2_AGENT_SPOOL_DIR"] = self.temp.name

    def tearDown(self):
        if self.old_spool:
            os.environ["M2_AGENT_SPOOL_DIR"] = self.old_spool
        else:
            os.environ.pop("M2_AGENT_SPOOL_DIR", None)
        self.temp.cleanup()

    def test_account_lock_excludes_second_run(self):
        lock = fixture_guard.acquire_account_lock("run-one", CREDENTIALS)
        self.assertTrue(lock.is_file())
        with self.assertRaises(fixture_guard.FixtureGuardError) as raised:
            fixture_guard.acquire_account_lock("run-two", CREDENTIALS)
        self.assertIn("session_lock_busy", str(raised.exception))
        fixture_guard.release_account_lock("run-one", CREDENTIALS)
        self.assertFalse(lock.exists())

    def test_proved_dead_process_lock_is_replaced(self):
        lock_root = Path(self.temp.name) / "locks"
        lock_root.mkdir()
        lock = lock_root / f"{CREDENTIALS.bot_login}.lock"
        lock.write_text(
            json.dumps({"run_id": "dead-run", "pid": 999_999_999}),
            encoding="utf-8",
        )
        acquired = fixture_guard.acquire_account_lock("new-run", CREDENTIALS)
        self.assertEqual(
            json.loads(acquired.read_text(encoding="utf-8"))["run_id"],
            "new-run",
        )
        fixture_guard.release_account_lock("new-run", CREDENTIALS)

    def test_unproved_legacy_lock_is_not_removed(self):
        lock_root = Path(self.temp.name) / "locks"
        lock_root.mkdir()
        lock = lock_root / f"{CREDENTIALS.bot_login}.lock"
        lock.write_text("legacy-run\n", encoding="utf-8")
        with self.assertRaisesRegex(fixture_guard.FixtureGuardError, "session_lock_busy"):
            fixture_guard.acquire_account_lock("new-run", CREDENTIALS)

    def test_release_refuses_wrong_owner(self):
        fixture_guard.acquire_account_lock("run-one", CREDENTIALS)
        with self.assertRaises(fixture_guard.FixtureGuardError):
            fixture_guard.release_account_lock("run-other", CREDENTIALS)
        fixture_guard.release_account_lock("run-one", CREDENTIALS)

    def test_run_marker_is_written_private(self):
        marker = fixture_guard.create_run_marker("run-three", CREDENTIALS)
        self.assertEqual(marker.stat().st_mode & 0o777, 0o600)
        self.assertIn("AgentComboBot", marker.read_text(encoding="utf-8"))


class FixtureGuardPreemptionTests(unittest.TestCase):
    @staticmethod
    def which(name):
        return f"/usr/bin/{name}" if name in {"podman", "docker"} else None

    @staticmethod
    def success(command, **_kwargs):
        core = command[-1]
        line = f"ENTEREGAME : {CREDENTIALS.bot_character} fixture\n"
        count = 2 if core.endswith("/first/syslog") else 0
        return SimpleNamespace(returncode=0, stdout=(line * count).encode(), stderr=b"")

    def test_podman_and_docker_are_supported(self):
        podman = fixture_guard.game_entergame_evidence(
            CREDENTIALS, runtime="podman", runner=self.success, which=self.which
        )
        docker = fixture_guard.game_entergame_evidence(
            CREDENTIALS, runtime="docker", runner=self.success, which=self.which
        )
        self.assertEqual((podman["runtime"], docker["runtime"]), ("podman", "docker"))

    def test_failed_log_command_is_evidence_unavailable(self):
        def fail_once(command, **_kwargs):
            return SimpleNamespace(returncode=1 if command[-1].endswith("/game1/syslog") else 0, stdout=b"", stderr=b"missing")
        evidence = fixture_guard.game_entergame_evidence(
            CREDENTIALS, runtime="docker", runner=fail_once, which=self.which
        )
        self.assertEqual(evidence["status"], "evidence_unavailable")

    def test_missing_runtime_is_evidence_unavailable(self):
        evidence = fixture_guard.game_entergame_evidence(
            CREDENTIALS, runner=self.success, which=lambda _name: None
        )
        self.assertEqual(evidence["status"], "evidence_unavailable")

    def test_complete_logs_without_extra_login_are_not_duplicate_evidence(self):
        def one_login(command, **_kwargs):
            line = f"ENTEREGAME : {CREDENTIALS.bot_character} fixture\n"
            count = 1 if command[-1].endswith("/first/syslog") else 0
            return SimpleNamespace(returncode=0, stdout=(line * count).encode(), stderr=b"")
        with tempfile.TemporaryDirectory() as directory:
            old_spool = os.environ.get("M2_AGENT_SPOOL_DIR")
            os.environ["M2_AGENT_SPOOL_DIR"] = directory
            try:
                evidence = fixture_guard.classify_preemption(
                    "run-one", CREDENTIALS, runtime="docker", runner=one_login, which=self.which
                )
            finally:
                if old_spool is None:
                    os.environ.pop("M2_AGENT_SPOOL_DIR", None)
                else:
                    os.environ["M2_AGENT_SPOOL_DIR"] = old_spool
        self.assertEqual(evidence["status"], "no_duplicate_login_found")

    def test_extra_entergame_proves_duplicate(self):
        with tempfile.TemporaryDirectory() as directory:
            old_spool = os.environ.get("M2_AGENT_SPOOL_DIR")
            os.environ["M2_AGENT_SPOOL_DIR"] = directory
            try:
                evidence = fixture_guard.classify_preemption(
                    "run-one", CREDENTIALS, runtime="docker", runner=self.success, which=self.which
                )
            finally:
                if old_spool is None:
                    os.environ.pop("M2_AGENT_SPOOL_DIR", None)
                else:
                    os.environ["M2_AGENT_SPOOL_DIR"] = old_spool
        self.assertEqual(evidence["status"], "duplicate_login_proved")
        self.assertEqual(evidence["reason"], "duplicate_login_session_preempted")


class FixtureGuardSqlTests(unittest.TestCase):
    def test_build_fixture_sql_targets_separate_dbs(self):
        account_sql, player_sql = fixture_guard.build_fixture_sql(CREDENTIALS)
        self.assertIn("INSERT INTO account", account_sql)
        self.assertIn(f"PASSWORD('{TEST_BOT_PASSWORD}')", account_sql)
        self.assertIn("INSERT INTO player", player_sql)
        self.assertIn("'AgentComboBot'", player_sql)
        self.assertIn("'ComboObserver'", player_sql)
        # Fresh level-1 warrior at the canonical Jinno creation point with
        # normal starter stats, Sword+0, and starter red potions.
        self.assertIn(", 0, 0, 0, 957300, 255200, 0, 41,", player_sql)
        self.assertIn(", 760, 260, 800, 0, 0, 1, 0, 6, 4, 3, 3,", player_sql)
        self.assertIn("'EQUIPMENT', 4, 1, 10", player_sql)
        self.assertIn("'INVENTORY', 0, 50, 27001", player_sql)
        self.assertIn("'INVENTORY', 1, 50, 27004", player_sql)
        self.assertIn("INSERT INTO player_index", player_sql)
        self.assertIn("empire=3", account_sql)
        self.assertIn("pid1, empire) VALUES", player_sql)
        self.assertIn(", 3);", player_sql)
        self.assertNotIn("DELETE FROM account", account_sql)

    def test_build_fixture_sql_provisions_movement_bot_at_observed_bank(self):
        _, player_sql = fixture_guard.build_fixture_sql(CREDENTIALS, profile="movement")
        bot_sql, observer_sql = player_sql.split("-- fixture character ComboObserver")
        self.assertIn(", 0, 0, 0, 955400, 253000, 0, 41, 955400, 253000, 41,", bot_sql)
        self.assertIn(", 0, 0, 0, 957300, 255200, 0, 41, 957300, 255200, 41,", observer_sql)

    def test_build_fixture_sql_can_provision_mounted_bot_only(self):
        _, player_sql = fixture_guard.build_fixture_sql(CREDENTIALS, profile="mounted")
        bot_sql, observer_sql = player_sql.split("-- fixture character ComboObserver")
        self.assertIn(", 2120, 940, 950, 1360, 680, 35, 0, 6, 4, 3, 3, 0, 0, 102,", bot_sql)
        self.assertIn(", 30, 1, 50, UNIX_TIMESTAMP() + 259200, 200, NOW());", bot_sql)
        self.assertIn("INSERT(REPEAT(CHAR(0), 1530), 788, 1, CHAR(10))", bot_sql)
        self.assertIn("REPEAT(CHAR(0), 1530)", observer_sql)
        self.assertIn("'INVENTORY', 2, 1, 50053", bot_sql)
        self.assertNotIn("'INVENTORY', 2, 1, 50053", observer_sql)
        self.assertIn(", 760, 260, 800, 0, 0, 1, 0, 6, 4, 3, 3,", observer_sql)
        self.assertIn(", 0, 0, 0, 0, 0, NOW());", observer_sql)
    def test_build_fixture_sql_provisions_pickup_bot_with_local_drop_bonuses(self):
        account_sql, player_sql = fixture_guard.build_fixture_sql(CREDENTIALS, profile="pickup")
        bot_sql, observer_sql = player_sql.split("-- fixture character ComboObserver")
        self.assertIn(", 0, 0, 0, 952500, 252500, 0, 41, 952500, 252500, 41,", bot_sql)
        self.assertIn(
            ", 1120, 440, 800, 360, 180, 10, 0, 15, 10, 9, 9, 0, 0, 0,",
            bot_sql,
        )
        self.assertIn("'EQUIPMENT', 4, 1, 10", bot_sql)
        self.assertIn("'INVENTORY', 0, 50, 27001", bot_sql)
        self.assertIn("'INVENTORY', 1, 50, 27004", bot_sql)
        self.assertIn("'EQUIPMENT', 7, 1, 70043", bot_sql)
        bot_account_sql, observer_account_sql = account_sql.split("-- fixture account comboobserver")
        self.assertIn("DATE_ADD(NOW(), INTERVAL 1 DAY)", bot_account_sql)
        self.assertNotIn("DATE_ADD(NOW(), INTERVAL 1 DAY)", observer_account_sql)
        self.assertNotIn("'INVENTORY', 2, 1, 50053", bot_sql)
        self.assertIn(", 760, 260, 800, 0, 0, 1, 0, 6, 4, 3, 3,", observer_sql)


    def test_provision_fixture_sends_sql_only_on_stdin(self):
        calls = []

        def runner(command, **kwargs):
            calls.append((command, kwargs))
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        result = fixture_guard.provision_fixture(
            CREDENTIALS,
            profile="mounted",
            runtime="podman",
            runner=runner,
            which=lambda name: f"/usr/bin/{name}",
        )
        self.assertEqual(result, {"profile": "mounted", "databases": ["account", "player"]})
        self.assertEqual(len(calls), 2)
        for index, (command, kwargs) in enumerate(calls):
            command_text = "\n".join(command)
            self.assertNotIn(TEST_BOT_PASSWORD, command_text)
            self.assertNotIn(TEST_OBSERVER_PASSWORD, command_text)
            if index == 0:
                self.assertIn(TEST_BOT_PASSWORD, kwargs["input"])
                self.assertIn(TEST_OBSERVER_PASSWORD, kwargs["input"])
            else:
                self.assertNotIn(TEST_BOT_PASSWORD, kwargs["input"])
                self.assertNotIn(TEST_OBSERVER_PASSWORD, kwargs["input"])
            self.assertTrue(kwargs["text"])
        self.assertEqual((calls[0][0][-1], calls[1][0][-1]), ("account", "player"))

    def test_provision_fixture_reports_failure_without_database_output(self):
        def runner(_command, **_kwargs):
            return SimpleNamespace(
                returncode=1,
                stdout="",
                stderr=f"database echoed {TEST_BOT_PASSWORD}",
            )

        with self.assertRaises(fixture_guard.FixtureGuardError) as raised:
            fixture_guard.provision_fixture(
                CREDENTIALS,
                runtime="docker",
                runner=runner,
                which=lambda name: f"/usr/bin/{name}",
            )
        self.assertNotIn(TEST_BOT_PASSWORD, str(raised.exception))


class FixtureGuardEquipmentSlotTests(unittest.TestCase):
    """DB item rows carry normalized wear cells; only TItemPos wire bytes are absolute."""

    def test_weapon_fixture_seeds_normalized_db_slot_four(self):
        _, player_sql = fixture_guard.build_fixture_sql(CREDENTIALS)
        self.assertIn("'EQUIPMENT', 4, 1, 10", player_sql)
        self.assertNotIn("'EQUIPMENT', 94", player_sql)

    def test_pickup_bonus_seeds_normalized_db_slot_seven(self):
        _, player_sql = fixture_guard.build_fixture_sql(CREDENTIALS, profile="pickup")
        bot_sql, _observer_sql = player_sql.split("-- fixture character ComboObserver")
        self.assertIn("'EQUIPMENT', 7, 1, 70043", bot_sql)
        self.assertNotIn("'EQUIPMENT', 97", bot_sql)


if __name__ == "__main__":
    unittest.main()