import copy
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from observatory import Observatory
from semantic_items import SemanticItemActions


def raw_item(window, cell, vnum=1000, count=1, sockets=None, attributes=None):
    return {
        "window": window,
        "cell": cell,
        "vnum": vnum,
        "count": count,
        "sockets": list(sockets or [0, 0, 0]),
        "attributes": list(attributes or [{"type": 0, "value": 0}] * 7),
        "flags": {"item": 0, "anti": 0, "highlight": False},
        "equipped": window == "equipment",
        "provenance": "client_packets",
    }


class FakeDriver:
    def __init__(self, records):
        self.records = {(record["window"], record["cell"]): copy.deepcopy(record) for record in records}
        self.sequence = 1
        self.map_generation = 1
        self.session_generation = 1
        self.calls = []
        self.reject = False
        self.no_op = False
        self.ambiguous = False

    def observe_raw(self):
        records = [copy.deepcopy(record) for _, record in sorted(self.records.items())]
        return {
            "ok": True,
            "view_source": "client_packets",
            "sequence": self.sequence,
            "session_generation": self.session_generation,
            "map_generation": self.map_generation,
            "map_identity": {"map_index": 41},
            "player": {"name": "Fixture", "x": 1, "y": 2, "z": 0,
                       "hp": 100, "max_hp": 100, "sp": 50, "max_sp": 50,
                       "gold": 0, "exp": 0, "level": 1},
            "inventory": [record for record in records if record["window"] == "inventory"],
            "equipment": [record for record in records if record["window"] == "equipment"],
            "entities": [],
            "ground_items": [],
        }

    def send_item_move(self, source_window, source_cell, destination_window, destination_cell, quantity):
        self.calls.append((source_window, source_cell, destination_window, destination_cell, quantity))
        if self.reject:
            return {"ok": False}
        if self.no_op:
            return {"ok": True, "packet_summary": {"name": "item_move", "header": 13, "wire_bytes": 8}}
        source_key = (source_window, source_cell)
        destination_key = (destination_window, destination_cell)
        source = self.records[source_key]
        destination = self.records.get(destination_key)
        if destination is None:
            moved = copy.deepcopy(source)
            moved["window"] = destination_window
            moved["cell"] = destination_cell
            moved["equipped"] = destination_window == "equipment"
            moved["count"] = quantity
            self.records[destination_key] = moved
        else:
            destination["count"] += quantity
        source["count"] -= quantity
        if source["count"] == 0:
            del self.records[source_key]
        if self.ambiguous:
            twins = [key for key, record in self.records.items()
                     if key != destination_key and record["vnum"] == moved["vnum"]]
            if twins:
                twin_key = twins[0]
                twin = self.records.pop(twin_key)
                extra_cell = next(cell for cell in range(89, -1, -1)
                                  if ("inventory", cell) not in self.records)
                twin["cell"] = extra_cell
                self.records[("inventory", extra_cell)] = twin
        self.sequence += 1
        return {"ok": True, "packet_summary": {"name": "item_move", "header": 13, "wire_bytes": 8}}


class Clock:
    def __init__(self):
        self.value = 0.0

    def __call__(self):
        return self.value

    def sleep(self, seconds):
        self.value += seconds


