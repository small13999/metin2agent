"""Independent adversarial tests for Core Adventuring I.

Behavioral coverage across the static-knowledge runtime, the Observatory
affects domain, semantic consumables, the recovery policy/executor, AutoHunt
recovery integration, and the public server schemas.  Every scenario runs on
synthetic data through public APIs with fake clocks; nothing imports private
artifacts, live transports, or verifier state.  The only source-text
assertions are the contract-required absences: no hardcoded potion vnums and
no invented wall-clock cooldown constants in policy-bearing modules.

Run: python3 -m unittest test_core_adventuring_adversarial -v
"""

import copy
import importlib.util
import json
import os
import re
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path
from typing import Any, Mapping

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import autohunt
import knowledge
from knowledge import (
    ARTIFACT_KIND,
    HP_RECOVERY_POINT_ID,
    KnowledgeError,
    KnowledgeIntegrityError,
    KnowledgeSchemaError,
    KnowledgeStore,
    SP_RECOVERY_POINT_ID,
    compute_catalog_digest,
    compute_digest,
    load,
)
from observatory import (
    MAX_EVIDENCE_DELTAS,
    ObservationError,
    Observatory,
)
from recovery import (
    DEFAULT_HP_PREFERENCE,
    DEFAULT_SP_PREFERENCE,
    SUCCESS_REASONS,
    TERMINAL_REASONS as RECOVERY_TERMINAL_REASONS,
    RecoveryConfig,
    RecoveryExecutor,
    RecoveryPolicy,
    evaluate_triggers,
)
from semantic_actions import ActionError
from semantic_consumables import (
    CLASSIFICATIONS,
    SUPPORTED_USAGE_CLASSES,
    UNSUPPORTED_USAGE_CLASSES,
    SemanticConsumables,
)

try:
    import jsonschema

    HAS_JSONSCHEMA = True
except ImportError:
    HAS_JSONSCHEMA = False


# ---------------------------------------------------------------------------
# Synthetic knowledge artifacts (closed generated record shape)
# ---------------------------------------------------------------------------

def knowledge_item(vnum=27001, usage_class="hp_instant", **overrides):
    """One fully closed normalized item record mirroring the generator."""
    record = {
        "vnum": vnum,
        "vnum_range": None,
        "source_name": "Red Potion",
        "locale_name": "Red Potion(HP)",
        "item_type": {"symbol": "ITEM_USE", "value": 1},
        "subtype": {"symbol": "USE_POTION_NODELAY", "value": 3},
        "size": 1,
        "anti_flags": {"raw_tokens": [], "decoded_bits": 0},
        "flags": {"raw_tokens": [], "decoded_bits": 0},
        "wear_flags": {"raw_tokens": [], "decoded_bits": 0},
        "immune_flags": {"raw_tokens": [], "decoded_bits": 0},
        "gold": 50,
        "shop_buy_price": 100,
        "refined_vnum": 0,
        "refine_set": 0,
        "magic_pct": 0,
        "limits": [],
        "applies": [],
        "values": [300, 0, 0, 100, 0, 0],
        "sockets": [0, 0, 0],
        "specular": 0,
        "gain_socket_pct": 0,
        "addon_type": 0,
        "stackable": True,
        "stack_ceiling": 200,
        "usage_class": usage_class,
    }
    record.update(overrides)
    return record


def artifact_document(items=None, points=None, affect_types=None, affect_bits=None,
                      extensions=None, manifest=None, features=None, fingerprints=None):
    manifest = list(manifest if manifest is not None else [("share/conf/item_proto.txt", 10, "a" * 64)])
    features = dict(features if features is not None else {})
    items = items if items is not None else {}
    points = points if points is not None else []
    affect_types = affect_types if affect_types is not None else []
    affect_bits = affect_bits if affect_bits is not None else []
    extensions = extensions if extensions is not None else {}
    catalog_digest = compute_catalog_digest({
        "items": items,
        "points": points,
        "affect_types": affect_types,
        "affect_bits": affect_bits,
        "extensions": extensions,
    })
    return {
        "schema_version": 1,
        "artifact": {
            "kind": ARTIFACT_KIND,
            "generator_version": "adv-gen-1",
            "created_at": "2026-01-01T00:00:00Z",
            "digest": compute_digest(manifest, features),
            "catalog_digest": catalog_digest,
        },
        "provenance": {
            "input_manifest": [
                {"path": path, "size": size, "sha256": digest}
                for path, size, digest in manifest
            ],
            "features": features,
            "fingerprints": dict(fingerprints if fingerprints is not None
                                 else {"build_fingerprint": "c" * 64}),
        },
        "items": items,
        "points": points,
        "affect_types": affect_types,
        "affect_bits": affect_bits,
        "extensions": extensions,
    }


def default_points():
    return [
        {"symbol": "POINT_HP_RECOVERY", "value": HP_RECOVERY_POINT_ID},
        {"symbol": "POINT_SP_RECOVERY", "value": SP_RECOVERY_POINT_ID},
    ]


def make_store(**kwargs):
    return KnowledgeStore(artifact_document(**kwargs))


