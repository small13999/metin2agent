import datetime as dt
import tempfile
import unittest
from pathlib import Path

import benchmark_control as control


class BenchmarkContractTests(unittest.TestCase):
    def test_contract_pins_model_effort_channel_and_jinno(self):
        self.assertEqual(control.SCHEMA_VERSION, 2)
        self.assertEqual(control.BENCHMARK_VERSION, 3)
        contract = control.benchmark_contract("omp-mcp-composite")
        self.assertEqual(contract["model_role"], "smol")
        self.assertEqual(contract["model"], "openai-codex/gpt-5.6-luna")
        self.assertEqual(contract["thinking_effort"], "max")
        self.assertEqual(contract["capability_tier"], "agent-mcp")
        self.assertEqual(contract["action_transport"], "client-protocol-unverified")
        self.assertFalse(contract["strict_player_equivalent"])
        self.assertEqual(
            contract["world"],
            {"channel": 1, "empire": {"id": 3, "name": "Jinno"}, "map_index": 41},
        )

    def test_browser_contract_is_strict_player_equivalent(self):
        contract = control.benchmark_contract("browser-ui")
        self.assertEqual(contract["action_transport"], "native-client-input")
        self.assertTrue(contract["strict_player_equivalent"])

    def test_server_direct_and_unverified_protocol_transports_are_not_strict(self):
        http = control.benchmark_contract("omp-http-composite")
        protocol = control.benchmark_contract("protocol-bot")
        self.assertEqual(http["action_transport"], "server-direct-diagnostic")
        self.assertEqual(protocol["action_transport"], "client-protocol-unverified")
        self.assertFalse(http["strict_player_equivalent"])
        self.assertFalse(protocol["strict_player_equivalent"])

    def test_create_command_requires_a_named_harness(self):
        parser = control.parser()
        args = parser.parse_args(["create", "--harness", "browser-ui"])
        self.assertEqual(args.harness, "browser-ui")
        self.assertFalse(hasattr(args, "model"))
        self.assertFalse(hasattr(args, "thinking_effort"))

    def test_state_reports_account_and_character_empire(self):
        database = object.__new__(control.Database)
        database.execute = lambda _sql: (
            "7\t8\tBot\t1\t0\t0\t41\t957300\t255200\t770\t300\t"
            "0000-00-00 00:00:00\t7\t1\t3\t3\n"
        )
        state = database.state("login", "Bot")
        self.assertEqual(state["account_empire"], 3)
        self.assertEqual(state["character_empire"], 3)
        self.assertEqual((state["map_index"], state["x"], state["y"]), (41, 957300, 255200))


class UsageTests(unittest.TestCase):
    def test_calculates_cost_across_all_token_categories(self):
        usage = control.normalize_usage(
            {
                "provider": "test",
                "pricing_version": "2026-08",
                "input_tokens": 1_000,
                "output_tokens": 500,
                "reasoning_tokens": 200,
                "cached_input_tokens": 100,
                "prices_per_million": {
                    "input": 1,
                    "output": 2,
                    "reasoning": 3,
                    "cached_input": 0.5,
                },
            }
        )
        self.assertEqual(usage["cost_usd"], 0.00265)
        self.assertEqual(usage["cost_source"], "calculated")

    def test_rejects_negative_token_counts(self):
        with self.assertRaisesRegex(ValueError, "must not be negative"):
            control.normalize_usage(
                {
                    "provider": "test",
                    "pricing_version": "2026-08",
                    "input_tokens": -1,
                    "output_tokens": 0,
                    "cost_usd": 0,
                }
            )


    def test_requires_provider_and_primary_token_counts(self):
        with self.assertRaisesRegex(ValueError, "usage.provider"):
            control.normalize_usage({"input_tokens": 1, "output_tokens": 1, "cost_usd": 0})
        with self.assertRaisesRegex(ValueError, "usage.output_tokens is required"):
            control.normalize_usage(
                {
                    "provider": "test",
                    "pricing_version": "2026-08",
                    "input_tokens": 1,
                    "cost_usd": 0,
                }
            )

    def test_rejects_non_finite_costs(self):
        with self.assertRaisesRegex(ValueError, "must be finite"):
            control.normalize_usage(
                {
                    "provider": "test",
                    "pricing_version": "2026-08",
                    "input_tokens": 1,
                    "output_tokens": 1,
                    "cost_usd": float("nan"),
                }
            )


class OutcomeTests(unittest.TestCase):
    def test_success_has_no_failure_record(self):
        self.assertIsNone(control.outcome_failure(True, None, None))
        with self.assertRaisesRegex(ValueError, "successful run"):
            control.outcome_failure(True, "timeout", None)

    def test_failure_requires_a_classification(self):
        with self.assertRaisesRegex(ValueError, "requires --failure-kind"):
            control.outcome_failure(False, None, None)
        self.assertEqual(
            control.outcome_failure(False, "client_error", "WASM trap"),
            {"kind": "client_error", "detail": "WASM trap"},
        )

