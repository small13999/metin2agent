"""Synthetic tests for the bounded static-knowledge runtime.

Source-independent fixtures only: no private proto rows, locale records,
host paths, packet payloads, or verifier fields.  Run with:

    python3 -m unittest test_knowledge -v
"""

import copy
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from knowledge import (
    DEFAULT_SEARCH_LIMIT,
    USAGE_CLASSES,
    HP_RECOVERY_POINT_ID,
    MAX_ARTIFACT_BYTES,
    MAX_ITEM_VNUM,
    MAX_POINT_ID,
    MAX_SEARCH_LIMIT,
    SP_RECOVERY_POINT_ID,
    KnowledgeError,
    KnowledgeIntegrityError,
    KnowledgeSchemaError,
    KnowledgeStore,
    KnowledgeUnavailableError,
    compute_catalog_digest,
    compute_digest,
    load,
)


def digest_for(manifest, features):
    return compute_digest(manifest, features)


def artifact_document(
    *,
    items=None,
    points=None,
    affect_types=None,
    affect_bits=None,
    extensions=None,
    manifest=None,
    features=None,
    fingerprints=None,
    schema_version=1,
):
    manifest = list(manifest if manifest is not None else [
        {"path": "share/conf/item_proto.txt", "size": 10, "sha256": "a" * 64},
        {"path": "share/conf/item_names.txt", "size": 20, "sha256": "b" * 64},
    ])
    features = dict(features if features is not None else {
        "_IMPROVED_PACKET_ENCRYPTION_": True,
        "__PET_SYSTEM__": False,
        "ENABLE_FLOOD_PRETECTION": 1,
    })
    document = {
        "schema_version": schema_version,
        "artifact": {
            "kind": "metin2_static_knowledge",
            "generator_version": "test-gen-1",
            "created_at": "2026-01-01T00:00:00.000Z",
            "digest": digest_for(
                [(entry["path"], entry["size"], entry["sha256"]) for entry in manifest],
                features,
            ),
            "catalog_digest": compute_catalog_digest({
                "items": items if items is not None else {},
                "points": points if points is not None else [],
                "affect_types": affect_types if affect_types is not None else [],
                "affect_bits": affect_bits if affect_bits is not None else [],
                "extensions": extensions if extensions is not None else {
                    "mobs": {"ordered_columns": [{"index": 0, "name": "VNUM"}]},
                },
            }),
        },
        "provenance": {
            "source_category": "exact r40250 server archive",
            "locale": "test_locale",
            "abi": "i686",
            "input_manifest": manifest,
            "features": features,
            "fingerprints": dict(fingerprints if fingerprints is not None else {
                "build_fingerprint": "c" * 64,
            }),
        },
        "items": items if items is not None else {},
        "points": points if points is not None else [],
        "affect_types": affect_types if affect_types is not None else [],
        "affect_bits": affect_bits if affect_bits is not None else [],
        "extensions": extensions if extensions is not None else {
            "mobs": {"ordered_columns": [{"index": 0, "name": "VNUM"}]},
        },
    }
    return document


def token_bits(bits=0, tokens=("ITEM_TUNABLE",)):
    return {"raw_tokens": list(tokens), "decoded_bits": bits}


def item_record(vnum, name="Red Potion", usage_class="hp_instant", **extra):
    record = {
        "vnum": vnum,
        "vnum_range": None,
        "source_name": name + "(NPC)",
        "locale_name": name,
        "item_type": {"symbol": "ITEM_USE", "value": 10},
        "subtype": {"symbol": "USE_POTION", "value": 1},
        "size": 1,
        "anti_flags": token_bits(0, ("ANTI_DROP",)),
        "flags": token_bits(0, ("STACKABLE",)),
        "wear_flags": token_bits(0, ()),
        "immune_flags": token_bits(0, ()),
        "gold": 50,
        "shop_buy_price": 100,
        "refined_vnum": 0,
        "refine_set": 0,
        "magic_pct": 0,
        "limits": [],
        "applies": [],
        "values": [300, 0, 0, 0, 0, 0],
        "sockets": [0, 0, 0],
        "specular": 0,
        "gain_socket_pct": 0,
        "addon_type": 0,
        "stackable": True,
        "stack_ceiling": 200,
        "usage_class": usage_class,
    }
    record.update(extra)
    return record


class KnowledgeFixtureMixin:
    def make_store(self, **kwargs):
        return KnowledgeStore(artifact_document(**kwargs))


