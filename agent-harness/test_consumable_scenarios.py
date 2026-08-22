#!/usr/bin/env python3
"""Fully synthetic coverage for the seventeen-case consumable Lab runner.

No live backend, network, or fixture credentials are touched.  The fake
backend models only client-visible canonical snapshots, semantic action
evidence, and verifier-plane snapshots with the exact shapes the runner
consumes, so every case and every failure layer is exercised
deterministically.
"""

from __future__ import annotations

import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path

# Guarded bootstrap so both `python3 -m unittest agent-harness/test_*.py`
# (repo root) and discovery from inside agent-harness can import siblings.
TEST_DIR = Path(__file__).resolve().parent
if str(TEST_DIR) not in sys.path:
    sys.path.insert(0, str(TEST_DIR))

from evidence import REQUIRED_FILES  # noqa: E402
import consumable_scenarios  # noqa: E402
from consumable_scenarios import (  # noqa: E402
    CASE_HANDLERS,
    DEATH_PROFILE,
    DELAYED_PROFILE,
    FULL_PROFILE,
    NORMAL_PROFILE,
    SCENARIO_IDS,
    ConsumableScenarioError,
    ConsumableScenarioRunner,
    _sanitize_verifier_summary,
    _typed_environment_code,
    _typed_error_detail,
    fixture_specs_for,
    profile_for,
)

#: Persistent affect wire key for death/map/reconnect cases: types 500..599
#: survive ClearAffect per char_affect.cpp, so death preservation is real.
PERSISTENT_AFFECT_KEY = (510, 2)
#: Scenario ids whose administrative setup seeds exactly one affect row.
_AFFECTED_CASES = frozenset(
    {
        "affect_add_remove",
        "affect_expiry",
        "affect_death",
        "affect_map_preserve",
        "affect_reconnect_reset",
    }
)

AFFECT_ROW = {
    "type": 1,
    "apply_on": 2,
    "apply_value": 100,
    "flag": 0,
    "duration": 30,
    "sp_cost": 0,
}
AFFECT_KEY = (1, 2)

#: Exact engine-granted world-entry row: input_login.cpp
#: ReviveInvisible(5) adds this type-215 affect to every character, so
#: client-visible collections always carry it beside any seeded fixture
#: row and resolution must target the declared key, not a row count.
REVIVE_INVISIBLE_ROW = {
    "type": 215,
    "apply_on": 0,
    "apply_value": 0,
    "flag": 28,
    "duration": 5,
    "sp_cost": 0,
    "generation": 1,
}

USAGE_BY_VNUM = {27001: "hp_nodelay", 27004: "sp_nodelay", 27002: "hp_delayed", 27005: "sp_delayed"}


def item(window, cell, vnum, count=1):
    return {
        "handle": {
            "window": window,
            "cell": cell,
            "generation": 1,
            "first_seen_revision": 1,
            "view_revision": 1,
            "session_generation": 1,
            # Signature binds the stack count: any consumption changes it,
            # so a handle captured before a use can never pass for the
            # post-consumption slot (mirrors real Observatory lineages).
            "signature": f"sig-{window}-{cell}-1-{vnum}-{count}",
        },
        "vnum": vnum,
        "count": count,
        "sockets": [0, 0, 0],
        "attributes": [],
        "flags": {"item": 0, "anti": 0, "highlight": False},
        "equipped": window != "inventory",
    }


def affect_row(**overrides):
    return {**AFFECT_ROW, **overrides}


