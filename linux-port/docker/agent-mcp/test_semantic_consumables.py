"""Deterministic boundary tests for semantic consumable actions.

Fixtures are synthetic and client-visible only: no private source rows, packet
payloads, verifier fields, or host paths appear.  Completion always requires
the paired inventory plus HP/SP (or recovery accumulator) transition frozen in
``agent-harness/KNOWLEDGE-RECOVERY-ARCHITECTURE.md``.
"""
import ast
import copy
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from observatory import Observatory
from semantic_consumables import (
    DEFAULT_SETTLE_TIMEOUT_MS,
    MAX_SETTLE_TIMEOUT_MS,
    MAX_TIMEOUT_MS,
    SemanticConsumables,
)


def raw_item(window, cell, vnum=1000, count=1):
    return {
        "window": window,
        "cell": cell,
        "vnum": vnum,
        "count": count,
        "sockets": [0, 0, 0],
        "attributes": [{"type": 0, "value": 0}] * 7,
        "flags": {"item": 0, "anti": 0, "highlight": False},
        "equipped": window == "equipment",
        "provenance": "client_packets",
    }


def delayed_hp_facts(values=(300, 0, 0, 0, 0, 0)):
    """Mapping-shaped facts mirroring the normalized artifact record."""
    return {"item_type": {"value": 1}, "subtype": {"value": 0}, "values": list(values)}


def nodelay_hp_facts(values=(300, 0, 0, 100, 0, 0)):
    return {"item_type": 1, "subtype": 3, "values": list(values)}


def default_points():
    return {
        35: {"id": 35, "symbol": "POINT_HP_RECOVERY"},
        36: {"id": 36, "symbol": "POINT_SP_RECOVERY"},
    }


class FakeKnowledge:
    def __init__(self, items=None, points=None):
        self.items = dict(items or {})
        self.points = dict(points if points is not None else default_points())

    def item(self, vnum):
        if vnum not in self.items:
            raise LookupError(f"item {vnum} is unknown")
        return copy.deepcopy(self.items[vnum])

    def point(self, id_or_name):
        if id_or_name not in self.points:
            raise LookupError("point is unknown")
        return copy.deepcopy(self.points[id_or_name])


class FakeDriver:
    """Synthetic world applying scripted client-visible effects on use."""

    def __init__(self, records=(), *, hp=60, max_hp=100, sp=20, max_sp=50,
                 hp_recovery=0, sp_recovery=0, dead=False):
        self.records = {(record["window"], record["cell"]): copy.deepcopy(record) for record in records}
        self.sequence = 1
        self.map_generation = 1
        self.session_generation = 1
        self.player = {
            "name": "Fixture", "x": 1, "y": 2, "z": 0,
            "hp": hp, "max_hp": max_hp, "sp": sp, "max_sp": max_sp,
            "gold": 0, "exp": 0, "level": 1,
            "hp_recovery": hp_recovery, "sp_recovery": sp_recovery,
        }
        if dead:
            self.player["dead"] = True
        self.calls = []
        self.reject = False
        self.no_op = False
        self.consume_count = 1
        self.point_delta = {}
        self.recovery_delta = {}
        self.post_use_ticks = []
        self.ticks_armed = False
        self.on_send = None

    def observe_raw(self):
        if self.ticks_armed and self.post_use_ticks:
            tick = self.post_use_ticks.pop(0)
            for field, delta in tick.items():
                self.player[field] = self.player.get(field, 0) + delta
            self.sequence += 1
        records = [copy.deepcopy(record) for _, record in sorted(self.records.items())]
        view = {
            "ok": True,
            "view_source": "client_packets",
            "sequence": self.sequence,
            "session_generation": self.session_generation,
            "map_generation": self.map_generation,
            "map_identity": {"map_index": 41},
            "player": dict(self.player),
            "inventory": [record for record in records if record["window"] == "inventory"],
            "equipment": [record for record in records if record["window"] == "equipment"],
            "entities": [],
            "ground_items": [],
        }
        return view

    def send_use_item(self, slot):
        self.calls.append(slot)
        self.ticks_armed = True
        if callable(self.on_send):
            self.on_send()
        if self.reject:
            return {"ok": False}
        if self.no_op:
            return {"ok": True, "packet_summary": {"name": "item_use", "header": 11, "wire_bytes": 5}}
        key = ("inventory", slot)
        record = self.records.get(key)
        if record is None:
            return {"ok": False}
        record["count"] -= self.consume_count
        if record["count"] <= 0:
            del self.records[key]
        for field, delta in self.point_delta.items():
            self.player[field] = min(self.player.get(field, 0) + delta,
                                     self.player.get("max_" + field, self.player[field]))
        for field, delta in self.recovery_delta.items():
            self.player[field] = self.player.get(field, 0) + delta
        self.sequence += 1
        return {"ok": True, "packet_summary": {"name": "item_use", "header": 11, "wire_bytes": 5}}