class KnowledgeLookupTests(KnowledgeFixtureMixin, unittest.TestCase):
    def setUp(self):
        self.store = self.make_store(
            items={
                "27001": item_record(27001, name="Red Potion(S)", usage_class="hp_instant"),
                "27004": item_record(27004, name="Blue Potion(S)", usage_class="sp_instant"),
                "1000": item_record(1000, name="Sword", usage_class=None),
            },
            points=[
                {"symbol": "POINT_HP", "value": 5},
                {"symbol": "POINT_HP_RECOVERY", "value": HP_RECOVERY_POINT_ID},
                {"symbol": "POINT_SP_RECOVERY", "value": SP_RECOVERY_POINT_ID},
            ],
            affect_types=[{"symbol": "AFFECT_SPEED_UP", "value": 1}],
            affect_bits=[{"symbol": "AFF_SPEED_UP", "value": 3}],
        )

    def test_exact_item_lookup_by_vnum(self):
        record = self.store.item(27001)
        self.assertEqual(record["vnum"], 27001)
        self.assertEqual(record["usage_class"], "hp_instant")
        self.assertEqual(self.store.item(1000)["vnum"], 1000)

    def test_metadata_counts_and_provenance_summary(self):
        meta = self.store.metadata()
        self.assertEqual(meta["counts"], {"items": 3, "points": 3, "affect_types": 1, "affect_bits": 1})
        self.assertEqual(meta["provenance"]["locale"], "test_locale")
        self.assertEqual(meta["provenance"]["input_count"], 2)
        self.assertEqual(meta["extensions"], ["mobs"])
        self.assertNotIn("input_manifest", meta["provenance"])

    def test_unknown_item_is_unavailable_not_guessed(self):
        with self.assertRaises(KnowledgeUnavailableError) as caught:
            self.store.item(999999)
        self.assertEqual(caught.exception.code, "unknown_item")
        with self.assertRaises(KnowledgeError) as caught:
            self.store.item(-1)
        self.assertEqual(caught.exception.code, "invalid_argument")
        with self.assertRaises(KnowledgeError):
            self.store.item(True)
        with self.assertRaises(KnowledgeError):
            self.store.item(MAX_ITEM_VNUM + 1)

    def test_search_by_usage_class_ordered_and_bounded(self):
        results = self.store.search_items(usage_class="hp_instant")
        self.assertEqual([record["vnum"] for record in results], [27001])
        everything = self.store.search_items(usage_class="hp_instant", query="potion")
        self.assertEqual([record["vnum"] for record in everything], [27001])

    def test_search_query_matches_names_casefold(self):
        results = self.store.search_items(query="BLUE POTION")
        self.assertEqual([record["vnum"] for record in results], [27004])
        none = self.store.search_items(query="shield")
        self.assertEqual(none, [])

    def test_search_requires_a_selector_no_dump_endpoint(self):
        with self.assertRaises(KnowledgeError) as caught:
            self.store.search_items()
        self.assertEqual(caught.exception.code, "invalid_argument")

    def test_point_lookup_by_id_and_symbol(self):
        by_id = self.store.point(HP_RECOVERY_POINT_ID)
        by_symbol = self.store.point("POINT_HP_RECOVERY")
        self.assertEqual(by_id, by_symbol)
        self.assertEqual(by_symbol["symbol"], "POINT_HP_RECOVERY")
        self.assertEqual(by_symbol["value"], 35)
        with self.assertRaises(KnowledgeUnavailableError) as caught:
            self.store.point("POINT_DOES_NOT_EXIST")
        self.assertEqual(caught.exception.code, "unknown_point")
        with self.assertRaises(KnowledgeUnavailableError):
            self.store.point(MAX_POINT_ID)

    def test_point_identifier_bounds_fail_closed(self):
        with self.assertRaises(KnowledgeError) as caught:
            self.store.point(MAX_POINT_ID + 1)
        self.assertEqual(caught.exception.code, "invalid_argument")
        with self.assertRaises(KnowledgeError):
            self.store.point(1.5)
        with self.assertRaises(KnowledgeError):
            self.store.point(None)

    def test_affect_lookup_separate_namespaces_with_domain_tag(self):
        affect_type = self.store.affect("AFFECT_SPEED_UP")
        self.assertEqual(affect_type["domain"], "affect_type")
        self.assertEqual(affect_type["value"], 1)
        affect_bit = self.store.affect(3)
        self.assertEqual(affect_bit["domain"], "affect_bit")
        self.assertEqual(affect_bit["symbol"], "AFF_SPEED_UP")
        with self.assertRaises(KnowledgeUnavailableError):
            self.store.affect("AFF_UNKNOWN")

    def test_affect_ambiguous_cross_namespace_value_fails_closed(self):
        store = self.make_store(
            affect_types=[{"symbol": "AFFECT_X", "value": 7}],
            affect_bits=[{"symbol": "AFF_X", "value": 7}],
        )
        with self.assertRaises(KnowledgeIntegrityError) as caught:
            store.affect(7)
        self.assertEqual(caught.exception.code, "ambiguous_affect")