class SemanticItemTests(unittest.TestCase):
    def layer(self, records, *, clock=None):
        driver = FakeDriver(records)
        observatory = Observatory("client-a", 1)
        if clock is None:
            actions = SemanticItemActions(driver, observatory, poll_ms=1)
        else:
            actions = SemanticItemActions(driver, observatory, clock=clock, sleeper=clock.sleep, poll_ms=1)
        snapshot = observatory.capture(driver.observe_raw())
        return driver, observatory, actions, snapshot

    @staticmethod
    def handle(snapshot, window="inventory", cell=1):
        pool = snapshot["equipment"] if window == "equipment" else snapshot["inventory"]
        return next(record["handle"] for record in pool
                    if record["handle"]["window"] == window and record["handle"]["cell"] == cell)

    def test_move_preserves_complete_visible_record_and_returns_delta(self):
        attrs = [{"type": 1, "value": 1500}] + [{"type": 0, "value": 0}] * 6
        driver, obs, actions, snap = self.layer([raw_item("inventory", 1, 19, 3, [7, -2, 0], attrs)])
        result = actions.move(self.handle(snap), {"window": "inventory", "cell": 5})
        self.assertTrue(result["ok"])
        self.assertTrue(result["accepted_intent"])
        self.assertEqual(result["terminal_reason"], "completed")
        self.assertIn("inventory_item_moved", [delta["type"] for delta in result["deltas"]])
        moved = driver.records[("inventory", 5)]
        self.assertEqual(moved["sockets"], [7, -2, 0])
        self.assertEqual(moved["attributes"], attrs)
        self.assertEqual(driver.calls, [("inventory", 1, "inventory", 5, 3)])

    def test_equip_and_unequip_use_one_move_path(self):
        driver, obs, actions, snap = self.layer([raw_item("inventory", 1, 19)])
        equipped = actions.equip(self.handle(snap), 4)
        self.assertTrue(equipped["ok"])
        self.assertIn("item_equipped", [delta["type"] for delta in equipped["deltas"]])
        current = obs.snapshot()
        unequipped = actions.unequip(self.handle(current, "equipment", 4), 8)
        self.assertTrue(unequipped["ok"])
        self.assertIn("item_unequipped", [delta["type"] for delta in unequipped["deltas"]])
        self.assertEqual(len(driver.calls), 2)

    def test_split_and_merge_conserve_exact_counts(self):
        driver, obs, actions, snap = self.layer([raw_item("inventory", 1, 1000, 20)])
        split = actions.split(self.handle(snap), 7, {"window": "inventory", "cell": 2})
        self.assertTrue(split["ok"])
        self.assertEqual(driver.records[("inventory", 1)]["count"], 13)
        self.assertEqual(driver.records[("inventory", 2)]["count"], 7)
        current = obs.snapshot()
        merge = actions.merge(self.handle(current, "inventory", 2), {"window": "inventory", "cell": 1})
        self.assertTrue(merge["ok"])
        self.assertEqual(driver.records[("inventory", 1)]["count"], 20)
        self.assertNotIn(("inventory", 2), driver.records)

    def test_incompatible_merge_and_occupied_destination_fail_before_send(self):
        records = [raw_item("inventory", 1, 1000, 2), raw_item("inventory", 2, 1001, 2)]
        driver, obs, actions, snap = self.layer(records)
        incompatible = actions.merge(self.handle(snap), {"window": "inventory", "cell": 2})
        self.assertEqual(incompatible["terminal_reason"], "incompatible_stack")
        occupied = actions.move(self.handle(snap), {"window": "inventory", "cell": 2})
        self.assertEqual(occupied["terminal_reason"], "destination_occupied")
        self.assertFalse(driver.calls)

    def test_quantity_and_stack_max_fail_before_send(self):
        records = [raw_item("inventory", 1, 1000, 10), raw_item("inventory", 2, 1000, 195)]
        driver, obs, actions, snap = self.layer(records)
        result = actions.merge(self.handle(snap), {"window": "inventory", "cell": 2}, quantity=10)
        self.assertEqual(result["terminal_reason"], "quantity_invalid")
        split = actions.split(self.handle(snap), 10, {"window": "inventory", "cell": 3})
        self.assertEqual(split["terminal_reason"], "quantity_invalid")
        self.assertFalse(driver.calls)

    def test_full_inventory_unequip_is_detected_before_send(self):
        records = [raw_item("inventory", cell, 2000 + cell) for cell in range(90)]
        records.append(raw_item("equipment", 4, 19))
        driver, obs, actions, snap = self.layer(records)
        result = actions.unequip(self.handle(snap, "equipment", 4))
        self.assertEqual(result["terminal_reason"], "inventory_full")
        self.assertFalse(driver.calls)

    def test_stale_handle_and_cell_reuse_fail_closed_before_send(self):
        driver, obs, actions, snap = self.layer([raw_item("inventory", 1, 1000)])
        stale = self.handle(snap)
        driver.records[("inventory", 1)] = raw_item("inventory", 1, 1001)
        driver.sequence += 1
        result = actions.move(stale, {"window": "inventory", "cell": 2})
        self.assertIn(result["terminal_reason"], {"item_replaced", "source_changed"})
        self.assertFalse(driver.calls)

    def test_inventory_handle_survives_map_change_but_not_session_change(self):
        driver, obs, actions, snap = self.layer([raw_item("inventory", 1, 1000)])
        handle = self.handle(snap)
        driver.map_generation = 2
        driver.sequence += 1
        moved = actions.move(handle, {"window": "inventory", "cell": 2})
        self.assertTrue(moved["ok"])

        driver2, obs2, actions2, snap2 = self.layer([raw_item("inventory", 1, 1000)])
        handle2 = self.handle(snap2)
        driver2.session_generation = 2
        driver2.sequence += 1
        changed = actions2.move(handle2, {"window": "inventory", "cell": 2})
        self.assertEqual(changed["terminal_reason"], "session_changed")
        self.assertFalse(driver2.calls)

    def test_identical_item_multi_move_is_conservatively_ambiguous(self):
        records = [raw_item("inventory", 1, 1000), raw_item("inventory", 2, 1000)]
        driver, obs, actions, snap = self.layer(records)
        driver.ambiguous = True
        result = actions.move(self.handle(snap), {"window": "inventory", "cell": 3})
        self.assertEqual(result["terminal_reason"], "ambiguous_item_identity")
        self.assertFalse(result["ok"])

    def test_server_rejection_and_native_exception_are_stable(self):
        driver, obs, actions, snap = self.layer([raw_item("inventory", 1)])
        driver.reject = True
        rejected = actions.move(self.handle(snap), {"window": "inventory", "cell": 2})
        self.assertEqual(rejected["terminal_reason"], "server_rejected")

        driver2, obs2, actions2, snap2 = self.layer([raw_item("inventory", 1)])
        def broken(*args):
            raise RuntimeError("private transport failed")
        driver2.send_item_move = broken
        rejected = actions2.move(self.handle(snap2), {"window": "inventory", "cell": 2})
        self.assertEqual(rejected["terminal_reason"], "server_rejected")

    def test_noop_times_out_with_bounded_evidence(self):
        clock = Clock()
        driver, obs, actions, snap = self.layer([raw_item("inventory", 1)], clock=clock)
        driver.no_op = True
        result = actions.move(self.handle(snap), {"window": "inventory", "cell": 2}, timeout_ms=3)
        self.assertEqual(result["terminal_reason"], "timeout")
        self.assertLessEqual(len(result["transitions"]), 64)

    def test_cancelled_action_and_same_cell_send_nothing(self):
        driver, obs, actions, snap = self.layer([raw_item("inventory", 1)])
        cancelled = actions.move(self.handle(snap), {"window": "inventory", "cell": 2}, cancel=lambda: True)
        self.assertEqual(cancelled["terminal_reason"], "cancelled")
        same = actions.move(self.handle(snap), {"window": "inventory", "cell": 1})
        self.assertEqual(same["terminal_reason"], "destination_invalid")
        self.assertEqual(driver.calls, [])

    def test_public_results_contain_no_database_or_verifier_fields(self):
        driver, obs, actions, snap = self.layer([raw_item("inventory", 1)])
        result = actions.move(self.handle(snap), {"window": "inventory", "cell": 2})
        text = repr(result).lower()
        self.assertNotIn("item_id", text)
        self.assertNotIn("owner_id", text)
        self.assertNotIn("verifier", text)