class FakeBackend:
    """Deterministic in-memory backend matching the ConsumableBackend protocol."""

    def __init__(self, scenario_id, *, defect=None):
        self.scenario_id = scenario_id
        self.defect = defect
        self.session_generation = 0
        # Real Observatory session_generation is per client process; a
        # reconnect launches a NEW container whose snapshots still report
        # generation 1.  Identity change is the cross-resume observable.
        self.instance_seq = 0
        self.revision = 0
        self.map_generation = 7
        self.opened = False
        self.cleaned = False
        self.profile = None
        self.traces = None
        self.knowledge_loaded = False
        self.hp_recovery = 0
        self.sp_recovery = 0
        # Exact-data affect fixture: administrative setup seeds one affect
        # row per affect case.  Ordinary bad affects (poison/fire/stun/slow)
        # drive add_remove + expiry; a persistent type 500..599 row drives
        # death/map/reconnect (ClearAffect keeps 500<=type<600).
        self.affect_active = False
        self.declared_affect: dict | None = None
        self.affect_elapsed = 0
        # Degraded observation envelope defect: the next N snapshot reads
        # return exactly {"schema_version": 1} -- the shape the live
        # map_preserve bundle (consumables-live-20260822T102145Z) recorded
        # from metin_state right after world entry.
        self.degraded_reads_left = 0
        if defect == "degraded_envelope":
            self.degraded_reads_left = 2
        self.affect_duration = AFFECT_ROW["duration"]
        self.affect_key = AFFECT_KEY
        self.affect_persistent = scenario_id in {
            "affect_death",
            "affect_map_preserve",
            "affect_reconnect_reset",
        }
        if self.affect_persistent:
            self.affect_key = PERSISTENT_AFFECT_KEY
        self.inventory: dict[int, dict] = {}
        self.verifier_state = {
            "yang": 1000,
            "hp_stacks": 10,
            "sp_stacks": 10,
            "hp_delayed_stacks": 5,
            "sp_delayed_stacks": 5,
            "affect_stacks": 0,
            "hp": 300,
            "max_hp": 770,
            "sp": 80,
            "max_sp": 300,
            "dead": False,
        }
        if scenario_id == "hp_full_reject":
            self.verifier_state["hp"] = self.verifier_state["max_hp"]
        if scenario_id == "sp_full_reject":
            self.verifier_state["sp"] = self.verifier_state["max_sp"]
        if scenario_id == "reserve_floor":
            self.verifier_state["hp"] = 50
        # The backend resolves each semantic class to an exact item
        # privately through its configured knowledge (CAI-TB-008); the
        # mapping below is backend-private and never enters evidence.
        class_vnum = {
            "hp_nodelay": 27001,
            "sp_nodelay": 27004,
            "hp_delayed": 27002,
            "sp_delayed": 27005,
        }
        affect_class_vnum = {"grant_affect": 27006, "dispel_affect": 27007}
        for spec in fixture_specs_for(scenario_id):
            vnum = spec.get("vnum") or class_vnum.get(
                spec.get("usage_class"), affect_class_vnum.get(spec.get("affect_class"))
            )
            self.inventory[spec["cell"]] = item(
                spec["window"], spec["cell"], vnum, spec["count"]
            )
        if profile_for(scenario_id) == FULL_PROFILE:
            filler = {cell: item("inventory", cell, 27003) for cell in range(90)}
            filler.update(self.inventory)
            self.inventory = filler
        if scenario_id in _AFFECTED_CASES:
            # Administrative setup seeds exactly one affect row before the
            # player phase; the client observes it on world entry.  Ordinary
            # bad affects carry a short bounded duration so natural expiry is
            # reachable; persistent rows outlive the case.
            self.affect_active = True
            if not self.affect_persistent:
                self.affect_duration = 6
            self.verifier_state["affect_stacks"] += 1
            self.declared_affect = {
                "type": self.affect_key[0],
                "apply_on": self.affect_key[1],
                "duration": self.affect_duration,
            }

    # -- Lab lifecycle -----------------------------------------------------

    def setup(self, profile):
        self.profile = profile
        summary = {"profile": profile, "inventory_records": len(self.inventory)}
        if self.declared_affect is not None:
            summary["seeded_affect"] = dict(self.declared_affect)
        return summary

    def allocate_traces(self):
        if self.defect == "trace_lane_not_ready":
            raise ConsumableScenarioError(
                "lane_not_fresh",
                "client lane already holds content",
                failure_kind="trace_defect",
            )
        self.traces = {"lanes": ["client", "server"], "fresh": True}
        return dict(self.traces)

    def open_session(self):
        self.session_generation += 1
        self.instance_seq += 1
        self.opened = True
        if self.session_generation > 1:
            # New session/world lifecycle resets the client-visible
            # collection; the authoritative persistent row survives and the
            # LoadAffect path re-sends it on world entry.
            if not self.affect_persistent:
                self.affect_active = False
                self.verifier_state["affect_stacks"] = max(
                    0, self.verifier_state["affect_stacks"]
                )
            self.affect_duration = AFFECT_ROW["duration"] if self.affect_persistent else 6
            # The re-sent row restarts its natural tick budget.
            self.affect_elapsed = 0
        return {"session_generation": self.session_generation}

    def close_session(self):
        self.opened = False
        return {"closed": True}

    def snapshot(self):
        if self.degraded_reads_left > 0:
            # Exact degraded envelope the live map_preserve bundle recorded:
            # no domains, no cursor -- only the schema version.
            self.degraded_reads_left -= 1
            return {"schema_version": 1}
        self.revision += 1
        records = []
        for cell, record in sorted(self.inventory.items()):
            value = copy.deepcopy(record)
            value["handle"]["view_revision"] = self.revision
            value["handle"]["session_generation"] = self.session_generation
            records.append(value)
        player = {
            "x": 957300 + self.map_generation * 5000,
            "y": 255200,
            "hp": self.verifier_state["hp"],
            "max_hp": self.verifier_state["max_hp"],
            "sp": self.verifier_state["sp"],
            "max_sp": self.verifier_state["max_sp"],
            "hp_recovery": self.hp_recovery,
            "sp_recovery": self.sp_recovery,
            "gold": self.verifier_state["yang"],
            "dead": self.verifier_state["dead"],
        }
        snapshot = {
            "schema_version": 1,
            "client_instance_id": f"m2c-test-{self.instance_seq}",
            "session_generation": self.session_generation,
            "view_revision": self.revision,
            "map_generation": self.map_generation,
            "captured_at_utc": "2026-08-21T12:00:00Z",
            "monotonic_ms": self.revision,
            "source": "client_packets",
            "map_identity": {},
            "player": player,
            "inventory": records,
            "equipment": [],
            "ground_items": [],
            "entities": [],
            "domain_provenance": {
                name: "client_packets"
                for name in (
                    "map_identity",
                    "player",
                    "inventory",
                    "equipment",
                    "ground_items",
                    "entities",
                )
            },
        }
        # Every world-entry collection also carries the engine-granted
        # revive-invisible noise row beside any seeded fixture row.
        affects = [dict(REVIVE_INVISIBLE_ROW)]
        if self.affect_active:
            row = affect_row(duration=self.affect_duration)
            row["type"], row["apply_on"] = self.affect_key
            row["handle"] = {
                "type": self.affect_key[0],
                "apply_on": self.affect_key[1],
                "generation": 1,
                "first_seen_revision": 1,
                "view_revision": self.revision,
                "session_generation": self.session_generation,
            }
            affects.append(row)
        snapshot["affects"] = affects
        return snapshot

    # -- knowledge and semantic actions --------------------------------------

    def load_static_knowledge(self):
        if self.defect == "knowledge_unavailable":
            return {
                "status": "unavailable",
                "reason": "fingerprint_mismatch",
                "fingerprint_matched": False,
                "digest": "",
            }
        self.knowledge_loaded = True
        return {
            "status": "loaded",
            "fingerprint_matched": True,
            "digest": "ab" * 32,
            "source": "explicit_server_configuration",
        }

    def use_consumable(self, *, handle=None, slot=None, timeout=3.0):
        cell = handle.get("cell") if isinstance(handle, dict) else slot
        source = self.inventory.get(cell)
        if source is None:
            return self.result(False, "item_lost", accepted=False)
        if isinstance(handle, dict) and handle.get("signature") != source["handle"]["signature"]:
            return self.result(False, "item_replaced", accepted=False)
        vnum = source["vnum"]
        usage_class = USAGE_BY_VNUM.get(vnum)
        if usage_class is None:
            return self._affect_use(vnum, cell, source)
        resource = usage_class[:2]
        maximum = self.verifier_state[f"max_{resource}"]
        if usage_class.endswith("delayed"):
            # Exact full-resource precheck: the queued accumulator counts
            # toward the maximum, so a saturated resource rejects pre-send.
            if self.verifier_state[resource] + getattr(
                self, f"{resource}_recovery"
            ) >= maximum:
                return self.result(False, "resource_full", accepted=False)
        elif self.verifier_state[resource] >= maximum:
            return self.result(False, "resource_full", accepted=False)
        source["count"] -= 1
        if source["count"] <= 0:
            self.inventory.pop(cell)
        else:
            # Consumption advances the slot's visible lineage: the count is
            # bound into the signature, so pre-use handles become stale.
            source["handle"]["signature"] = (
                f"sig-inventory-{cell}-1-{source['vnum']}-{source['count']}"
            )
        if self.defect == "silent_success":
            # Implementation defect fixture: stack consumed, no client-visible
            # point transition, yet the action claims completion.
            return self.result(True, "completed", accepted=True)
        counter = {
            "hp_nodelay": ("hp", "hp_stacks"),
            "sp_nodelay": ("sp", "sp_stacks"),
            "hp_delayed": ("hp", "hp_delayed_stacks"),
            "sp_delayed": ("sp", "sp_delayed_stacks"),
        }[usage_class]
        before = self.verifier_state[resource]
        settle = None
        if usage_class in ("hp_nodelay", "sp_nodelay"):
            self.verifier_state[resource] = min(before + 50, maximum)
        else:
            # Exact single-use cooldown semantics: each accepted use queues
            # one recovery unit capped at the remaining deficit, and the
            # bounded settle observes part of that queue applying before
            # the action returns (preserved runs: hp 200->250->300).
            queued = getattr(self, f"{resource}_recovery")
            queued = min(queued + 300, maximum - before)
            drained = min(queued, 50)
            setattr(self, f"{resource}_recovery", queued - drained)
            self.verifier_state[resource] = before + drained
            settle = {
                "point": resource,
                "before": before,
                "peak": self.verifier_state[resource],
                "observed": True,
                "interrupted": None,
                "elapsed_ms": 900,
            }
        self.verifier_state[counter[1]] -= 1
        result = self.result(True, "completed", accepted=True, usage_class=usage_class)
        if settle is not None:
            result["settle"] = settle
        return result

    def _affect_use(self, vnum, cell, source):
        # The sole USE_CLEAR consumable: one normal use removes the seeded
        # ordinary bad affect and its authoritative row.  Persistent rows
        # (500<=type<600) are not clearable; the use is rejected.
        if self.affect_persistent or not self.affect_active:
            return self.result(False, "no_clearable_affect", accepted=False)
        source["count"] -= 1
        if source["count"] <= 0:
            self.inventory.pop(cell)
        self.affect_active = False
        self.verifier_state["affect_stacks"] -= 1
        return self.result(True, "completed", accepted=True, usage_class="clear_affect")

    def recovery_run(self, *, owner, timeout):
        if self.defect == "recovery_crash":
            raise RuntimeError("executor exploded")
        uses = 0
        transitions = []
        reserve_floor = self.scenario_id == "reserve_floor"
        # Deterministic semantic preference: delayed HP potion first
        # (mirrors DEFAULT_HP_PREFERENCE), nodelay second.
        counters = {27002: "hp_delayed_stacks", 27001: "hp_stacks"}
        while self.verifier_state["hp"] < self.verifier_state["max_hp"]:
            candidate = next(
                (
                    cell
                    for vnum in (27002, 27001)
                    for cell in sorted(self.inventory)
                    if self.inventory[cell]["vnum"] == vnum
                ),
                None,
            )
            if candidate is None:
                break
            if reserve_floor:
                # The floor equals the whole fixture: recovery stops before
                # consuming the protected stack and reports the typed reason.
                return self.result(
                    True,
                    "reserve_floor",
                    accepted=True,
                    uses=uses,
                    transitions=transitions,
                    lease_owner=owner,
                    packet_summaries=[],
                )
            source = self.inventory[candidate]
            source["count"] -= 1
            if source["count"] <= 0:
                self.inventory.pop(candidate)
            self.verifier_state["hp"] = min(
                self.verifier_state["hp"] + 150, self.verifier_state["max_hp"]
            )
            self.verifier_state[counters[source["vnum"]]] -= 1
            uses += 1
            transitions.append({"revision_before": self.revision, "revision_after": self.revision})
        if uses == 0:
            return self.result(
                True,
                "no_suitable_item",
                accepted=True,
                uses=0,
                transitions=[],
                packet_summaries=[],
                lease_owner=owner,
            )
        return self.result(
            True,
            "resources_restored",
            accepted=True,
            uses=uses,
            transitions=transitions,
            lease_owner=owner,
            packet_summaries=[],
        )

    def autohunt_cycle(self, *, owner, timeout):
        recovery = self.recovery_run(owner=owner, timeout=timeout)
        reason = recovery.get("terminal_reason")
        return {
            **recovery,
            "terminal_reason": "resources_restored"
            if reason in ("resources_restored", "reserve_floor", "no_suitable_item")
            else reason,
            "nested_recovery": True,
            "lease_owner": owner,
            "competing_controller": False,
        }

    def revive(self, *, owner, timeout):
        self.verifier_state["dead"] = False
        return self.result(True, "completed", accepted=True)

    def wait_ticks(self, ticks):
        for _ in range(ticks):
            if self.affect_active and not self.verifier_state.get("dead"):
                # Wire reality (live bundle consumables-affect_expiry-
                # 1bc586780d1d421b): the client-visible duration holds at
                # the seeded value -- one AffectAdd packet, no per-tick
                # refresh -- until natural ticks remove the row entirely.
                # Death is packet-driven on the client-visible collection;
                # no remove arrives while dead, so the clock freezes.
                self.affect_elapsed += 1
                if self.affect_elapsed >= self.affect_duration:
                    self.affect_active = False
                    self.verifier_state["affect_stacks"] -= 1
        return {"ticks": ticks}

    def kill_player(self):
        """Death fixture: mark dead without touching the affect collection."""
        self.verifier_state["dead"] = True
        return {"dead": True}


    def warp(self, destination):
        self.map_generation += 1
        return {"destination": destination, "map_generation": self.map_generation}

    # -- verifier plane and traces -------------------------------------------

    def verifier_summary(self):
        # Allowlisted summary only: named counters, no rows, no identifiers.
        return {
            "schema_version": 1,
            "provenance": "verifier_only",
            "captured_at_utc": "2026-08-21T12:00:01Z",
            "state": dict(self.verifier_state),
        }

    def client_trace_summary(self):
        return {"status": "healthy", "events": self.revision}

    def server_trace_summary(self):
        return {"status": "healthy", "events": self.revision}

    def cleanup(self):
        self.cleaned = True
        if self.defect == "cleanup_fails":
            raise RuntimeError("fixture removal failed")
        return {"removed": True}

    @staticmethod
    def result(ok, reason, *, accepted, usage_class="?", packets=None, **extra):
        summaries = packets if packets is not None else ([] if not accepted else [{"name": "use_item"}])
        return {
            "schema_version": 1,
            "action_id": f"action-{reason}",
            "ok": ok,
            "terminal_reason": reason,
            "accepted_intent": accepted,
            "usage_class": usage_class,
            "packet_summaries": summaries,
            "deltas": [],
            **extra,
        }


