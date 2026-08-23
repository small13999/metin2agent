import copy
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from observatory import ObservationError, Observatory


def item(cell=1, *, window="inventory", vnum=1000, count=1, sockets=None, attributes=None):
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


def view(sequence=1, *, map_generation=1, gold=10, hp=100, inventory=None,
         equipment=None, entities=None, ground_items=None, session_generation=1,
         x=10, y=20, affects=None, hp_recovery=0, sp_recovery=0, shop=None):
    return {
        "ok": True,
        "view_source": "client_packets",
        "sequence": sequence,
        "session_generation": session_generation,
        "map_generation": map_generation,
        "map_identity": {"map_index": 41, "map_name": "metin2_map_c1"},
        "player": {
            "name": "Fixture", "x": x, "y": y, "z": 0,
            "hp": hp, "max_hp": 100, "sp": 50, "max_sp": 50,
            "exp": 0, "level": 1, "gold": gold,
            "hp_recovery": hp_recovery, "sp_recovery": sp_recovery,
        },
        "inventory": list(inventory or []),
        "equipment": list(equipment or []),
        "entities": list(entities or []),
        "ground_items": list(ground_items or []),
        "affects": list(affects or []),
        "shop": shop,
    }

def affect(type_=1, apply_on=2, **overrides):
    record = {
        "type": type_,
        "apply_on": apply_on,
        "apply_value": 2000,
        "flag": 0,
        "duration": 30,
        "sp_cost": 0,
    }
    record.update(overrides)
    return record


class ObservatorySnapshotTests(unittest.TestCase):
    def test_snapshot_schema_provenance_and_complete_item_handle(self):
        obs = Observatory("client-a", 1)
        snap = obs.capture(view(inventory=[item(
            12, count=20, sockets=[1, -2, 3],
            attributes=[{"type": 1, "value": 1500}] + [{"type": 0, "value": 0}] * 6,
        )]))
        self.assertEqual(snap["schema_version"], 1)
        self.assertEqual(snap["source"], "client_packets")
        self.assertEqual(snap["session_generation"], 1)
        self.assertEqual(snap["view_revision"], 1)
        self.assertEqual(set(snap["domain_provenance"].values()), {"client_packets"})
        record = snap["inventory"][0]
        self.assertEqual(record["sockets"], [1, -2, 3])
        self.assertEqual(record["attributes"][0], {"type": 1, "value": 1500})
        self.assertEqual(record["handle"]["window"], "inventory")
        self.assertEqual(record["handle"]["session_generation"], 1)
        self.assertNotIn("id", record)
        self.assertNotIn("owner_id", record)

    def test_domain_selection_keeps_envelope_and_omits_large_domains(self):
        obs = Observatory("client-a", 1)
        obs.capture(view(inventory=[item()]))
        selected = obs.snapshot(["player", "equipment"])
        self.assertIn("client_instance_id", selected)
        self.assertIn("player", selected)
        self.assertIn("equipment", selected)
        self.assertNotIn("inventory", selected)
        self.assertNotIn("entities", selected)

    def test_revision_regression_and_session_mismatch_fail_closed(self):
        obs = Observatory("client-a", 1)
        obs.capture(view(sequence=3))
        with self.assertRaises(ObservationError) as caught:
            obs.capture(view(sequence=2))
        self.assertEqual(caught.exception.code, "revision_regressed")
        with self.assertRaises(ObservationError) as caught:
            obs.capture(view(sequence=4, session_generation=2))
        self.assertEqual(caught.exception.code, "session_changed")

    def test_inventory_handle_survives_map_change_but_reuse_increments(self):
        obs = Observatory("client-a", 1)
        first = obs.capture(view(sequence=1, inventory=[item()]))["inventory"][0]["handle"]
        mapped = obs.capture(view(sequence=2, map_generation=2, inventory=[item()]))["inventory"][0]["handle"]
        self.assertEqual(first["generation"], mapped["generation"])
        obs.capture(view(sequence=3, map_generation=2))
        reused = obs.capture(view(sequence=4, map_generation=2, inventory=[item(vnum=1001)]))["inventory"][0]["handle"]
        self.assertGreater(reused["generation"], first["generation"])

    def test_verifier_and_database_fields_are_rejected(self):
        obs = Observatory("client-a", 1)
        leaked = view()
        leaked["verifier_only"] = {"item_id": 123}
        with self.assertRaises(ObservationError) as caught:
            obs.capture(leaked)
        self.assertEqual(caught.exception.code, "verifier_field_rejected")