class PersistenceTests(unittest.TestCase):
    def event(self, name, second):
        timestamp = dt.datetime(2026, 8, 16, 10, 0, second, tzinfo=dt.timezone.utc)
        return {"name": name, "at": control.isoformat(timestamp), "data": {}}

    def test_requires_world_reentry_after_level_two(self):
        observed = self.event("level2_observed", 10)
        before = [self.event("world_reentered", 9), observed]
        after = [observed, self.event("world_reentered", 11)]
        self.assertFalse(control.durable_after_level2(before, observed))
        self.assertTrue(control.durable_after_level2(after, observed))

    def test_requires_a_post_level_two_database_save(self):
        observed = self.event("level2_observed", 10)
        self.assertFalse(control.saved_after_level2({"last_play": "0000-00-00 00:00:00"}, observed))
        self.assertFalse(control.saved_after_level2({"last_play": "2026-08-16 10:00:09"}, observed))
        self.assertTrue(control.saved_after_level2({"last_play": "2026-08-16 10:00:11"}, observed))

    def test_event_log_is_append_only_and_ordered(self):
        with tempfile.TemporaryDirectory() as temporary:
            run_dir = Path(temporary)
            control.append_event(run_dir, "runner_started")
            control.append_event(run_dir, "world_entered", {"map": 1})
            events = control.read_events(run_dir)
        self.assertEqual([event["name"] for event in events], ["runner_started", "world_entered"])
        self.assertEqual(events[1]["data"], {"map": 1})

    def test_rejects_unknown_events(self):
        with tempfile.TemporaryDirectory() as temporary:
            with self.assertRaisesRegex(ValueError, "unsupported event"):
                control.append_event(Path(temporary), "agent_claimed_success")

    def test_milestones_require_prerequisites_and_are_unique(self):
        with tempfile.TemporaryDirectory() as temporary:
            run_dir = Path(temporary)
            with self.assertRaisesRegex(ValueError, "requires fixture_created"):
                control.record_milestone(run_dir, "runner_started")
            control.append_event(run_dir, "fixture_created")
            control.record_milestone(run_dir, "runner_started")
            with self.assertRaisesRegex(ValueError, "already recorded"):
                control.record_milestone(run_dir, "runner_started")
            with self.assertRaisesRegex(ValueError, "requires level2_observed"):
                control.record_milestone(run_dir, "world_reentered")


    def test_observe_records_sanitized_level_two_client_state(self):
        with tempfile.TemporaryDirectory() as temporary:
            run_dir = Path(temporary)
            control.atomic_json(
                run_dir / "manifest.json",
                {
                    "schema_version": control.SCHEMA_VERSION,
                    "fixture": {"character": "M2B1234ABCD"},
                },
            )
            control.append_event(run_dir, "world_entered")
            state_path = run_dir / "state.json"
            control.atomic_json(
                state_path,
                {
                    "player": {
                        "name": "M2B1234ABCD",
                        "level": 2,
                        "exp": 17,
                        "map_index": 41,
                        "x": 957300,
                        "y": 255200,
                        "dead": False,
                    },
                    "entities": [{"vid": 99}],
                },
            )

            event = control.observe_level2(run_dir, state_path)

            self.assertEqual(event["name"], "level2_observed")
            self.assertEqual(event["data"]["state"]["level"], 2)
            self.assertNotIn("entities", event["data"]["state"])
            with self.assertRaisesRegex(ValueError, "already recorded"):
                control.observe_level2(run_dir, state_path)

    def test_observe_rejects_wrong_character_and_sublevel_state(self):
        with tempfile.TemporaryDirectory() as temporary:
            run_dir = Path(temporary)
            control.atomic_json(
                run_dir / "manifest.json",
                {
                    "schema_version": control.SCHEMA_VERSION,
                    "fixture": {"character": "M2B1234ABCD"},
                },
            )
            control.append_event(run_dir, "world_entered")
            state_path = run_dir / "state.json"
            base = {
                "name": "M2B1234ABCD",
                "level": 2,
                "exp": 0,
                "map_index": 41,
                "x": 957300,
                "y": 255200,
            }
            control.atomic_json(state_path, {"player": {**base, "name": "OTHER"}})
            with self.assertRaisesRegex(ValueError, "observed player must be"):
                control.observe_level2(run_dir, state_path)
            control.atomic_json(state_path, {"player": {**base, "level": 1}})
            with self.assertRaisesRegex(ValueError, "level must be at least 2"):
                control.observe_level2(run_dir, state_path)

if __name__ == "__main__":
    unittest.main()