DEATH_KILL_DEFECT = object()


class RunnerHarness(unittest.TestCase):
    """Shared harness: one runner over per-scenario FakeBackend instances."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.backends = {}

    def tearDown(self):
        self.temp.cleanup()

    def runner(self, defects=None):
        defects = defects or {}

        def factory(scenario_id):
            backend = FakeBackend(scenario_id, defect=defects.get(scenario_id))
            self.backends[scenario_id] = backend
            return backend

        return ConsumableScenarioRunner(
            backend_factory=factory,
            evidence_root=self.root,
            namespace={"login": "m2l0123456789", "character": "M2L0123456789"},
        )

    def only_bundle(self) -> Path:
        children = [child for child in self.root.iterdir() if child.is_dir()]
        self.assertEqual(len(children), 1, msg=[str(child) for child in children])
        return children[0]

    def scenario_bundle(self, scenario_id: str) -> Path:
        """The exactly-one bundle directory run_one created for scenario_id;
        per-scenario lookups stay meaningful when one harness root serves
        several sequential runs."""
        matches = list(self.root.glob(f"consumables-{scenario_id}-*"))
        self.assertEqual(len(matches), 1, msg=[str(child) for child in matches])
        return matches[0]

    def read_json(self, bundle: Path, name: str):
        return json.loads((bundle / name).read_text(encoding="utf-8"))

    def run_ok(self, scenario_id, defects=None) -> Path:
        summary = self.runner(defects).run_one(scenario_id)
        self.assertTrue(summary["success"], msg=summary.get("failure"))
        self.assertIn("run_handle", summary)
        return self.only_bundle()

    def assert_player_kinds(self, bundle: Path, *kinds):
        assertions = self.read_json(bundle, "assertions.json")
        present = {row["kind"] for row in assertions["player_assertions"]}
        missing = [kind for kind in kinds if kind not in present]
        self.assertEqual(missing, [], msg=f"missing {missing} in {sorted(present)}")


class ContractTests(RunnerHarness):
    def test_scenario_ids_are_exactly_the_seventeen_frozen_cases(self):
        expected = (
            "knowledge_generation_load",
            "hp_delayed_use",
            "sp_delayed_use",
            "hp_full_reject",
            "sp_full_reject",
            "stale_consumable_handle",
            "nodelay_reuse_boundary",
            "delayed_recovery_boundary",
            "reserve_floor",
            "out_of_consumables",
            "affect_add_remove",
            "affect_expiry",
            "affect_death",
            "affect_map_preserve",
            "affect_reconnect_reset",
            "autohunt_recovery",
            "consumable_restart_persistence",
        )
        self.assertEqual(SCENARIO_IDS, expected)
        self.assertEqual(set(CASE_HANDLERS), set(SCENARIO_IDS))
        self.assertEqual(len(SCENARIO_IDS), 17)

    def test_profiles_are_declared_per_case(self):
        delayed = {
            "hp_delayed_use",
            "sp_delayed_use",
            "delayed_recovery_boundary",
            "reserve_floor",
            "autohunt_recovery",
        }
        full = {"hp_full_reject", "sp_full_reject"}
        for scenario_id in SCENARIO_IDS:
            if scenario_id in full:
                self.assertEqual(profile_for(scenario_id), FULL_PROFILE)
            elif scenario_id == "affect_death":
                self.assertEqual(profile_for(scenario_id), DEATH_PROFILE)
            elif scenario_id in delayed:
                self.assertEqual(profile_for(scenario_id), DELAYED_PROFILE)
            else:
                self.assertEqual(profile_for(scenario_id), NORMAL_PROFILE)

    def test_fixture_specs_stay_natural_and_case_specific(self):
        self.assertEqual(fixture_specs_for("out_of_consumables"), [])
        reserve = fixture_specs_for("reserve_floor")
        self.assertEqual([spec["count"] for spec in reserve], [1])
        add_remove = fixture_specs_for("affect_add_remove")
        self.assertEqual(
            [spec["affect_class"] for spec in add_remove if "affect_class" in spec],
            ["clear_affect"],
        )
        expiry = fixture_specs_for("affect_expiry")
        self.assertNotIn("clear_affect", [spec.get("affect_class") for spec in expiry])

    def test_unknown_scenario_is_rejected_before_backend_creation(self):
        created = []
        with self.assertRaises(ConsumableScenarioError) as caught:
            ConsumableScenarioRunner(
                backend_factory=lambda scenario_id: created.append(scenario_id),
                evidence_root=self.root,
                namespace={"login": "m2l0123456789", "character": "M2L0123456789"},
            ).run_one("consumable_everything")
        self.assertEqual(caught.exception.code, "scenario_unknown")
        self.assertEqual(created, [])


class HappyPathTests(RunnerHarness):
    def test_all_seventeen_cases_pass_with_complete_immutable_bundles(self):
        summary = self.runner().run_all()
        failures = [
            entry for entry in summary["results"] if not entry["success"]
        ]
        self.assertEqual(failures, [], msg=json.dumps(failures, indent=1))
        self.assertEqual((summary["passed"], summary["failed"], summary["total"]), (17, 0, 17))
        for entry, bundle in zip(
            summary["results"], sorted(child for child in self.root.iterdir() if child.is_dir())
        ):
            self.assertEqual(entry["run_handle"], f"consumable-run:{entry['run_id']}")
            self.assertEqual(
                sorted(path.name for path in bundle.iterdir()), sorted(REQUIRED_FILES)
            )
            final = self.read_json(bundle, "result.json")
            self.assertTrue(final["success"])
            self.assertTrue(final["player_evidence_valid"])
            self.assertEqual((bundle / "result.json").stat().st_mode & 0o777, 0o444)
            manifest = self.read_json(bundle, "manifest.json")
            self.assertEqual(manifest["live_claim_status"], "not_yet_run")
            self.assertEqual(manifest["graphical_dimension"], "not_exercised")

    def test_six_phases_entered_in_order_and_setup_sealed_once(self):
        self.run_ok("hp_delayed_use")
        bundle = self.only_bundle()
        result = self.read_json(bundle, "result.json")
        phases = [row["phase"] for row in result["phases"]]
        setup = self.read_json(bundle, "setup.json")
        # setup.json freezes the sealed setup generation; result.json carries
        # the complete six-phase path.
        self.assertEqual(
            [row["phase"] for row in setup["phases_entered"]],
            [
                "administrative_setup",
                "player_session_start",
                "player_actions",
            ],
        )
        self.assertEqual(
            phases,
            [
                "administrative_setup",
                "player_session_start",
                "player_actions",
                "player_session_close",
                "verifier_checks",
                "cleanup",
            ],
        )
        self.assertEqual(setup["setup_generation"], 1)
        self.assertTrue(result["player_evidence_valid"])

    def test_player_assertions_and_verifier_checks_are_stored_separately(self):
        self.run_ok("knowledge_generation_load")
        assertions = self.read_json(self.only_bundle(), "assertions.json")
        self.assertGreater(len(assertions["player_assertions"]), 0)
        self.assertGreater(len(assertions["verifier_checks"]), 0)
        player_kinds = {row["kind"] for row in assertions["player_assertions"]}
        verifier_kinds = {row["kind"] for row in assertions["verifier_checks"]}
        self.assertNotIn("verifier_conserved", player_kinds)
        self.assertNotIn("verifier_field_equal", player_kinds)
        self.assertIn("verifier_conserved", verifier_kinds)
        before = self.read_json(self.only_bundle(), "verifier-before.json")
        after = self.read_json(self.only_bundle(), "verifier-after.json")
        self.assertEqual(before["provenance"], "verifier_only")
        self.assertEqual(after["provenance"], "verifier_only")

    def test_traces_allocated_in_setup_phase_with_summaries_recorded(self):
        self.run_ok("affect_add_remove")
        backend = self.backends["affect_add_remove"]
        self.assertIsNotNone(backend.traces)
        client = self.read_json(self.only_bundle(), "client-trace-summary.json")
        server = self.read_json(self.only_bundle(), "server-trace-summary.json")
        self.assertEqual(client["status"], "healthy")
        self.assertEqual(server["status"], "healthy")

    def test_action_log_is_bounded_jsonl_with_schema_version(self):
        self.run_ok("nodelay_reuse_boundary")
        actions = [
            json.loads(line)
            for line in (self.only_bundle() / "actions.jsonl")
            .read_text(encoding="utf-8")
            .splitlines()
            if line.strip()
        ]
        self.assertGreaterEqual(len(actions), 2)
        self.assertLessEqual(len(actions), 64)
        self.assertTrue(all(row.get("schema_version") == 1 for row in actions))


class CaseSemanticsTests(RunnerHarness):
    def test_knowledge_generation_load_pairs_load_and_consumption(self):
        bundle = self.run_ok("knowledge_generation_load")
        self.assert_player_kinds(
            bundle, "static_knowledge_loaded", "knowledge_class_resolved", "action_terminal_reason"
        )
        self.assertTrue(self.backends["knowledge_generation_load"].knowledge_loaded)
        self.assertEqual(self.backends["knowledge_generation_load"].verifier_state["hp_stacks"], 9)

    def test_hp_delayed_use_reports_settle_evidence(self):
        bundle = self.run_ok("hp_delayed_use")
        self.assert_player_kinds(bundle, "action_terminal_reason", "delayed_settle_reported")
        self.assertEqual(self.backends["hp_delayed_use"].verifier_state["hp_delayed_stacks"], 4)

    def test_sp_delayed_use_reports_settle_evidence(self):
        bundle = self.run_ok("sp_delayed_use")
        self.assert_player_kinds(bundle, "action_terminal_reason", "delayed_settle_reported")
        self.assertEqual(self.backends["sp_delayed_use"].verifier_state["sp_delayed_stacks"], 4)

    def test_hp_full_reject_never_consumes_or_sends(self):
        bundle = self.run_ok("hp_full_reject")
        self.assert_player_kinds(bundle, "pre_send_rejection", "resources_unchanged")
        self.assertEqual(self.backends["hp_full_reject"].verifier_state["hp_stacks"], 10)

    def test_sp_full_reject_never_consumes_or_sends(self):
        bundle = self.run_ok("sp_full_reject")
        self.assert_player_kinds(bundle, "pre_send_rejection", "resources_unchanged")
        self.assertEqual(self.backends["sp_full_reject"].verifier_state["sp_stacks"], 10)

    def test_stale_consumable_handle_second_use_fails_closed(self):
        bundle = self.run_ok("stale_consumable_handle")
        self.assert_player_kinds(bundle, "stale_consumable_rejected")
        self.assertEqual(
            self.backends["stale_consumable_handle"].verifier_state["hp_stacks"], 9
        )

    def test_nodelay_reuse_boundary_uses_two_instant_units_exactly(self):
        bundle = self.run_ok("nodelay_reuse_boundary")
        reasons = [
            row
            for row in self.read_json(bundle, "assertions.json")["player_assertions"]
            if row["kind"] == "action_terminal_reason"
        ]
        # Exactly two completed client-visible uses, no drain action.
        self.assertEqual(len(reasons), 2)
        self.assertTrue(all(row["passed"] for row in reasons))
        backend = self.backends["nodelay_reuse_boundary"]
        self.assertEqual(backend.verifier_state["hp_stacks"], 8)

    def test_delayed_recovery_boundary_completes_two_settled_single_uses(self):
        bundle = self.run_ok("delayed_recovery_boundary")
        assertions = self.read_json(bundle, "assertions.json")["player_assertions"]
        settles = [
            row
            for row in assertions
            if row["kind"] == "delayed_settle_reported"
        ]
        # Two successful single-uses each carry the exact preserved settle
        # payload with a real observed transition -- never a renamed marker.
        self.assertEqual(len(settles), 2)
        self.assertTrue(all(row["passed"] for row in settles))
        for row in settles:
            self.assertIn("observed': True", row["detail"])
            self.assertNotIn("reported", row["detail"])
        # The saturated third attempt is rejected before send -- and it must
        # be resource_full, not a stale_handle artifact: the handler resolves
        # the third target from a fresh snapshot because the second
        # consumption advanced the slot's generation and count.
        rejections = [
            row
            for row in assertions
            if row["kind"] == "pre_send_rejection" and "resource_full" in row["detail"]
        ]
        self.assertEqual(len(rejections), 1)
        self.assertTrue(rejections[0]["passed"])
        backend = self.backends["delayed_recovery_boundary"]
        self.assertEqual(backend.verifier_state["hp_delayed_stacks"], 3)

    def test_reserve_floor_stops_before_protected_stacks(self):
        bundle = self.run_ok("reserve_floor")
        self.assert_player_kinds(
            bundle, "recovery_terminal_reason", "recovery_counters_bounded", "inventory_unchanged"
        )
        backend = self.backends["reserve_floor"]
        self.assertEqual(backend.verifier_state["hp_stacks"], 10)
        self.assertEqual(len(backend.inventory), 1)

    def test_affect_add_remove_lifecycle(self):
        bundle = self.run_ok("affect_add_remove")
        # Setup-seeded bad affect is visible before play and removed by the
        # normal USE_CLEAR use; the one-item clear stack leaves the visible
        # inventory; verifier net zero.
        self.assert_player_kinds(
            bundle, "affect_added_visible", "affect_removed_visible", "clear_stack_consumed"
        )
        backend = self.backends["affect_add_remove"]
        self.assertEqual(backend.verifier_state["affect_stacks"], 0)
        self.assertNotIn(6, backend.inventory)

    def test_affect_expiry_holds_visible_duration_then_expires(self):
        bundle = self.run_ok("affect_expiry")
        # Wire reality: the client-visible duration holds at the seeded
        # value until natural ticks remove the row -- an intermediate
        # decreased value never appears and is never required.
        self.assert_player_kinds(
            bundle, "affect_added_visible", "affect_duration_bounded", "affect_removed_visible"
        )
        assertions = self.read_json(bundle, "assertions.json")["player_assertions"]
        bounded = next(row for row in assertions if row["kind"] == "affect_duration_bounded")
        self.assertTrue(bounded["passed"])
        self.assertIn("unobservable", bounded["detail"])
        self.assertEqual(self.backends["affect_expiry"].verifier_state["affect_stacks"], 0)

    def test_affect_death_preserves_collection_then_revives(self):
        bundle = self.run_ok("affect_death")
        self.assert_player_kinds(
            bundle,
            "affects_preserved_through_death",
            "player_dead_observed",
            "action_terminal_reason",
        )
        self.assertEqual(self.backends["affect_death"].verifier_state["affect_stacks"], 1)

    def test_affect_map_preserve_keeps_collection_across_warp(self):
        bundle = self.run_ok("affect_map_preserve")
        self.assert_player_kinds(
            bundle,
            "player_position_displaced",
            "affects_preserved_across_warp",
            "affect_present_with_remaining_duration",
            "session_instance_unchanged",
        )
        self.assertEqual(
            self.backends["affect_map_preserve"].verifier_state["affect_stacks"], 1
        )

    def test_degraded_envelope_reads_are_retried_not_fixture_failures(self):
        # The live map_preserve bundle recorded metin_state serving exactly
        # {"schema_version": 1} right after world entry; the case must
        # re-read bounded instead of failing the fixture, and the bundle
        # keeps the real degraded first read as evidence.
        bundle = self.run_ok(
            "affect_map_preserve", {"affect_map_preserve": "degraded_envelope"}
        )
        before = self.read_json(bundle, "player-before.json")
        self.assertEqual(before, {"schema_version": 1})
        self.assert_player_kinds(bundle, "affects_preserved_across_warp")

    def test_affect_reconnect_resyncs_persistent_row_in_new_session(self):
        bundle = self.run_ok("affect_reconnect_reset")
        # The authoritative persistent row survives; the new session's
        # LoadAffect path re-sends it, so the fresh snapshot shows the same
        # wire key under a CHANGED client instance and restarted handle.
        self.assert_player_kinds(
            bundle, "session_instance_advanced", "affect_reobserved_in_new_session"
        )
        self.assertEqual(
            self.backends["affect_reconnect_reset"].verifier_state["affect_stacks"], 1
        )

    def test_autohunt_recovery_runs_nested_under_one_lease(self):
        bundle = self.run_ok("autohunt_recovery")
        self.assert_player_kinds(
            bundle, "nested_recovery_single_lease", "recovery_counters_bounded"
        )

    def test_consumable_restart_persistence_survives_new_session(self):
        bundle = self.run_ok("consumable_restart_persistence")
        self.assert_player_kinds(bundle, "restart_persistence")
        self.assert_player_kinds(bundle, "session_instance_advanced")
        self.assertEqual(
            self.backends["consumable_restart_persistence"].verifier_state["hp_stacks"], 9
        )


class DeclaredAffectResolutionTests(RunnerHarness):
    """The declared wire key resolves from the setup manifest's
    ``seeded_affect`` against the engine-granted revive-invisible noise
    row; removing the seeded row still fails typed."""

    def test_every_affect_case_resolves_seed_beside_revive_noise(self):
        for scenario_id in sorted(_AFFECTED_CASES):
            with self.subTest(scenario_id=scenario_id):
                summary = self.runner().run_one(scenario_id)
                self.assertTrue(summary["success"], msg=summary.get("failure"))
                # One harness root serves every subTest (setUp runs once per
                # method), so address each run's own bundle instead of
                # assuming a sole directory.
                bundle = self.scenario_bundle(scenario_id)
                manifest = self.read_json(bundle, "manifest.json")
                seeded = manifest["setup"]["seeded_affect"]
                self.assertEqual(
                    seeded["type"],
                    self.backends[scenario_id].affect_key[0],
                )
                # The declared (type, apply_on) pair resolves in this run's
                # own first client-visible snapshot beside the engine-granted
                # revive-invisible noise row -- never by row count.
                before = self.read_json(bundle, "player-before.json")
                visible = [
                    (row["type"], row.get("apply_on")) for row in before["affects"]
                ]
                self.assertIn(
                    (
                        REVIVE_INVISIBLE_ROW["type"],
                        REVIVE_INVISIBLE_ROW["apply_on"],
                    ),
                    visible,
                )
                self.assertIn((seeded["type"], seeded["apply_on"]), visible)

    def test_missing_seed_row_fails_typed_against_revive_noise(self):
        class SeedlessSnapshotBackend(FakeBackend):
            """Declares the seed administratively but never shows it."""

            def snapshot(self):
                snap = super().snapshot()
                snap["affects"] = [
                    row
                    for row in snap.get("affects", [])
                    if row.get("type") == REVIVE_INVISIBLE_ROW["type"]
                ]
                return snap

        backend = SeedlessSnapshotBackend("affect_add_remove")
        summary = ConsumableScenarioRunner(
            backend_factory=lambda scenario_id: backend,
            evidence_root=self.root,
            namespace={"login": "m2l0123456789", "character": "M2L0123456789"},
        ).run_one("affect_add_remove")
        self.assertFalse(summary["success"])
        failure = summary["failure"]
        self.assertEqual(failure["kind"], "fixture_defect")
        # Bounded typed detail carries the code plus the exception class
        # name only; message text never enters evidence (CAI-TB-012).
        self.assertIn("affect_setup_missing", failure["detail"])
        self.assertIn("ConsumableScenarioError", failure["detail"])
        # The adversarial condition lives in the failed run's bundle: the
        # first snapshot held only the revive-invisible noise row while the
        # manifest still declared the administrative seed.
        bundle = self.only_bundle()
        before = self.read_json(bundle, "player-before.json")
        self.assertEqual(
            [row["type"] for row in before["affects"]],
            [REVIVE_INVISIBLE_ROW["type"]],
        )
        manifest = self.read_json(bundle, "manifest.json")
        self.assertEqual(manifest["setup"]["seeded_affect"]["type"], AFFECT_KEY[0])


class FailurePathTests(RunnerHarness):
    def _run_failed(self, scenario_id, defects):
        summary = self.runner(defects).run_one(scenario_id)
        self.assertFalse(summary["success"])
        self.assertIsNotNone(summary["failure"])
        return self.only_bundle(), summary

    def test_failed_player_transition_preserves_bundle_and_classification(self):
        bundle, summary = self._run_failed(
            "hp_delayed_use", {"hp_delayed_use": "silent_success"}
        )
        self.assertIn("player:", summary["failure"]["detail"])
        self.assertIn("settle=None", summary["failure"]["detail"])
        self.assertEqual(sorted(path.name for path in bundle.iterdir()), sorted(REQUIRED_FILES))
        final = self.read_json(bundle, "result.json")
        self.assertFalse(final["success"])
        self.assertTrue(final["player_evidence_valid"])
        assertions = self.read_json(bundle, "assertions.json")
        self.assertGreater(assertions["failed"], 0)
        detail = assertions["runner_failure"]
        self.assertIn("player:", detail)

    def test_failed_verifier_acceptance_fails_run_without_leaking_into_player_plane(self):
        class LyingVerifierBackend(FakeBackend):
            def __init__(self, scenario_id):
                super().__init__(scenario_id)
                self.snapshots_taken = 0

            def verifier_summary(self):
                payload = super().verifier_summary()
                self.snapshots_taken += 1
                if self.snapshots_taken >= 2:
                    payload["state"]["hp_delayed_stacks"] = 99
                return payload

        holder = {}

        def factory(scenario_id):
            backend = LyingVerifierBackend(scenario_id)
            holder[scenario_id] = backend
            return backend

        summary = ConsumableScenarioRunner(
            backend_factory=factory,
            evidence_root=self.root,
            namespace={"login": "m2l0123456789", "character": "M2L0123456789"},
        ).run_one("hp_delayed_use")
        self.backends.update(holder)
        self.assertFalse(summary["success"])
        self.assertEqual(summary["failure"]["kind"], "implementation_defect")
        assertions = self.read_json(self.only_bundle(), "assertions.json")
        failed_verifier = [row for row in assertions["verifier_checks"] if not row["passed"]]
        self.assertEqual(len(failed_verifier), 1)
        detail = assertions["runner_failure"]
        self.assertIn("verifier:", detail)
        self.assertNotIn("player:", detail)

    def test_missing_trace_lane_is_trace_defect(self):
        _, summary = self._run_failed(
            "affect_expiry", {"affect_expiry": "trace_lane_not_ready"}
        )
        self.assertEqual(summary["failure"]["kind"], "trace_defect")
        self.assertIn("lane_not_fresh", summary["failure"]["detail"])

    def test_unexpected_backend_error_is_environment_defect(self):
        _, summary = self._run_failed(
            "autohunt_recovery", {"autohunt_recovery": "recovery_crash"}
        )
        self.assertEqual(summary["failure"]["kind"], "environment_defect")

    def test_cleanup_failure_records_environment_defect_after_cleanup_ran(self):
        bundle, summary = self._run_failed(
            "stale_consumable_handle", {"stale_consumable_handle": "cleanup_fails"}
        )
        self.assertIn("cleanup_failed", summary["failure"]["detail"])
        self.assertIn("environment_runtime_failure", summary["failure"]["detail"])
        self.assertEqual(summary["failure"]["kind"], "environment_defect")
        self.assertTrue(self.backends["stale_consumable_handle"].cleaned)
        self.assertTrue(self.read_json(bundle, "result.json")["failure"])

    def test_knowledge_mismatch_is_typed_unavailable_never_fallback(self):
        bundle, summary = self._run_failed(
            "knowledge_generation_load", {"knowledge_generation_load": "knowledge_unavailable"}
        )
        self.assertEqual(summary["failure"]["kind"], "implementation_defect")
        self.assertIn("fingerprint_matched=False", summary["failure"]["detail"])
        manifest = self.read_json(bundle, "manifest.json")
        self.assertEqual(manifest["live_claim_status"], "not_yet_run")


class LeakageTests(RunnerHarness):
    def test_no_privileged_material_enters_any_artifact(self):
        summary = self.runner().run_one("autohunt_recovery")
        bundle = self.only_bundle()
        forbidden = ("[redacted:", "password", "sql", "raw_packet", "verifier_telemetry")
        for artifact in sorted(bundle.iterdir()):
            text = artifact.read_text(encoding="utf-8").lower()
            for marker in forbidden:
                self.assertNotIn(marker, text, msg=f"{artifact.name}: {marker}")
        after = self.read_json(bundle, "verifier-after.json")
        self.assertIn("hp_stacks", after["state"])
        self.assertIn("hp_delayed_stacks", after["state"])

    def test_verifier_fields_absent_from_player_snapshots(self):
        self.run_ok("reserve_floor")
        bundle = self.only_bundle()
        for name in ("player-before.json", "player-after.json"):
            snapshot = self.read_json(bundle, name)
            self.assertIsNone(snapshot.get("state"))
            self.assertIsNone(snapshot.get("verifier_state"))
            self.assertEqual(snapshot["source"], "client_packets")

    def test_every_case_handler_is_table_registered(self):
        for scenario_id in SCENARIO_IDS:
            self.assertIn(scenario_id, CASE_HANDLERS)


class BoundaryAdversarialTests(RunnerHarness):
    """Adversarial coverage for CAI-TB-008/009/010/012."""

    POTION_VNUMS = (27001, 27002, 27004, 27005, 27006, 27007, 27003)

    def _artifact_texts(self, bundle: Path) -> dict[str, str]:
        return {
            artifact.name: artifact.read_text(encoding="utf-8")
            for artifact in sorted(bundle.iterdir())
        }

    def test_no_potion_or_affect_vnums_in_runner_vocabulary(self):
        # The runner module itself must not embed potion/affect vnums.
        source = Path(consumable_scenarios.__file__).read_text(encoding="utf-8")
        for vnum in self.POTION_VNUMS:
            self.assertNotIn(str(vnum), source, msg=f"runner embeds vnum {vnum}")

    def test_fixture_specs_carry_semantic_classes_only(self):
        for scenario_id in SCENARIO_IDS:
            for spec in fixture_specs_for(scenario_id):
                self.assertNotIn("vnum", spec, msg=f"{scenario_id}: {spec}")
                self.assertTrue(
                    "usage_class" in spec or "affect_class" in spec,
                    msg=f"{scenario_id}: {spec} lacks a semantic class",
                )

    def test_raw_verifier_shaped_input_is_rejected_fail_closed(self):
        raw_snapshot = {
            "schema_version": 1,
            "provenance": "verifier_only",
            "rows": [
                {"item_id": 424242, "owner_id": 17, "account_id": 3, "char_id": 9},
            ],
            "state": {"player_id": 5},
        }
        for payload in (
            raw_snapshot,
            {"state": {"item_id": 1}},
            {"state": {"host_path": "/var/lib/mysql"}},
            {"raw_rows": []},
            "not-an-object",
        ):
            with self.assertRaises(ConsumableScenarioError) as caught:
                _sanitize_verifier_summary(payload)
            self.assertIn(
                caught.exception.code,
                {"verifier_summary_invalid", "verifier_summary_leak"},
            )

    def test_allowlisted_verifier_summary_passes_sanitizer(self):
        clean = {
            "schema_version": 1,
            "provenance": "verifier_only",
            "captured_at_utc": "2026-08-21T12:00:01Z",
            "state": {"hp_stacks": 9, "yang": 1000},
        }
        self.assertEqual(_sanitize_verifier_summary(clean), clean)

    def test_unexpected_errors_map_to_typed_codes_without_message_text(self):
        class HostileError(RuntimeError):
            def __str__(self):
                return "/secret/host/path password=hunter2 SELECT * FROM player"

        error = HostileError("boom")
        code = _typed_environment_code(error)
        detail = _typed_error_detail(error)
        self.assertEqual(code, "environment_runtime_failure")
        self.assertEqual(detail, "HostileError")
        self.assertNotIn("password", detail)
        self.assertNotIn("/", detail)

    def test_results_and_manifests_expose_logical_handles_not_paths(self):
        summary = self.runner().run_one("affect_add_remove")
        self.assertTrue(summary["success"], msg=summary.get("failure"))
        self.assertNotIn("bundle", summary)
        self.assertTrue(summary["run_handle"].startswith("consumable-run:"))
        for name, text in self._artifact_texts(self.only_bundle()).items():
            self.assertNotIn(str(self.root), text, msg=f"{name} leaks the host root")
            self.assertNotIn("/tmp/", text, msg=f"{name} leaks a filesystem path")

    def test_manifest_carries_hashed_correlation_not_login_or_character(self):
        self.run_ok("reserve_floor")
        manifest = self.read_json(self.only_bundle(), "manifest.json")
        setup = self.read_json(self.only_bundle(), "setup.json")
        result = self.read_json(self.only_bundle(), "result.json")
        for artifact in (manifest, setup, result):
            blob = json.dumps(artifact)
            self.assertNotIn("m2l0123456789", blob)
            self.assertNotIn("M2L0123456789", blob)
        self.assertEqual(manifest["fixture_correlation"], self.runner().correlation)
        self.assertRegex(manifest["fixture_correlation"], r"^[0-9a-f]{16}$")

if __name__ == "__main__":
    unittest.main()
