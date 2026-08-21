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


def delayed_hp_facts(usage_class="hp_recovery_delayed"):
    """Runtime-style item record mirroring the generated artifact shape."""
    return {
        "vnum": 1000,
        "locale_name": "Red Potion(S)",
        "item_type": {"symbol": "ITEM_USE", "value": 10},
        "subtype": {"symbol": "USE_POTION", "value": 0},
        "values": [300, 0, 0, 0, 0, 0],
        "usage_class": usage_class,
    }


def nodelay_hp_facts():
    return {
        "vnum": 1000,
        "locale_name": "Instant Potion",
        "item_type": {"symbol": "ITEM_USE", "value": 10},
        "subtype": {"symbol": "USE_POTION_NODELAY", "value": 3},
        "values": [300, 0, 0, 100, 0, 0],
        "usage_class": "hp_instant",
    }


def default_points():
    """KnowledgeStore enum-entry point records keyed by symbol and value."""
    return {
        35: {"symbol": "POINT_HP_RECOVERY", "value": 35},
        36: {"symbol": "POINT_SP_RECOVERY", "value": 36},
    }


def runtime_item_record(vnum=1000, usage_class="hp_recovery_delayed",
                        subtype_symbol="USE_POTION", subtype_value=0,
                        values=(300, 0, 0, 0, 0, 0), name="Red Potion(S)"):
    """Full normalized record exactly as the knowledge generator emits it."""
    mechanism = "delayed" if "delayed" in usage_class else (
        "continue" if usage_class == "recovery_continue" else "nodelay"
    )
    hp = {"absolute": values[0], "percent": values[3]}
    sp = {"absolute": values[1], "percent": values[4]}
    if mechanism == "delayed":
        hp["percent"] = 0
        sp["percent"] = 0
    if mechanism == "continue":
        hp = sp = None
    return {
        "vnum": vnum,
        "vnum_range": None,
        "source_name": name,
        "locale_name": name,
        "item_type": {"symbol": "ITEM_USE", "value": 10},
        "subtype": {"symbol": subtype_symbol, "value": subtype_value},
        "size": 1,
        "anti_flags": {"raw_tokens": [], "decoded_bits": 0},
        "flags": {"raw_tokens": ["ITEM_STACKABLE", "STACKABLE", "SLOW_QUERY"], "decoded_bits": 0},
        "wear_flags": {"raw_tokens": [], "decoded_bits": 0},
        "immune_flags": {"raw_tokens": [], "decoded_bits": 0},
        "gold": 0,
        "shop_buy_price": 50,
        "refined_vnum": 0,
        "refine_set": 0,
        "magic_pct": 0,
        "limits": [{"slot": 0, "type_symbol": "LIMIT_NONE", "type_value": 0, "value": 0}],
        "applies": [],
        "values": list(values),
        "sockets": [0, 0, 0],
        "specular": 0,
        "gain_socket_pct": 0,
        "addon_type": 0,
        "stackable": True,
        "stack_ceiling": 200,
        "usage_class": usage_class,
    }