class KnowledgeSearchBoundTests(KnowledgeFixtureMixin, unittest.TestCase):
    def test_limit_bounds_and_deterministic_ordering(self):
        items = {str(vnum): item_record(vnum, name=f"Potion {vnum:05d}", usage_class="hp_instant")
                 for vnum in (300, 100, 200)}
        store = self.make_store(items=items)
        results = store.search_items(usage_class="hp_instant", limit=2)
        self.assertEqual([record["vnum"] for record in results], [100, 200])
        full = store.search_items(usage_class="hp_instant", limit=MAX_SEARCH_LIMIT)
        self.assertEqual([record["vnum"] for record in full], [100, 200, 300])
        for bad_limit in (0, -1, MAX_SEARCH_LIMIT + 1, True, 2.5, "10"):
            with self.assertRaises(KnowledgeError) as caught:
                store.search_items(usage_class="hp_instant", limit=bad_limit)
            self.assertEqual(caught.exception.code, "invalid_argument")

    def test_default_limit_is_the_agreed_twenty(self):
        items = {str(vnum): item_record(vnum, name=f"P{vnum}", usage_class="sp_instant")
                 for vnum in range(1, 60)}
        store = self.make_store(items=items)
        self.assertEqual(len(store.search_items(usage_class="sp_instant")), DEFAULT_SEARCH_LIMIT)


