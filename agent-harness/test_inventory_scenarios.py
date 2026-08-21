"""Deterministic coverage for the eleven-case inventory scenario runner."""

from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path

from evidence import REQUIRED_FILES
from inventory_scenarios import (
    CallbackInventoryBackend,
    FULL_PROFILE,
    InventoryScenarioError,
    InventoryScenarioRunner,
    NORMAL_PROFILE,
    SCENARIO_IDS,
    fixture_specs_for,
)


def item(window, cell, vnum, count=1, *, generation=1, sockets=None, attributes=None):
    return {
        "handle": {
            "window": window,
            "cell": cell,
            "generation": generation,
            "first_seen_revision": 1,
            "view_revision": 1,
            "session_generation": 1,
            "signature": f"sig-{window}-{cell}-{generation}-{vnum}",
        },
        "vnum": vnum,
        "count": count,
        "sockets": list(sockets or [0, 0, 0]),
        "attributes": list(attributes or []),
        "flags": {"item": 0, "anti": 0, "highlight": False},
        "equipped": window == "equipment",
        "provenance": "client_packets",
    }


class FakeBackend:
    def __init__(self, scenario_id, *, defect=None):
        self.scenario_id = scenario_id
        self.defect = defect
        self.session_generation = 0
        self.revision = 0
        self.opened = False
        self.cleaned = False
        self.profile = None
        self.inventory = {}
        self.equipment = {}

    def setup(self, profile):
        self.profile = profile
        self.inventory = {
            0: item("inventory", 0, 27001, 10),
            1: item("inventory", 1, 27001, 5),
            2: item("inventory", 2, 27002, 5),
            20: item("inventory", 20, 10),
            30: item("inventory", 30, 27003),
            31: item("inventory", 31, 27003),
            40: item(
                "inventory",
                40,
                300,
                sockets=[11, -2, 3],
                attributes=[{"type": 1, "value": 5}, {"type": 2, "value": -6}],
            ),
        }
        self.equipment = {}
        if self.scenario_id != "inventory_equip":
            self.inventory.pop(20)
            self.equipment[4] = item("equipment", 4, 10)
        if profile == FULL_PROFILE:
            filler = {}
            for cell in range(90):
                filler[cell] = self.inventory.get(cell, item("inventory", cell, 27003))
            self.inventory = filler
        return {"profile": profile, "inventory_records": len(self.inventory)}

    def open_session(self):
        self.session_generation += 1
        self.opened = True
        return {"session_generation": self.session_generation}

    def close_session(self):
        self.opened = False
        return {"closed": True}

    def snapshot(self):
        self.revision += 1
        records = []
        for cell, record in sorted(self.inventory.items()):
            value = copy.deepcopy(record)
            value["handle"]["view_revision"] = self.revision
            value["handle"]["session_generation"] = self.session_generation
            records.append(value)
        equipment = []
        for cell, record in sorted(self.equipment.items()):
            value = copy.deepcopy(record)
            value["handle"]["view_revision"] = self.revision
            value["handle"]["session_generation"] = self.session_generation
            equipment.append(value)
        return {
            "schema_version": 1,
            "client_instance_id": "m2c-test",
            "session_generation": self.session_generation,
            "view_revision": self.revision,
            "map_generation": 0,
            "captured_at_utc": "2026-08-21T12:00:00Z",
            "monotonic_ms": self.revision,
            "source": "client_packets",
            "map_identity": {},
            "player": {},
            "inventory": records,
            "equipment": equipment,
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

    def item_action(self, operation, **arguments):
        handle = arguments["handle"]
        source_window = handle["window"]
        source_cell = handle["cell"]
        source_table = self.inventory if source_window == "inventory" else self.equipment
        source = source_table.get(source_cell)
        if source is None:
            return self.result(False, "item_lost", accepted=False)
        if self.defect == "server_rejects_move" and operation == "move":
            return self.result(False, "server_rejected", accepted=True)
        if operation == "move":
            destination = arguments["destination"]
            moved = source_table.pop(source_cell)
            moved["handle"] = {
                **moved["handle"],
                "window": destination["window"],
                "cell": destination["cell"],
            }
            target = self.inventory if destination["window"] == "inventory" else self.equipment
            target[destination["cell"]] = moved
            if self.scenario_id == "inventory_identical_ambiguity":
                return self.result(False, "ambiguous_item_identity", accepted=True)
            return self.result(True, "completed", accepted=True)
        if operation == "equip":
            slot = arguments["slot"]
            moved = self.inventory.pop(source_cell)
            moved["handle"] = {**moved["handle"], "window": "equipment", "cell": slot}
            moved["equipped"] = True
            self.equipment[slot] = moved
            return self.result(True, "completed", accepted=True)
        if operation == "unequip":
            if len(self.inventory) == 90:
                return self.result(False, "inventory_full", accepted=False)
            destination = arguments.get("destination_cell")
            if destination is None:
                destination = next(cell for cell in range(90) if cell not in self.inventory)
            moved = self.equipment.pop(source_cell)
            moved["handle"] = {**moved["handle"], "window": "inventory", "cell": destination}
            moved["equipped"] = False
            self.inventory[destination] = moved
            return self.result(True, "completed", accepted=True)
        if operation == "split":
            destination = arguments["destination"]["cell"]
            quantity = arguments["quantity"]
            source["count"] -= quantity
            created = copy.deepcopy(source)
            created["count"] = quantity
            created["handle"] = {**created["handle"], "cell": destination}
            self.inventory[destination] = created
            return self.result(True, "completed", accepted=True)
        if operation == "merge":
            destination = arguments["destination"]["cell"]
            target = self.inventory[destination]
            if source["vnum"] != target["vnum"]:
                return self.result(False, "incompatible_stack", accepted=False)
            target["count"] += source["count"]
            self.inventory.pop(source_cell)
            return self.result(True, "completed", accepted=True)
        raise AssertionError(operation)

    @staticmethod
    def result(ok, reason, *, accepted):
        return {
            "schema_version": 1,
            "action_id": f"action-{reason}",
            "ok": ok,
            "terminal_reason": reason,
            "accepted_intent": accepted,
            "packet_summaries": [{"name": "item_move"}] if accepted else [],
            "deltas": [],
        }

    def verifier_snapshot(self):
        return {"provenance": "verifier_only", "state": {"item_count": len(self.inventory) + len(self.equipment)}}

    def client_trace_summary(self):
        return {"status": "healthy", "events": self.revision}

    def server_trace_summary(self):
        return {"status": "healthy", "events": self.revision}

    def cleanup(self):
        self.cleaned = True
        return {"removed": True}


class InventoryScenarioRunnerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.backends = {}

    def tearDown(self):
        self.temp.cleanup()

    def runner(self, *, defect=None):
        def factory(scenario_id):
            backend = FakeBackend(scenario_id, defect=defect)
            self.backends[scenario_id] = backend
            return backend

        return InventoryScenarioRunner(
            backend_factory=factory,
            evidence_root=self.root,
            namespace={"login": "m2l0123456789", "character": "M2L0123456789"},
        )

    def test_scenario_id_contract_is_exact_and_stable(self):
        self.assertEqual(len(SCENARIO_IDS), 11)
        self.assertEqual(len(set(SCENARIO_IDS)), len(SCENARIO_IDS))
        self.assertEqual(SCENARIO_IDS[0], "inventory_snapshot_completeness")
        self.assertEqual(SCENARIO_IDS[-1], "inventory_session_persistence")

    def test_all_scenarios_pass_and_write_complete_immutable_bundles(self):
        result = self.runner().run_all()
        self.assertEqual(result["passed"], 11)
        self.assertEqual(result["failed"], 0)
        self.assertEqual(result["total"], 11)
        for entry in result["results"]:
            run_dir = Path(entry["bundle"])
            self.assertEqual(set(path.name for path in run_dir.iterdir()), set(REQUIRED_FILES))
            final = json.loads((run_dir / "result.json").read_text(encoding="utf-8"))
            self.assertTrue(final["success"])
            self.assertEqual((run_dir / "result.json").stat().st_mode & 0o777, 0o444)

    def test_every_scenario_uses_its_declared_fixture_profile(self):
        self.runner().run_all()
        for scenario_id, backend in self.backends.items():
            expected = FULL_PROFILE if scenario_id == "inventory_full" else NORMAL_PROFILE
            self.assertEqual(backend.profile, expected)
            self.assertTrue(backend.cleaned)

    def test_move_defect_fails_mechanically_and_preserves_bundle(self):
        result = self.runner(defect="server_rejects_move").run_one("inventory_move")
        self.assertFalse(result["success"])
        self.assertEqual(result["failure"]["kind"], "implementation_defect")
        run_dir = Path(result["bundle"])
        self.assertEqual(set(path.name for path in run_dir.iterdir()), set(REQUIRED_FILES))
        assertions = json.loads((run_dir / "assertions.json").read_text(encoding="utf-8"))
        self.assertGreater(assertions["failed"], 0)

    def test_fixture_specs_keep_stack_actions_natural_and_attributes_separate(self):
        split_specs = fixture_specs_for("inventory_split_stack")
        split_source = next(spec for spec in split_specs if spec["window"] == "inventory" and spec["cell"] == 0)
        attribute_probe = next(spec for spec in split_specs if spec["window"] == "inventory" and spec["cell"] == 40)
        self.assertNotIn("attributes", split_source)
        self.assertEqual(attribute_probe["vnum"], 10)
        self.assertEqual(attribute_probe["sockets"], [11, 0, 3])
        equip_specs = fixture_specs_for("inventory_equip")
        self.assertIn(
            {"window": "inventory", "cell": 20, "vnum": 10, "count": 1},
            equip_specs,
        )
        self.assertFalse(any(spec["window"] == "equipment" for spec in equip_specs))

    def test_callback_backend_forwards_every_operation_without_alternate_logic(self):
        calls = []

        def record(name, value):
            calls.append((name, value))
            return {"name": name}

        backend = CallbackInventoryBackend(
            setup_call=lambda profile: record("setup", profile),
            open_call=lambda: record("open", None),
            close_call=lambda: record("close", None),
            snapshot_call=lambda: record("snapshot", None),
            action_call=lambda **kwargs: record("action", kwargs),
            verifier_call=lambda: record("verifier", None),
            client_trace_call=lambda: record("client_trace", None),
            server_trace_call=lambda: record("server_trace", None),
            cleanup_call=lambda: record("cleanup", None),
        )
        self.assertEqual(backend.setup(NORMAL_PROFILE)["name"], "setup")
        backend.open_session()
        backend.snapshot()
        backend.item_action("move", handle={})
        backend.verifier_snapshot()
        backend.client_trace_summary()
        backend.server_trace_summary()
        backend.close_session()
        backend.cleanup()
        self.assertEqual([name for name, _ in calls], [
            "setup", "open", "snapshot", "action", "verifier",
            "client_trace", "server_trace", "close", "cleanup",
        ])

    def test_unknown_scenario_is_rejected_before_backend_creation(self):
        with self.assertRaises(InventoryScenarioError) as caught:
            self.runner().run_one("inventory_everything")
        self.assertEqual(caught.exception.code, "scenario_unknown")


if __name__ == "__main__":
    unittest.main()