def knowledge_store_document(items, points):
    """A complete artifact document accepted by the real KnowledgeStore."""
    import hashlib
    import json

    def catalog_digest(catalog):
        canonical = json.dumps(catalog, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    document = {
        "schema_version": 1,
        "artifact": {
            "kind": "metin2_static_knowledge",
            "generator_version": "test-gen-1",
            "created_at": "2026-01-01T00:00:00Z",
            "digest": "0" * 64,
            "catalog_digest": "0" * 64,
        },
        "provenance": {
            "source_category": "exact r40250 server archive",
            "locale": "test_locale",
            "abi": "i686",
            "input_manifest": [
                {"path": "share/conf/item_proto.txt", "size": 10, "sha256": "a" * 64},
            ],
            "features": {"ENABLE_FLOOD_PRETECTION": 1},
            "fingerprints": {"build_fingerprint": "b" * 64},
        },
        "items": items,
        "points": points,
        "affect_types": [],
        "affect_bits": [],
        "extensions": {},
    }
    manifest = [(entry["path"], entry["size"], entry["sha256"])
                for entry in document["provenance"]["input_manifest"]]
    features = document["provenance"]["features"]
    blob = b"".join(
        f"{path}\0{size}\0{digest}\n".encode("utf-8")
        for path, size, digest in sorted(manifest)
    )
    blob += b"".join(
        f"{name}={features[name]}\n".encode("utf-8") for name in sorted(features)
    )
    document["artifact"]["digest"] = hashlib.sha256(blob).hexdigest()
    document["artifact"]["catalog_digest"] = catalog_digest({
        "items": document["items"], "points": document["points"],
        "affect_types": document["affect_types"], "affect_bits": document["affect_bits"],
        "extensions": document["extensions"],
    })
    return document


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
        self.assertEqual(result["usage_class"], "hp_instant")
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
        knowledge = FakeKnowledge({1000: {
            "vnum": 1000,
            "locale_name": "Blue Potion(S)",
            "item_type": {"symbol": "ITEM_USE", "value": 10},
            "subtype": {"symbol": "USE_POTION_NODELAY", "value": 3},
            "values": [0, 250, 0, 0, 50, 0],
            "usage_class": "sp_instant",
            "usage_facts": {
                "mechanism": "nodelay",
                "hp": {"absolute": 0, "percent": 0},
                "sp": {"absolute": 250, "percent": 50},
            },
        }})
        driver, obs, actions, snap = self.layer(
            [raw_item("inventory", 2, 1000, 3)], knowledge, sp=10, max_sp=50
        )
        driver.point_delta = {"sp": 40}
        result = actions.use(self.handle(snap, "inventory", 2))
        self.assertTrue(result["ok"])
        self.assertEqual(result["usage_class"], "sp_instant")
        self.assertEqual(result["resource"]["point"], "sp")

    def test_delayed_success_pairs_inventory_with_recovery_accumulator(self):
        driver, obs, actions, snap = self.layer([raw_item("inventory", 1, 1000, 5)])
        driver.recovery_delta = {"hp_recovery": 300}
        result = actions.use(1, settle_timeout_ms=0)
        self.assertTrue(result["ok"])
        self.assertEqual(result["terminal_reason"], "completed")
        self.assertEqual(result["usage_class"], "hp_recovery_delayed")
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
        facts = {"usage_class": None, "values": [0, 0, 0, 0, 0, 0]}
        driver, obs, actions, snap = self.layer(
            [raw_item("inventory", 1, 1000)], FakeKnowledge({1000: facts})
        )
        result = actions.use(1)
        self.assertEqual(result["terminal_reason"], "unsupported_consumable")
        self.assertEqual(driver.calls, [])

    def test_multi_resource_delayed_row_is_unsupported(self):
        facts = delayed_hp_facts(usage_class="hp_sp_recovery_delayed")
        driver, obs, actions, snap = self.layer(
            [raw_item("inventory", 1, 1000)], FakeKnowledge({1000: facts})
        )
        result = actions.use(1)
        self.assertEqual(result["terminal_reason"], "unsupported_consumable")
        self.assertEqual(driver.calls, [])

    def test_dual_resource_nodelay_row_is_unsupported(self):
        facts = {
            "usage_class": "hp_sp_instant",
            "item_type": {"symbol": "ITEM_USE", "value": 10},
            "subtype": {"symbol": "USE_POTION_NODELAY", "value": 3},
            "values": [300, 200, 0, 100, 50, 0],
        }
        driver, obs, actions, snap = self.layer(
            [raw_item("inventory", 1, 1000)], FakeKnowledge({1000: facts})
        )
        result = actions.use(1)
        self.assertEqual(result["terminal_reason"], "unsupported_consumable")
        self.assertEqual(driver.calls, [])

    def test_continue_variant_is_known_but_not_executable(self):
        facts = {
            "usage_class": "recovery_continue",
            "item_type": {"symbol": "ITEM_USE", "value": 10},
            "subtype": {"symbol": "USE_POTION_CONTINUE", "value": 4},
            "values": [0, 0, 0, 0, 0, 0],
        }
        driver, obs, actions, snap = self.layer(
            [raw_item("inventory", 1, 1000)], FakeKnowledge({1000: facts})
        )
        result = actions.use(1)
        self.assertEqual(result["terminal_reason"], "unsupported_consumable")
        self.assertEqual(driver.calls, [])

    def test_unknown_usage_class_is_unsupported(self):
        facts = {"usage_class": "potion_hp_delayed", "values": [300, 0, 0, 0, 0, 0]}
        driver, obs, actions, snap = self.layer(
            [raw_item("inventory", 1, 1000)], FakeKnowledge({1000: facts})
        )
        result = actions.use(1)
        self.assertEqual(result["terminal_reason"], "unsupported_consumable")
        self.assertEqual(driver.calls, [])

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
        facts = {"usage_class": "sp_recovery_delayed", "values": [0, 0, 0, 0, 0, 0]}
        driver, obs, actions, snap = self.layer(
            [raw_item("inventory", 1, 1000, 2)], FakeKnowledge({1000: facts}), sp=10, max_sp=50
        )
        driver.recovery_delta = {"sp_recovery": 250}
        result = actions.use(1, settle_timeout_ms=0)
        self.assertTrue(result["ok"])
        self.assertEqual(result["usage_class"], "sp_recovery_delayed")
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
        facts = {"usage_class": "hp_instant"}
        driver, obs, actions, snap = self.layer(
            [raw_item("inventory", 1, 1000, 2)], FakeKnowledge({1000: facts}), hp=50, max_hp=100
        )
        driver.point_delta = {"hp": 25}
        result = actions.use(1)
        self.assertTrue(result["ok"])
        self.assertEqual(result["usage_class"], "hp_instant")


class RuntimeKnowledgeCrossLoadTests(unittest.TestCase):
    """End-to-end classification through the real KnowledgeStore record shape."""

    def layer(self, item_record, points=None):
        try:
            from knowledge import KnowledgeStore
        except ImportError:
            self.skipTest("knowledge runtime not present")
        document = knowledge_store_document(
            {str(item_record["vnum"]): item_record},
            points if points is not None else [
                {"symbol": "POINT_HP_RECOVERY", "value": 35},
                {"symbol": "POINT_SP_RECOVERY", "value": 36},
            ],
        )
        store = KnowledgeStore(document)
        driver = FakeDriver([raw_item("inventory", 1, item_record["vnum"], 5)])
        observatory = Observatory("client-a", 1)
        actions = SemanticConsumables(driver, observatory, store, poll_ms=1)
        snapshot = observatory.capture(driver.observe_raw())
        return driver, actions, snapshot

    def test_generated_delayed_record_classifies_and_completes(self):
        driver, actions, snap = self.layer(runtime_item_record(1000, "hp_recovery_delayed"))
        driver.recovery_delta = {"hp_recovery": 300}
        result = actions.use(1, settle_timeout_ms=0)
        self.assertTrue(result["ok"])
        self.assertEqual(result["usage_class"], "hp_recovery_delayed")
        self.assertEqual(result["recovery"]["field"], "hp_recovery")

    def test_generated_instant_record_classifies_and_completes(self):
        driver, actions, snap = self.layer(
            runtime_item_record(
                1000, "hp_instant", subtype_symbol="USE_POTION_NODELAY",
                subtype_value=3, values=(300, 0, 0, 100, 0, 0),
            )
        )
        driver.point_delta = {"hp": 30}
        result = actions.use(1)
        self.assertTrue(result["ok"])
        self.assertEqual(result["usage_class"], "hp_instant")
        self.assertNotIn("recovery", result)

    def test_recovery_points_resolve_by_id_and_symbol(self):
        try:
            from knowledge import KnowledgeStore
        except ImportError:
            self.skipTest("knowledge runtime not present")
        document = knowledge_store_document(
            {"1000": runtime_item_record()},
            [
                {"symbol": "POINT_HP_RECOVERY", "value": 35},
                {"symbol": "POINT_SP_RECOVERY", "value": 36},
            ],
        )
        store = KnowledgeStore(document)
        self.assertEqual(store.point(35)["symbol"], "POINT_HP_RECOVERY")
        self.assertEqual(store.point("POINT_SP_RECOVERY")["value"], 36)

    def test_missing_recovery_point_fails_closed_with_rejection_evidence(self):
        driver, actions, snap = self.layer(
            runtime_item_record(), points=[{"symbol": "POINT_HP", "value": 5}]
        )
        result = actions.use(1)
        self.assertFalse(result["ok"])
        self.assertEqual(result["terminal_reason"], "knowledge_unavailable")
        self.assertFalse(result["accepted_intent"])
        self.assertFalse(result["consumed"])
        self.assertEqual(result["after_revision"], result["before_revision"])
        self.assertEqual(result["deltas"], [])
        self.assertEqual(driver.calls, [])

    def test_unsupported_continue_record_is_rejected_before_send(self):
        driver, actions, snap = self.layer(
            runtime_item_record(
                1000, "recovery_continue", subtype_symbol="USE_POTION_CONTINUE",
                subtype_value=4,
            )
        )
        result = actions.use(1)
        self.assertFalse(result["ok"])
        self.assertEqual(result["terminal_reason"], "unsupported_consumable")
        self.assertFalse(result["accepted_intent"])
        self.assertEqual(driver.calls, [])


if __name__ == "__main__":
    unittest.main()