class KnowledgeSchemaRejectionTests(KnowledgeFixtureMixin, unittest.TestCase):
    def test_unsupported_schema_version_rejected(self):
        for version in (0, 2, "1", None, 1.0):
            with self.assertRaises(KnowledgeSchemaError) as caught:
                self.make_store(schema_version=version)
            self.assertEqual(caught.exception.code, "unsupported_schema_version" if isinstance(version, int) else "malformed_artifact")

    def test_missing_section_and_unknown_section_rejected(self):
        document = artifact_document()
        del document["points"]
        with self.assertRaises(KnowledgeSchemaError) as caught:
            KnowledgeStore(document)
        self.assertEqual(caught.exception.code, "malformed_artifact")
        document = artifact_document()
        document["mobs"] = []
        with self.assertRaises(KnowledgeSchemaError):
            KnowledgeStore(document)

    def test_unsupported_artifact_kind_rejected(self):
        for kind, code in (
            ("other_kind", "unsupported_artifact_kind"),
            ("", "malformed_record"),
            (None, "malformed_record"),
            (7, "malformed_record"),
        ):
            document = artifact_document()
            document["artifact"]["kind"] = kind
            with self.assertRaises(KnowledgeSchemaError) as caught:
                KnowledgeStore(document)
            self.assertEqual(caught.exception.code, code)

    def test_exact_artifact_kind_accepted(self):
        store = self.make_store()
        self.assertEqual(store.metadata()["artifact"]["kind"], "metin2_static_knowledge")

    def test_apply_index_domain_distinguished_from_slot(self):
        record = item_record(27010, applies=[
            {"slot": 0, "apply_index": 91, "apply_symbol": "APPLY_RESIST_SWORD", "point_symbol": None, "value": 5},
        ])
        self.make_store(items={"27010": record})
        for bad in (-1, 255, True):
            entry = {"slot": 0, "apply_index": bad, "apply_symbol": "APPLY_X", "point_symbol": None, "value": 1}
            with self.assertRaises(KnowledgeSchemaError) as caught:
                self.make_store(items={"27011": item_record(27011, applies=[entry])})
            self.assertEqual(caught.exception.code, "malformed_record")
        with self.assertRaises(KnowledgeSchemaError) as caught:
            self.make_store(items={"27012": item_record(27012, applies=[
                {"slot": 3, "apply_index": 0, "apply_symbol": "APPLY_NONE", "point_symbol": None, "value": 0},
            ])})
        self.assertEqual(caught.exception.code, "malformed_record")

    def test_addon_type_range_is_minus_one_to_zero(self):
        self.make_store(items={"27020": item_record(27020, addon_type=-1)})
        for bad in (-2, 1, 7):
            with self.assertRaises(KnowledgeSchemaError) as caught:
                self.make_store(items={"27021": item_record(27021, addon_type=bad)})
            self.assertEqual(caught.exception.code, "malformed_record")

    def test_size_zero_reserved_for_item_none(self):
        none_record = item_record(27030)
        none_record["item_type"] = {"symbol": "ITEM_NONE", "value": 0}
        none_record["size"] = 0
        self.make_store(items={"27030": none_record})
        with self.assertRaises(KnowledgeSchemaError) as caught:
            self.make_store(items={"27031": item_record(27031, size=0)})
        self.assertEqual(caught.exception.code, "malformed_record")
        with self.assertRaises(KnowledgeSchemaError) as caught:
            self.make_store(items={"27032": item_record(27032, size=256)})
        self.assertEqual(caught.exception.code, "malformed_record")

    def test_malformed_records_rejected(self):
        with self.assertRaises(KnowledgeSchemaError):
            self.make_store(items={"abc": item_record(1)})
        with self.assertRaises(KnowledgeSchemaError):
            self.make_store(items={"007": item_record(7)})
        with self.assertRaises(KnowledgeSchemaError):
            self.make_store(items={"10": {"vnum": 11}})
        with self.assertRaises(KnowledgeSchemaError):
            self.make_store(points=[{"symbol": "POINT_HP"}])
        with self.assertRaises(KnowledgeSchemaError):
            self.make_store(points=[{"symbol": "POINT HP", "value": 5}])
        with self.assertRaises(KnowledgeSchemaError):
            self.make_store(points=[{"symbol": "POINT_HP", "value": True}])
        with self.assertRaises(KnowledgeSchemaError):
            self.make_store(points=[{"symbol": "POINT_HP", "value": MAX_POINT_ID + 1}])
        with self.assertRaises(KnowledgeSchemaError):
            self.make_store(affect_types=[{"symbol": "AFFECT_X", "value": -1}])
        with self.assertRaises(KnowledgeSchemaError):
            document = artifact_document()
            document["provenance"]["input_manifest"][0]["sha256"] = "nothex"
            KnowledgeStore(document)
        with self.assertRaises(KnowledgeSchemaError):
            document = artifact_document()
            document["artifact"]["digest"] = "z" * 64
            KnowledgeStore(document)

    def test_duplicate_keys_rejected(self):
        with self.assertRaises(KnowledgeIntegrityError) as caught:
            self.make_store(points=[
                {"symbol": "POINT_HP", "value": 5},
                {"symbol": "POINT_HP", "value": 6},
            ])
        self.assertEqual(caught.exception.code, "duplicate_key")
        with self.assertRaises(KnowledgeIntegrityError):
            self.make_store(points=[
                {"symbol": "POINT_HP", "value": 5},
                {"symbol": "POINT_MP", "value": 5},
            ])
        with self.assertRaises(KnowledgeIntegrityError):
            self.make_store(manifest=[
                {"path": "share/conf/item_proto.txt", "size": 1, "sha256": "a" * 64},
                {"path": "share/conf/item_proto.txt", "size": 2, "sha256": "b" * 64},
            ])

    def test_host_path_shapes_in_manifest_rejected(self):
        for path in ("/etc/passwd", "C:\\item_proto.txt", "../escape.txt", "a/../b.txt", "./x"):
            with self.assertRaises(KnowledgeIntegrityError) as caught:
                self.make_store(manifest=[{"path": path, "size": 1, "sha256": "a" * 64}])
            self.assertEqual(caught.exception.code, "invalid_input_path")

    def test_verifier_and_database_fields_never_enter_artifacts(self):
        for field in ("verifier_only", "db_id", "raw_packet", "secret"):
            record = item_record(27001)
            record[field] = 123
            with self.assertRaises(KnowledgeIntegrityError) as caught:
                self.make_store(items={"27001": record})
            self.assertEqual(caught.exception.code, "forbidden_field_rejected")


