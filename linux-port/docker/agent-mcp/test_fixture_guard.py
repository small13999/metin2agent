import importlib.util
import os
import sys
import tempfile
import unittest
from pathlib import Path

MODULE_PATH = Path(__file__).with_name("fixture_guard.py")
SPEC = importlib.util.spec_from_file_location("fixture_guard", MODULE_PATH)
fixture_guard = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
sys.modules["fixture_guard"] = fixture_guard
SPEC.loader.exec_module(fixture_guard)

CREDENTIALS = fixture_guard.FixtureCredentials(
    bot_login="agentcombotest",
    bot_password="combobot42",
    bot_character="AgentComboBot",
    observer_login="comboobserver",
    observer_password="observer42",
    observer_character="ComboObserver",
)


class FixtureGuardCredentialsTests(unittest.TestCase):
    def test_credentials_round_trip_is_private(self):
        with tempfile.TemporaryDirectory() as directory:
            path = fixture_guard.write_credentials(CREDENTIALS, Path(directory) / "creds.json")
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            loaded = fixture_guard.load_credentials(path)
        self.assertEqual(loaded, CREDENTIALS)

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

    def test_release_refuses_wrong_owner(self):
        fixture_guard.acquire_account_lock("run-one", CREDENTIALS)
        with self.assertRaises(fixture_guard.FixtureGuardError):
            fixture_guard.release_account_lock("run-other", CREDENTIALS)
        fixture_guard.release_account_lock("run-one", CREDENTIALS)

    def test_run_marker_is_written_private(self):
        marker = fixture_guard.create_run_marker("run-three", CREDENTIALS)
        self.assertEqual(marker.stat().st_mode & 0o777, 0o600)
        self.assertIn("AgentComboBot", marker.read_text(encoding="utf-8"))


class FixtureGuardSqlTests(unittest.TestCase):
    def test_build_fixture_sql_targets_separate_dbs(self):
        account_sql, player_sql = fixture_guard.build_fixture_sql(CREDENTIALS)
        self.assertIn("INSERT INTO account", account_sql)
        self.assertIn("PASSWORD('combobot42')", account_sql)
        self.assertIn("INSERT INTO player", player_sql)
        self.assertIn("'AgentComboBot'", player_sql)
        self.assertIn("'ComboObserver'", player_sql)
        # Fresh level-1 warrior at the canonical Jinno creation point with
        # normal starter stats, Sword+0, and starter red potions.
        self.assertIn(", 0, 0, 0, 957300, 255200, 0, 41,", player_sql)
        self.assertIn(", 760, 260, 800, 0, 0, 1, 0, 6, 4, 3, 3,", player_sql)
        self.assertIn("'EQUIPMENT', 4, 1, 10", player_sql)
        self.assertIn("'INVENTORY', 0, 50, 27001", player_sql)
        self.assertIn("INSERT INTO player_index", player_sql)
        self.assertIn("empire=3", account_sql)
        self.assertIn("pid1, empire) VALUES", player_sql)
        self.assertIn(", 3);", player_sql)
        self.assertNotIn("DELETE FROM account", account_sql)

    def test_build_fixture_sql_can_provision_mounted_bot_only(self):
        _, player_sql = fixture_guard.build_fixture_sql(CREDENTIALS, mounted_bot=True)
        bot_sql, observer_sql = player_sql.split("-- fixture character ComboObserver")
        self.assertIn(", 5240, 1240, 1135, 1960, 980, 50, 0, 90, 67, 3, 3,", bot_sql)
        self.assertIn(", 30, 1, 50, UNIX_TIMESTAMP() + 259200, 200, NOW());", bot_sql)
        self.assertIn("INSERT(REPEAT(CHAR(0), 1530), 788, 1, CHAR(10))", bot_sql)
        self.assertIn("REPEAT(CHAR(0), 1530)", observer_sql)
        self.assertIn("'INVENTORY', 2, 1, 50053", bot_sql)
        self.assertNotIn("'INVENTORY', 2, 1, 50053", observer_sql)
        self.assertIn(", 760, 260, 800, 0, 0, 1, 0, 6, 4, 3, 3,", observer_sql)
        self.assertIn(", 0, 0, 0, 0, 0, NOW());", observer_sql)

if __name__ == "__main__":
    unittest.main()