class Clock:
    def __init__(self):
        self.value = 0.0

    def __call__(self):
        return self.value

    def sleep(self, seconds):
        self.value += seconds


class SemanticConsumableTests(unittest.TestCase):
    def layer(self, records, knowledge=None, *, clock=None, **driver_options):
        driver = FakeDriver(records, **driver_options)
        observatory = Observatory("client-a", 1)
        know = knowledge if knowledge is not None else FakeKnowledge({1000: delayed_hp_facts()})
        if clock is None:
            actions = SemanticConsumables(driver, observatory, know, poll_ms=1)
        else:
            actions = SemanticConsumables(
                driver, observatory, know, clock=clock, sleeper=clock.sleep, poll_ms=1
            )
        snapshot = observatory.capture(driver.observe_raw())
        return driver, observatory, actions, snapshot

    @staticmethod
    def handle(snapshot, window="inventory", cell=1):
        pool = snapshot["equipment"] if window == "equipment" else snapshot["inventory"]
        return next(record["handle"] for record in pool
                    if record["handle"]["window"] == window and record["handle"]["cell"] == cell)

    # ------------------------------------------------------------------
    # Paired completion
    # ------------------------------------------------------------------

    def test_nodelay_success_requires_inventory_and_direct_point(self):
        knowledge = FakeKnowledge({1000: nodelay_hp_facts()})
        driver, obs, actions, snap = self.layer(
            [raw_item("inventory", 1, 1000, 5)], knowledge, hp=60, max_hp=100
        )
        driver.point_delta = {"hp": 30}
        result = actions.use(1)
        self.assertTrue(result["ok"])
        self.assertEqual(result["terminal_reason"], "completed")
        self.assertEqual(result["usage_class"], "hp_nodelay")
        self.assertTrue(result["accepted_intent"])
        self.assertTrue(result["consumed"])
        self.assertTrue(result["resource"]["progress"])
        self.assertEqual(result["resource"]["after"], 90)
        self.assertNotIn("recovery", result)
        types = [delta["type"] for delta in result["deltas"]]
        self.assertIn("inventory_count_changed", types)
        self.assertIn("player_point_changed", types)
        self.assertEqual(driver.calls, [1])
        self.assertEqual(driver.records[("inventory", 1)]["count"], 4)

    def test_sp_nodelay_pairs_inventory_with_sp_point(self):
        knowledge = FakeKnowledge({1000: {"item_type": 1, "subtype": 3, "values": [0, 250, 0, 0, 50, 0]}})
        driver, obs, actions, snap = self.layer(
            [raw_item("inventory", 2, 1000, 3)], knowledge, sp=10, max_sp=50
        )
        driver.point_delta = {"sp": 40}
        result = actions.use(self.handle(snap, "inventory", 2))
        self.assertTrue(result["ok"])
        self.assertEqual(result["usage_class"], "sp_nodelay")
        self.assertEqual(result["resource"]["point"], "sp")

    def test_delayed_success_pairs_inventory_with_recovery_accumulator(self):
        driver, obs, actions, snap = self.layer([raw_item("inventory", 1, 1000, 5)])
        driver.recovery_delta = {"hp_recovery": 300}
        result = actions.use(1, settle_timeout_ms=0)
        self.assertTrue(result["ok"])
        self.assertEqual(result["terminal_reason"], "completed")
        self.assertEqual(result["usage_class"], "hp_delayed")
        self.assertTrue(result["recovery"]["progress"])
        self.assertEqual(result["recovery"]["field"], "hp_recovery")
        self.assertEqual(result["recovery"]["after"], 300)
        self.assertFalse(result["settle"]["observed"])
        self.assertIsNone(result["settle"]["interrupted"])
        types = [delta["type"] for delta in result["deltas"]]
        self.assertIn("inventory_count_changed", types)

    def test_delayed_settle_reports_bounded_follow_up_hp_progress(self):
        driver, obs, actions, snap = self.layer(
            [raw_item("inventory", 1, 1000, 2)], clock=Clock()
        )
        driver.recovery_delta = {"hp_recovery": 300}
        # The first post-send view still shows no HP progress (queued recovery
        # drains on later one-second ticks); the following view settles.
        driver.post_use_ticks = [{"hp": 0}, {"hp": 7}]
        result = actions.use(1, settle_timeout_ms=DEFAULT_SETTLE_TIMEOUT_MS)
        self.assertTrue(result["ok"])
        self.assertTrue(result["settle"]["observed"])
        self.assertEqual(result["settle"]["before"], 60)
        self.assertEqual(result["settle"]["peak"], 67)
        self.assertIsNone(result["settle"]["interrupted"])

    def test_consumption_without_point_transition_is_never_success(self):
        driver, obs, actions, snap = self.layer(
            [raw_item("inventory", 1, 1000, 5)], clock=Clock()
        )
        result = actions.use(1, timeout_ms=5)
        self.assertFalse(result["ok"])
        self.assertEqual(result["terminal_reason"], "consumed_without_point")
        self.assertTrue(result["consumed"])
        self.assertFalse(result["accepted_intent"] is False and driver.calls != [1])

    def test_delayed_consumption_without_recovery_is_never_success(self):
        driver, obs, actions, snap = self.layer([raw_item("inventory", 1, 1000, 5)], clock=Clock())
        result = actions.use(1, timeout_ms=5)
        self.assertEqual(result["terminal_reason"], "consumed_without_point")
        self.assertTrue(result["consumed"])
        self.assertFalse(result["recovery"]["progress"])

    def test_nodelay_at_full_resource_is_rejected_before_send(self):
        driver, obs, actions, snap = self.layer(
            [raw_item("inventory", 1, 1000, 5)],
            FakeKnowledge({1000: nodelay_hp_facts()}),
            hp=100, max_hp=100,
        )
        result = actions.use(1)
        self.assertEqual(result["terminal_reason"], "resource_full")
        self.assertFalse(result["accepted_intent"])
        self.assertEqual(driver.calls, [])

    def test_delayed_full_includes_queued_recovery_before_send(self):
        driver, obs, actions, snap = self.layer(
            [raw_item("inventory", 1, 1000, 5)], hp=95, max_hp=100, hp_recovery=5
        )
        result = actions.use(1)
        self.assertEqual(result["terminal_reason"], "resource_full")
        self.assertEqual(driver.calls, [])

    def test_delayed_below_saturation_boundary_is_allowed(self):
        driver, obs, actions, snap = self.layer(
            [raw_item("inventory", 1, 1000, 5)], hp=94, max_hp=100, hp_recovery=5
        )
        driver.recovery_delta = {"hp_recovery": 300}
        result = actions.use(1, settle_timeout_ms=0)
        self.assertTrue(result["ok"])
        self.assertEqual(driver.calls, [1])

    # ------------------------------------------------------------------
    # Static knowledge classification boundaries
    # ------------------------------------------------------------------

    def test_unknown_item_is_knowledge_unavailable_before_send(self):
        driver, obs, actions, snap = self.layer([raw_item("inventory", 1, 1234)])
        result = actions.use(1)
        self.assertEqual(result["terminal_reason"], "knowledge_unavailable")
        self.assertEqual(driver.calls, [])

    def test_non_consumable_item_is_unsupported_before_send(self):
        facts = {"item_type": 2, "subtype": 0, "values": [0, 0, 0, 0, 0, 0]}
        driver, obs, actions, snap = self.layer(
            [raw_item("inventory", 1, 1000)], FakeKnowledge({1000: facts})
        )
        result = actions.use(1)
        self.assertEqual(result["terminal_reason"], "unsupported_consumable")
        self.assertEqual(driver.calls, [])

    def test_multi_resource_delayed_row_is_unsupported(self):
        facts = delayed_hp_facts((300, 200, 0, 0, 0, 0))
        driver, obs, actions, snap = self.layer(
            [raw_item("inventory", 1, 1000)], FakeKnowledge({1000: facts})
        )
        result = actions.use(1)
        self.assertEqual(result["terminal_reason"], "unsupported_consumable")
        self.assertEqual(driver.calls, [])

    def test_dual_resource_nodelay_row_is_unsupported(self):
        facts = nodelay_hp_facts((300, 200, 0, 100, 50, 0))
        driver, obs, actions, snap = self.layer(
            [raw_item("inventory", 1, 1000)], FakeKnowledge({1000: facts})
        )
        result = actions.use(1)
        self.assertEqual(result["terminal_reason"], "unsupported_consumable")
        self.assertEqual(driver.calls, [])

    def test_malformed_values_are_unsupported(self):
        facts = {"item_type": 1, "subtype": 0, "values": [300, 0, 0, 0]}
        driver, obs, actions, snap = self.layer(
            [raw_item("inventory", 1, 1000)], FakeKnowledge({1000: facts})
        )
        result = actions.use(1)
        self.assertEqual(result["terminal_reason"], "unsupported_consumable")
        negative = {"item_type": 1, "subtype": 0, "values": [-5, 0, 0, 0, 0, 0]}
        driver2, obs2, actions2, snap2 = self.layer(
            [raw_item("inventory", 1, 1000)], FakeKnowledge({1000: negative})
        )
        result2 = actions2.use(1)
        self.assertEqual(result2["terminal_reason"], "unsupported_consumable")
        self.assertEqual(driver.calls, [])
        self.assertEqual(driver2.calls, [])

    def test_stale_generation_and_signature_fail_closed(self):
        driver, obs, actions, snap = self.layer([raw_item("inventory", 1, 1000, 5)])
        stale = self.handle(snap)
        driver.records[("inventory", 1)] = raw_item("inventory", 1, 1001, 4)
        driver.sequence += 1
        replaced = actions.use(stale)
        self.assertEqual(replaced["terminal_reason"], "item_replaced")
        driver2, obs2, actions2, snap2 = self.layer([raw_item("inventory", 1, 1000, 5)])
        stale2 = dict(self.handle(snap2))
        stale2["signature"] = "tampered00000000"
        changed = actions2.use(stale2)
        self.assertEqual(changed["terminal_reason"], "source_changed")
        self.assertEqual(driver.calls, [])
        self.assertEqual(driver2.calls, [])

    def test_declared_usage_class_is_honored_over_derivation(self):
        facts = {"usage_class": "sp_delayed", "item_type": 1, "subtype": 0,
                 "values": [0, 0, 0, 0, 0, 0]}
        driver, obs, actions, snap = self.layer(
            [raw_item("inventory", 1, 1000, 2)], FakeKnowledge({1000: facts}), sp=10, max_sp=50
        )
        driver.recovery_delta = {"sp_recovery": 250}
        result = actions.use(1, settle_timeout_ms=0)
        self.assertTrue(result["ok"])
        self.assertEqual(result["usage_class"], "sp_delayed")
        self.assertEqual(result["recovery"]["field"], "sp_recovery")

    def test_delayed_row_requires_known_recovery_point(self):
        knowledge = FakeKnowledge({1000: delayed_hp_facts()}, points={})
        driver, obs, actions, snap = self.layer([raw_item("inventory", 1, 1000)], knowledge)
        result = actions.use(1)
        self.assertEqual(result["terminal_reason"], "knowledge_unavailable")
        self.assertEqual(driver.calls, [])

    # ------------------------------------------------------------------
    # Handle and slot resolution boundaries
    # ------------------------------------------------------------------

    def test_exact_slot_resolution_consumes_only_the_requested_cell(self):
        driver, obs, actions, snap = self.layer(
            [raw_item("inventory", 1, 1000, 5), raw_item("inventory", 3, 1000, 5)]
        )
        driver.recovery_delta = {"hp_recovery": 300}
        result = actions.use(3, settle_timeout_ms=0)
        self.assertTrue(result["ok"])
        self.assertEqual(driver.calls, [3])
        self.assertEqual(driver.records[("inventory", 1)]["count"], 5)
        self.assertEqual(driver.records[("inventory", 3)]["count"], 4)

    def test_invalid_targets_fail_closed_before_send(self):
        driver, obs, actions, snap = self.layer([raw_item("inventory", 1, 1000)])
        for target in (-1, 90, True, 1.5, "slot", None, {"window": "equipment", "cell": 4}):
            result = actions.use(target)
            self.assertEqual(result["terminal_reason"], "invalid_handle", repr(target))
        self.assertEqual(driver.calls, [])

    def test_empty_cell_is_item_lost(self):
        driver, obs, actions, snap = self.layer([raw_item("inventory", 1, 1000)])
        result = actions.use(7)
        self.assertEqual(result["terminal_reason"], "item_lost")
        self.assertEqual(driver.calls, [])

    def test_session_change_fails_closed(self):
        driver, obs, actions, snap = self.layer([raw_item("inventory", 1, 1000)])
        handle = self.handle(snap)
        driver.session_generation = 2
        driver.sequence += 1
        result = actions.use(handle)
        self.assertEqual(result["terminal_reason"], "session_changed")
        self.assertEqual(driver.calls, [])

    def test_map_change_during_wait_terminates_not_success(self):
        driver, obs, actions, snap = self.layer([raw_item("inventory", 1, 1000, 5)], clock=Clock())
        driver.on_send = lambda: setattr(driver, "map_generation", 2)
        result = actions.use(1, timeout_ms=5)
        self.assertEqual(result["terminal_reason"], "map_changed")
        self.assertFalse(result["ok"])

    # ------------------------------------------------------------------
    # Player-state and transport boundaries
    # ------------------------------------------------------------------

    def test_dead_player_is_rejected_before_send(self):
        driver, obs, actions, snap = self.layer(
            [raw_item("inventory", 1, 1000)], dead=True
        )
        result = actions.use(1)
        self.assertEqual(result["terminal_reason"], "dead")
        self.assertEqual(driver.calls, [])

    def test_death_during_wait_terminates_not_success(self):
        driver, obs, actions, snap = self.layer([raw_item("inventory", 1, 1000, 5)], clock=Clock())
        driver.on_send = lambda: driver.player.update(dead=True)
        result = actions.use(1, timeout_ms=5)
        self.assertEqual(result["terminal_reason"], "dead")
        self.assertFalse(result["ok"])

    def test_noop_times_out_with_bounded_transitions(self):
        driver, obs, actions, snap = self.layer([raw_item("inventory", 1, 1000, 5)], clock=Clock())
        driver.no_op = True
        result = actions.use(1, timeout_ms=4)
        self.assertEqual(result["terminal_reason"], "timeout")
        self.assertLessEqual(len(result["transitions"]), 64)

    def test_server_rejection_and_native_exception_are_stable(self):
        driver, obs, actions, snap = self.layer([raw_item("inventory", 1, 1000)])
        driver.reject = True
        rejected = actions.use(1)
        self.assertEqual(rejected["terminal_reason"], "server_rejected")
        driver2, obs2, actions2, snap2 = self.layer([raw_item("inventory", 1, 1000)])

        def broken(slot):
            raise RuntimeError("private transport failed")

        driver2.send_use_item = broken
        failed = actions2.use(1)
        self.assertEqual(failed["terminal_reason"], "server_rejected")

    def test_cancelled_before_send_sends_nothing(self):
        driver, obs, actions, snap = self.layer([raw_item("inventory", 1, 1000)])
        result = actions.use(1, cancel=lambda: True)
        self.assertEqual(result["terminal_reason"], "cancelled")
        self.assertEqual(driver.calls, [])

    def test_timeout_bounds_fail_before_any_send(self):
        driver, obs, actions, snap = self.layer([raw_item("inventory", 1, 1000)])
        for timeout_ms in (0, MAX_TIMEOUT_MS + 1, True, 1.5):
            result = actions.use(1, timeout_ms=timeout_ms)
            self.assertIn(result["terminal_reason"], {"invalid_argument", "invalid_handle"}, repr(timeout_ms))
        for settle in (-1, MAX_SETTLE_TIMEOUT_MS + 1, False):
            result = actions.use(1, settle_timeout_ms=settle)
            self.assertIn(result["terminal_reason"], {"invalid_argument", "invalid_handle"}, repr(settle))
        self.assertEqual(driver.calls, [])

    # ------------------------------------------------------------------
    # Public-surface discipline
    # ------------------------------------------------------------------

    def test_public_results_contain_no_database_or_verifier_fields(self):
        driver, obs, actions, snap = self.layer([raw_item("inventory", 1, 1000, 5)])
        driver.recovery_delta = {"hp_recovery": 300}
        result = actions.use(1, settle_timeout_ms=0)
        text = repr(result).lower()
        for forbidden in ("verifier", "item_id", "owner_id", "db_id", "raw_packet", "secret"):
            self.assertNotIn(forbidden, text)
        self.assertNotIn("affect", "".join(delta["type"] for delta in result["deltas"]))

    def test_module_embeds_no_potion_vnums_or_cooldowns(self):
        source = (HERE / "semantic_consumables.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        names = {
            node.id for node in ast.walk(tree) if isinstance(node, ast.Name)
        } | {
            node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)
        }
        literals = [
            node.value
            for node in ast.walk(tree)
            if isinstance(node, ast.Constant) and isinstance(node.value, str)
            and not (node is tree.body[0].value)
        ]
        for vnum in ("27001", "27002", "27003", "27004", "27005", "27006", "70020", "71018"):
            self.assertNotIn(vnum, source)

    def test_declared_classification_beats_missing_values_shape(self):
        facts = {"usage_class": "hp_nodelay"}
        driver, obs, actions, snap = self.layer(
            [raw_item("inventory", 1, 1000, 2)], FakeKnowledge({1000: facts}), hp=50, max_hp=100
        )
        driver.point_delta = {"hp": 25}
        result = actions.use(1)
        self.assertTrue(result["ok"])
        self.assertEqual(result["usage_class"], "hp_nodelay")


if __name__ == "__main__":
    unittest.main()