class KnowledgeDigestFingerprintTests(KnowledgeFixtureMixin, unittest.TestCase):
    def test_digest_mismatch_detected(self):
        document = artifact_document()
        document["artifact"]["digest"] = "0" * 64
        with self.assertRaises(KnowledgeIntegrityError) as caught:
            KnowledgeStore(document)
        self.assertEqual(caught.exception.code, "digest_mismatch")

    def test_digest_covers_features_and_manifest_ordering(self):
        manifest = [
            {"path": "b.txt", "size": 2, "sha256": "2" * 64},
            {"path": "a.txt", "size": 1, "sha256": "1" * 64},
        ]
        features = {"B_FLAG": False, "A_FLAG": True}
        document = artifact_document(manifest=manifest, features=features)
        KnowledgeStore(document)  # sorted rendering must verify
        shuffled = artifact_document(
            manifest=list(reversed(manifest)),
            features={"A_FLAG": True, "B_FLAG": False},
        )
        self.assertEqual(shuffled["artifact"]["digest"], document["artifact"]["digest"])
        changed = artifact_document(manifest=manifest, features=features)
        # A feature flip after generation must invalidate the declared digest.
        changed["provenance"]["features"]["A_FLAG"] = False
        with self.assertRaises(KnowledgeIntegrityError):
            KnowledgeStore(changed)

    def test_fingerprint_match_and_mismatch_case_insensitive(self):
        store = self.make_store(fingerprints={"build_fingerprint": "C" * 64})
        store.check_fingerprint("c" * 64)
        with self.assertRaises(KnowledgeIntegrityError) as caught:
            store.check_fingerprint("d" * 64)
        self.assertEqual(caught.exception.code, "fingerprint_mismatch")

    def test_load_fingerprint_argument_enforced(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "knowledge.json"
            path.write_text(json.dumps(artifact_document()), encoding="utf-8")
            store = load(path, expected_fingerprint="c" * 64)
            self.assertEqual(store.metadata()["counts"]["items"], 0)
            with self.assertRaises(KnowledgeIntegrityError):
                load(path, expected_fingerprint="d" * 64)

    def test_missing_fingerprint_declaration_fails_closed(self):
        store = self.make_store(fingerprints={})
        with self.assertRaises(KnowledgeIntegrityError) as caught:
            store.check_fingerprint("c" * 64)
        self.assertEqual(caught.exception.code, "fingerprint_unavailable")

    def test_catalog_digest_required_and_recomputed(self):
        document = artifact_document()
        del document["artifact"]["catalog_digest"]
        with self.assertRaises(KnowledgeSchemaError) as caught:
            KnowledgeStore(document)
        self.assertIn(caught.exception.code, {"malformed_artifact", "malformed_record"})
        document = artifact_document()
        document["artifact"]["catalog_digest"] = "0" * 64
        with self.assertRaises(KnowledgeIntegrityError) as caught:
            KnowledgeStore(document)
        self.assertEqual(caught.exception.code, "catalog_digest_mismatch")

    def test_catalog_mutation_invalidates_catalog_digest(self):
        for mutate in (
            lambda doc: doc["items"]["27001"].update({"gold": 999}),
            lambda doc: doc["points"].append({"symbol": "POINT_EXTRA", "value": 200}),
            lambda doc: doc["affect_types"].pop(),
            lambda doc: doc["affect_bits"][0].update({"value": 4}),
            lambda doc: doc["extensions"].update({"mobs": {"constants": {}}}),
            lambda doc: doc["extensions"].update({"skills": {}}),
        ):
            document = artifact_document(
                items={"27001": item_record(27001)},
                points=[{"symbol": "POINT_HP", "value": 5}],
                affect_types=[{"symbol": "AFFECT_X", "value": 1}],
                affect_bits=[{"symbol": "AFF_X", "value": 3}],
            )
            mutate(document)
            with self.assertRaises(KnowledgeIntegrityError) as caught:
                KnowledgeStore(document)
            self.assertEqual(caught.exception.code, "catalog_digest_mismatch")

    def test_innocuous_looking_tampering_is_bound(self):
        # Reordering keys or re-encoding values changes the canonical JSON
        # and must fail; only byte-equal catalogs verify.
        document = artifact_document(items={"27001": item_record(27001)})
        KnowledgeStore(document)
        reordered = artifact_document(items={"27001": item_record(27001)})
        record = reordered["items"]["27001"]
        keys = sorted(record.keys(), reverse=True)
        reordered["items"]["27001"] = {key: record[key] for key in keys}
        KnowledgeStore(reordered)  # canonical JSON is key-order independent
        coerced = artifact_document(items={"27001": item_record(27001)})
        coerced["items"]["27001"]["stackable"] = 1
        with self.assertRaises(KnowledgeSchemaError):
            KnowledgeStore(coerced)




class KnowledgeFileLoadingTests(unittest.TestCase):
    def test_missing_file_is_unavailable(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "absent.json"
            with self.assertRaises(KnowledgeUnavailableError) as caught:
                load(missing)
            self.assertEqual(caught.exception.code, "artifact_unavailable")

    def test_malformed_json_and_duplicate_json_keys_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            broken = Path(tmp) / "broken.json"
            broken.write_text("{not json", encoding="utf-8")
            with self.assertRaises(KnowledgeSchemaError) as caught:
                load(broken)
            self.assertEqual(caught.exception.code, "malformed_json")
            duplicate = Path(tmp) / "duplicate.json"
            duplicate.write_text('{"schema_version": 1, "schema_version": 1}', encoding="utf-8")
            with self.assertRaises(KnowledgeIntegrityError) as caught:
                load(duplicate)
            self.assertEqual(caught.exception.code, "duplicate_key")

    def test_artifact_byte_ceiling_is_64_mib(self):
        self.assertEqual(MAX_ARTIFACT_BYTES, 64 * 1024 * 1024)

    def test_oversized_artifact_rejected_without_loading(self):
        with tempfile.TemporaryDirectory() as tmp:
            huge = Path(tmp) / "huge.json"
            with open(huge, "wb") as handle:
                handle.seek(MAX_ARTIFACT_BYTES)
                handle.write(b" ")
            with self.assertRaises(KnowledgeSchemaError) as caught:
                load(huge)
            self.assertEqual(caught.exception.code, "artifact_too_large")


class KnowledgeImmutabilityTests(KnowledgeFixtureMixin, unittest.TestCase):
    def test_accessor_results_are_defensive_copies(self):
        store = self.make_store(
            items={"27001": item_record(27001)},
            points=[{"symbol": "POINT_HP", "value": 5}],
            affect_types=[{"symbol": "AFFECT_X", "value": 1}],
        )
        record = store.item(27001)
        record["locale_name"] = "tampered"
        record["injected"] = True
        self.assertEqual(store.item(27001)["locale_name"], "Red Potion")
        self.assertNotIn("injected", store.item(27001))
        meta = store.metadata()
        meta["counts"]["items"] = 999
        meta["artifact"]["digest"] = "f" * 64
        self.assertEqual(store.metadata()["counts"]["items"], 1)
        point = store.point("POINT_HP")
        point["value"] = 77
        self.assertEqual(store.point("POINT_HP")["value"], 5)
        affect = store.affect("AFFECT_X")
        affect["domain"] = "smuggled"
        self.assertEqual(store.affect("AFFECT_X")["domain"], "affect_type")
        results = store.search_items(usage_class="hp_instant")
        results[0]["vnum"] = 1
        self.assertEqual(store.search_items(usage_class="hp_instant")[0]["vnum"], 27001)

    def test_constructor_snapshots_caller_document(self):
        document = artifact_document(items={"27001": item_record(27001)})
        store = KnowledgeStore(document)
        # Mutating the caller's document after construction must not change
        # verified store state.
        document["items"]["27001"]["locale_name"] = "mutated"
        document["items"]["27002"] = item_record(27002)
        document["provenance"]["features"]["NEW_FLAG"] = True
        self.assertEqual(store.item(27001)["locale_name"], "Red Potion")
        with self.assertRaises(KnowledgeUnavailableError):
            store.item(27002)
        self.assertIsNone(store.metadata()["provenance"]["features"].get("NEW_FLAG"))

    def test_public_surface_returns_fresh_bounded_objects(self):
        store = self.make_store(items={"27001": item_record(27001)})
        for name in ("metadata", "item", "search_items", "point", "affect"):
            self.assertTrue(callable(getattr(store, name)))
        self.assertIsNot(store.item(27001), store.item(27001))
        meta = store.metadata()
        self.assertNotIn("input_manifest", meta["provenance"])
        self.assertNotIn("items", meta)


if __name__ == "__main__":
    unittest.main()