class ObservatoryDeltaTests(unittest.TestCase):
    def setUp(self):
        self.obs = Observatory("client-a", 1, history_limit=64)
        self.obs.capture(view(sequence=1))

    def event_types(self):
        return [event["type"] for event in self.obs.changes()["events"]]

    def test_player_world_ground_and_item_delta_families(self):
        actor = {"vid": 5, "race": 101, "name": "mob", "kind": "monster", "x": 30, "y": 40, "z": 0, "dead": False}
        ground = {"vid": 9, "vnum": 2000, "count": 1, "x": 11, "y": 20, "z": 0, "owner": "Fixture"}
        self.obs.capture(view(sequence=2, gold=25, hp=90, x=11, inventory=[item(count=5)], entities=[actor], ground_items=[ground]))
        types = set(self.event_types())
        self.assertTrue({"yang_changed", "player_point_changed", "player_position_changed", "entity_appeared", "ground_item_appeared", "inventory_item_added"} <= types)

        actor2 = dict(actor, x=31, dead=True)
        ground2 = dict(ground, owner="")
        changed = item(count=4, sockets=[7, 0, 0], attributes=[{"type": 1, "value": 10}] + [{"type": 0, "value": 0}] * 6)
        self.obs.capture(view(sequence=3, gold=25, hp=90, x=11, inventory=[changed], entities=[actor2], ground_items=[ground2]))
        types = set(self.event_types())
        self.assertTrue({"entity_changed", "ground_item_ownership_changed", "inventory_count_changed", "inventory_socket_changed", "inventory_attribute_changed"} <= types)

        self.obs.capture(view(sequence=4, gold=25, hp=90, x=11))
        types = set(self.event_types())
        self.assertTrue({"entity_disappeared", "ground_item_disappeared", "inventory_item_removed"} <= types)
        self.obs.capture(view(sequence=5, map_generation=2, gold=25, hp=90, x=11))
        self.assertIn("map_changed", self.event_types())

    def test_unique_equip_and_unequip_emit_conservative_move_events(self):
        weapon = item(cell=3, vnum=19)
        self.obs.capture(view(sequence=2, inventory=[weapon]))
        equipped = item(cell=4, window="equipment", vnum=19)
        self.obs.capture(view(sequence=3, equipment=[equipped]))
        events = self.obs.changes()["events"]
        self.assertIn("item_equipped", [event["type"] for event in events])
        self.obs.capture(view(sequence=4, inventory=[item(cell=8, vnum=19)]))
        self.assertIn("item_unequipped", self.event_types())

    def test_identical_candidates_do_not_invent_move_identity(self):
        twin1 = item(cell=1, vnum=500)
        twin2 = item(cell=2, vnum=500)
        self.obs.capture(view(sequence=2, inventory=[twin1, twin2]))
        self.obs.capture(view(sequence=3, inventory=[item(cell=3, vnum=500), item(cell=4, vnum=500)]))
        recent = [event for event in self.obs.changes()["events"] if event["from_revision"] == 2]
        self.assertNotIn("inventory_item_moved", [event["type"] for event in recent])

    def test_event_order_is_deterministic(self):
        self.obs.capture(view(sequence=2, gold=11, x=12, inventory=[item(cell=5), item(cell=2)]))
        first = copy.deepcopy(self.obs.changes()["events"])
        second = self.obs.changes()["events"]
        self.assertEqual(first, second)
        event_ids = [event["event_id"] for event in first]
        self.assertEqual(event_ids, sorted(event_ids))