class KnowledgeCrossLoadIntegrityTests(unittest.TestCase):
    """Digest/fingerprint binding across the in-memory and file-load paths."""

    def test_cross_load_file_matches_in_memory_store(self):
        items = {
            "27001": knowledge_item(27001),
            "27004": knowledge_item(27004, usage_class="sp_instant"),
        }
        document = artifact_document(items=items, points=default_points())
        in_memory = KnowledgeStore(copy.deepcopy(document))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "knowledge.json"
            path.write_text(json.dumps(document), encoding="utf-8")
            loaded = load(path)
        self.assertEqual(loaded.item(27001), in_memory.item(27001))
        self.assertEqual(loaded.metadata()["counts"], in_memory.metadata()["counts"])
        self.assertEqual(
            loaded.search_items(usage_class="sp_instant"),
            in_memory.search_items(usage_class="sp_instant"),
        )

    def test_tampered_catalog_record_rejected_as_catalog_digest_mismatch(self):
        # The input-manifest digest alone does not cover records: mutating a
        # served fact must fail via the catalog digest specifically.
        document = artifact_document(items={"27001": knowledge_item()}, points=default_points())
        document["items"]["27001"]["values"] = [1, 2, 3, 4, 5, 6]
        with self.assertRaises(KnowledgeIntegrityError) as caught:
            KnowledgeStore(document)
        self.assertEqual(caught.exception.code, "catalog_digest_mismatch")

    def test_swapped_usage_classes_between_records_detected(self):
        items = {
            "27001": knowledge_item(27001, usage_class="hp_instant"),
            "27004": knowledge_item(27004, usage_class="sp_instant"),
        }
        document = artifact_document(items=items)
        document["items"]["27001"]["usage_class"] = "sp_instant"
        document["items"]["27004"]["usage_class"] = "hp_instant"
        with self.assertRaises(KnowledgeIntegrityError) as caught:
            KnowledgeStore(document)
        self.assertEqual(caught.exception.code, "catalog_digest_mismatch")

    def test_feature_flip_fails_the_input_manifest_digest(self):
        features = {"LC_IsYMIR": False}
        document = artifact_document(features=features, points=default_points())
        document["provenance"]["features"]["LC_IsYMIR"] = True
        with self.assertRaises(KnowledgeIntegrityError) as caught:
            KnowledgeStore(document)
        self.assertEqual(caught.exception.code, "digest_mismatch")

    def test_on_disk_tamper_after_load_cannot_change_verified_store(self):
        document = artifact_document(items={"27001": knowledge_item()})
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "knowledge.json"
            path.write_text(json.dumps(document), encoding="utf-8")
            store = load(path)
            tampered = copy.deepcopy(document)
            tampered["items"]["27001"]["locale_name"] = "Tampered"
            path.write_text(json.dumps(tampered), encoding="utf-8")
            self.assertEqual(store.item(27001)["locale_name"], "Red Potion(HP)")
            with self.assertRaises(KnowledgeIntegrityError):
                load(path)

    def test_load_enforces_fingerprint_at_construction(self):
        document = artifact_document(fingerprints={"build_fingerprint": "AB" * 32})
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "knowledge.json"
            path.write_text(json.dumps(document), encoding="utf-8")
            store = load(path, expected_fingerprint="ab" * 32)
            self.assertEqual(store.metadata()["counts"]["items"], 0)
            with self.assertRaises(KnowledgeIntegrityError) as caught:
                load(path, expected_fingerprint="cd" * 32)
            self.assertEqual(caught.exception.code, "fingerprint_mismatch")

    def test_duplicate_key_inside_nested_item_record_rejected_at_parse(self):
        document = artifact_document(items={"27001": knowledge_item()})
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "dupe.json"
            body = json.dumps(document)
            broken = body.replace(
                '"source_name": "Red Potion"',
                '"source_name": "Red Potion", "source_name": "Twin"',
                1,
            )
            path.write_text(broken, encoding="utf-8")
            with self.assertRaises(KnowledgeIntegrityError) as caught:
                load(path)
            self.assertEqual(caught.exception.code, "duplicate_key")

    def test_zero_vnum_record_rejected_boundary(self):
        with self.assertRaises(KnowledgeSchemaError):
            make_store(items={"0": knowledge_item(0)})

    def test_missing_catalog_digest_rejected(self):
        document = artifact_document()
        del document["artifact"]["catalog_digest"]
        with self.assertRaises(KnowledgeSchemaError) as caught:
            KnowledgeStore(document)
        self.assertEqual(caught.exception.code, "malformed_record")


class KnowledgeClosedSurfaceTests(unittest.TestCase):
    """Allowlisted projections, bounded search, and forbidden-field defense."""

    def test_item_dto_is_allowlisted_projection(self):
        store = make_store(items={"27001": knowledge_item()}, points=default_points())
        dto = store.item(27001)
        self.assertNotIn("gold", dto)
        self.assertNotIn("shop_buy_price", dto)
        self.assertNotIn("magic_pct", dto)
        for field in ("vnum", "values", "usage_class", "stack_ceiling", "locale_name"):
            self.assertIn(field, dto)

    def test_optional_subtype_omitted_from_dto_when_absent(self):
        record = knowledge_item()
        del record["subtype"]
        store = make_store(items={"27001": record})
        self.assertNotIn("subtype", store.item(27001))

    def test_point_and_affect_dtos_are_symbol_value_only(self):
        store = make_store(
            points=default_points(),
            affect_types=[{"symbol": "AFFECT_SPEED_UP", "value": 1}],
        )
        self.assertEqual(
            store.point(HP_RECOVERY_POINT_ID),
            {"symbol": "POINT_HP_RECOVERY", "value": HP_RECOVERY_POINT_ID},
        )
        self.assertEqual(
            store.affect("AFFECT_SPEED_UP"),
            {"symbol": "AFFECT_SPEED_UP", "value": 1, "domain": "affect_type"},
        )

    def test_metadata_hides_raw_sections_but_declares_both_digests(self):
        store = make_store(items={"27001": knowledge_item()}, points=default_points())
        meta = store.metadata()
        self.assertNotIn("items", meta)
        self.assertNotIn("input_manifest", meta["provenance"])
        self.assertIn("catalog_digest", meta["artifact"])
        self.assertIn("digest", meta["artifact"])

    def test_search_matches_source_name_not_only_locale(self):
        items = {"27004": knowledge_item(27004, locale_name="Blue Elixir",
                                         source_name="HP Potion(S)")}
        store = make_store(items=items)
        hits = store.search_items(query="potion(s)")
        self.assertEqual([record["vnum"] for record in hits], [27004])

    def test_search_limit_bounds_fail_closed(self):
        store = make_store(items={"27001": knowledge_item()})
        for limit in (0, 101, True, 1.5, "5"):
            with self.assertRaises(KnowledgeError) as caught:
                store.search_items(usage_class="hp_instant", limit=limit)
            self.assertEqual(caught.exception.code, "invalid_argument", repr(limit))

    def test_search_ordering_is_vnum_sorted_across_pages(self):
        items = {str(vnum): knowledge_item(vnum) for vnum in (500, 100, 300)}
        store = make_store(items=items)
        page = store.search_items(usage_class="hp_instant", limit=2)
        self.assertEqual([record["vnum"] for record in page], [100, 300])
        remainder = store.search_items(usage_class="hp_instant", limit=100)
        self.assertEqual([record["vnum"] for record in remainder], [100, 300, 500])

    def test_forbidden_field_nested_in_raw_tokens_rejected(self):
        record = knowledge_item()
        record["flags"]["raw_tokens"] = [{"verifier_snapshot": 1}]
        with self.assertRaises(KnowledgeIntegrityError) as caught:
            make_store(items={"27001": record})
        self.assertEqual(caught.exception.code, "forbidden_field_rejected")

    def test_unknown_extension_section_rejected(self):
        with self.assertRaises(KnowledgeSchemaError) as caught:
            make_store(extensions={"drops": {}})
        self.assertEqual(caught.exception.code, "unknown_field")

    def test_numeric_domain_entry_rejects_extra_fields(self):
        with self.assertRaises(KnowledgeSchemaError) as caught:
            make_store(points=[{"symbol": "POINT_HP_RECOVERY", "value": 35, "note": "x"}])
        self.assertEqual(caught.exception.code, "unknown_field")


# ---------------------------------------------------------------------------
# Observatory affects: bounds, paired ordering, stale handles, cursors
# ---------------------------------------------------------------------------

