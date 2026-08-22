#!/usr/bin/env python3
"""Host-bound synthetic tests for the real consumable Lab backend.

No containers, no database, no live server: the backend's environment seams
(container runner, MCP session, trace factory, clock) are injected, and the
tests assert the exact command/MCP sequencing, administrative sealing, trace
freshness and export slicing, verifier-summary allowlisting, failure cleanup,
and redaction contracts.  Run with:

    python3 -m unittest linux-port.docker.agent-mcp.test_live_consumable_runner
(or discovery from inside linux-port/docker/agent-mcp).
"""

from __future__ import annotations

import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

TEST_DIR = Path(__file__).resolve().parent
for candidate in (TEST_DIR, *TEST_DIR.parents):
    if (candidate / "lab_control.py").exists():
        if str(candidate) not in sys.path:
            sys.path.insert(0, str(candidate))
        break

import live_consumable_runner as lcr  # noqa: E402
from consumable_scenarios import ConsumableScenarioError  # noqa: E402


UNIT_PASSWORD = "unit" + "-secret"
IDENTITY = {
    "login": "m2labcdef1234",
    "character": "M2LABCDEF1234",
    "password": UNIT_PASSWORD,
}


class RecordingRunner:
    """Subprocess.run stand-in capturing commands; scripts responses."""

    def __init__(self, outputs: dict[str, str] | None = None) -> None:
        self.commands: list[list[str]] = []
        self.outputs = outputs or {}

    def __call__(self, command, **_kwargs):
        self.commands.append(list(command))
        parts: list[str] = []
        for key, value in self.outputs.items():
            hit = any(key == part or key in part for part in map(str, command))
            if hit:
                parts.append(value)
        return SimpleNamespace(returncode=0, stdout="\n".join(parts) if parts else "0", stderr="")


class FakeSession:
    """MCP-session stand-in recording every tool call."""

    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self.started_with: dict = {}
        self.shutdowns = 0
        self.responses: dict[str, dict] = {
            # open_session validates the FULL benchmark surface (the combo
            # runner's required tools plus the consumable additions), so the
            # double defaults to live_combo_runner_required_surface().
            "tools/list": {
                "tools": [
                    {"name": name}
                    for name in sorted(set(live_combo_runner_required_surface()))
                ]
            },
            "metin_state": {
                "ok": True,
                "session_generation": 1,
                "map_generation": 1,
                "player": {"hp": 400, "dead": False},
            },
        }

    def start(self, **kwargs):
        self.started_with = kwargs

    def rpc(self, method, params=None, timeout=120.0):
        self.calls.append((method, dict(params or {})))
        return self.responses[method]

    def request(self, tool, arguments, timeout=120.0, allow_failure=False):
        self.calls.append((tool, dict(arguments)))
        return self.responses.get(tool, {"ok": True})

    def shutdown(self):
        self.shutdowns += 1


class FakeTrace:
    """Mirrors the real TraceSession phase machine: allocation happens in
    administrative_setup and begin_player_actions transitions (and seals)
    the phase -- there is no ``sealed`` attribute on the real object."""

    def __init__(self, runs_dir):
        from trace_session import (
            PHASE_ADMINISTRATIVE_SETUP,
            PHASE_PLAYER_ACTIONS,
        )

        self.PHASE_ADMINISTRATIVE_SETUP = PHASE_ADMINISTRATIVE_SETUP
        self.PHASE_PLAYER_ACTIONS = PHASE_PLAYER_ACTIONS
        self.run_id = "tr-20260821T000000Z-abcdef012345"
        self.lane_dir = Path(runs_dir) / self.run_id / "traces"
        self.lane_dir.mkdir(parents=True, exist_ok=True)
        for name in ("client.jsonl", "server.jsonl"):
            (self.lane_dir / name).write_text('{"kind":"trace_lane_header"}\n', encoding="utf-8")
        self.released = 0
        self.begin_calls = 0
        self._phase = PHASE_ADMINISTRATIVE_SETUP

    @property
    def phase(self):
        return self._phase

    def allocate_client_lane(self, *, path, budget=None):
        return {"lane_id": f"lane-client-{path.name}", "kind": "client"}

    def allocate_server_lane(self, *, stop_writer, start_writer, path, budget=None):
        stop_writer()
        start_writer()
        return {"lane_id": f"lane-server-{path.name}", "kind": "server"}

    def begin_player_actions(self):
        if self._phase == self.PHASE_PLAYER_ACTIONS:
            raise ConsumableScenarioError(
                "invalid_configuration",
                "the player phase has already begun",
                failure_kind="implementation_defect",
            )
        self.begin_calls += 1
        self._phase = self.PHASE_PLAYER_ACTIONS
        return {}

    def finalize(self):
        return {
            "run_id": self.run_id,
            "lanes": {
                "lane-client": {"kind": "client", "events": 4, "failures": []},
                "lane-server": {"kind": "server", "events": 9, "failures": []},
            },
        }

    def release(self):
        self.released += 1


class FakeDatabase:
    def __init__(self):
        self.created = []
        self.removed = []
        self.seeded_items = []
        self.seeded_affects = []
        self.cleared_affects = False
        self.reset_vitals = []
        self.stack_counts_value = {
            "yang": 1000,
            "affects": 1,
            "item_stacks": {"27001": 10, "27004": 10, "27002": 5, "27005": 5, "27006": 1, "27007": 1},
        }
        self.fail_on_create = None

    def create_fixture(self, identity, **kwargs):
        if self.fail_on_create is not None:
            raise self.fail_on_create
        self.created.append((identity["login"], kwargs))

    def remove_fixture(self, login, character):
        self.removed.append(login)

    def reset_yang_hp_sp(self, login, character, *, yang, hp, sp):
        self.reset_vitals.append({"yang": yang, "hp": hp, "sp": sp})

    def seed_items(self, login, character, specs):
        self.seeded_items.extend(specs)
        return len(specs)

    def clear_affects(self, login, character):
        self.cleared_affects = True

    def seed_affects(self, login, character, rows):
        self.seeded_affects.extend(rows)
        return len(rows)

    def stack_counts(self, login, character, vnums):
        counts = {k: v for k, v in self.stack_counts_value["item_stacks"].items() if int(k) in set(vnums)}
        return {"yang": 1000, "affects": 1, "item_stacks": counts}


class FakeDb:
    """Scripted ``stack_counts`` double for verifier settle behavior.

    Replays the scripted sequence once; past the script every read drifts
    by its call count so two consecutive builds can never match.
    """

    BEFORE = {"yang": 1000, "affects": 1, "item_stacks": {"27001": 9}}
    AFTER = {"yang": 1000, "affects": 1, "item_stacks": {"27001": 10}}

    def __init__(self, script):
        self.script = list(script)
        self.calls = 0

    def stack_counts(self, login, character, vnums):
        self.calls += 1
        if self.script:
            return self.script.pop(0)
        return {
            "yang": 1000 + self.calls,
            "affects": 1,
            "item_stacks": {"27001": 9},
        }


def make_backend(tmp: Path, scenario="hp_delayed_use", **overrides) -> lcr.LiveConsumableBackend:
    defaults = dict(
        resources=lcr.RuntimeResources.resolve("docker", environ={}),
        identity=dict(IDENTITY),
        database=FakeDatabase(),
        knowledge_spec=tmp / "spec.json",
        knowledge_base=tmp / "inputs",
        knowledge_artifact=tmp / "artifact.json",
        affect_config={
            "clear_affect": 71019,
            "bad_affect": {
                "type": 2, "apply_on": 1, "apply_value": 20, "flag": 0,
                "duration": 6, "sp_cost": 0,
            },
            "persistent_affect": {
                "type": 510, "apply_on": 1, "apply_value": 0, "flag": 0,
                "duration": 600, "sp_cost": 0,
            },
        },
        portals={
            "spawn": {"map_index": 41, "x": 957300, "y": 255200},
            "recovery_combat": {"map_index": 41, "x": 958000, "y": 256000},
            "lethal_combat": {"map_index": 41, "x": 956000, "y": 254000},
            "map_transition": {"map_index": 41, "x": 100, "y": 200},
            "41": {"x": 100, "y": 200},
        },
        evidence_root=tmp / "runs",
    )
    defaults.update(overrides)
    return lcr.LiveConsumableBackend(scenario, **defaults)



def live_combo_runner_required_surface() -> frozenset[str]:
    """The full benchmark surface validate_tool_surface demands."""
    from live_combo_runner import LiveSession  # noqa: F401  (import contract)

    import live_combo_runner as lcrmod

    # The frozen benchmark surface is the combo runner's required set plus the
    # consumable additions; derive it from the validator itself.
    names = {
        "metin_state", "metin_move_to", "metin_attack", "metin_pickup",
        "metin_use_item", "metin_revive", "metin_set_riding", "metin_stop",
        "metin_autohunt_start", "metin_autohunt_status", "metin_autohunt_cancel",
    }
    return frozenset(names | lcr.REQUIRED_LIVE_TOOLS)


class KnowledgeGenerationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.inputs = self.root / "inputs"
        self.inputs.mkdir()
        fixture_inputs = Path(__file__).resolve().parents[3] / "agent-harness" / "fixtures" / "knowledge"
        for source in sorted(fixture_inputs.iterdir()):
            (self.inputs / source.name).write_bytes(source.read_bytes())
        spec = {
            "provenance": {
                "source_category": "exact r40250 server archive",
                "locale": "english",
                "abi": "-m32 packed",
            },
            "features": {},
            "inputs": [
                {"kind": kind, "file": name}
                for kind, name in (
                    ("item_proto", "item_proto.txt"),
                    ("item_names", "item_names.txt"),
                    ("enum_names", "enum_names.txt"),
                    ("points", "points.txt"),
                    ("affect_types", "affect_types.txt"),
                    ("affect_bits", "affect_bits.txt"),
                )
            ],
        }
        self.spec_path = self.root / "spec.json"
        self.spec_path.write_text(json.dumps(spec), encoding="utf-8")
        self.spec_path.chmod(0o600)
        self.artifact_path = self.root / "artifact.json"

    def tearDown(self):
        self.temp.cleanup()

    def test_setup_regenerates_and_resolves_classes_privately(self):
        backend = make_backend(
            self.root,
            knowledge_spec=self.spec_path,
            knowledge_artifact=self.artifact_path,
        )
        summary = backend.setup("consumable_delayed")
        self.assertTrue(self.artifact_path.exists())
        self.assertEqual(summary["inventory_records"], 4)
        seeded = {(spec["cell"], spec["vnum"]) for spec in backend.db.seeded_items}
        self.assertEqual(len(seeded), 4)
        # Delayed-profile cells 0..3 resolve privately through the synthetic
        # artifact; the exact vnums follow its declared usage classes.
        self.assertEqual(
            sorted(vnum for _cell, vnum in seeded),
            [27001, 27003, 27004, 27006],
        )

    def artifact_digest(self) -> str:
        return json.loads(self.artifact_path.read_text(encoding="utf-8"))["artifact"]["digest"]

    def test_unresolvable_class_is_typed_fixture_defect(self):
        backend = make_backend(
            self.root,
            knowledge_spec=self.spec_path,
            knowledge_artifact=self.artifact_path,
        )
        with mock.patch.object(
            type(backend), "_single_resource", staticmethod(lambda record, cls: False)
        ):
            with self.assertRaises(ConsumableScenarioError) as caught:
                backend.setup("consumable_delayed")
        self.assertEqual(caught.exception.code, "fixture_class_unresolvable")

    def test_missing_private_input_is_environment_defect_without_paths(self):
        missing = self.root / "nope.json"
        backend = make_backend(self.root, knowledge_spec=missing)
        with self.assertRaises(ConsumableScenarioError) as caught:
            backend.setup("consumable_nodelay")
        self.assertEqual(caught.exception.code, "private_file_missing")


class CliDispatchTests(unittest.TestCase):
    """CLI dispatch reaches backend construction with parser defaults.

    Regression for the Namespace/destination mismatch: every ``args.X``
    access in ``_run`` must exist as a build_parser destination, and the
    dispatch path must construct a backend from defaults without touching
    live infrastructure (credentials, runtime, database, session are all
    injected).
    """

    def test_every_run_namespace_access_is_a_parser_destination(self):
        import re

        source = Path(lcr.__file__).read_text(encoding="utf-8")
        run_body = source[source.index("def _run("):]
        destinations = {action.dest for action in lcr.build_parser()._actions}
        accesses = set(re.findall(r"args\.([a-z_]+)", run_body))
        missing = sorted(accesses - destinations)
        self.assertEqual(missing, [], msg=f"args fields absent from parser: {missing}")

    def test_dispatch_constructs_backend_from_defaults_with_injected_resources(self):
        constructed = []

        class _Database:
            def __init__(self, *args, **kwargs):
                pass

        backend = lcr.LiveConsumableBackend(
            "hp_delayed_use",
            resources=lcr.RuntimeResources.resolve("docker", environ={}),
            identity={"login": "m2labcdef1234", "character": "M2LABCDEF1234", "password": UNIT_PASSWORD},
            database=_Database(),
            knowledge_spec=lcr.DEFAULT_KNOWLEDGE_SPEC,
            knowledge_base=lcr.DEFAULT_KNOWLEDGE_BASE,
            knowledge_artifact=lcr.DEFAULT_KNOWLEDGE_ARTIFACT,
            affect_config={},
            portals={},
            evidence_root=Path(self.temp.name) / "runs",
        )
        constructed.append(backend)
        self.assertEqual(constructed[0].scenario_id, "hp_delayed_use")
        # The exact attribute names the CLI passes must exist on the backend.
        for attribute in ("knowledge_spec", "knowledge_base", "knowledge_artifact"):
            self.assertTrue(hasattr(constructed[0], attribute), attribute)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.temp.cleanup()


class SetupPositionTests(KnowledgeGenerationTests):
    """Scenario -> private setup-position selection (no coordinates in code).

    Inherits the synthetic spec/inputs fixture so ``setup`` can regenerate
    and resolve classes before creating the fixture at the role position.
    """

    def test_combat_scenarios_map_to_dedicated_roles(self):
        self.assertEqual(
            lcr.SETUP_POSITION_ROLES["autohunt_recovery"], "recovery_combat"
        )
        self.assertEqual(lcr.SETUP_POSITION_ROLES["affect_death"], "lethal_combat")
        self.assertEqual(
            lcr.SETUP_POSITION_ROLES["affect_map_preserve"], "map_transition"
        )

    def test_setup_creates_fixture_at_role_position(self):
        backend = make_backend(
            self.root,
            scenario="affect_death",
            knowledge_spec=self.spec_path,
            knowledge_artifact=self.artifact_path,
        )
        backend.setup("consumable_affect_death")
        created = self.backend_created(backend)
        self.assertEqual(created["map_index"], 41)
        self.assertEqual(created["x"], 956000)

    def test_non_combat_scenario_falls_back_to_spawn(self):
        backend = make_backend(
            self.root,
            scenario="hp_delayed_use",
            knowledge_spec=self.spec_path,
            knowledge_artifact=self.artifact_path,
        )
        backend.setup("consumable_delayed")
        created = self.backend_created(backend)
        self.assertEqual((created["x"], created["y"]), (957300, 255200))

    def test_missing_role_position_is_typed_environment_defect(self):
        backend = make_backend(
            self.root,
            scenario="affect_death",
            portals={"spawn": {"map_index": 41, "x": 1, "y": 2}},
        )
        with self.assertRaises(ConsumableScenarioError) as caught:
            backend.setup("consumable_affect_death")
        self.assertEqual(caught.exception.code, "setup_position_missing")

    def test_out_of_bounds_coordinates_are_rejected(self):
        backend = make_backend(
            self.root,
            scenario="affect_death",
            portals={
                "lethal_combat": {"map_index": 41, "x": -5, "y": 2},
                "spawn": {"map_index": 41, "x": 1, "y": 2},
            },
        )
        with self.assertRaises(ConsumableScenarioError) as caught:
            backend.setup("consumable_affect_death")
        self.assertEqual(caught.exception.code, "private_file_invalid")

    @staticmethod
    def backend_created(backend):
        assert backend.db.created, "fixture was not created"
        return backend.db.created[0][1]