class ObservatoryCursorTests(unittest.TestCase):
    def test_bounded_history_and_cursor_expiry(self):
        obs = Observatory("client-a", 1, history_limit=1)
        obs.capture(view(sequence=1))
        old = obs.cursor()
        obs.capture(view(sequence=2, gold=11))
        obs.capture(view(sequence=3, gold=12))
        with self.assertRaises(ObservationError) as caught:
            obs.changes(old)
        self.assertEqual(caught.exception.code, "cursor_expired")
        self.assertLessEqual(len(obs.changes()["events"]), 1)

    def test_cursor_session_and_map_scope_errors(self):
        obs = Observatory("client-a", 1)
        obs.capture(view(sequence=1))
        cursor = obs.cursor()
        foreign = dict(cursor, session_generation=2)
        with self.assertRaises(ObservationError) as caught:
            obs.changes(foreign)
        self.assertEqual(caught.exception.code, "session_changed")
        obs.capture(view(sequence=2, map_generation=2))
        with self.assertRaises(ObservationError) as caught:
            obs.changes(cursor, require_map_generation=True)
        self.assertEqual(caught.exception.code, "map_generation_changed")

    def test_change_response_limit_and_cursor_pagination(self):
        obs = Observatory("client-a", 1)
        obs.capture(view(sequence=1))
        obs.capture(view(sequence=2, gold=11, hp=90, x=11))
        page = obs.changes(limit=1)
        self.assertEqual(len(page["events"]), 1)
        self.assertTrue(page["has_more"])
        next_page = obs.changes(page["next_cursor"], limit=100)
        self.assertGreaterEqual(len(next_page["events"]), 1)


class ObservatoryWaitTests(unittest.TestCase):
    def setUp(self):
        self.obs = Observatory("client-a", 1)
        self.obs.capture(view(sequence=1))

    @staticmethod
    def sequenced(*values):
        values = iter(values)
        last = None
        def observe():
            nonlocal last
            try:
                last = next(values)
            except StopIteration:
                pass
            return copy.deepcopy(last)
        return observe

    def test_item_count_yang_equipment_ground_actor_point_and_map_waits(self):
        cases = []
        cases.append(({"kind": "item_count_changed", "window": "inventory", "cell": 1, "to_count": 2},
                      [view(sequence=2, inventory=[item(count=1)]), view(sequence=3, inventory=[item(count=2)])]))
        cases.append(({"kind": "yang_changed", "from_gold": 10, "to_gold": 12}, [view(sequence=2, gold=12)]))
        cases.append(({"kind": "equipment_slot_changed", "slot": 4}, [
            view(sequence=2, inventory=[item(cell=1, vnum=19)]),
            view(sequence=3, equipment=[item(cell=4, window="equipment", vnum=19)]),
        ]))
        cases.append(({"kind": "ground_item_disappeared", "vid": 9}, [view(sequence=2, ground_items=[{"vid": 9, "vnum": 1, "count": 1, "x": 1, "y": 1, "z": 0}]), view(sequence=3)]))
        cases.append(({"kind": "actor_disappeared_or_dead", "vid": 5}, [view(sequence=2, entities=[{"vid": 5, "race": 1, "name": "m", "kind": "monster", "x": 1, "y": 1, "z": 0, "dead": True}])]))
        cases.append(({"kind": "player_point_threshold", "point": "hp", "at_most": 50}, [view(sequence=2, hp=40)]))
        cases.append(({"kind": "map_generation_changed", "from_map_generation": 1}, [view(sequence=2, map_generation=2)]))
        for condition, values in cases:
            with self.subTest(condition=condition["kind"]):
                obs = Observatory("client-a", 1)
                obs.capture(view(sequence=1))
                result = obs.wait_for(condition, self.sequenced(*values), timeout_ms=100, poll_interval_ms=1)
                self.assertEqual(result["reason"], "condition_met")

    def test_item_exists_and_move_conditions_use_safe_handle(self):
        obs = Observatory("client-a", 1)
        initial = obs.capture(view(sequence=1, inventory=[item(cell=1, vnum=19)]))
        handle = initial["inventory"][0]["handle"]
        exists = {"kind": "item_exists", "window": "inventory", "cell": 1,
                  "generation": handle["generation"], "signature": handle["signature"]}
        result = obs.wait_for(exists, lambda: view(sequence=1, inventory=[item(cell=1, vnum=19)]), timeout_ms=20, poll_interval_ms=1)
        self.assertTrue(result["ok"])
        moved = {"kind": "item_moved", "window": "inventory", "cell": 1,
                 "generation": handle["generation"], "signature": handle["signature"],
                 "to_window": "inventory", "to_cell": 2}
        result = obs.wait_for(moved, lambda: view(sequence=2, inventory=[item(cell=2, vnum=19)]), timeout_ms=20, poll_interval_ms=1)
        self.assertTrue(result["ok"])

    def test_quiet_timeout_cancel_and_non_session_errors(self):
        quiet = self.obs.wait_for(
            {"kind": "no_relevant_state_changed", "quiet_ms": 2, "domains": ["inventory"]},
            lambda: view(sequence=1), timeout_ms=30, poll_interval_ms=1,
        )
        self.assertTrue(quiet["ok"])
        cancelled = self.obs.wait_for(
            {"kind": "yang_changed", "to_gold": 99}, lambda: view(sequence=1),
            timeout_ms=30, poll_interval_ms=1, cancel=lambda: True,
        )
        self.assertEqual(cancelled["reason"], "cancelled")
        timed = self.obs.wait_for(
            {"kind": "yang_changed", "to_gold": 99}, lambda: view(sequence=1),
            timeout_ms=3, poll_interval_ms=1,
        )
        self.assertEqual(timed["reason"], "timeout")
        with self.assertRaises(ObservationError) as caught:
            self.obs.wait_for({"kind": "yang_changed", "to_gold": 99}, lambda: view(sequence=0), timeout_ms=10, poll_interval_ms=1)
        self.assertEqual(caught.exception.code, "revision_regressed")