class ReplacingDriver(FakeDriver):
    """Server-side replacement of the source cell right after the send."""

    def send_item_move(self, source_window, source_cell, destination_window, destination_cell, quantity):
        result = super().send_item_move(
            source_window, source_cell, destination_window, destination_cell, quantity
        )
        self.records[(source_window, source_cell)] = raw_item(source_window, source_cell, 4321)
        self.sequence += 1
        return result


class SemanticItemBoundaryTests(unittest.TestCase):
    def layer(self, records, *, driver_class=FakeDriver):
        driver = driver_class(records)
        observatory = Observatory("client-a", 1)
        actions = SemanticItemActions(driver, observatory, poll_ms=1)
        snapshot = observatory.capture(driver.observe_raw())
        return driver, observatory, actions, snapshot

    @staticmethod
    def handle(snapshot, window="inventory", cell=1):
        pool = snapshot["equipment"] if window == "equipment" else snapshot["inventory"]
        return next(record["handle"] for record in pool
                    if record["handle"]["window"] == window and record["handle"]["cell"] == cell)

    def test_split_of_the_whole_stack_is_rejected_before_send(self):
        driver, obs, actions, snap = self.layer([raw_item("inventory", 1, 1000, 20)])
        result = actions.split(self.handle(snap), 20, {"window": "inventory", "cell": 2})
        self.assertEqual(result["terminal_reason"], "quantity_invalid")
        self.assertFalse(result["accepted_intent"])
        self.assertEqual(driver.calls, [])

    def test_merge_to_exact_stack_maximum_conserves_counts(self):
        driver, obs, actions, snap = self.layer([
            raw_item("inventory", 1, 1000, 5),
            raw_item("inventory", 2, 1000, 195),
        ])
        result = actions.merge(self.handle(snap), {"window": "inventory", "cell": 2})
        self.assertTrue(result["ok"])
        self.assertEqual(result["terminal_reason"], "completed")
        self.assertEqual(driver.records[("inventory", 2)]["count"], 200)
        self.assertNotIn(("inventory", 1), driver.records)
        self.assertEqual(len(driver.calls), 1)

    def test_merge_beyond_stack_maximum_is_rejected_before_send(self):
        driver, obs, actions, snap = self.layer([
            raw_item("inventory", 1, 1000, 6),
            raw_item("inventory", 2, 1000, 195),
        ])
        result = actions.merge(self.handle(snap), {"window": "inventory", "cell": 2})
        self.assertEqual(result["terminal_reason"], "quantity_invalid")
        self.assertEqual(driver.calls, [])

    def test_merge_into_equipment_window_is_incompatible_before_send(self):
        driver, obs, actions, snap = self.layer([
            raw_item("inventory", 1, 1000, 5),
            raw_item("equipment", 4, 1000, 5),
        ])
        result = actions.merge(
            self.handle(snap), {"window": "equipment", "cell": 4}
        )
        self.assertEqual(result["terminal_reason"], "incompatible_stack")
        self.assertEqual(driver.calls, [])

    def test_equip_slot_bounds_are_public_normalized_cells(self):
        driver, obs, actions, snap = self.layer([raw_item("inventory", 1, 19)])
        overflow = actions.equip(self.handle(snap), 32)
        self.assertEqual(overflow["terminal_reason"], "destination_invalid")
        self.assertEqual(driver.calls, [])
        foreign_window = actions.move(
            self.handle(snap), {"window": "belt", "cell": 0}
        )
        self.assertEqual(foreign_window["terminal_reason"], "destination_invalid")
        self.assertEqual(driver.calls, [])
        boundary = actions.equip(self.handle(snap), 31)
        self.assertTrue(boundary["ok"])
        self.assertIn(("inventory", 1, "equipment", 31, 1), driver.calls)

    def test_unequip_to_explicit_occupied_cell_is_rejected_before_send(self):
        driver, obs, actions, snap = self.layer([
            raw_item("inventory", 5, 27001, 50),
            raw_item("equipment", 4, 19),
        ])
        result = actions.unequip(self.handle(snap, "equipment", 4), 5)
        self.assertEqual(result["terminal_reason"], "destination_occupied")
        self.assertEqual(driver.calls, [])

    def test_source_replacement_during_the_wait_fails_closed(self):
        driver, obs, actions, snap = self.layer(
            [raw_item("inventory", 1, 19)], driver_class=ReplacingDriver
        )
        result = actions.move(self.handle(snap), {"window": "inventory", "cell": 2}, timeout_ms=500)
        self.assertFalse(result["ok"])
        self.assertEqual(result["terminal_reason"], "item_replaced")
        self.assertEqual(len(driver.calls), 1)

    def test_split_with_identical_twins_is_never_reported_ambiguous(self):
        driver, obs, actions, snap = self.layer([
            raw_item("inventory", 1, 1000, 20),
            raw_item("inventory", 2, 1000, 20),
        ])
        result = actions.split(self.handle(snap), 7, {"window": "inventory", "cell": 3})
        self.assertTrue(result["ok"])
        self.assertEqual(result["terminal_reason"], "completed")
        self.assertEqual(driver.records[("inventory", 1)]["count"], 13)
        self.assertEqual(driver.records[("inventory", 2)]["count"], 20)
        self.assertEqual(driver.records[("inventory", 3)]["count"], 7)

    def test_timeout_bounds_fail_before_any_send(self):
        driver, obs, actions, snap = self.layer([raw_item("inventory", 1, 1000, 3)])
        for timeout_ms in (0, 30001, True, 1.5):
            result = actions.execute(
                "move", self.handle(snap),
                destination={"window": "inventory", "cell": 2},
                timeout_ms=timeout_ms,
            )
            self.assertEqual(result["terminal_reason"], "quantity_invalid")
            self.assertFalse(result["accepted_intent"])
        self.assertEqual(driver.calls, [])


if __name__ == "__main__":
    unittest.main()