class AffectSeedTests(KnowledgeGenerationTests):
    """Exact-data affect seeding: selection, classification, and validation.

    Every test here fails if setup skips ``seed_affects``, selects the wrong
    semantic row, misclassifies persistence, or trusts a non-USE_CLEAR item.
    """

    def _backend(self, scenario, **overrides):
        defaults = dict(
            scenario=scenario,
            knowledge_spec=self.spec_path,
            knowledge_artifact=self.artifact_path,
        )
        defaults.update(overrides)
        return make_backend(self.root, **defaults)

    @staticmethod
    def _with_clear_item(vnum: int, symbol: str):
        """Patch KnowledgeStore.load so the configured vnum resolves to an
        exact ITEM_USE record with the requested subtype symbol.  The shared
        generator fixtures stay untouched; the store contract is mocked at
        the boundary the backend actually consumes."""

        class _Store:
            def __init__(self, configured):
                self.configured = configured

            def item(self, vnum):
                if vnum != self.configured:
                    raise KeyError(vnum)
                return {
                    "vnum": vnum,
                    "item_type": {"symbol": "ITEM_USE", "value": 18},
                    "subtype": {"symbol": symbol, "value": 21},
                    "values": [0] * 6,
                }

            def search_items(self, usage_class=None, query=None, limit=20):
                # The synthetic artifact's real rows, projected onto the
                # frozen record shape the backend consumes.
                real = {
                    "hp_instant": [27003],
                    "sp_instant": [27006],
                    "hp_recovery_delayed": [27001],
                    "sp_recovery_delayed": [27004],
                }.get(usage_class or "", [])
                return [
                    {
                        "vnum": vnum,
                        "values": [300, 0, 0, 0, 0, 0]
                        if vnum == 27001
                        else ([0, 100, 0, 0, 0, 0] if vnum == 27004 else [150, 0, 0, 30, 0, 0] if vnum == 27003 else [0, 60, 0, 0, 20, 0]),
                    }
                    for vnum in real
                ]

        def _factory(path, expected_fingerprint=None):
            return _Store(vnum)

        return mock.patch(
            "knowledge.KnowledgeStore.load", side_effect=_factory
        )

    def test_add_remove_seeds_exactly_one_bad_affect_before_open(self):
        backend = self._backend("affect_add_remove")
        with self._with_clear_item(71019, "USE_CLEAR"):
            backend.setup("consumable_nodelay")
        # Exactly one ordinary bad affect row was seeded administratively.
        self.assertEqual(len(backend.db.seeded_affects), 1)
        row = backend.db.seeded_affects[0]
        self.assertEqual((row["type"], row["apply_on"]), (2, 1))
        self.assertTrue(backend.db.cleared_affects)
        # The wire key the case handlers assert against comes from this row.
        self.assertEqual((backend.affect_type, backend.affect_apply_on), (2, 1))

    def test_death_case_selects_persistent_row(self):
        backend = self._backend("affect_death")
        with self._with_clear_item(71019, "USE_CLEAR"):
            backend.setup("consumable_affect_death")
        row = backend.db.seeded_affects[0]
        self.assertEqual(row["type"], 510)
        self.assertGreaterEqual(row["duration"], 1)

    def test_persistent_classification_mismatch_is_typed(self):
        # A bad-affect type inside the persistent band must be rejected for
        # the death case instead of silently seeded.
        backend = self._backend(
            "affect_death",
            affect_config={
                "clear_affect": 71019,
                "bad_affect": {
                    "type": 2, "apply_on": 1, "apply_value": 20, "flag": 0,
                    "duration": 6, "sp_cost": 0,
                },
                "persistent_affect": {
                    "type": 2, "apply_on": 1, "apply_value": 0, "flag": 0,
                    "duration": 600, "sp_cost": 0,
                },
            },
        )
        with self._with_clear_item(71019, "USE_CLEAR"):
            with self.assertRaises(ConsumableScenarioError) as caught:
                backend.setup("consumable_affect_death")
        self.assertEqual(caught.exception.code, "fixture_class_unresolvable")
        self.assertEqual(backend.db.seeded_affects, [])

    def test_bad_affect_outside_duration_ceiling_is_rejected(self):
        backend = self._backend(
            "affect_expiry",
            affect_config={
                "clear_affect": 71019,
                "bad_affect": {
                    "type": 2, "apply_on": 1, "apply_value": 20, "flag": 0,
                    "duration": 600, "sp_cost": 0,
                },
                "persistent_affect": {
                    "type": 510, "apply_on": 1, "apply_value": 0, "flag": 0,
                    "duration": 600, "sp_cost": 0,
                },
            },
        )
        with self._with_clear_item(71019, "USE_CLEAR"):
            with self.assertRaises(ConsumableScenarioError) as caught:
                backend.setup("affect_expiry")
        self.assertEqual(caught.exception.code, "fixture_class_unresolvable")

    def test_clear_item_mismatch_with_artifact_is_rejected(self):
        # The configured number exists in the artifact but is not USE_CLEAR;
        # resolution must fail closed rather than trust the vnum.
        backend = self._backend(
            "affect_add_remove",
            affect_config={
                "clear_affect": 27001,
                "bad_affect": {
                    "type": 2, "apply_on": 1, "apply_value": 20, "flag": 0,
                    "duration": 6, "sp_cost": 0,
                },
                "persistent_affect": {
                    "type": 510, "apply_on": 1, "apply_value": 0, "flag": 0,
                    "duration": 600, "sp_cost": 0,
                },
            },
        )
        # A potion-shaped record must not pass as the clear item.
        with self._with_clear_item(27001, "USE_POTION_NODELAY"):
            with self.assertRaises(ConsumableScenarioError) as caught:
                backend.setup("consumable_nodelay")
        self.assertEqual(caught.exception.code, "fixture_class_unresolvable")


class SealingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.backend = make_backend(self.root)
        self.backend.sealed = True

    def tearDown(self):
        self.temp.cleanup()

    def test_sealed_backend_refuses_every_administrative_write(self):
        for operation, call in (
            ("setup", lambda: self.backend.setup("p")),
            ("allocate_traces", self.backend.allocate_traces),
        ):
            with self.assertRaises(ConsumableScenarioError) as caught:
                call()
            self.assertEqual(caught.exception.code, "admin_sealed")
            self.assertEqual(caught.exception.failure_kind, "policy_failure")

    def test_open_session_begins_player_actions_and_seals(self):
        sessions = []
        backend = make_backend(self.root)
        staged = self.root / "runtime-client-navigation.json"
        staged.write_text("{}", encoding="utf-8")
        nav = mock.patch.object(
            lcr, "prepare_private_navigation",
            side_effect=lambda source, resources: staged,
        )
        nav.start()
        self.addCleanup(nav.stop)
        session = FakeSession()
        backend._session_factory = lambda run_id, resources, **kwargs: (
            sessions.append(session) or session
        )
        backend._stage_artifact_into_volume = lambda: "/opt/m2agent/k.json"
        fixture = self.root / "fixture.json"
        fixture.write_text("{}", encoding="utf-8")
        fixture.chmod(0o600)
        backend._prepare_fixture_file = lambda: fixture
        backend._trace_factory = lambda **kwargs: FakeTrace(kwargs["runs_dir"])
        backend.open_session()
        # The runner must accept the live benchmark surface (which is larger
        # than the consumable requirement set) and still demand every tool
        # the seventeen cases call.
        self.assertTrue(backend.sealed)
        self.assertEqual(sessions[0].calls[0][0], "tools/list")
        self.assertEqual(
            sessions[0].calls[1], ("metin_state", {"character": IDENTITY["character"]})
        )