class ObservatoryEvidenceTests(unittest.TestCase):
    def test_action_evidence_is_bounded_and_rejects_leakage(self):
        obs = Observatory("client-a", 1)
        obs.capture(view())
        evidence = obs.action_evidence(
            intent={"operation": "move"}, terminal_reason="completed", elapsed_ms=5,
            before_revision=1, after_revision=2,
            deltas=[{"type": "inventory_item_moved"}] * 100,
            transitions=[{"state": "wait"}] * 100,
            packet_summaries=[{"header": 13}] * 20,
        )
        self.assertTrue(evidence["ok"])
        self.assertTrue(evidence["deltas_truncated"])
        self.assertTrue(evidence["transitions_truncated"])
        self.assertTrue(evidence["packet_summaries_truncated"])
        with self.assertRaises(ObservationError) as caught:
            obs.action_evidence(intent={"operation": "move", "item_id": 7}, terminal_reason="completed", elapsed_ms=1)
        self.assertEqual(caught.exception.code, "verifier_field_rejected")


class ObservatoryDomainAliasTests(unittest.TestCase):
    def setUp(self):
        self.obs = Observatory("client-a", 1)
        self.actor = {"vid": 5, "race": 101, "name": "mob", "kind": "monster", "x": 30, "y": 40, "z": 0, "dead": False}
        self.obs.capture(view(sequence=1, entities=[self.actor]))

    def test_world_actors_alias_selects_entities_domain(self):
        selected = self.obs.snapshot(["world_actors"])
        self.assertIn("entities", selected)
        self.assertNotIn("inventory", selected)
        self.assertNotIn("player", selected)
        self.assertEqual(set(selected["domain_provenance"]), {"entities"})

    def test_alias_and_canonical_name_dedupe_to_one_selection(self):
        selected = self.obs.snapshot(["world_actors", "entities"])
        self.assertEqual(set(selected["domain_provenance"]), {"entities"})

    def test_changes_filters_through_the_alias(self):
        self.obs.capture(view(sequence=2, entities=[dict(self.actor, x=31)]))
        aliased = self.obs.changes(domains=["world_actors"])
        self.assertTrue(aliased["events"])
        self.assertEqual({event["domain"] for event in aliased["events"]}, {"entities"})
        other = self.obs.changes(domains=["player"])
        self.assertEqual(other["events"], [])

    def test_unknown_and_malformed_domains_fail_closed(self):
        for domains in (["actors"], ["recent_changes"], "entities"):
            with self.assertRaises(ObservationError) as caught:
                self.obs.snapshot(domains)
            self.assertEqual(caught.exception.code, "invalid_domain")
            with self.assertRaises(ObservationError) as caught:
                self.obs.changes(domains=domains)
            self.assertEqual(caught.exception.code, "invalid_domain")

    def test_empty_domain_selection_returns_envelope_only(self):
        selected = self.obs.snapshot([])
        self.assertNotIn("entities", selected)
        self.assertIn("schema_version", selected)


