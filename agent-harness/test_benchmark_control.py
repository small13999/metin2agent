import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import benchmark_control as control


class FakeDatabase:
    def __init__(self, state):
        self._state = state

    def state(self, _login, _character):
        return dict(self._state)


class BenchmarkContractTests(unittest.TestCase):
    def test_contract_versions_and_strictness(self):
        self.assertEqual(control.SCHEMA_VERSION, 3)
        self.assertEqual(control.BENCHMARK_VERSION, 4)
        protocol = control.benchmark_contract("omp-mcp-composite")
        browser = control.benchmark_contract("browser-ui")
        self.assertFalse(protocol["strict_player_equivalent"])
        self.assertFalse(browser["strict_player_equivalent"])
        self.assertEqual(protocol["world"]["map_index"], 41)

    def test_legacy_manifest_is_readable_but_not_mutable(self):
        with tempfile.TemporaryDirectory() as temporary:
            run_dir = Path(temporary)
            control.atomic_json(run_dir / "manifest.json", {"schema_version": 2})
            self.assertEqual(control.load_manifest(run_dir)["schema_version"], 2)
            with self.assertRaisesRegex(ValueError, "read-only"):
                control.load_manifest(run_dir, mutable=True)

    def test_state_reports_database_verifier_fields(self):
        database = object.__new__(control.Database)
        database.execute = lambda _sql: (
            "7\t8\tBot\t1\t0\t0\t41\t957300\t255200\t770\t300\t"
            "0000-00-00 00:00:00\t7\t1\t3\t3\n"
        )
        state = database.state("login", "Bot")
        self.assertEqual((state["map_index"], state["x"], state["y"]), (41, 957300, 255200))


class UsageTests(unittest.TestCase):
    def test_calculates_cost_across_token_categories(self):
        usage = control.normalize_usage({
            "provider": "test", "pricing_version": "test-v1",
            "input_tokens": 1000, "output_tokens": 500,
            "reasoning_tokens": 200, "cached_input_tokens": 100,
            "prices_per_million": {"input": 1, "output": 2, "reasoning": 3, "cached_input": 0.5},
        })
        self.assertEqual(usage["cost_usd"], 0.00265)
    def test_create_output_does_not_expose_credentials(self):
        class CreateDatabase:
            def create_fixture(self, _login, _password, _character):
                return {"level": 1, "map_index": 41}
            def rates(self):
                return {"drop": 100, "exp": 100, "yang": 100}
            def remove_fixture(self, _login, _character):
                self.removed = True
        with tempfile.TemporaryDirectory() as temporary:
            args = SimpleNamespace(
                run_id="l2-20260819T100000Z-1234abcd",
                runs_dir=Path(temporary),
                run_kind="smoke",
                track="warm",
                harness="omp-mcp-composite",
                timeout=60,
            )
            output = control.create_episode(args, CreateDatabase())
            secret_path = Path(output["credentials_file"])
            secret = json.loads(secret_path.read_text(encoding="utf-8"))
            serialized = json.dumps(output)
            self.assertNotIn(secret["login"], serialized)
            self.assertNotIn(secret["password"], serialized)
            self.assertEqual(secret_path.stat().st_mode & 0o777, 0o600)



    def test_rejects_negative_and_nonfinite_usage(self):
        with self.assertRaises(ValueError):
            control.normalize_usage({"provider": "x", "pricing_version": "v", "input_tokens": -1, "output_tokens": 0, "cost_usd": 0})
        with self.assertRaises(ValueError):
            control.normalize_usage({"provider": "x", "pricing_version": "v", "input_tokens": 1, "output_tokens": 0, "cost_usd": float("nan")})