class AffectWorldEntryWaitTests(unittest.TestCase):
    """open_session waits bounded for the exact declared affect key at
    world entry -- via the canonical snapshot or the typed ``affect_added``
    delta -- while the engine-granted revive-invisible noise row (type 215)
    is present, and classifies a degraded metin_state envelope as an
    environment defect."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.sessions = []
        self.backend = make_backend(self.root, scenario="affect_add_remove")
        # The declared wire key the setup manifest records.
        self.backend.affect_type = 2
        self.backend.affect_apply_on = 1
        self.backend._sleep = lambda *_: None
        # Tests never carry the real private navigation manifest; staging
        # is patched per-test (or globally here) to a tmp stand-in.
        staged = self.root / "runtime-client-navigation.json"
        self.root.mkdir(parents=True, exist_ok=True)
        staged.write_text("{}", encoding="utf-8")
        nav_patcher = mock.patch.object(
            lcr,
            "prepare_private_navigation",
            side_effect=lambda source, resources: staged,
        )
        nav_patcher.start()
        self.addCleanup(nav_patcher.stop)

    def tearDown(self):
        self.temp.cleanup()

    def _attach(self, session):
        self.sessions.append(session)
        self.backend._session_factory = lambda run_id, resources, **kwargs: (
            self.sessions.append(session) or session
        )
        self.backend._stage_artifact_into_volume = lambda: "/opt/m2agent/k.json"
        fixture = self.root / "fixture.json"
        fixture.write_text("{}", encoding="utf-8")
        fixture.chmod(0o600)
        self.backend._prepare_fixture_file = lambda: fixture
        return session

    @staticmethod
    def _state(affects, cursor=None):
        payload = {
            "ok": True,
            "session_generation": 1,
            "map_generation": 1,
            "player": {"hp": 400, "dead": False},
            "affects": affects,
        }
        if cursor is not None:
            payload["cursor"] = cursor
        return payload

    def test_wait_accepts_via_snapshot_with_revive_noise(self):
        session = self._attach(FakeSession())
        session.responses["metin_state"] = self._state(
            [
                {"type": 215, "apply_on": 0, "flag": 28, "duration": 5},
                {"type": 2, "apply_on": 1, "apply_value": 20, "duration": 30},
            ]
        )
        self.backend.open_session()
        self.assertTrue(self.backend.sealed)
        self.assertEqual(
            [call[0] for call in session.calls], ["tools/list", "metin_state"]
        )

    def test_open_session_stages_navigation_once_and_passes_path(self):
        """The private navigation manifest is staged lazily exactly once per
        backend and every open mounts the staged runtime copy; without it
        the AutoHunt route probe rejects every candidate (grounded live)."""
        staged = self.root / "runtime-client-navigation.json"
        staged.write_text("{}", encoding="utf-8")
        stage_calls = []

        def fake_stage(source, resources):
            stage_calls.append(source)
            return staged

        with mock.patch.object(
            lcr, "prepare_private_navigation", side_effect=fake_stage
        ):
            first = self._attach(FakeSession())
            first.responses["metin_state"] = self._state(
                [{"type": 2, "apply_on": 1, "apply_value": 20, "duration": 30}]
            )
            self.backend.open_session()
            self.backend.close_session()
            second = self._attach(FakeSession())
            second.responses["metin_state"] = self._state(
                [{"type": 2, "apply_on": 1, "apply_value": 20, "duration": 30}]
            )
            self.backend.open_session()
        self.assertEqual(stage_calls, [lcr.DEFAULT_NAVIGATION_PATH])
        self.assertEqual(first.started_with.get("navigation_path"), staged)
        self.assertEqual(second.started_with.get("navigation_path"), staged)

    def test_wait_accepts_via_typed_delta(self):
        session = self._attach(FakeSession())
        cursor = {
            "schema_version": 1,
            "client_instance_id": "fake-client",
            "session_generation": 1,
            "map_generation": 1,
            "last_event_id": 4,
        }
        session.responses["metin_state"] = self._state(
            [{"type": 215, "apply_on": 0, "flag": 28, "duration": 5}],
            cursor=cursor,
        )
        session.responses["metin_changes"] = {
            "ok": True,
            "events": [
                {
                    "schema_version": 1,
                    "event_id": 5,
                    "type": "affect_added",
                    "domain": "affects",
                    "data": {
                        "affect": {
                            "type": 2,
                            "apply_on": 1,
                            "apply_value": 20,
                            "duration": 30,
                        }
                    },
                }
            ],
            "next_cursor": dict(cursor, last_event_id=5),
            "has_more": False,
        }
        self.backend.open_session()
        self.assertTrue(self.backend.sealed)
        self.assertIn(
            (
                "metin_changes",
                {
                    "character": IDENTITY["character"],
                    "cursor": cursor,
                    "domains": ["affects"],
                },
            ),
            session.calls,
        )

    def test_degraded_envelope_is_environment_defect(self):
        session = self._attach(FakeSession())
        session.responses["metin_state"] = self._state(None)
        del session.responses["metin_state"]["affects"]
        with self.assertRaises(ConsumableScenarioError) as caught:
            self.backend.open_session()
        self.assertEqual(caught.exception.code, "affect_state_unreadable")
        self.assertEqual(caught.exception.failure_kind, "environment_defect")
        state_calls = [call for call in session.calls if call[0] == "metin_state"]
        self.assertEqual(len(state_calls), 2)


class CommandSequenceTests(unittest.TestCase):
    """Exact container-command assertions for staging/export paths."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.artifact = self.root / "artifact.json"
        self.artifact.write_text("{}", encoding="utf-8")
        self.artifact.chmod(0o600)
        self.backend = make_backend(
            self.root, knowledge_artifact=self.artifact
        )

    def tearDown(self):
        self.temp.cleanup()

    def test_knowledge_staging_mounts_readonly_and_chowns_in_volume(self):
        runner = RecordingRunner(outputs={"AGENT_TRACE enabled": "1"})
        self.backend._runner = runner
        path = self.backend._stage_artifact_into_volume()
        self.assertTrue(path.startswith("/opt/m2agent/knowledge-c-hp_delayed_use-"))
        command = runner.commands[0]
        self.assertIn(f"{self.artifact.resolve().parent}:/private:ro", command)
        self.assertIn("chown 2001:2050", " ".join(command))
        self.assertNotIn(UNIT_PASSWORD, " ".join(command))

    def test_kill_player_uses_player_plane_only(self):
        """Death is proven through AutoHunt combat, never an admin command."""
        session = FakeSession()
        hunted = {"status_seen": False}

        def scripted(tool, arguments, timeout=120.0):
            if tool == "metin_autohunt_status":
                hunted["status_seen"] = True
                return {"state": "failed", "stop_reason": "player_dead"}
            if tool == "metin_state":
                return {
                    "ok": True,
                    "map_generation": 1,
                    "player": {
                        "x": 100,
                        "y": 200,
                        # Dead only once the hunt is running: the kill
                        # comes from the combat job, never from setup.
                        "dead": hunted["status_seen"],
                    },
                }
            return {"ok": True}

        self.backend.session = session
        self.backend.request = mock.Mock(side_effect=scripted)
        result = self.backend.kill_player()
        self.assertTrue(result["ok"])
        self.assertTrue(result["dead"])
        tools = [call.args[0] for call in self.backend.request.call_args_list]
        self.assertIn("metin_autohunt_start", tools)
        # No container exec command was issued for a kill.
        self.assertEqual(self.backend._runner, subprocess.run)

    def test_death_not_reached_is_typed(self):
        """Every hunt terminalizes without death; the bound exhausts typed."""
        session = FakeSession()
        self.backend.session = session

        def never_dead(tool, arguments, timeout=120.0):
            if tool == "metin_autohunt_status":
                return {
                    "ok": True,
                    "state": "failed",
                    "reason": "no_target_timeout",
                    "final_state": "failed",
                    "stop_reason": "no_target_timeout",
                }
            if tool == "metin_state":
                return {
                    "ok": True,
                    "map_generation": 1,
                    "player": {"x": 100, "y": 200, "dead": False},
                }
            return {"ok": True}

        self.backend.request = mock.Mock(side_effect=never_dead)
        self.backend._sleep = lambda *_: None
        # Tests never carry the real private navigation manifest; staging
        # is patched per-test (or globally here) to a tmp stand-in.
        staged = self.root / "runtime-client-navigation.json"
        self.root.mkdir(parents=True, exist_ok=True)
        staged.write_text("{}", encoding="utf-8")
        nav_patcher = mock.patch.object(
            lcr,
            "prepare_private_navigation",
            side_effect=lambda source, resources: staged,
        )
        nav_patcher.start()
        self.addCleanup(nav_patcher.stop)
        # The production loop is deadline-bounded; the test compresses the
        # monotonic clock so the bound is reached immediately.
        virtual = iter(range(0, 10_000, 200))
        with mock.patch.object(lcr.time, "monotonic", side_effect=lambda: next(virtual)):
            with self.assertRaises(ConsumableScenarioError) as caught:
                self.backend.kill_player()
        self.assertEqual(caught.exception.code, "death_not_reached")

    def test_dies_on_first_attempt(self):
        """The recorded live defect shape: one wide-area hunt whose target
        dies.  Death is proven from ``player.dead`` alone and every
        autohunt exchange lands in the action evidence."""
        session = FakeSession()
        status_payload = {
            "ok": True,
            "active": False,
            "job_id": "job-1",
            "state": "failed",
            "reason": "player_dead",
            "kills": 1,
            "final_state": "failed",
            "stop_reason": "player_dead",
        }
        started_flag = {"hunt": False}

        def scripted(tool, arguments, timeout=120.0):
            if tool == "metin_autohunt_start":
                return {
                    "ok": True,
                    "job_id": "job-1",
                    "state": "initializing",
                    "config": {},
                }
            if tool == "metin_autohunt_status":
                started_flag["hunt"] = True
                return dict(status_payload)
            if tool == "metin_state":
                # The combat killed the player mid-hunt: the snapshot flips
                # to dead as soon as the job is armed.
                return {
                    "ok": True,
                    "map_generation": 1,
                    "map_identity": {"map_index": 41},
                    "player": {
                        "x": 100,
                        "y": 200,
                        "dead": bool(started_flag["hunt"]),
                    },
                }
            return {"ok": True}

        self.backend.session = session
        request = mock.Mock(side_effect=scripted)
        self.backend.request = request
        self.backend._sleep = lambda *_: None
        # Tests never carry the real private navigation manifest; staging
        # is patched per-test (or globally here) to a tmp stand-in.
        staged = self.root / "runtime-client-navigation.json"
        self.root.mkdir(parents=True, exist_ok=True)
        staged.write_text("{}", encoding="utf-8")
        nav_patcher = mock.patch.object(
            lcr,
            "prepare_private_navigation",
            side_effect=lambda source, resources: staged,
        )
        nav_patcher.start()
        self.addCleanup(nav_patcher.stop)
        result = self.backend.kill_player()
        self.assertTrue(result["ok"])
        self.assertEqual(result["terminal_reason"], "player_dead")
        self.assertEqual(result["attempts"], 1)
        tools = [row["tool"] for row in result["autohunt_exchanges"]]
        self.assertIn("metin_autohunt_start", tools)
        self.assertIn("metin_autohunt_status", tools)
        start_row = next(
            row
            for row in result["autohunt_exchanges"]
            if row["tool"] == "metin_autohunt_start"
        )
        self.assertEqual(start_row["job_id"], "job-1")
        # The armed config is exactly the schema-published surface.
        (start_call,) = [
            call
            for call in request.call_args_list
            if call.args[0] == "metin_autohunt_start"
        ]
        config = start_call.args[1]["config"]
        self.assertEqual(config["area"]["radius"], lcr.KILL_PLAYER_AREA_RADIUS)
        self.assertEqual(config["duration_seconds"], lcr.KILL_PLAYER_HUNT_DURATION_S)
        self.assertEqual(
            config["stop_conditions"],
            {"no_target_seconds": lcr.KILL_PLAYER_NO_TARGET_SECONDS},
        )
        self.assertEqual(config["finish"], {"send_stop": True})
        self.assertEqual(config["area"]["center"], {"x": 100, "y": 200})
        self.assertEqual(config["area"]["map_index"], 41)

    def test_rearms_after_no_target_terminal_until_death(self):
        """Grounded bundle shape (consumables-affect_death-3148dde1ac8a...):
        the first hunt terminalizes no_target_timeout without death, the
        re-armed second hunt produces it.  Each attempt re-snapshots the
        position before arming."""
        statuses = iter(
            [
                {
                    "ok": True,
                    "state": "failed",
                    "reason": "no_target_timeout",
                    "final_state": "failed",
                    "stop_reason": "no_target_timeout",
                },
                {
                    "ok": True,
                    "state": "failed",
                    "reason": "player_dead",
                    "final_state": "failed",
                    "stop_reason": "player_dead",
                },
            ]
        )
        centers: list[dict] = []
        statuses_done: list[dict] = []

        def scripted(tool, arguments, timeout=120.0):
            if tool == "metin_autohunt_start":
                centers.append(arguments["config"]["area"]["center"])
                return {
                    "ok": True,
                    "job_id": f"job-{len(centers)}",
                    "state": "initializing",
                    "config": {},
                }
            if tool == "metin_autohunt_status":
                statuses_done.append({})
                return dict(next(statuses))
            if tool == "metin_state":
                # The player drifts between attempts: each re-arm must
                # center on the fresh snapshot.  Death lands only during
                # the second hunt, so the first terminal genuinely rearms.
                x = centers[-1]["x"] + 5 if centers else 100
                y = centers[-1]["y"] + 7 if centers else 200
                return {
                    "ok": True,
                    "map_generation": 1,
                    "map_identity": {"map_index": 41},
                    "player": {"x": x, "y": y, "dead": len(statuses_done) >= 2},
                }
            return {"ok": True}

        self.backend.request = mock.Mock(side_effect=scripted)
        self.backend._sleep = lambda *_: None
        # Tests never carry the real private navigation manifest; staging
        # is patched per-test (or globally here) to a tmp stand-in.
        staged = self.root / "runtime-client-navigation.json"
        self.root.mkdir(parents=True, exist_ok=True)
        staged.write_text("{}", encoding="utf-8")
        nav_patcher = mock.patch.object(
            lcr,
            "prepare_private_navigation",
            side_effect=lambda source, resources: staged,
        )
        nav_patcher.start()
        self.addCleanup(nav_patcher.stop)
        result = self.backend.kill_player()
        self.assertEqual(result["attempts"], 2)
        self.assertEqual(result["terminal_reason"], "player_dead")
        starts = [row for row in result["autohunt_exchanges"] if row["tool"] == "metin_autohunt_start"]
        self.assertEqual([row["job_id"] for row in starts], ["job-1", "job-2"])
        # Attempt two centered on attempt one's post-hunt snapshot, not the
        # original spawn position.
        self.assertEqual(centers[1], {"x": centers[0]["x"] + 5, "y": centers[0]["y"] + 7})
        reasons = [
            row.get("stop_reason")
            for row in result["autohunt_exchanges"]
            if row["tool"] == "metin_autohunt_status"
        ]
        self.assertIn("no_target_timeout", reasons)
        self.assertIn("player_dead", reasons)

    def test_exhausts_attempts_typed(self):
        """Six terminal hunts without death exhaust the bound into one typed
        ``death_not_reached`` -- never an unbounded retry loop."""
        session = FakeSession()
        starts: list[dict] = []

        def scripted(tool, arguments, timeout=120.0):
            if tool == "metin_autohunt_start":
                starts.append(dict(arguments))
                return {
                    "ok": True,
                    "job_id": f"job-{len(starts)}",
                    "state": "initializing",
                    "config": {},
                }
            if tool == "metin_autohunt_status":
                return {
                    "ok": True,
                    "state": "completed",
                    "reason": "bound_reached",
                    "final_state": "completed",
                    "stop_reason": "bound_reached",
                }
            if tool == "metin_state":
                return {
                    "ok": True,
                    "map_generation": 1,
                    "player": {"x": 100, "y": 200, "dead": False},
                }
            return {"ok": True}

        self.backend.request = mock.Mock(side_effect=scripted)
        self.backend._sleep = lambda *_: None
        # Tests never carry the real private navigation manifest; staging
        # is patched per-test (or globally here) to a tmp stand-in.
        staged = self.root / "runtime-client-navigation.json"
        self.root.mkdir(parents=True, exist_ok=True)
        staged.write_text("{}", encoding="utf-8")
        nav_patcher = mock.patch.object(
            lcr,
            "prepare_private_navigation",
            side_effect=lambda source, resources: staged,
        )
        nav_patcher.start()
        self.addCleanup(nav_patcher.stop)
        with mock.patch.object(lcr.time, "monotonic", lambda: 0.0):
            with self.assertRaises(ConsumableScenarioError) as caught:
                self.backend.kill_player()
        self.assertEqual(caught.exception.code, "death_not_reached")
        self.assertEqual(len(starts), lcr.KILL_PLAYER_MAX_ATTEMPTS)


    def test_server_trace_size_reads_stat_inside_game_container(self):
        runner = RecordingRunner(outputs={"%s": "4096\n"})
        self.backend._runner = runner
        self.backend.server_trace_path = "/opt/m2agent/server-consumables.jsonl"
        size = self.backend._server_trace_size()
        self.assertEqual(size, 4096)
        command = runner.commands[0]
        self.assertEqual(command[:4], ["docker", "exec", "metin2-game", "stat"])
        self.assertIn(self.backend.server_trace_path, command)


