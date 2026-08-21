import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import live_combo_runner

UNIT_TEST_PASSWORD = "unit" + "-secret"
OBSERVER_TEST_PASSWORD = "observer" + "-secret"


class RecordingInput(io.StringIO):
    def __init__(self):
        super().__init__()
        self.was_closed = False

    def close(self):
        self.was_closed = True
        super().close()


class FakeProcess:
    def __init__(self, *, returncode=None, stderr="", wait_returncode=0):
        self.stdin = RecordingInput()
        self.stdout = io.StringIO()
        self.stderr = io.StringIO(stderr)
        self.returncode = returncode
        self.wait_returncode = wait_returncode
        self.killed = False

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        self.returncode = self.wait_returncode
        return self.returncode

    def kill(self):
        self.killed = True
        self.returncode = -9


class CommandHarness:
    def __init__(self, *, network_returncode=0):
        self.network_returncode = network_returncode
        self.commands = []

    def __call__(self, command, **_kwargs):
        self.commands.append(command)
        returncode = self.network_returncode if command[1:3] == ["network", "inspect"] else 0
        return SimpleNamespace(returncode=returncode, stdout="", stderr="")


class LiveSessionIsolationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.fixture = Path(self.temp.name) / "fixture.json"
        self.fixture.write_text(
            json.dumps(
                {
                    "login": "fixture",
                    "password": UNIT_TEST_PASSWORD,
                    "character": "Fixture",
                }
            )
            + "\n",
            encoding="utf-8",
        )
        self.fixture.chmod(0o600)

    def tearDown(self):
        self.temp.cleanup()

    def resources(self, runtime="docker", **overrides):
        return live_combo_runner.RuntimeResources.resolve(runtime, environ={}, **overrides)

    @mock.patch.object(live_combo_runner.time, "sleep")
    def test_docker_runner_reproduces_agent_isolation(self, _sleep):
        process = FakeProcess()
        harness = CommandHarness()
        session = live_combo_runner.LiveSession(
            "run-id", self.resources("docker"), popen=lambda *_args, **_kwargs: process, runner=harness
        )
        session.start(trace_name="trace.jsonl", fixture_path=self.fixture)
        command = session.command
        self.assertEqual(command[:2], ["docker", "run"])
        self.assertIn("metin2_agent-client", command)
        self.assertNotIn("metin2_backend", command)
        for required in ("--read-only", "--cap-drop", "ALL", "no-new-privileges", "2001:2050"):
            self.assertIn(required, command)
        self.assertIn("metin2_agent-spool:/opt/m2agent", command)
        self.assertIn(f"{self.fixture.resolve()}:{live_combo_runner.PRIVATE_FIXTURE_CONTAINER_PATH}:ro", command)
        self.assertIn("M2_AGENT_MODE=benchmark-v1", command)
        self.assertIn("M2_GAME_HOST=metin2-game", command)
        self.assertEqual(command[command.index("--entrypoint") + 2], "metin2/agent-mcp:40250")
        self.assertNotIn(UNIT_TEST_PASSWORD, "\n".join(command))

    @mock.patch.object(live_combo_runner.time, "sleep")
    def test_extra_env_passes_only_allowlisted_knowledge_keys(self, _sleep):
        process = FakeProcess()
        harness = CommandHarness()
        session = live_combo_runner.LiveSession(
            "run-id", self.resources("docker"), popen=lambda *_a, **_k: process, runner=harness
        )
        session.start(
            trace_name="trace.jsonl",
            fixture_path=self.fixture,
            extra_env={
                "M2_STATIC_KNOWLEDGE_PATH": "/opt/m2agent/knowledge-run.json",
                "M2_STATIC_KNOWLEDGE_FINGERPRINT": "ab" * 32,
            },
        )
        command = session.command
        self.assertIn("M2_STATIC_KNOWLEDGE_PATH=/opt/m2agent/knowledge-run.json", command)
        self.assertIn(f"M2_STATIC_KNOWLEDGE_FINGERPRINT={'ab' * 32}", command)

    @mock.patch.object(live_combo_runner.time, "sleep")
    def test_extra_env_rejects_non_allowlisted_keys_before_container_start(self, _sleep):
        harness = CommandHarness()
        popen = mock.Mock()
        session = live_combo_runner.LiveSession(
            "run-id", self.resources("docker"), popen=popen, runner=harness
        )
        with self.assertRaisesRegex(live_combo_runner.RequestFailed, "not allowlisted"):
            session.start(
                trace_name="trace.jsonl",
                fixture_path=self.fixture,
                extra_env={"M2_GAME_HOST": "evil-host"},
            )
        popen.assert_not_called()

    def test_resource_defaults_and_overrides_cover_podman_and_docker(self):
        docker = self.resources("docker")
        podman = self.resources("podman")
        self.assertEqual(docker.game_host, "metin2-game")
        self.assertEqual(docker.image, "metin2/agent-mcp:40250")
        self.assertEqual(podman.game_host, "metin2-game")
        self.assertEqual(podman.image, "localhost/metin2/agent-mcp:40250")
        configured = live_combo_runner.RuntimeResources.resolve(
            "podman",
            environ={
                "COMPOSE_PROJECT_NAME": "fixtureproj",
                "M2_GAME_CONTAINER": "fixture-game",
                "M2_DATABASE_CONTAINER": "fixture-db",
                "M2_GAME_HOST": "game.internal",
                "M2_AGENT_NETWORK": "fixture-network",
                "M2_AGENT_VOLUME": "fixture-volume",
                "M2_AGENT_IMAGE": "fixture-image",
            },
        )
        self.assertEqual(
            (configured.project, configured.game_container, configured.database_container),
            ("fixtureproj", "fixture-game", "fixture-db"),
        )
        self.assertEqual(configured.game_host, "game.internal")
        self.assertEqual(configured.network, "fixture-network")
        self.assertEqual(configured.volume, "fixture-volume")
        self.assertEqual(configured.image, "fixture-image")
        explicit = live_combo_runner.RuntimeResources.resolve(
            "docker", environ={}, project="p", game_host="host", network="net", image="img", volume="vol"
        )
        self.assertEqual((explicit.network, explicit.volume, explicit.game_host), ("net", "vol", "host"))

    def test_project_name_derives_compose_resources(self):
        resources = live_combo_runner.RuntimeResources.resolve(
            "docker", environ={"COMPOSE_PROJECT_NAME": "custom"}
        )
        self.assertEqual(resources.network, "custom_agent-client")
        self.assertEqual(resources.volume, "custom_agent-spool")

    def test_missing_agent_network_fails_before_container_start(self):
        harness = CommandHarness(network_returncode=1)
        popen = mock.Mock()
        session = live_combo_runner.LiveSession("run-id", self.resources(), popen=popen, runner=harness)
        with self.assertRaisesRegex(live_combo_runner.RequestFailed, "required agent network"):
            session.start(trace_name="trace.jsonl", fixture_path=self.fixture)
        popen.assert_not_called()

    @mock.patch.object(live_combo_runner.time, "sleep")
    def test_early_container_exit_is_reported_and_removed(self, _sleep):
        process = FakeProcess(
            returncode=3, stderr=f"startup failed with {UNIT_TEST_PASSWORD}"
        )
        harness = CommandHarness()
        session = live_combo_runner.LiveSession(
            "run-id",
            self.resources(),
            redactor=live_combo_runner.SecretRedactor(UNIT_TEST_PASSWORD),
            popen=lambda *_args, **_kwargs: process,
            runner=harness,
        )
        with self.assertRaises(live_combo_runner.RequestFailed) as raised:
            session.start(trace_name="trace.jsonl", fixture_path=self.fixture)
        self.assertNotIn(UNIT_TEST_PASSWORD, str(raised.exception))
        self.assertIn("[redacted]", str(raised.exception))
        self.assertTrue(any(command[1:3] == ["rm", "-f"] for command in harness.commands))

    @mock.patch.object(live_combo_runner.time, "sleep")
    def test_shutdown_closes_stdin_and_removes_runner_container(self, _sleep):
        process = FakeProcess()
        harness = CommandHarness()
        session = live_combo_runner.LiveSession(
            "run-id", self.resources(), popen=lambda *_args, **_kwargs: process, runner=harness
        )
        session.start(trace_name="trace.jsonl", fixture_path=self.fixture)
        shutdown = session.shutdown()
        self.assertTrue(process.stdin.was_closed)
        self.assertEqual(shutdown, {"closed": True, "forced": False, "returncode": 0})
        self.assertTrue(any(command[1:3] == ["rm", "-f"] for command in harness.commands))
        self.assertEqual(session.shutdown(), shutdown)

    def test_trace_bundle_exports_run_slice_and_reports_exhausted_server_lane(self):
        destination = Path(self.temp.name) / "bundle"
        server_payload = b'{"schema_version":1,"event":"packet"}\n'

        def runner(command, **_kwargs):
            if command[1] == "run":
                destination.mkdir(parents=True, exist_ok=True)
                (destination / "client.jsonl").write_text(
                    '{"schema_version":1,"event":"intent"}\n',
                    encoding="utf-8",
                )
            elif command[1] == "cp":
                destination.mkdir(parents=True, exist_ok=True)
                (destination / "server-full.jsonl").write_bytes(server_payload)
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        result = live_combo_runner.export_trace_bundle(
            self.resources(),
            client_trace_name="client.jsonl",
            server_start_bytes=len(server_payload),
            output_dir=destination,
            runner=runner,
        )

        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["blockers"], ["server_trace_did_not_advance"])
        self.assertEqual((destination / "server-run.jsonl").read_bytes(), b"")
        self.assertFalse((destination / "server-full.jsonl").exists())

    def test_trace_bundle_blocks_when_server_lane_was_reset(self):
        destination = Path(self.temp.name) / "reset-bundle"
        server_payload = b'{"schema_version":1,"event":"packet"}\n'

        def runner(command, **_kwargs):
            if command[1] == "run":
                destination.mkdir(parents=True, exist_ok=True)
                (destination / "client.jsonl").write_text(
                    '{"schema_version":1,"event":"intent"}\n',
                    encoding="utf-8",
                )
            elif command[1] == "cp":
                destination.mkdir(parents=True, exist_ok=True)
                (destination / "server-full.jsonl").write_bytes(server_payload)
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        result = live_combo_runner.export_trace_bundle(
            self.resources(),
            client_trace_name="client.jsonl",
            server_start_bytes=len(server_payload) + 1,
            output_dir=destination,
            runner=runner,
        )

        self.assertEqual(result["status"], "blocked")
        self.assertEqual(
            result["blockers"],
            ["server_trace_truncated_or_reset"],
        )
        self.assertEqual((destination / "server-run.jsonl").read_bytes(), b"")
        self.assertFalse((destination / "server-full.jsonl").exists())

    def test_validation_runner_rejects_lifecycle_calls_without_emitting_rpc(self):
        session = live_combo_runner.LiveSession("run-id", self.resources())
        session._exchange = mock.Mock()
        for tool in ("metin_client_create", "metin_login_with_character", "metin_client_close"):
            with self.assertRaisesRegex(live_combo_runner.RequestFailed, "hidden lifecycle"):
                session.request(tool, {"password": UNIT_TEST_PASSWORD})
        session._exchange.assert_not_called()

    def test_benchmark_tool_surface_requires_gameplay_and_hides_lifecycle(self):
        names = {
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
        listed = {"tools": [{"name": name} for name in names]}
        self.assertEqual(set(live_combo_runner.validate_tool_surface(listed)), names)
        listed["tools"].append({"name": "metin_client_create"})
        with self.assertRaisesRegex(live_combo_runner.RequestFailed, "exposed lifecycle"):
            live_combo_runner.validate_tool_surface(listed)

    def test_private_benchmark_fixture_is_minimal_and_secret_free_from_command(self):
        credentials = live_combo_runner.FixtureCredentials(
            bot_login="fixture",
            bot_password=UNIT_TEST_PASSWORD,
            bot_character="Fixture",
            observer_login="observer",
            observer_password=OBSERVER_TEST_PASSWORD,
            observer_character="Observer",
        )
        harness = CommandHarness()
        path = live_combo_runner.prepare_benchmark_fixture(
            credentials, self.fixture, self.resources(), runner=harness
        )
        value = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(
            value,
            {
                "login": "fixture",
                "password": UNIT_TEST_PASSWORD,
                "character": "Fixture",
            },
        )
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        command_text = "\n".join(harness.commands[0])
        self.assertNotIn(UNIT_TEST_PASSWORD, command_text)
        self.assertNotIn(OBSERVER_TEST_PASSWORD, command_text)


class ScenarioSafetyTests(unittest.TestCase):
    def test_level_appropriate_targets_use_authoritative_low_level_races(self):
        state = {
            "player": {"level": 10},
            "entities": [
                {"kind": "monster", "vid": 1, "race": 101, "level": 1, "distance": 500},
                {"kind": "monster", "vid": 2, "race": 102, "level": 3, "distance": 600},
                {"kind": "monster", "vid": 3, "race": 171, "level": 1, "distance": 700},
                {"kind": "monster", "vid": 4, "race": 172, "level": 3, "distance": 800},
                {"kind": "monster", "vid": 5, "race": 106, "level": 13, "distance": 400},
                {"kind": "monster", "vid": 6, "race": 101, "level": 1, "distance": 7001},
            ],
        }

        targets = live_combo_runner._level_appropriate_targets(state)

        self.assertEqual([target["vid"] for target in targets], [1, 3, 2, 4])

    def test_level_appropriate_config_accepts_distant_visible_packs(self):
        config = live_combo_runner.autohunt_config(
            {"player": {"x": 1000, "y": 1000, "level": 10}},
            [{"vid": 1, "race": 101, "level": 1, "distance": 2699}],
            duration=30,
            kills=1,
            loot=True,
            allowed_races=[101],
            level_appropriate=True,
        )

        self.assertEqual(config["target"]["max_target_distance"], 7000)
        self.assertEqual(config["area"]["radius"], 7000)


    def test_pack_probe_rejects_new_ownerless_yang_left_on_ground(self):
        before = {
            "player": {"name": "Fixture", "gold": 100},
            "inventory": [],
            "ground_items": [],
        }
        after = {
            "player": {"name": "Fixture", "gold": 100},
            "inventory": [],
            "ground_items": [
                {
                    "vid": 88,
                    "vnum": 1,
                    "count": 2,
                    "x": 1000,
                    "y": 1000,
                    "z": 0,
                    "owner": "",
                    "generation": 1,
                    "first_seen_revision": 10,
                    "view_revision": 10,
                }
            ],
        }
        status = {
            "final_state": "completed",
            "pack_targets_remaining": 0,
            "pickup_attempts": 0,
            "pickup_successes": 0,
        }

        with self.assertRaisesRegex(
            live_combo_runner.RequestFailed,
            "left newly published owned loot",
        ):
            live_combo_runner._assert_pack_pickup_outcome(status, before, after)

    @mock.patch.object(live_combo_runner, "wait_for_pack_job")
    def test_pickup_probe_keeps_one_session_and_advances_pack_to_pack(self, wait_job):
        def state(x, gold):
            return {
                "player": {
                    "name": "Fixture",
                    "x": x,
                    "y": 1000,
                    "z": 0,
                    "level": 10,
                    "gold": gold,
                },
                "entities": [
                    {
                        "kind": "monster",
                        "vid": x,
                        "race": 101,
                        "level": 1,
                        "distance": 500,
                        "dead": False,
                    }
                ],
                "inventory": [],
                "ground_items": [],
            }

        session = mock.Mock()
        session.request.side_effect = [
            state(1000, 100),
            {"job_id": "pack-1"},
            state(1400, 100),
            state(1400, 100),
            {"job_id": "pack-2"},
            state(1800, 102),
            state(1800, 102),
        ]
        completed = {
            "active": False,
            "final_state": "completed",
            "stop_reason": "completed",
            "kills": 1,
            "pack_targets_remaining": 0,
            "pickup_attempts": 0,
            "pickup_successes": 0,
            "action_trace": [],
        }
        picked = {
            **completed,
            "pickup_attempts": 1,
            "pickup_successes": 1,
            "action_trace": [
                {
                    "action": "pickup",
                    "result": {
                        "ok": True,
                        "evidence": "ground_item_and_yang",
                    },
                }
            ],
        }
        wait_job.side_effect = [(completed, []), (picked, [])]

        result = live_combo_runner.run_pickup_scenario(
            session,
            "Fixture",
            max_kills=2,
            duration=30,
        )

        self.assertEqual(result["mode"], "persistent_pack_probe")
        self.assertEqual(result["kills"], 2)
        self.assertEqual(result["pickup_successes"], 1)
        self.assertEqual(
            [pack["outcome"] for pack in result["packs"]],
            ["no_drop", "picked"],
        )
        starts = [
            call.args[1]["config"]
            for call in session.request.call_args_list
            if call.args[0] == "metin_autohunt_start"
        ]
        self.assertEqual(
            [config["area"]["center"]["x"] for config in starts],
            [1000, 1400],
        )
        self.assertTrue(
            all(not config["finish"]["return_to_anchor"] for config in starts)
        )
    def test_autohunt_fails_cleanly_when_no_monster_is_inside_area(self):
        with self.assertRaisesRegex(
            live_combo_runner.RequestFailed,
            "no deterministic low-level target is within 7000 units",
        ):
            live_combo_runner.run_autohunt_scenario(
                mock.Mock(),
                "Fixture",
                {"player": {"x": 1000, "y": 1000}},
                [{"vid": 7, "race": 101, "distance": 5001}],
                duration=30,
                kills=1,
            )

    def test_fixture_lock_precedes_private_fixture_replacement(self):
        credentials = live_combo_runner.FixtureCredentials(
            bot_login="fixture",
            bot_password=UNIT_TEST_PASSWORD,
            bot_character="Fixture",
            observer_login="observer",
            observer_password=OBSERVER_TEST_PASSWORD,
            observer_character="Observer",
        )
        events = []

        def acquire(*_args):
            events.append("lock")
            return Path("/tmp/fixture.lock")

        def prepare(*_args, **_kwargs):
            events.append("prepare")
            raise RuntimeError("fixture preparation stopped")

        def release(*_args):
            events.append("release")

        with (
            mock.patch.object(live_combo_runner, "load_credentials", return_value=credentials),
            mock.patch.object(live_combo_runner, "create_run_marker", return_value=Path("/tmp/marker")),
            mock.patch.object(live_combo_runner, "acquire_account_lock", side_effect=acquire),
            mock.patch.object(live_combo_runner, "prepare_benchmark_fixture", side_effect=prepare),
            mock.patch.object(live_combo_runner, "release_account_lock", side_effect=release),
        ):
            with self.assertRaisesRegex(RuntimeError, "fixture preparation stopped"):
                live_combo_runner.main(["--runtime", "docker", "--no-provision"])

        self.assertEqual(events, ["lock", "prepare", "release"])


if __name__ == "__main__":
    unittest.main()