class ObservationTests(unittest.TestCase):
    character = "M2B1234ABCD"

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.run_dir = Path(self.temp.name)
        control.atomic_json(self.run_dir / "manifest.json", {
            "schema_version": control.SCHEMA_VERSION,
            "fixture": {"login": "m2b1234abcd", "character": self.character},
        })
        control.append_event(self.run_dir, "world_entered")
        self.state_path = self.run_dir / "state.json"

    def tearDown(self):
        self.temp.cleanup()

    def state(self, **updates):
        value = {
            "ok": True,
            "view_source": "client_packets",
            "phase": 5,
            "sequence": 12,
            "map_generation": 2,
            "player": {"name": self.character, "level": 2, "exp": 17, "x": 957300, "y": 255200, "dead": False},
            "map_identity": {
                "source": "client_map_resolver",
                "map_index": 41,
                "map_name": "fixture-map",
                "coordinate_source": "exact_r40250_client_atlas",
                "index_binding_source": "runner_static_configuration",
                "resolver_fingerprint": "test",
            },
            "observation": {
                "source": "client_packets", "client_instance_id": "unit-client",
                "view_revision": 12, "map_generation": 2,
                "captured_at": "2026-08-19T10:00:00.000Z", "monotonic_ms": 100,
                "protocol_build_fingerprint": None,
            },
        }
        value.update(updates)
        return value

    def write(self, value):
        control.atomic_json(self.state_path, value)

    def test_records_explicit_sanitized_observation_with_provenance(self):
        self.write(self.state())
        event = control.observe_level2(self.run_dir, self.state_path)
        self.assertEqual(event["data"]["state"]["level"], 2)
        self.assertEqual(event["data"]["map_identity"]["map_index"], 41)
        self.assertEqual(event["data"]["provenance"]["client_instance_id"], "unit-client")

    def test_rejects_disallowed_source(self):
        self.write(self.state(view_source="database"))
        with self.assertRaisesRegex(ValueError, "client_packets"):
            control.observe_level2(self.run_dir, self.state_path)

    def test_rejects_malformed_provenance(self):
        value = self.state()
        value["observation"]["view_revision"] = 11
        self.write(value)
        with self.assertRaisesRegex(ValueError, "revision"):
            control.observe_level2(self.run_dir, self.state_path)

    def test_rejects_wrong_character(self):
        value = self.state()
        value["player"]["name"] = "OTHER"
        self.write(value)
        with self.assertRaisesRegex(ValueError, "observed player"):
            control.observe_level2(self.run_dir, self.state_path)

    def test_rejects_observation_before_world_entry(self):
        (self.run_dir / "events.jsonl").unlink()
        self.write(self.state())
        with self.assertRaisesRegex(ValueError, "requires world_entered"):
            control.observe_level2(self.run_dir, self.state_path)

    def test_rejects_unknown_map_identity(self):
        value = self.state()
        value["map_identity"] = {"source": "unknown", "map_index": None}
        self.write(value)
        with self.assertRaisesRegex(ValueError, "known client map resolver"):
            control.observe_level2(self.run_dir, self.state_path)

    def test_rejects_non_game_phase(self):
        self.write(self.state(phase=1))
        with self.assertRaisesRegex(ValueError, "game world phase"):
            control.observe_level2(self.run_dir, self.state_path)

    def test_rejects_resolver_without_exact_sources(self):
        value = self.state()
        del value["map_identity"]["coordinate_source"]
        self.write(value)
        with self.assertRaisesRegex(ValueError, "exact client atlas"):
            control.observe_level2(self.run_dir, self.state_path)


class VerificationTests(unittest.TestCase):
    def event(self, name, second):
        timestamp = dt.datetime(2026, 8, 19, 10, 0, second, tzinfo=dt.timezone.utc)
        data = {}
        if name == "level2_observed":
            data = {
                "state": {"name": "M2B1234ABCD", "level": 2, "exp": 0, "x": 957300, "y": 255200},
                "map_identity": {
                    "source": "client_map_resolver",
                    "map_index": 41,
                    "map_name": "fixture-map",
                    "coordinate_source": "exact_r40250_client_atlas",
                    "index_binding_source": "runner_static_configuration",
                    "resolver_fingerprint": "test",
                },
                "provenance": {
                    "source": "client_packets", "client_instance_id": "unit-client",
                    "view_revision": 12, "map_generation": 2,
                    "captured_at": control.isoformat(timestamp), "monotonic_ms": 100,
                },
                "phase": control.WORLD_PHASE,
                "sequence": 12,
                "map_generation": 2,
            }
        return {"name": name, "at": control.isoformat(timestamp), "data": data}

    def make_run(self, events):
        temporary = tempfile.TemporaryDirectory()
        run_dir = Path(temporary.name)
        control.atomic_json(run_dir / "manifest.json", {
            "schema_version": control.SCHEMA_VERSION,
            "fixture": {"login": "m2b1234abcd", "character": "M2B1234ABCD"},
        })
        with (run_dir / "events.jsonl").open("w", encoding="utf-8") as handle:
            for event in events:
                handle.write(json.dumps(event) + "\n")
        return temporary, run_dir

    def test_missing_explicit_observation_fails_even_if_database_is_level_two(self):
        temporary, run_dir = self.make_run([])
        self.addCleanup(temporary.cleanup)
        state = {"level": 2, "last_play": "2026-08-19 10:00:20"}
        with self.assertRaises(RuntimeError):
            control.verify_episode(run_dir, FakeDatabase(state), False)
        self.assertIsNone(control.first_event(control.read_events(run_dir), "level2_observed"))

    def test_persistence_without_later_reentry_fails(self):
        observed = self.event("level2_observed", 10)
        temporary, run_dir = self.make_run([observed])
        self.addCleanup(temporary.cleanup)
        state = {"level": 2, "last_play": "2026-08-19 10:00:20"}
        with self.assertRaises(RuntimeError):
            control.verify_episode(run_dir, FakeDatabase(state), True)

    def test_valid_observation_save_and_reentry_is_durable(self):
        observed = self.event("level2_observed", 10)
        temporary, run_dir = self.make_run([observed, self.event("world_reentered", 15)])
        self.addCleanup(temporary.cleanup)
        state = {"level": 2, "last_play": "2026-08-19 10:00:20"}
        result = control.verify_episode(run_dir, FakeDatabase(state), True)
        self.assertTrue(result["durable_persistence_verified"])
        self.assertIsNotNone(control.first_event(control.read_events(run_dir), "persistence_verified"))

    def test_tampered_recorded_observation_is_rejected(self):
        observed = self.event("level2_observed", 10)
        observed["data"]["phase"] = 1
        temporary, run_dir = self.make_run([observed])
        self.addCleanup(temporary.cleanup)
        state = {"level": 2, "last_play": "2026-08-19 10:00:20"}
        with self.assertRaisesRegex(ValueError, "game world phase"):
            control.verify_episode(run_dir, FakeDatabase(state), False)


if __name__ == "__main__":
    unittest.main()