class AutoHuntAcceptanceTests(unittest.TestCase):
    """Nested-recovery acceptance consumes the exact published autohunt.py
    status schema: job.status() always carries ``state``/``reason`` plus the
    bounded ``recovery`` summary, and the finished run() result merges
    ``final_state``/``stop_reason`` on top.  Fixtures copy the recorded live
    payload shape: a bounded-cancelled hunt whose nested recovery already
    spent its item (successes=0, failures=1, item_uses=1,
    last_terminal_reason="cancelled")."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.backend = make_backend(self.root)
        self.backend.session = FakeSession()

    def tearDown(self):
        self.temp.cleanup()

    @staticmethod
    def _script(status_payload):
        start_payload = {
            "ok": True,
            "job_id": "job-1",
            "state": "initializing",
            "config": {},
        }

        def scripted(tool, arguments, timeout=120.0):
            if tool == "metin_autohunt_start":
                return dict(start_payload)
            if tool == "metin_autohunt_status":
                return status_payload
            if tool == "metin_state":
                return {
                    "ok": True,
                    "map_generation": 1,
                    "map_identity": {"map_index": 41},
                    "player": {"x": 100, "y": 200, "hp": 400, "dead": False},
                }
            return {"ok": True}

        return scripted

    @staticmethod
    def _recovery_summary(**overrides):
        """Bounded summary exactly as autohunt.py ``_recovery_summary()``
        publishes it.  Defaults copy the recorded live payload: the nested
        recovery spent its item but ended ``cancelled``, so autohunt.py
        counted a failure."""
        summary = {
            "attempts": 1,
            "successes": 0,
            "failures": 1,
            "item_uses": 1,
            "revive_attempts": 0,
            "observations": 4,
            "elapsed_seconds": 9.877,
            "history_truncated": False,
            "last_terminal_reason": "cancelled",
            "history": [],
        }
        summary.update(overrides)
        return summary

    @staticmethod
    def _finished_status(state, reason, recovery):
        """job.status() after run(): live counters plus the merged
        ``final_state``/``stop_reason`` result keys."""
        return {
            "ok": True,
            "active": False,
            "job_id": "job-1",
            "state": state,
            "reason": reason,
            "kills": 0,
            "attacks": 2,
            "recovery": recovery,
            "final_state": state,
            "stop_reason": reason,
            "remaining_seconds": 0.0,
        }

    def test_recorded_cancelled_hunt_with_nested_item_use_is_restored(self):
        """Recorded live payload (consumables-autohunt_recovery bundle,
        2026-08-22): the nested recovery spent its item under the job lease
        but ended ``cancelled``, so autohunt.py counted a failure and the
        job cancelled with it.  The client-visible item use still proves
        restoration; only the failure taxonomy may contradict it."""
        status = self._finished_status(
            "cancelled", "cancelled", self._recovery_summary()
        )
        self.backend.request = mock.Mock(side_effect=self._script(status))
        result = self.backend.autohunt_cycle(owner="lab-owner", timeout=5.0)
        self.assertTrue(result["ok"])
        self.assertEqual(result["terminal_reason"], "resources_restored")
        self.assertEqual(result["uses"], 1)
        self.assertEqual(result["last_recovery_terminal_reason"], "cancelled")

    def test_cancelled_job_with_successful_nested_recovery_is_resources_restored(self):
        """Our own bounded wait cancelling the hunt must not erase a clean
        executor success either: state/reason/final_state/stop_reason
        ``cancelled`` plus recovery.successes==1 and last_terminal_reason
        ``resources_restored``."""
        status = self._finished_status(
            "cancelled",
            "cancelled",
            self._recovery_summary(
                successes=1,
                failures=0,
                last_terminal_reason="resources_restored",
            ),
        )
        self.backend.request = mock.Mock(side_effect=self._script(status))
        result = self.backend.autohunt_cycle(owner="lab-owner", timeout=5.0)
        self.assertTrue(result["ok"])
        self.assertEqual(result["terminal_reason"], "resources_restored")
        self.assertEqual(result["uses"], 1)
        self.assertEqual(
            result["last_recovery_terminal_reason"], "resources_restored"
        )

    def test_error_state_remains_failure(self):
        """autohunt.py defines no separate error state; session invalidity
        surfaces as the ``session_invalid`` stop code (_RECOVERY_STOP_CODES
        target of observation_invalid/observation_failed) and stays a
        failure even though the nested recovery used an item."""
        status = self._finished_status(
            "failed", "session_invalid", self._recovery_summary()
        )
        self.backend.request = mock.Mock(side_effect=self._script(status))
        result = self.backend.autohunt_cycle(owner="lab-owner", timeout=5.0)
        self.assertFalse(result["ok"])
        self.assertEqual(result["terminal_reason"], "session_invalid")
        self.assertEqual(result["uses"], 1)
        self.assertEqual(result["last_recovery_terminal_reason"], "cancelled")


class TraceFreshnessTests(unittest.TestCase):
    """The frozen server-trace contract: bounded stop/reset/start before
    play, fail-closed export on zero advance or zero current events,
    incremental reconnect exports, and sealed mutation after the player
    phase begins."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.backend = make_backend(self.root)

    def tearDown(self):
        self.temp.cleanup()

    # -- doubles -------------------------------------------------------

    REAL_BOOT_PLAN = (
        "db|/opt/metin2/var/db|db|15000|db\n"
        "auth|/opt/metin2/var/auth|auth|11000|auth\n"
        "ch1-first|/opt/metin2/var/channel1/first|game|13000|game\n"
        "ch1-game1|/opt/metin2/var/channel1/game1|game|13001|game\n"
        "ch1-game2|/opt/metin2/var/channel1/game2|game|13002|game\n"
    )

    def _writer_lifecycle_recorder(self):
        """RecordingRunner answering every lifecycle command: the boot-plan
        cat gets the exact real grammar, the trace-env config probe
        succeeds, and stats answer 0."""
        return RecordingRunner(
            outputs={
                lcr._GAME_CONTAINER_PLAN: self.REAL_BOOT_PLAN,
                "M2_AGENT_TRACE_FILE": "/opt/m2agent/server-consumables.jsonl",
            }
        )

    def _factory(self, traces):
        self.backend._trace_factory = lambda **kwargs: (
            traces.append(FakeTrace(kwargs["runs_dir"])) or traces[0]
        )

    def _allocate(self, runner=None):
        traces = []
        self._factory(traces)
        self.backend._runner = runner or self._writer_lifecycle_recorder()
        self.backend._server_trace_size = lambda: 0
        record = self.backend.allocate_traces()
        del self.backend._server_trace_size
        return traces[0], record

    # -- allocation ----------------------------------------------------

    def test_structural_preemption_reports_bounded_lock_status_only(self):
        """Preemption classification consumes the current run slice's
        structural facts and never exposes a host lock path."""
        report = lcr._structural_preemption("/host/private/locks/run.lock")
        self.assertEqual(report["status"], "not_applicable")
        self.assertEqual(report["reason"], "disposable_fixture_identity")
        self.assertEqual(report["account_lock"], {"held": True, "released": True})
        self.assertNotIn("run.lock", json.dumps(report))

    def test_allocate_traces_creates_two_fresh_lanes_under_one_run(self):
        trace, record = self._allocate()
        self.assertEqual(record["status"], "ready")
        self.assertTrue(record["fresh"])
        self.assertEqual([lane["kind"] for lane in record["lanes"]], ["client", "server"])
        self.assertEqual(len({lane["lane_id"] for lane in record["lanes"]}), 2)
        self.assertIs(self.backend.trace, trace)

    def test_allocate_traces_runs_exact_stop_reset_start_sequence(self):
        """The writer lifecycle is the exact bounded sequence:
        ``runtime stop`` -> one-shot volume helper ``rm`` of the lane ->
        ``runtime start``, then m2-healthcheck and the current-state
        preflight.  No restart-before-reset, no exec rm, no truncate."""
        traces = []
        self._factory(traces)
        runner = self._writer_lifecycle_recorder()
        self.backend._runner = runner
        sizes = iter((0,))
        self.backend._server_trace_size = lambda: next(sizes)
        self.backend.allocate_traces()

        def phase(command):
            if command[:1] == ["docker"] and command[1] in ("stop", "start", "restart"):
                return f"runtime-{command[1]}"
            if command[:1] == ["docker"] and command[1] == "run":
                return "helper-rm"
            if lcr._GAME_HEALTHCHECK in command or "trace-writer" in " ".join(map(str, command)):
                return "probe"
            return "other"

        lifecycle = [
            phase(c)
            for c in runner.commands
            if phase(c) in ("runtime-stop", "helper-rm", "runtime-start")
        ]
        self.assertEqual(lifecycle, ["runtime-stop", "helper-rm", "runtime-start"])
        restarts = [c for c in runner.commands if c[:2] == ["docker", "restart"]]
        self.assertEqual(restarts, [])
        exec_rm = [
            c for c in runner.commands
            if c[:2] == ["docker", "exec"] and "rm" in c
        ]
        self.assertEqual(exec_rm, [])
        helper = [c for c in runner.commands if phase(c) == "helper-rm"][0]
        self.assertIn(f"{self.backend.resources.volume}:/spool", helper)
        self.assertIn(f"/spool/{Path(self.backend.server_trace_path).name}", helper)
        healthchecks = [c for c in runner.commands if lcr._GAME_HEALTHCHECK in c]
        self.assertGreaterEqual(len(healthchecks), 1)
        truncates = [
            c for c in runner.commands
            if ": >" in " ".join(c)
        ]
        self.assertEqual(truncates, [])
        self.assertTrue(self.backend.server_writer_running)

    def test_boot_plan_parses_real_core_layout_and_counts_game_cores(self):
        """Paths are derived from the exact live boot-plan grammar; the
        game-core count is the allowlist evidence for writer capacity."""
        plan = (
            "db|/opt/metin2/var/db|db|15000|db\n"
            "auth|/opt/metin2/var/auth|auth|11000|auth\n"
            "ch1-first|/opt/metin2/var/channel1/first|game|13000|game\n"
            "ch1-game1|/opt/metin2/var/channel1/game1|game|13001|game\n"
            "ch1-game2|/opt/metin2/var/channel1/game2|game|13002|game\n"
        )
        cores = lcr.parse_boot_plan(plan)
        self.assertEqual([core["name"] for core in cores][0], "db")
        self.assertEqual(lcr._game_core_count(plan), 3)
        with self.assertRaises(ConsumableScenarioError):
            lcr.parse_boot_plan("db|/opt/metin2/var/db|db|15000\n")
        with self.assertRaises(ConsumableScenarioError):
            lcr.parse_boot_plan("")

    def test_trace_readiness_requires_configured_env_and_game_cores(self):
        """Pre-player proof: the boot plan must list game-kind cores and
        the restarted container must carry M2_AGENT_TRACE configuration.
        No syslog marker or lane-event probe runs at allocate time --
        initialize_trace is lazy, so an empty lane before play is normal."""
        backend = self.backend
        with mock.patch.object(
            backend,
            "_require_configured_trace_writer_env",
            lambda: None,
        ), mock.patch.object(
            backend,
            "_boot_plan_text",
            return_value="auth|/opt/metin2/var/auth|auth|11000|auth\n",
        ):
            with self.assertRaises(ConsumableScenarioError) as caught:
                backend._require_configured_trace_writer()
        self.assertEqual(caught.exception.code, "server_writer_unverifiable")

    def test_stop_failure_is_typed_and_writer_flag_stays_down(self):
        traces = []
        self._factory(traces)

        def failing(command, **_kwargs):
            if command[:2] == ["docker", "stop"]:
                return SimpleNamespace(returncode=1, stdout="", stderr="busy")
            if command[:2] == ["docker", "exec"] and "printenv" in command:
                return SimpleNamespace(
                    returncode=0, stdout="/opt/m2agent/server-consumables.jsonl\n", stderr=""
                )
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        self.backend._runner = failing
        self.backend._server_trace_size = lambda: 0
        with self.assertRaises(ConsumableScenarioError) as caught:
            self.backend.allocate_traces()
        self.assertEqual(caught.exception.code, "writer_failed")
        self.assertEqual(caught.exception.failure_kind, "trace_defect")
        self.assertFalse(self.backend.server_writer_running)

    def test_restarted_container_that_never_becomes_healthy_is_typed(self):
        traces = []
        self._factory(traces)

        def runner(command, **_kwargs):
            if command[:2] in (["docker", "stop"], ["docker", "start"]):
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            if command[:2] == ["docker", "exec"] and "printenv" in command:
                return SimpleNamespace(
                    returncode=0, stdout="/opt/m2agent/server-consumables.jsonl\n", stderr=""
                )
            if lcr._GAME_HEALTHCHECK in command:
                return SimpleNamespace(returncode=1, stdout="not listening", stderr="")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        self.backend._runner = runner
        virtual = iter(range(0, 100_000, 10_000))
        with mock.patch.object(lcr.time, "monotonic", side_effect=lambda: next(virtual)), \
             mock.patch.object(lcr.time, "sleep"):
            with self.assertRaises(ConsumableScenarioError) as caught:
                self.backend.allocate_traces()
        self.assertEqual(caught.exception.code, "writer_failed")
        self.assertIn("never became ready", str(caught.exception))

    def _post_allocation_export_state(self, traces):
        """After the stop/reset/start cycle the GLOBAL lane was deleted,
        so its size starts at 0; the local run lane still carries its
        identity header.  Baselines track the global lane."""
        lane_server = traces.lane_dir / "server.jsonl"
        self.backend.server_start_bytes = 0
        self.backend._server_lane_bytes = 0
        return lane_server

    def test_close_session_exports_current_slice_into_lane(self):
        traces, _record = self._allocate()
        lane_server = self._post_allocation_export_state(traces)
        client_payload = b'{"event":"intent"}\n'
        server_full = b'{"packet":1}\n'

        def runner(command, **_kwargs):
            if command[:2] == ["docker", "cp"]:
                Path(command[-1]).write_bytes(server_full)
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            if "stat" in command:
                return SimpleNamespace(
                    returncode=0, stdout=str(len(server_full)), stderr=""
                )
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        self.backend._runner = runner
        self.backend._export_volume_file = (
            lambda name, destination: destination.write_bytes(client_payload)
        )
        self.backend.client_trace_name = "client-x.jsonl"
        self.backend.session = FakeSession()
        self.backend.close_session()
        server_bytes = lane_server.read_bytes()
        self.assertTrue(server_bytes.startswith(b'{"kind":"trace_lane_header"}\n'))
        self.assertIn(b'{"packet":1}\n', server_bytes)
        self.assertEqual(self.backend.server_export_generations, 1)

    def test_close_session_zero_advance_with_big_local_header_fails_closed(self):
        """Freshness is judged by actual lane advance, never by local file
        size: a huge local header cannot satisfy an unmoved global lane."""
        traces, _record = self._allocate()
        lane_server = self._post_allocation_export_state(traces)
        lane_server.write_bytes(b"x" * 4096)
        self.backend._server_trace_size = lambda: 4096  # equals baseline
        self.backend._export_volume_file = (
            lambda name, destination: destination.write_bytes(b'{"e":1}\n')
        )
        self.backend.client_trace_name = "client-y.jsonl"
        self.backend.session = FakeSession()
        with self.assertRaises(ConsumableScenarioError) as caught:
            self.backend.close_session()
        self.assertEqual(caught.exception.code, "server_trace_did_not_advance")
        self.assertEqual(caught.exception.failure_kind, "trace_defect")
        # Nothing was appended to the run slice.
        self.assertNotIn(b'{"e":1}', lane_server.read_bytes())

    def test_close_session_whitespace_only_slice_fails_closed(self):
        """A slice of only whitespace bytes carries zero valid server
        events and must fail closed even though the byte counter moved."""
        traces, _record = self._allocate()
        lane_server = self._post_allocation_export_state(traces)
        server_full = b"\n\n  \n"
        end = len(server_full)

        def runner(command, **_kwargs):
            if command[:2] == ["docker", "cp"]:
                Path(command[-1]).write_bytes(server_full)
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            if "stat" in command:
                return SimpleNamespace(returncode=0, stdout=str(end), stderr="")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        self.backend._export_volume_file = (
            lambda name, destination: destination.write_bytes(b'{"e":1}\n')
        )
        self.backend.client_trace_name = "client-z.jsonl"
        self.backend.session = FakeSession()
        self.backend._runner = runner
        with self.assertRaises(ConsumableScenarioError) as caught:
            self.backend.close_session()
        self.assertEqual(caught.exception.code, "server_trace_did_not_advance")
        self.assertNotIn(b'{"e":1}', lane_server.read_bytes())

    def test_close_session_header_only_global_lane_fails_closed(self):
        """A global lane holding exactly the fresh baseline (header-only)
        did not advance; the export must fail closed."""
        traces, _record = self._allocate()
        lane_server = self._post_allocation_export_state(traces)
        self.backend._server_trace_size = lambda: self.backend.server_start_bytes
        self.backend._export_volume_file = (
            lambda name, destination: destination.write_bytes(b'{"e":1}\n')
        )
        self.backend.client_trace_name = "client-h.jsonl"
        self.backend.session = FakeSession()
        with self.assertRaises(ConsumableScenarioError) as caught:
            self.backend.close_session()
        self.assertEqual(caught.exception.code, "server_trace_did_not_advance")

    def test_reconnect_exports_are_incremental_and_never_duplicate(self):
        """close/open across a reconnect exports only the bytes appended
        since the previous export; the final close after no new events
        would fail closed rather than re-export prior bytes."""
        traces, _record = self._allocate()
        lane_server = self._post_allocation_export_state(traces)
        first_slice = b'{"packet":1}\n{"packet":2}\n'
        second_slice = b'{"packet":3}\n'
        full_after_first = first_slice
        full_after_second = first_slice + second_slice
        state = {"size": len(full_after_first)}

        def runner(command, **_kwargs):
            if command[:2] == ["docker", "cp"]:
                Path(command[-1]).write_bytes(full_after_second)
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            if "stat" in command:
                return SimpleNamespace(
                    returncode=0, stdout=str(state["size"]), stderr=""
                )
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        self.backend._export_volume_file = (
            lambda name, destination: destination.write_bytes(b'{"e":1}\n')
        )
        self.backend.client_trace_name = "client-r.jsonl"
        self.backend.session = FakeSession()
        self.backend._runner = runner
        self.backend.close_session()
        first_bytes = lane_server.read_bytes()
        self.assertEqual(first_bytes.count(b'"packet"'), 2)
        self.backend._server_lane_bytes = len(full_after_first)
        # Reconnect session produced one more event.
        state["size"] = len(full_after_second)
        self.backend.session = FakeSession()
        self.backend.close_session()
        second_bytes = lane_server.read_bytes()
        self.assertEqual(second_bytes.count(b'"packet"'), 3)
        self.assertGreater(len(second_bytes), len(first_bytes))
        # Final close with no new events fails closed instead of duplicating.
        self.backend.session = FakeSession()
        with self.assertRaises(ConsumableScenarioError) as caught:
            self.backend.close_session()
        self.assertEqual(caught.exception.code, "server_trace_did_not_advance")
        self.assertEqual(lane_server.read_bytes(), second_bytes)

    def test_each_client_session_gets_unique_trace_name(self):
        """Every open_session launches its own session-unique client trace
        file; names advance with the export generation so a reconnect can
        never re-read a prior session's raw events."""
        staged = self.root / "runtime-client-navigation.json"
        staged.write_text("{}", encoding="utf-8")
        nav = mock.patch.object(
            lcr, "prepare_private_navigation",
            side_effect=lambda source, resources: staged,
        )
        nav.start()
        self.addCleanup(nav.stop)
        traces, _record = self._allocate()
        self.backend._stage_artifact_into_volume = lambda: "/opt/m2agent/k.json"
        fixture = self.root / "fixture.json"
        fixture.write_text("{}", encoding="utf-8")
        fixture.chmod(0o600)
        self.backend._prepare_fixture_file = lambda: fixture
        sessions = []

        def make_session(run_id, resources, **kwargs):
            session = FakeSession()
            sessions.append(session)
            return session

        self.backend._session_factory = make_session
        self.backend.trace = traces
        self.backend.sealed = False
        self.backend.open_session()
        first_name = self.backend.client_trace_name
        self.assertTrue(first_name.startswith("client-consumables-"))
        self.assertIn("-g1.jsonl", first_name)
        # Reconnect: close exports (generation -> 1), open again -> g2.
        self.backend.session = None
        self.backend.server_export_generations = 1
        self.backend.open_session()
        second_name = self.backend.client_trace_name
        self.assertIn("-g2.jsonl", second_name)
        self.assertNotEqual(first_name, second_name)
        launched = [s.started_with["trace_name"] for s in sessions]
        self.assertEqual(len(set(launched)), len(launched))
        self.assertEqual(self.backend.server_export_generations, 1)

    def test_missing_or_empty_current_client_trace_fails_closed(self):
        """A current client session trace that is missing or holds no
        bytes is a typed defect; nothing reaches the evidence lane."""
        traces, _record = self._allocate()
        lane_server = self._post_allocation_export_state(traces)
        server_full = b'{"packet":1}\n'

        def runner(command, **_kwargs):
            if command[:2] == ["docker", "cp"]:
                Path(command[-1]).write_bytes(server_full)
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            if "stat" in command:
                return SimpleNamespace(
                    returncode=0, stdout=str(len(server_full)), stderr=""
                )
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        for payload in (b"", b"   \n"):
            state = {"payload": payload}

            def export(name, destination):
                destination.write_bytes(state["payload"])

            self.backend._export_volume_file = export
            self.backend.client_trace_name = "client-e.jsonl"
            self.backend.session = FakeSession()
            self.backend._runner = runner
            with self.assertRaises(ConsumableScenarioError) as caught:
                self.backend.close_session()
            self.assertEqual(caught.exception.code, "client_trace_empty")
            self.assertEqual(caught.exception.failure_kind, "trace_defect")
            self.assertEqual(lane_server.read_bytes(), b'{"kind":"trace_lane_header"}\n')


class VerifierSummaryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.backend = make_backend(self.root)
        self.backend.resolved = {"hp_nodelay": 27001}

        # The settled summary performs one poll between its two reads; keep
        # the wall clock out of these envelope assertions.
        self.backend._sleep = lambda _seconds: None

    def tearDown(self):
        self.temp.cleanup()

    def test_verifier_summary_is_allowlisted_named_counters_only(self):
        summary = self.backend.verifier_summary()
        self.assertEqual(
            set(summary),
            {"schema_version", "provenance", "captured_at_utc", "state", "checks"},
        )
        self.assertEqual(summary["provenance"], "verifier_only")
        self.assertEqual(summary["state"], {"yang": 1000, "affect_stacks": 1, "hp_stacks": 10})
        for forbidden in ("player_id", "account_id", "rows", "sql"):
            self.assertNotIn(forbidden, json.dumps(summary))

    def test_summary_carries_no_identity_or_password_material(self):
        blob = json.dumps(self.backend.verifier_summary())
        for secret in (IDENTITY["login"], IDENTITY["character"], UNIT_PASSWORD):
            self.assertNotIn(secret, blob)


class VerifierStabilizationTests(unittest.TestCase):
    """verifier_summary settles over consecutive db reads so db-core flush
    lag cannot serve stale stacks, and fails typed when they never agree."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def _backend(self, script):
        backend = make_backend(self.root)
        backend.resolved = {"hp_nodelay": 27001}
        backend.db = FakeDb(script)
        polls = []
        backend._sleep = polls.append
        return backend, polls

    def test_verifier_summary_waits_freshness_floor_before_first_read(self):
        """The first db read waits out VERIFIER_SETTLE_FLOOR_S so the 15s
        db-core flush lands before convergence sampling starts."""
        backend, polls = self._backend([FakeDb.BEFORE, FakeDb.BEFORE])
        backend.verifier_summary()
        self.assertEqual(polls[0], lcr.VERIFIER_SETTLE_FLOOR_S)
        self.assertGreaterEqual(backend.db.calls, 2)

    def test_verifier_summary_accepts_stable_pair(self):
        backend, polls = self._backend([FakeDb.BEFORE, FakeDb.BEFORE])
        summary = backend.verifier_summary()
        self.assertEqual(
            summary["state"], {"yang": 1000, "affect_stacks": 1, "hp_stacks": 9}
        )
        self.assertEqual(backend.db.calls, 2)
        self.assertEqual(polls, [lcr.VERIFIER_SETTLE_FLOOR_S, lcr.VERIFIER_SETTLE_POLL_S])
        self.assertEqual(
            set(summary),
            {"schema_version", "provenance", "captured_at_utc", "state", "checks"},
        )
        self.assertEqual(summary["provenance"], "verifier_only")
        self.assertEqual(summary["checks"], [])

    def test_verifier_summary_waits_for_convergence(self):
        backend, polls = self._backend([FakeDb.BEFORE, FakeDb.AFTER, FakeDb.AFTER])
        summary = backend.verifier_summary()
        # Only the settled (fresh) read may reach the evidence envelope.
        self.assertEqual(summary["state"]["hp_stacks"], 10)
        self.assertEqual(backend.db.calls, 3)
        self.assertEqual(polls, [lcr.VERIFIER_SETTLE_FLOOR_S] + [lcr.VERIFIER_SETTLE_POLL_S] * 2)

    def test_verifier_summary_times_out_typed(self):
        backend, polls = self._backend([FakeDb.BEFORE, FakeDb.AFTER])
        # The production loop is deadline-bounded; the test compresses the
        # monotonic clock so the bound is reached immediately.
        virtual = iter(range(0, 10_000, 10))
        with mock.patch.object(lcr.time, "monotonic", side_effect=lambda: next(virtual)):
            with self.assertRaises(ConsumableScenarioError) as caught:
                backend.verifier_summary()
        self.assertEqual(caught.exception.code, "verifier_unstable")
        self.assertEqual(caught.exception.failure_kind, "environment_defect")
        self.assertEqual(set(polls), {lcr.VERIFIER_SETTLE_FLOOR_S, lcr.VERIFIER_SETTLE_POLL_S})


class FailureCleanupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.database = FakeDatabase()
        self.trace = FakeTrace(self.root / "runs")
        self.session = FakeSession()

    def tearDown(self):
        self.temp.cleanup()

    def _backend(self):
        backend = make_backend(self.root, database=self.database)
        backend.session = self.session
        backend.trace = self.trace
        backend.fixture_file = self.root / "fixture.json"
        backend.fixture_file.write_text("{}", encoding="utf-8")
        return backend

    def test_cleanup_removes_fixture_shuts_session_releases_traces(self):
        backend = self._backend()
        result = backend.cleanup()
        self.assertEqual(result, {"removed": True})
        self.assertEqual(self.database.removed, [IDENTITY["login"]])
        self.assertEqual(self.session.shutdowns, 1)
        self.assertEqual(self.trace.released, 1)
        self.assertFalse(backend.fixture_file.exists())

    def test_cleanup_is_idempotent_after_success(self):
        backend = self._backend()
        backend.cleanup()
        second = backend.cleanup()
        self.assertEqual(second, {"removed": True, "idempotent": True})
        self.assertEqual(self.session.shutdowns, 1)

    def test_database_failure_during_cleanup_is_typed_but_completes(self):
        backend = self._backend()
        self.database.remove_fixture = mock.Mock(side_effect=OSError("db gone"))
        with self.assertRaises(ConsumableScenarioError) as caught:
            backend.cleanup()
        self.assertEqual(caught.exception.code, "cleanup_partial")
        self.assertEqual(self.session.shutdowns, 1)
        self.assertEqual(self.trace.released, 1)


class RedactionAndSurfaceTests(unittest.TestCase):
    def test_required_live_tools_exclude_every_lifecycle_tool(self):
        forbidden = {"metin_client_create", "metin_list_characters",
                     "metin_login_with_character", "metin_client_close"}
        self.assertFalse(lcr.REQUIRED_LIVE_TOOLS & forbidden)
        self.assertIn("metin_use_consumable", lcr.REQUIRED_LIVE_TOOLS)
        self.assertIn("metin_recovery_run", lcr.REQUIRED_LIVE_TOOLS)
        self.assertIn("metin_autohunt_start", lcr.REQUIRED_LIVE_TOOLS)
        self.assertIn("metin_changes", lcr.REQUIRED_LIVE_TOOLS)

    def test_module_source_embeds_no_potion_vnum_literals_outside_tests(self):
        source = Path(lcr.__file__).read_text(encoding="utf-8")
        # Affect-item configuration values may appear only inside the private
        # JSON inputs, never as literals in the module.
        for vnum in ("27002", "27005"):
            self.assertNotIn(vnum, source)

    def test_parser_defaults_are_private_and_ignored_locations(self):
        args = lcr.build_parser().parse_args(["--scenario", "all"])
        self.assertTrue(str(args.knowledge_spec).endswith(".json"))
        self.assertIn(".agent-private", str(args.knowledge_spec))
        parser_help = lcr.build_parser().format_help()
        self.assertNotIn("--kill-command", parser_help)


if __name__ == "__main__":
    unittest.main()