def raw_view(sequence=1, *, map_generation=1, session_generation=1, gold=10,
             hp=100, inventory=None, affects=None):
    return {
        "ok": True,
        "view_source": "client_packets",
        "sequence": sequence,
        "session_generation": session_generation,
        "map_generation": map_generation,
        "map_identity": {"map_index": 41},
        "player": {
            "name": "Fixture", "x": 10, "y": 20, "z": 0,
            "hp": hp, "max_hp": 100, "sp": 50, "max_sp": 50,
            "gold": gold, "level": 1,
            "hp_recovery": 0, "sp_recovery": 0,
        },
        "inventory": list(inventory or []),
        "equipment": [],
        "entities": [],
        "ground_items": [],
        "affects": list(affects or []),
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


class ObservatoryAffectsAdversarialTests(unittest.TestCase):
    def setUp(self):
        self.obs = Observatory("client-adv", 1)
        self.obs.capture(raw_view(1))

    def capture_affects(self, sequence, affects):
        return self.obs.capture(raw_view(sequence, affects=affects))

    def test_exact_wire_bounds_accepted_and_exceeded_rejected(self):
        edge = affect(type_=2**32 - 1, apply_on=255, apply_value=-(2**31),
                      flag=2**32 - 1, duration=-(2**31), sp_cost=-(2**31))
        snap = self.capture_affects(2, [edge])
        self.assertEqual(len(snap["affects"]), 1)
        for bad in (
            affect(type_=2**32),
            affect(apply_on=256),
            affect(apply_value=2**31),
            affect(flag=2**32),
            affect(duration=-(2**31) - 1),
            affect(sp_cost=2**31),
        ):
            with self.assertRaises(ObservationError) as caught:
                self.capture_affects(2, [bad])
            self.assertEqual(caught.exception.code, "invalid_view")

    def test_remove_and_change_in_one_capture_ordered_by_wire_key(self):
        self.capture_affects(2, [affect(1, 1), affect(2, 1)])
        cursor = self.obs.cursor()
        self.capture_affects(3, [affect(2, 1, duration=29)])
        events = self.obs.changes(cursor)["events"]
        self.assertEqual([event["type"] for event in events],
                         ["affect_removed", "affect_changed"])
        self.assertEqual(events[0]["data"]["type"], 1)

    def test_stale_generation_wait_times_out_but_unguarded_matches(self):
        self.capture_affects(2, [affect()])
        stale_handle = self.obs.snapshot(["affects"])["affects"][0]["handle"]
        self.capture_affects(3, [affect(apply_value=999)])  # same key, new generation

        def stable():
            return raw_view(4, affects=[affect(apply_value=999)])

        stale = self.obs.wait_for(
            {"kind": "affect_present", "type": 1, "apply_on": 2,
             "generation": stale_handle["generation"]},
            stable, timeout_ms=25, poll_interval_ms=1,
        )
        self.assertFalse(stale["ok"])
        self.assertEqual(stale["reason"], "timeout")
        fresh = self.obs.wait_for(
            {"kind": "affect_present", "type": 1, "apply_on": 2},
            stable, timeout_ms=25, poll_interval_ms=1,
        )
        self.assertTrue(fresh["ok"])

    def test_session_change_inside_wait_reports_reason_not_raise(self):
        result = self.obs.wait_for(
            {"kind": "yang_changed", "to_gold": 99},
            lambda: raw_view(2, session_generation=9),
            timeout_ms=50, poll_interval_ms=1,
        )
        self.assertEqual(result["reason"], "session_changed")
        self.assertFalse(result["ok"])

    def test_history_bound_expires_old_cursor_with_pagination_intact(self):
        bounded = Observatory("client-adv", 1, history_limit=2)
        bounded.capture(raw_view(1))
        old = bounded.cursor()
        bounded.capture(raw_view(2, gold=11))
        bounded.capture(raw_view(3, gold=12))
        bounded.capture(raw_view(4, gold=13))
        with self.assertRaises(ObservationError) as caught:
            bounded.changes(old)
        self.assertEqual(caught.exception.code, "cursor_expired")
        first = bounded.changes(limit=1)
        self.assertTrue(first["has_more"])
        second = bounded.changes(first["next_cursor"])
        self.assertFalse(second["has_more"])
        ids = [event["event_id"] for event in first["events"] + second["events"]]
        self.assertEqual(ids, sorted(ids))

    def test_action_evidence_bounds_and_rejections(self):
        evidence = self.obs.action_evidence(
            intent={"action": "probe"},
            terminal_reason="completed",
            elapsed_ms=1,
            deltas=[{"n": index} for index in range(MAX_EVIDENCE_DELTAS + 5)],
        )
        self.assertEqual(len(evidence["deltas"]), MAX_EVIDENCE_DELTAS)
        self.assertTrue(evidence["deltas_truncated"])
        with self.assertRaises(ObservationError) as caught:
            self.obs.action_evidence(intent={"action": "x"}, terminal_reason="completed",
                                     elapsed_ms=-1)
        self.assertEqual(caught.exception.code, "invalid_argument")
        with self.assertRaises(ObservationError) as caught:
            self.obs.action_evidence(intent={"action": "x", "token": "z"},
                                     terminal_reason="completed", elapsed_ms=1)
        self.assertEqual(caught.exception.code, "verifier_field_rejected")


# ---------------------------------------------------------------------------
# Semantic consumables: paired-transition off-by-one, settle, classification
# ---------------------------------------------------------------------------

class FakeClock:
    def __init__(self):
        self.value = 0.0

    def __call__(self):
        return self.value

    def sleep(self, seconds):
        self.value += seconds


class AdvConsumableDriver:
    """Synthetic world with scripted post-send observations."""

    def __init__(self, records=(), *, hp=60, max_hp=100, sp=20, max_sp=50, **options):
        self.records = {(record["window"], record["cell"]): copy.deepcopy(record)
                        for record in records}
        self.sequence = 1
        self.map_generation = 1
        self.session_generation = 1
        self.player = {
            "name": "Fixture", "x": 1, "y": 2, "z": 0,
            "hp": hp, "max_hp": max_hp, "sp": sp, "max_sp": max_sp,
            "gold": 0, "exp": 0, "level": 1,
            "hp_recovery": 0, "sp_recovery": 0,
        }
        self.calls = []
        self.reject = False
        self.no_op = False
        self.consume_count = 1
        self.point_delta = {}
        self.recovery_delta = {}
        self.post_use_ticks = []
        self.ticks_armed = False
        self.break_session_after_ticks = False
        self.on_send = None
        for name, value in options.items():
            setattr(self, name, value)

    def observe_raw(self):
        if self.ticks_armed and self.post_use_ticks:
            tick = self.post_use_ticks.pop(0)
            for field, delta in tick.items():
                self.player[field] = self.player.get(field, 0) + delta
            self.sequence += 1
            if not self.post_use_ticks and self.break_session_after_ticks:
                self.session_generation += 1
                self.sequence += 1
        records = [copy.deepcopy(record) for _, record in sorted(self.records.items())]
        return {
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

    def send_use_item(self, slot):
        self.calls.append(slot)
        self.ticks_armed = True
        if callable(self.on_send):
            self.on_send()
        if self.reject:
            return {"ok": False}
        if self.no_op:
            return {"ok": True, "packet_summary": {"name": "item_use"}}
        key = ("inventory", slot)
        record = self.records.get(key)
        if record is None:
            return {"ok": False}
        record["count"] -= self.consume_count
        if record["count"] <= 0:
            del self.records[key]
        for field, delta in self.point_delta.items():
            ceiling = self.player.get("max_" + field)
            self.player[field] = min(self.player.get(field, 0) + delta, ceiling)
        for field, delta in self.recovery_delta.items():
            self.player[field] = self.player.get(field, 0) + delta
        self.sequence += 1
        return {"ok": True, "packet_summary": {"name": "item_use"}}


class AdvKnowledge:
    def __init__(self, items=None, points=None):
        self.items = dict(items or {})
        self.points = points if points is not None else {
            HP_RECOVERY_POINT_ID: {"symbol": "POINT_HP_RECOVERY", "value": HP_RECOVERY_POINT_ID},
            SP_RECOVERY_POINT_ID: {"symbol": "POINT_SP_RECOVERY", "value": SP_RECOVERY_POINT_ID},
        }

    def item(self, vnum):
        if vnum not in self.items:
            raise LookupError("unknown item")
        return copy.deepcopy(self.items[vnum])

    def point(self, id_or_name):
        if id_or_name not in self.points:
            raise LookupError("unknown point")
        return copy.deepcopy(self.points[id_or_name])


def instant_hp_facts(vnum=1000):
    return knowledge_item(vnum, usage_class="hp_instant")


def delayed_hp_facts(vnum=1000):
    record = knowledge_item(vnum, usage_class="hp_recovery_delayed")
    record["subtype"] = {"symbol": "USE_POTION", "value": 0}
    record["values"] = [300, 0, 0, 0, 0, 0]
    return record


class ConsumableLayer:
    def __init__(self, records, facts=None, knowledge=None, *, clock=None, **driver_options):
        self.driver = AdvConsumableDriver(records, **driver_options)
        self.clock = clock or FakeClock()
        self.knowledge = knowledge if knowledge is not None else AdvKnowledge(facts or {})
        self.actions = SemanticConsumables(
            self.driver,
            Observatory("client-adv", 1),
            self.knowledge,
            clock=self.clock,
            sleeper=self.clock.sleep,
            poll_ms=1,
        )


class ConsumablePairedTransitionTests(unittest.TestCase):
    def test_stack_moved_by_more_than_one_use_fails_after_accept(self):
        layer = ConsumableLayer(
            [{"window": "inventory", "cell": 1, "vnum": 1000, "count": 5}],
            {1000: instant_hp_facts()},
            consume_count=2,
        )
        layer.driver.point_delta = {"hp": 30}
        result = layer.actions.use(1)
        self.assertFalse(result["ok"])
        self.assertEqual(result["terminal_reason"], "source_changed")
        self.assertTrue(result["accepted_intent"])
        self.assertFalse(result["consumed"])

    def test_point_rise_without_consumption_is_timeout_never_success(self):
        layer = ConsumableLayer(
            [{"window": "inventory", "cell": 1, "vnum": 1000, "count": 5}],
            {1000: instant_hp_facts()},
            no_op=True,
        )
        # Natural regen raises HP while the use itself does nothing: the
        # stack never moves and the paired completion can never converge.
        layer.driver.post_use_ticks = [{"hp": 30}]
        result = layer.actions.use(1, timeout_ms=40)
        self.assertFalse(result["ok"])
        self.assertEqual(result["terminal_reason"], "timeout")
        self.assertFalse(result["consumed"])
        self.assertTrue(result["resource"]["progress"])

    def test_settle_reports_bounded_follow_up_progress(self):
        layer = ConsumableLayer(
            [{"window": "inventory", "cell": 1, "vnum": 1000, "count": 3}],
            {1000: delayed_hp_facts()},
        )
        layer.driver.recovery_delta = {"hp_recovery": 300}
        # First tick drains during the paired wait (no HP change); the second
        # lands inside the bounded settle window and must be reported.
        layer.driver.post_use_ticks = [{"hp": 0}, {"hp": 7}]
        result = layer.actions.use(1, settle_timeout_ms=4000)
        self.assertTrue(result["ok"])
        self.assertTrue(result["settle"]["observed"])
        self.assertEqual(result["settle"]["peak"], 67)
        self.assertIsNone(result["settle"]["interrupted"])

    def test_settle_cancelled_before_progress_reports_interrupted(self):
        layer = ConsumableLayer(
            [{"window": "inventory", "cell": 1, "vnum": 1000, "count": 3}],
            {1000: delayed_hp_facts()},
        )
        layer.driver.recovery_delta = {"hp_recovery": 300}
        observations = {"count": 0}

        def cancel_after_wait_pair():
            return observations["count"] >= 2

        original_observe = layer.driver.observe_raw

        def counting_observe():
            view = original_observe()
            observations["count"] += 1
            return view

        layer.driver.observe_raw = counting_observe
        result = layer.actions.use(1, settle_timeout_ms=4000,
                                   cancel=cancel_after_wait_pair)
        self.assertTrue(result["ok"])
        self.assertEqual(result["settle"]["interrupted"], "cancelled")
        self.assertFalse(result["settle"]["observed"])

    def test_settle_session_change_reports_code_not_raise(self):
        layer = ConsumableLayer(
            [{"window": "inventory", "cell": 1, "vnum": 1000, "count": 3}],
            {1000: delayed_hp_facts()},
        )
        layer.driver.recovery_delta = {"hp_recovery": 300}
        # The session bump must land during the bounded settle window, not
        # during the paired wait: arm it once the accumulator rise is visible
        # (the paired wait has then already converged on recovery progress).
        armed = {"bump": False}
        original_observe = layer.driver.observe_raw

        def arming_observe():
            view = original_observe()
            if not armed["bump"] and layer.driver.player.get("hp_recovery", 0) >= 300:
                armed["bump"] = True
            elif armed["bump"]:
                armed["bump"] = False
                layer.driver.session_generation += 1
                layer.driver.sequence += 1
            return view

        layer.driver.observe_raw = arming_observe
        result = layer.actions.use(1, settle_timeout_ms=4000)
        self.assertTrue(result["ok"])
        self.assertEqual(result["settle"]["interrupted"], "session_changed")
        self.assertFalse(result["settle"]["observed"])

    def test_resource_full_equality_includes_queued_recovery(self):
        facts = {1000: delayed_hp_facts()}
        blocked = ConsumableLayer(
            [{"window": "inventory", "cell": 1, "vnum": 1000, "count": 2}], facts,
            hp=37, max_hp=50,
        )
        blocked.driver.player["hp_recovery"] = 13
        result = blocked.actions.use(1)
        self.assertEqual(result["terminal_reason"], "resource_full")
        self.assertEqual(blocked.driver.calls, [])

        allowed = ConsumableLayer(
            [{"window": "inventory", "cell": 1, "vnum": 1000, "count": 2}], facts,
            hp=37, max_hp=50,
        )
        allowed.driver.player["hp_recovery"] = 12
        allowed.driver.recovery_delta = {"hp_recovery": 300}
        ok = allowed.actions.use(1, settle_timeout_ms=0)
        self.assertTrue(ok["ok"])
        self.assertEqual(allowed.driver.calls, [1])

    def test_back_to_back_uses_have_no_invented_pacing_delay(self):
        layer = ConsumableLayer(
            [{"window": "inventory", "cell": 1, "vnum": 1000, "count": 4}],
            {1000: instant_hp_facts()},
        )
        layer.driver.point_delta = {"hp": 10}
        first = layer.actions.use(1)
        second = layer.actions.use(1)
        self.assertTrue(first["ok"])
        self.assertTrue(second["ok"])
        # Two full semantic actions on a fake clock: any invented wall-clock
        # cooldown would surface as large slept intervals between them.
        self.assertLess(layer.clock.value, 5.0)


class ConsumableClassificationBoundaryTests(unittest.TestCase):
    def test_artifact_known_but_unexecutable_classes_rejected_before_send(self):
        for usage_class in sorted(UNSUPPORTED_USAGE_CLASSES):
            layer = ConsumableLayer(
                [{"window": "inventory", "cell": 1, "vnum": 1000, "count": 2}],
                {1000: knowledge_item(1000, usage_class=usage_class)},
            )
            result = layer.actions.use(1)
            self.assertEqual(result["terminal_reason"], "unsupported_consumable", usage_class)
            self.assertEqual(layer.driver.calls, [])

    def test_recovery_point_value_mismatch_fails_closed(self):
        knowledge = AdvKnowledge({1000: delayed_hp_facts()})
        knowledge.points[HP_RECOVERY_POINT_ID] = {
            "symbol": "POINT_HP_RECOVERY", "value": SP_RECOVERY_POINT_ID,
        }
        layer = ConsumableLayer(
            [{"window": "inventory", "cell": 1, "vnum": 1000, "count": 2}], knowledge=knowledge,
        )
        result = layer.actions.use(1)
        self.assertEqual(result["terminal_reason"], "knowledge_unavailable")
        self.assertEqual(layer.driver.calls, [])

    def test_recovery_point_symbol_mismatch_fails_closed(self):
        knowledge = AdvKnowledge({1000: delayed_hp_facts()})
        knowledge.points[HP_RECOVERY_POINT_ID] = {
            "symbol": "POINT_MP_RECOVERY", "value": HP_RECOVERY_POINT_ID,
        }
        layer = ConsumableLayer(
            [{"window": "inventory", "cell": 1, "vnum": 1000, "count": 2}], knowledge=knowledge,
        )
        result = layer.actions.use(1)
        self.assertEqual(result["terminal_reason"], "knowledge_unavailable")

    def test_classification_table_covers_exactly_the_supported_vocabulary(self):
        self.assertEqual(set(CLASSIFICATIONS), set(SUPPORTED_USAGE_CLASSES))
        self.assertFalse(SUPPORTED_USAGE_CLASSES & UNSUPPORTED_USAGE_CLASSES)


# ---------------------------------------------------------------------------
# Recovery executor: reserve floors, settle waiting, cancellation, caching
# ---------------------------------------------------------------------------

def adv_snapshot(player=None, inventory=(), session_generation=1, map_generation=1,
                 revision=1):
    base_player = {"name": "Fixture", "x": 1, "y": 2, "z": 0, "dead": False}
    base_player.update(player or {})
    return {
        "schema_version": 1,
        "client_instance_id": "client-adv",
        "session_generation": session_generation,
        "map_generation": map_generation,
        "view_revision": revision,
        "source": "client_packets",
        "player": base_player,
        "inventory": list(inventory),
        "equipment": [],
        "ground_items": [],
        "entities": [],
        "domain_provenance": {},
    }


def adv_item(cell, vnum=27001, count=5, generation=1):
    return {
        "handle": {
            "window": "inventory",
            "cell": cell,
            "generation": generation,
            "first_seen_revision": 1,
            "view_revision": 1,
            "session_generation": 1,
            "signature": f"sig{cell}",
        },
        "vnum": vnum,
        "count": count,
        "sockets": [0, 0, 0],
        "attributes": [],
        "flags": {"item": 0, "anti": 0, "highlight": False},
        "equipped": False,
        "provenance": "client_packets",
    }


class ScriptedObservation:
    def __init__(self, snapshots, clock=None):
        self.snapshots = list(snapshots)
        self.calls = 0
        self.clock = clock

    def observe(self):
        self.calls += 1
        if self.clock is not None:
            self.clock.value += 10.0
        if self.calls > len(self.snapshots):
            last = copy.deepcopy(self.snapshots[-1])
            last["view_revision"] += self.calls - len(self.snapshots)
            return last
        return self.snapshots[self.calls - 1]


class RecordingConsumables:
    def __init__(self, results=None):
        self.calls = []
        self.results = list(results or [])

    def use_item(self, slot, *, owner, timeout):
        self.calls.append({"slot": slot, "owner": owner, "timeout": timeout})
        if self.results:
            return self.results.pop(0)
        return {"ok": True, "reason": "completed"}


class CountingKnowledge:
    def __init__(self, classes=None, malformed=()):
        self.classes = dict(classes or {})
        self.malformed = list(malformed)
        self.queries = []

    def search_items(self, usage_class=None, query=None, limit=20):
        self.queries.append(usage_class)
        rows = [{"vnum": vnum, "usage_class": usage_class}
                for vnum in self.classes.get(usage_class, [])]
        return rows + list(self.malformed)


class ManualClock:
    def __init__(self):
        self.value = 1000.0

    def __call__(self):
        return self.value


def run_recovery(snapshots, config=None, consumables=None, knowledge=None, clock=None,
                 cancel=None, deadline=None):
    executor = RecoveryExecutor(
        ScriptedObservation(snapshots, clock=clock),
        consumables or RecordingConsumables(),
        knowledge=knowledge
        or CountingKnowledge(classes={
            "hp_recovery_delayed": (27001,),
            "hp_instant": (27004,),
            "sp_recovery_delayed": (27004,),
            "sp_instant": (27001,),
        }),
        clock=clock or ManualClock(),
    )
    return executor.run(config or RecoveryConfig(hp_trigger_percent=50), "job-adv",
                        cancel=cancel, deadline=deadline)


class RecoveryExecutorAdversarialTests(unittest.TestCase):
    def test_reserve_floor_across_stacks_blocks_only_at_total(self):
        # Total 4 above floor 3: one use is permitted.
        above = run_recovery(
            [
                adv_snapshot({"hp": 10, "max_hp": 100},
                             [adv_item(1, count=2), adv_item(2, count=2)]),
                adv_snapshot({"hp": 90, "max_hp": 100},
                             [adv_item(1, count=1), adv_item(2, count=2)], revision=2),
            ],
            config=RecoveryConfig(hp_trigger_percent=50, hp_reserve_count=3),
            knowledge=CountingKnowledge(classes={"hp_recovery_delayed": (27001,)}),
        )
        self.assertEqual(above["terminal_reason"], "resources_restored")
        self.assertEqual(above["uses"], 1)
        # Total 2 below floor 3: blocked before any action.
        below = run_recovery(
            [adv_snapshot({"hp": 10, "max_hp": 100},
                          [adv_item(1, count=1), adv_item(2, count=1)])],
            config=RecoveryConfig(hp_trigger_percent=50, hp_reserve_count=3),
            knowledge=CountingKnowledge(classes={"hp_recovery_delayed": (27001,)}),
        )
        self.assertEqual(below["terminal_reason"], "reserve_floor")
        self.assertEqual(below["uses"], 0)

    def test_hp_reserve_does_not_block_sp_recovery(self):
        knowledge = CountingKnowledge(classes={"sp_instant": (27004,)})
        consumables = RecordingConsumables()
        result = run_recovery(
            [
                adv_snapshot({"hp": 100, "max_hp": 100, "sp": 5, "max_sp": 50},
                             [adv_item(1, vnum=27001, count=5),
                              adv_item(2, vnum=27004, count=3)]),
                adv_snapshot({"hp": 100, "max_hp": 100, "sp": 45, "max_sp": 50},
                             [adv_item(1, vnum=27001, count=5),
                              adv_item(2, vnum=27004, count=2)], revision=2),
            ],
            config=RecoveryConfig(hp_trigger_percent=50, sp_trigger_percent=50,
                                  hp_reserve_count=5),
            consumables=consumables,
            knowledge=knowledge,
        )
        self.assertEqual(result["terminal_reason"], "resources_restored")
        self.assertEqual(consumables.calls[0]["slot"], 2)

    def test_delayed_progress_without_settle_holds_single_use_until_budget(self):
        # Accumulator rises (progress) but HP never settles: the executor must
        # wait for the real rise instead of double-dosing, and only the time
        # budget ends the run.
        clock = ManualClock()
        consumables = RecordingConsumables()
        result = run_recovery(
            [
                adv_snapshot({"hp": 10, "max_hp": 100, "hp_recovery": 0}, [adv_item(1)]),
                adv_snapshot({"hp": 10, "max_hp": 100, "hp_recovery": 300},
                             [adv_item(1, count=4)], revision=2),
            ],
            config=RecoveryConfig(hp_trigger_percent=50, max_elapsed_seconds=30),
            consumables=consumables,
            clock=clock,
        )
        self.assertEqual(result["terminal_reason"], "time_budget_exhausted")
        self.assertEqual(result["uses"], 1)
        self.assertEqual(len(consumables.calls), 1)
        self.assertGreaterEqual(clock.value - 1000.0, 30.0)

    def test_cancellation_after_first_use_terminates_cancelled(self):
        flag = {"cancelled": False}

        class FlipOnce(RecordingConsumables):
            def use_item(self, slot, *, owner, timeout):
                result = super().use_item(slot, owner=owner, timeout=timeout)
                flag["cancelled"] = True
                return result

        result = run_recovery(
            [
                adv_snapshot({"hp": 10, "max_hp": 100}, [adv_item(1)]),
                adv_snapshot({"hp": 90, "max_hp": 100}, [adv_item(1, count=4)], revision=2),
            ],
            consumables=FlipOnce(),
            cancel=lambda: flag["cancelled"],
        )
        self.assertEqual(result["terminal_reason"], "cancelled")
        self.assertEqual(result["uses"], 1)

    def test_session_change_midrun_reports_baseline_session(self):
        result = run_recovery(
            [
                adv_snapshot({"hp": 10, "max_hp": 100}, [adv_item(1)], session_generation=4),
                adv_snapshot({"hp": 10, "max_hp": 100}, [adv_item(1)],
                             session_generation=5, revision=5),
            ],
        )
        self.assertEqual(result["terminal_reason"], "session_changed")
        self.assertEqual(result["session_generation"], 4)

    def test_bounded_run_reports_clean_transition_sequence(self):
        result = run_recovery(
            [
                adv_snapshot({"hp": 10, "max_hp": 100}, [adv_item(1)]),
                adv_snapshot({"hp": 90, "max_hp": 100}, [adv_item(1, count=4)], revision=2),
            ],
        )
        self.assertTrue(result["ok"])
        self.assertFalse(result["transitions_truncated"])
        self.assertFalse(result["evidence_truncated"])
        events = [row["event"] for row in result["transitions"]]
        self.assertEqual(events, ["run_started", "use_sent", "use_result", "progress"])
        self.assertEqual(result["evidence"][0]["use_index"], 1)

    def test_knowledge_cache_resolves_each_class_once_across_uses(self):
        knowledge = CountingKnowledge(
            classes={"hp_recovery_delayed": (27001,)},
            malformed=[{"junk": True}],
        )
        consumables = RecordingConsumables()
        states = [adv_snapshot({"hp": 10, "max_hp": 100}, [adv_item(1, count=9)])]
        for index in range(1, 4):
            states.append(
                adv_snapshot({"hp": 10 + index * 20, "max_hp": 100},
                             [adv_item(1, count=9 - index)], revision=index + 1)
            )
        result = run_recovery(states, consumables=consumables, knowledge=knowledge)
        self.assertEqual(result["terminal_reason"], "resources_restored")
        self.assertEqual(result["uses"], 3)
        # The executor resolves every class in the preference once, then
        # caches across uses.
        self.assertEqual(sorted(set(knowledge.queries)),
                         sorted({"hp_recovery_delayed", "hp_instant"}))
        # The one malformed row is counted once per class resolution
        # (two classes in the preference), never silently used.
        self.assertEqual(result["detail"]["malformed_knowledge_records"], 2)


# ---------------------------------------------------------------------------
# AutoHunt recovery integration: config, stop codes, metrics, lease ownership
# ---------------------------------------------------------------------------

def autohunt_config_value(**overrides):
    value = {
        "area": {"type": "circle", "map_index": 1,
                 "center": {"x": 1000, "y": 1000}, "radius": 1000},
        "target": {"allowed_races": [101]},
        "loot": {"enabled": False},
        "duration_seconds": 5,
        "stop_conditions": {"poll_seconds": 0.05},
    }
    value.update(overrides)
    return value


def scripted_recovery(reason, **overrides):
    result = {
        "ok": reason in SUCCESS_REASONS,
        "terminal_reason": reason,
        "owner": "autohunt-test",
        "uses": 0,
        "revive_attempts": 0,
        "observations": 1,
        "no_progress_streak": 0,
        "elapsed_seconds": 0.01,
        "session_generation": 0,
        "map_generation": 7,
        "view_revision_first": 1,
        "view_revision_last": 4,
        "resources_targeted": [],
        "transitions": [],
        "transitions_truncated": False,
        "evidence": [],
        "evidence_truncated": False,
        "detail": {},
    }
    result.update(overrides)
    return result


class CapturingExecutor:
    def __init__(self, results):
        self.results = list(results)
        self.calls = []

    def run(self, config, owner, *, cancel=None, deadline=None):
        call = {"owner": owner, "cancel": cancel, "deadline": deadline, "config": config}
        self.calls.append(call)
        index = min(len(self.calls) - 1, len(self.results) - 1)
        return self.results[index]


def make_probe_job(recovery_mapping, executor):
    clock = FakeClock()
    parsed = autohunt.AutoHuntConfig.from_mapping(
        autohunt_config_value(recovery=recovery_mapping)
    )
    job = autohunt.AutoHuntJob(layer=object(), config=parsed, clock=clock,
                               sleeper=clock.sleep, recovery_executor=executor)
    return job, clock


class AutoHuntRecoveryAdversarialTests(unittest.TestCase):
    def test_config_rejects_unknown_top_level_and_recovery_fields(self):
        with self.assertRaises(ActionError) as caught:
            autohunt.AutoHuntConfig.from_mapping(autohunt_config_value(cooldown_seconds=5))
        self.assertEqual(caught.exception.code, "invalid_config")
        with self.assertRaises(ActionError):
            autohunt.AutoHuntConfig.from_mapping(
                autohunt_config_value(recovery={"hp_trigger_percent": 50,
                                                "cooldown_seconds": 5})
            )
        with self.assertRaises(ActionError):
            autohunt.AutoHuntConfig.from_mapping(autohunt_config_value(recovery="enabled"))

    def test_legacy_config_has_no_recovery_and_survives_roundtrip(self):
        parsed = autohunt.AutoHuntConfig.from_mapping(autohunt_config_value())
        self.assertIsNone(parsed.recovery)
        self.assertIsNone(parsed.as_dict()["recovery"])

    def test_every_failed_terminal_maps_to_stable_stop_code(self):
        unmapped = sorted(
            reason for reason in RECOVERY_TERMINAL_REASONS - SUCCESS_REASONS
            if reason not in autohunt._RECOVERY_STOP_CODES
        )
        self.assertEqual(unmapped, [])

    def test_successful_terminals_never_appear_in_stop_codes(self):
        overlap = sorted(set(autohunt._RECOVERY_STOP_CODES) & SUCCESS_REASONS)
        self.assertEqual(overlap, [])

    def test_recovery_runs_under_job_owner_with_hunt_deadline(self):
        executor = CapturingExecutor([scripted_recovery("resources_restored", uses=1)])
        job, _ = make_probe_job({"hp_trigger_percent": 50}, executor)
        low_view = {"player": {"hp": 10, "max_hp": 100}}
        self.assertTrue(job._recovery_decision(low_view, 1234.5, "pre_attack"))
        self.assertEqual(len(executor.calls), 1)
        self.assertEqual(executor.calls[0]["owner"], job.job_id)
        self.assertEqual(executor.calls[0]["deadline"], 1234.5)
        self.assertTrue(callable(executor.calls[0]["cancel"]))

    def test_metrics_fold_into_bounded_history_with_truncation(self):
        executor = CapturingExecutor([
            scripted_recovery("resources_restored", uses=2, revive_attempts=1,
                              elapsed_seconds=0.5, observations=3),
        ])
        job, _ = make_probe_job({"hp_trigger_percent": 50}, executor)
        low_view = {"player": {"hp": 10, "max_hp": 100}}
        for _ in range(autohunt.MAX_JOB_RECOVERY_HISTORY + 2):
            self.assertTrue(job._recovery_decision(low_view, job.clock() + 999.0, "probe"))
        summary = job.status()["recovery"]
        self.assertEqual(summary["attempts"], autohunt.MAX_JOB_RECOVERY_HISTORY + 2)
        self.assertEqual(summary["successes"], summary["attempts"])
        self.assertEqual(summary["item_uses"], 2 * summary["attempts"])
        self.assertEqual(summary["revive_attempts"], summary["attempts"])
        self.assertEqual(summary["observations"], 3 * summary["attempts"])
        self.assertEqual(len(summary["history"]), autohunt.MAX_JOB_RECOVERY_HISTORY)
        self.assertTrue(summary["history_truncated"])
        self.assertEqual(summary["last_terminal_reason"], "resources_restored")

    def test_cancellation_token_reflects_job_event(self):
        executor = CapturingExecutor([scripted_recovery("cancelled")])
        job, _ = make_probe_job({"hp_trigger_percent": 50}, executor)
        job._cancel_event.set()
        with self.assertRaises(ActionError):
            job._recovery_decision({"player": {"hp": 10, "max_hp": 100}}, 999.0, "probe")
        self.assertTrue(executor.calls[0]["cancel"]())

    def test_alive_untriggered_view_skips_executor_entirely(self):
        executor = CapturingExecutor([])
        job, _ = make_probe_job({"hp_trigger_percent": 50}, executor)
        self.assertFalse(
            job._recovery_decision({"player": {"hp": 90, "max_hp": 100}}, 999.0, "probe")
        )
        self.assertEqual(executor.calls, [])
        self.assertEqual(job.recovery_attempts, 0)


# ---------------------------------------------------------------------------
# Public server schemas and boundary plumbing
# ---------------------------------------------------------------------------

_MODULE_SPEC = importlib.util.spec_from_file_location(
    "metin_agent_server_adv", HERE / "server.py"
)
server = importlib.util.module_from_spec(_MODULE_SPEC)
sys.modules["metin_agent_server_adv"] = server
_MODULE_SPEC.loader.exec_module(server)
del sys.modules["metin_agent_server_adv"]


class _EnvKnowledgeArtifact:
    """Writes one valid synthetic artifact and points the server env at it."""

    def __enter__(self):
        document = artifact_document(
            items={"27001": knowledge_item()},
            points=default_points(),
        )
        handle = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
        json.dump(document, handle)
        handle.close()
        self.path = handle.name
        self._patcher = unittest.mock.patch.dict(
            os.environ, {"M2_STATIC_KNOWLEDGE_PATH": self.path}
        )
        self._patcher.start()
        return self

    def __exit__(self, *exception):
        self._patcher.stop()
        os.unlink(self.path)


@unittest.skipUnless(HAS_JSONSCHEMA, "jsonschema is unavailable")
class ServerSchemaContractTests(unittest.TestCase):
    def validate(self, schema, instance):
        validator = jsonschema.Draft202012Validator(schema)
        return sorted(validator.iter_errors(instance), key=lambda error: list(error.path))

    def test_recovery_config_schema_bounds_match_runtime(self):
        schema = server.RECOVERY_CONFIG_SCHEMA
        self.assertEqual(self.validate(schema, {"hp_trigger_percent": 1}), [])
        self.assertEqual(self.validate(schema, {
            "sp_trigger_percent": 100,
            "max_uses": 64,
            "no_progress_limit": 16,
            "max_revive_attempts": 4,
            "hp_reserve_count": 200,
        }), [])
        for bad in (
            {"hp_trigger_percent": 0},
            {"hp_trigger_percent": 101},
            {"max_uses": 65},
            {"no_progress_limit": 17},
            {"max_revive_attempts": 5},
            {"hp_reserve_count": 201},
            {"hp_trigger_percent": 50, "unknown_field": True},
            {},
        ):
            self.assertTrue(self.validate(schema, bad), bad)

    def test_autohunt_schema_is_closed_against_unknown_fields(self):
        schema = server.AUTOHUNT_CONFIG_SCHEMA
        good = {"area": {"center": {"x": 0, "y": 0}, "radius": 10}}
        self.assertEqual(self.validate(schema, good), [])
        self.assertTrue(self.validate(schema, {
            "area": {"center": {"x": 0, "y": 0}, "radius": 10}, "teleport": True,
        }))
        self.assertTrue(self.validate(schema, {
            "area": {"center": {"x": 0, "y": 0}, "radius": 0},
        }))

    def test_consumable_schema_enforces_slot_xor_handle(self):
        schema = server.CONSUMABLE_USE_SCHEMA
        self.assertEqual(self.validate(schema, {"character": "c", "slot": 89}), [])
        self.assertEqual(self.validate(schema, {"character": "c", "handle": {
            "window": "inventory", "cell": 1, "generation": 1,
            "first_seen_revision": 0, "view_revision": 0,
            "session_generation": 1, "signature": "s"}}), [])
        self.assertTrue(self.validate(schema, {"character": "c"}))
        self.assertTrue(self.validate(schema, {"character": "c", "slot": 1, "handle": {}}))

    def test_new_tool_schemas_are_closed_and_publicly_named(self):
        expected = {
            "metin_knowledge_metadata", "metin_knowledge_item",
            "metin_knowledge_search_items", "metin_knowledge_point",
            "metin_knowledge_affect", "metin_use_consumable",
            "metin_recovery_run", "metin_autohunt_start",
        }
        names = {tool["name"] for tool in server.TOOLS}
        self.assertTrue(expected <= names)
        for tool in server.TOOLS:
            self.assertTrue(tool["name"].startswith("metin_"), tool["name"])
            self.assertNotIn("verifier", tool["name"])
            self.assertNotIn("lab", tool["name"])
        for name in expected:
            tool = next(item for item in server.TOOLS if item["name"] == name)
            self.assertIs(tool["inputSchema"].get("additionalProperties"), False, name)

    def test_recovery_run_argument_contract_and_typed_config_error(self):
        with self.assertRaisesRegex(server.BridgeError, "requires character and config"):
            server.tool_call(None, "metin_recovery_run", {"character": "c"}, object())
        with self.assertRaisesRegex(server.BridgeError, "must be a recovery configuration"):
            server.tool_call(None, "metin_recovery_run",
                             {"character": "c", "config": "fast"}, object())
        with self.assertRaises(server.RecoveryConfigError) as caught:
            server.tool_call(None, "metin_recovery_run",
                             {"character": "c",
                              "config": {"hp_trigger_percent": 50, "bogus": 1}},
                             object())
        self.assertEqual(caught.exception.recovery_code, "invalid_config")

    def test_knowledge_status_redacts_private_host_path(self):
        with _EnvKnowledgeArtifact() as environment:
            client = server.M2Client(
                type("C", (), {"call": staticmethod(lambda *a: {"ok": True})})()
            )
            self.assertIn(str(environment.path), str(client._knowledge_store._source))
            status = client.knowledge_status()
            self.assertTrue(status["available"])
            self.assertIsNone(status["artifact"]["source"])

    def test_public_error_text_redacts_host_paths(self):
        cleaned = server._public_error_text("open failed for /opt/m2agent/fixture.json")
        self.assertNotIn("/opt", cleaned)
        self.assertIn("[redacted]", cleaned)
        error = server.KnowledgeQueryError("boom", "artifact_unavailable",
                                           {"path": "/usr/private/store.json"})
        self.assertNotIn("/usr", error.details["path"])


# ---------------------------------------------------------------------------
# Contract-required source absences (policy constants, vnums, cooldowns)
# ---------------------------------------------------------------------------

class SourceDisciplineTests(unittest.TestCase):
    POTION_VNUM_LITERALS = ("27001", "27002", "27003", "27004", "27005", "27006",
                            "70020", "71018")

    def test_policy_modules_embed_no_potion_vnums(self):
        for module_name in ("recovery.py", "autohunt.py"):
            source = (HERE / module_name).read_text(encoding="utf-8")
            for literal in self.POTION_VNUM_LITERALS:
                self.assertNotIn(literal, source, f"{module_name} embeds vnum {literal}")

    def test_no_invented_cooldown_constants(self):
        pattern = re.compile(r"cooldown\w*\s*=", re.IGNORECASE)
        for module_name in ("semantic_consumables.py", "recovery.py", "autohunt.py"):
            source = (HERE / module_name).read_text(encoding="utf-8")
            self.assertIsNone(pattern.search(source), module_name)

    def test_policy_preferences_stay_inside_generated_vocabulary(self):
        for preference in (DEFAULT_HP_PREFERENCE, DEFAULT_SP_PREFERENCE):
            self.assertTrue(preference)
            for usage_class in preference:
                self.assertIn(usage_class, knowledge.USAGE_CLASSES)
                self.assertNotIn(usage_class, UNSUPPORTED_USAGE_CLASSES)


if __name__ == "__main__":
    unittest.main()