class ObservatoryCursorContractTests(unittest.TestCase):
    def setUp(self):
        self.obs = Observatory("client-a", 1)
        self.obs.capture(view(sequence=1))
        self.obs.capture(view(sequence=2, gold=11))
        self.cursor = self.obs.cursor()

    def variants(self):
        missing = dict(self.cursor); del missing["map_generation"]
        extra = dict(self.cursor, extra_field=1)
        wrong_schema = dict(self.cursor, schema_version=2)
        foreign_client = dict(self.cursor, client_instance_id="client-b")
        foreign_session = dict(self.cursor, session_generation=9)
        boolean_field = dict(self.cursor, last_event_id=True)
        negative_field = dict(self.cursor, map_generation=-1)
        past_newest = dict(self.cursor, last_event_id=self.cursor["last_event_id"] + 100)
        return [missing, extra, wrong_schema, foreign_client, foreign_session,
                boolean_field, negative_field, past_newest]

    def test_cursor_structure_is_exact_and_scoped(self):
        self.assertEqual(
            set(self.cursor),
            {"schema_version", "client_instance_id", "session_generation",
             "map_generation", "last_event_id"},
        )
        self.assertEqual(self.cursor["schema_version"], 1)
        self.assertEqual(self.cursor["session_generation"], 1)
        self.assertEqual(self.cursor["map_generation"], 1)
        self.assertGreaterEqual(self.cursor["last_event_id"], 0)

    def test_drifted_cursors_fail_closed_with_stable_codes(self):
        expected = [
            "cursor_invalid", "cursor_invalid", "cursor_invalid",
            "session_changed", "session_changed",
            "cursor_invalid", "cursor_invalid", "cursor_invalid",
        ]
        for cursor, code in zip(self.variants(), expected):
            with self.assertRaises(ObservationError) as caught:
                self.obs.changes(cursor)
            self.assertEqual(caught.exception.code, code)
        with self.assertRaises(ObservationError) as caught:
            self.obs.changes("not-a-cursor")
        self.assertEqual(caught.exception.code, "cursor_invalid")

    def test_none_cursor_serves_retained_history_after_eviction(self):
        bounded = Observatory("client-a", 1, history_limit=1)
        bounded.capture(view(sequence=1))
        stale = bounded.cursor()
        bounded.capture(view(sequence=2, gold=11))
        bounded.capture(view(sequence=3, gold=12))
        with self.assertRaises(ObservationError) as caught:
            bounded.changes(stale)
        self.assertEqual(caught.exception.code, "cursor_expired")
        page = bounded.changes(None)
        self.assertGreaterEqual(len(page["events"]), 1)
        self.assertFalse(page["has_more"])
        self.assertEqual(
            page["next_cursor"]["last_event_id"],
            page["events"][-1]["event_id"],
        )

    def test_map_scope_check_is_opt_in(self):
        self.obs.capture(view(sequence=3, map_generation=2))
        page = self.obs.changes(self.cursor)
        self.assertGreaterEqual(len(page["events"]), 1)
        with self.assertRaises(ObservationError) as caught:
            self.obs.changes(self.cursor, require_map_generation=True)
        self.assertEqual(caught.exception.code, "map_generation_changed")


class ObservatoryConditionWhitelistTests(unittest.TestCase):
    def test_unknown_kind_and_extra_fields_fail_before_polling(self):
        obs = Observatory("client-a", 1)
        obs.capture(view())
        cases = [
            {"kind": "gold_changed", "to_gold": 5},
            {"kind": "yang_changed", "to_gold": 5, "bogus": 1},
            {"kind": "item_count_changed", "window": "inventory", "cell": 1},
            "yang_changed",
        ]
        for condition in cases:
            with self.assertRaises(ObservationError) as caught:
                obs.wait_for(condition, lambda: view(), timeout_ms=5, poll_interval_ms=1)
            self.assertEqual(caught.exception.code, "invalid_condition")

    def test_fresh_cursor_reports_scope_before_any_capture(self):
        cursor = Observatory("client-a", 3).cursor()
        self.assertEqual(cursor["schema_version"], 1)
        self.assertEqual(cursor["client_instance_id"], "client-a")
        self.assertEqual(cursor["session_generation"], 3)
        self.assertEqual(cursor["map_generation"], 0)


class ObservatoryAffectsTests(unittest.TestCase):
    def setUp(self):
        self.obs = Observatory("client-a", 1)
        self.obs.capture(view(sequence=1))

    def types_since(self, cursor=None):
        return [event["type"] for event in self.obs.changes(cursor)["events"]]

    def test_snapshot_provenance_ordering_and_handle(self):
        snap = self.obs.capture(view(sequence=2, affects=[affect(2), affect(1)]))
        self.assertEqual(snap["domain_provenance"]["affects"], "client_packets")
        self.assertEqual([record["type"] for record in snap["affects"]], [1, 2])
        handle = snap["affects"][0]["handle"]
        self.assertEqual(
            set(handle),
            {"type", "apply_on", "generation", "first_seen_revision",
             "view_revision", "session_generation"},
        )
        self.assertEqual(handle["generation"], 1)
        self.assertEqual(handle["session_generation"], 1)
        for record in snap["affects"]:
            self.assertEqual(set(record) - {"handle"}, {
                "type", "apply_on", "apply_value", "flag", "duration", "sp_cost",
                "provenance",
            })

    def test_affects_domain_selection_and_filtering(self):
        self.obs.capture(view(sequence=2, affects=[affect()]))
        selected = self.obs.snapshot(["affects"])
        self.assertIn("affects", selected)
        self.assertNotIn("inventory", selected)
        self.assertEqual(set(selected["domain_provenance"]), {"affects"})
        self.obs.capture(view(sequence=3, affects=[affect(duration=29)], gold=11))
        only_affects = self.obs.changes(domains=["affects"])
        self.assertEqual({event["domain"] for event in only_affects["events"]}, {"affects"})
        other = self.obs.changes(domains=["player"])
        self.assertTrue(other["events"])
        self.assertNotIn("affect_changed", [event["type"] for event in other["events"]])

    def test_add_change_remove_lifecycle_events(self):
        self.obs.capture(view(sequence=2, affects=[affect()]))
        added = self.obs.changes()["events"]
        self.assertEqual([event["type"] for event in added], ["affect_added"])
        self.assertEqual(added[0]["domain"], "affects")
        cursor = self.obs.cursor()
        self.obs.capture(view(sequence=3, affects=[affect(duration=29)]))
        changed = self.obs.changes(cursor)["events"]
        self.assertEqual([event["type"] for event in changed], ["affect_changed"])
        self.assertEqual(changed[0]["data"]["changes"], {"duration": {"from": 30, "to": 29}})
        cursor = self.obs.cursor()
        self.obs.capture(view(sequence=4))
        removed = self.obs.changes(cursor)["events"]
        self.assertEqual([event["type"] for event in removed], ["affect_removed"])
        self.assertEqual(removed[0]["data"], {"type": 1, "apply_on": 2, "generation": 2})

    def test_duplicate_wire_key_collapses_to_change(self):
        # The native bridge keys the collection by (type, apply_on); a second
        # server affect on the same wire key replaces the first client-side.
        self.obs.capture(view(sequence=2, affects=[affect(apply_value=100)]))
        cursor = self.obs.cursor()
        snap = self.obs.capture(view(sequence=3, affects=[affect(apply_value=500)]))
        events = self.obs.changes(cursor)["events"]
        self.assertEqual([event["type"] for event in events], ["affect_changed"])
        self.assertEqual(events[0]["data"]["changes"], {"apply_value": {"from": 100, "to": 500}})
        self.assertEqual(len(snap["affects"]), 1)
        with self.assertRaises(ObservationError) as caught:
            self.obs.capture(view(sequence=4, affects=[affect(), affect()]))
        self.assertEqual(caught.exception.code, "invalid_view")

    def test_removal_is_conservative_across_duplicate_history(self):
        # A remove packet carries only (type, apply_on); the tracker deletes
        # the wire key without claiming which indistinguishable record left.
        self.obs.capture(view(sequence=2, affects=[affect(apply_value=100)]))
        cursor = self.obs.cursor()
        self.obs.capture(view(sequence=3, affects=[affect(apply_value=500)]))
        self.obs.capture(view(sequence=4))
        removed = [event for event in self.obs.changes(cursor)["events"]
                   if event["type"] == "affect_removed"]
        self.assertEqual(len(removed), 1)
        self.assertEqual(removed[0]["data"]["type"], 1)
        self.assertEqual(removed[0]["data"]["apply_on"], 2)
        self.assertNotIn("apply_value", removed[0]["data"])

    def test_readd_after_removal_gets_new_generation(self):
        first = self.obs.capture(view(sequence=2, affects=[affect()]))["affects"][0]["handle"]
        self.obs.capture(view(sequence=3))
        cursor = self.obs.cursor()
        second = self.obs.capture(view(sequence=4, affects=[affect()]))["affects"][0]["handle"]
        self.assertGreater(second["generation"], first["generation"])
        self.assertEqual(self.types_since(cursor), ["affect_added"])

    def test_map_warp_preserves_affects_without_reset(self):
        self.obs.capture(view(sequence=2, affects=[affect()]))
        cursor = self.obs.cursor()
        snap = self.obs.capture(view(sequence=3, map_generation=2, affects=[affect()]))
        self.assertEqual(len(snap["affects"]), 1)
        self.assertEqual(snap["affects"][0]["handle"]["generation"], 1)
        self.assertEqual(self.types_since(cursor), ["map_changed"])

    def test_expiry_via_duration_tick_emits_change_then_removal(self):
        self.obs.capture(view(sequence=2, affects=[affect(duration=1)]))
        cursor = self.obs.cursor()
        self.obs.capture(view(sequence=3, affects=[affect(duration=0)]))
        self.assertEqual(self.types_since(cursor), ["affect_changed"])
        cursor = self.obs.cursor()
        self.obs.capture(view(sequence=4))
        self.assertEqual(self.types_since(cursor), ["affect_removed"])

    def test_malformed_affect_records_fail_closed(self):
        cases = [
            [affect(type_=-1)],
            [affect(apply_on=256)],
            [affect(apply_value=2**31)],
            [affect(flag=-1)],
            [{"type": 1, "apply_on": 2}],
            [dict(affect(), verifier_only=1)],
            ["not-a-record"],
        ]
        for bad in cases:
            with self.subTest(record=bad):
                with self.assertRaises(ObservationError) as caught:
                    self.obs.capture(view(sequence=2, affects=bad))
                self.assertIn(caught.exception.code, {"invalid_view", "verifier_field_rejected"})

    def test_affect_wait_for_add_change_and_removal(self):
        add_wait = self.obs.wait_for(
            {"kind": "no_relevant_state_changed", "quiet_ms": 1},
            self._sequenced(view(sequence=2, affects=[affect()])),
            timeout_ms=20, poll_interval_ms=1,
        )
        self.assertTrue(add_wait["ok"])
        obs = Observatory("client-a", 1)
        obs.capture(view(sequence=1))
        result = obs.wait_for(
            {"kind": "affect_removed", "type": 1, "apply_on": 2},
            self._sequenced(view(sequence=2, affects=[affect()]), view(sequence=3)),
            timeout_ms=20, poll_interval_ms=1,
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["state"], {"type": 1, "apply_on": 2})
        present = obs.wait_for(
            {"kind": "affect_present", "type": 1, "apply_on": 2},
            self._sequenced(view(sequence=4, affects=[affect()])),
            timeout_ms=20, poll_interval_ms=1,
        )
        self.assertTrue(present["ok"])
        self.assertEqual(present["state"]["handle"]["generation"], 2)
        stale = Observatory("client-a", 1)
        stale.capture(view(sequence=1, affects=[affect()]))
        handle = stale.snapshot(["affects"])["affects"][0]["handle"]
        result = stale.wait_for(
            {"kind": "affect_present", "type": 1, "apply_on": 2, "generation": handle["generation"]},
            self._sequenced(view(sequence=2)),
            timeout_ms=20, poll_interval_ms=1,
        )
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "timeout")

    @staticmethod
    def _sequenced(*values):
        values = iter(values)
        last = None
        def observe():
            nonlocal last
            try:
                last = next(values)
            except StopIteration:
                pass
            return copy.deepcopy(last)
        return observe

    def test_recovery_accumulator_point_changes_are_typed_player_events(self):
        cursor = self.obs.cursor()
        self.obs.capture(view(sequence=2, hp_recovery=300))
        events = self.obs.changes(cursor)["events"]
        self.assertEqual(
            [event["data"] for event in events],
            [{"point": "hp_recovery", "from": 0, "to": 300}],
        )
        self.assertEqual({event["domain"] for event in events}, {"player"})
        cursor = self.obs.cursor()
        # A delayed potion drain drops the accumulator while SP rises; both
        # transitions are ordinary typed player point deltas.
        self.obs.capture(view(sequence=3, hp_recovery=200, sp_recovery=250))
        events = self.obs.changes(cursor)["events"]
        self.assertEqual(
            [event["data"] for event in events],
            [
                {"point": "hp_recovery", "from": 300, "to": 200},
                {"point": "sp_recovery", "from": 0, "to": 250},
            ],
        )
        snap = self.obs.snapshot(["player"])
        self.assertEqual(snap["player"]["hp_recovery"], 200)
        self.assertEqual(snap["player"]["sp_recovery"], 250)

    def test_recovery_points_stay_outside_threshold_whitelist(self):
        for point in ("hp_recovery", "sp_recovery"):
            with self.assertRaises(ObservationError) as caught:
                self.obs.wait_for(
                    {"kind": "player_point_threshold", "point": point, "at_most": 10},
                    lambda: view(), timeout_ms=5, poll_interval_ms=1,
                )
            self.assertEqual(caught.exception.code, "invalid_condition")

    def test_affects_rank_appends_after_equipment(self):
        from observatory import DELTA_DOMAIN_RANK, EQUIPMENT_DOMAIN, SNAPSHOT_DOMAINS
        self.assertEqual(DELTA_DOMAIN_RANK["affects"], DELTA_DOMAIN_RANK[EQUIPMENT_DOMAIN] + 1)
        self.assertEqual(SNAPSHOT_DOMAINS[-2], "affects")
        # Shop appends last: passthrough domain without delta events.
        self.assertEqual(SNAPSHOT_DOMAINS[-1], "shop")

    def test_shop_domain_passthrough_and_provenance(self):
        offers = {"owner_vid": 2819, "items": [
            {"vnum": 19, "price": 1600, "count": 1, "display_pos": 0},
            {"vnum": 27, "price": 500, "count": 200, "display_pos": 1},
        ]}
        snap = self.obs.capture(view(sequence=2, shop=offers))
        self.assertEqual(snap["shop"], offers)
        self.assertEqual(snap["domain_provenance"]["shop"], "client_packets")
        selected = self.obs.snapshot(["shop"])
        self.assertEqual(selected["shop"], offers)

    def test_shop_closed_stays_out_of_provenance(self):
        from observatory import SNAPSHOT_DOMAINS
        snap = self.obs.capture(view(sequence=2))
        self.assertIsNone(snap.get("shop"))
        self.assertNotIn("shop", snap["domain_provenance"])
        self.assertEqual(SNAPSHOT_DOMAINS[:6], (
            "map_identity", "player", "inventory", "equipment",
            "ground_items", "entities",
        ))


    def test_affect_event_orders_after_equipment_in_same_capture(self):
        # Within one capture an affect delta is the last domain block; player
        # and item deltas keep their historical ranks ahead of it.
        self.obs.capture(view(sequence=2, equipment=[item(cell=4, window="equipment", vnum=19)]))
        cursor = self.obs.cursor()
        self.obs.capture(view(
            sequence=3,
            inventory=[item(cell=8, vnum=19)],
            affects=[affect()],
            gold=11,
        ))
        types = self.types_since(cursor)
        self.assertLess(types.index("yang_changed"), types.index("item_unequipped"))
        self.assertLess(types.index("item_unequipped"), types.index("affect_added"))


if __name__ == "__main__":
    unittest.main()
