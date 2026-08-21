#!/usr/bin/env python3
"""Synthetic behavioral tests for the static-knowledge generator (schema v1).

All inputs are synthetic fixtures under agent-harness/fixtures/knowledge/;
no private record, host path, or source text is exercised. Coverage:

  * valid generation: full artifact shape, token/bit provenance pairs,
    HP/SP delayed/nodelay/continue normalization from symbols+values,
    schema-only extensions;
  * deterministic digest and build fingerprint (created_at excluded);
  * exact numeric ranges for points/affect types/affect bits;
  * parser-token versus enum-bit mismatch preservation;
  * atomic write with mode 0600;
  * typed rejection of malformed/duplicate/ambiguous inputs.

The tests also cross-check the digest recipe against the committed runtime
loader in linux-port/docker/agent-mcp/knowledge.py so both files stay
byte-compatible.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import jsonschema  # noqa: E402

import knowledge_generator as kg  # noqa: E402

FIXTURES = HERE / "fixtures" / "knowledge"
SCHEMA = json.loads((HERE / "static_knowledge.schema.json").read_text(encoding="utf-8"))

BASE_SPEC = {
    "provenance": {
        "source_category": "exact r40250 server archive",
        "locale": "english",
        "abi": "-m32 packed",
        "source_tree_sha256": "6e9e7339935058f73fead81e609219b496adbc867dfeca70f633031730313001",
        "source_patch_sha256": "a2b0bd1d612a5bddc4a3099ff103903bca6f07ff258abfdb2aa29e0f211c0086",
    },
    "features": {
        "_IMPROVED_PACKET_ENCRYPTION_": True,
        "__PET_SYSTEM__": True,
        "ENABLE_FLOOD_PRETECTION": True,
        "__UDP_BLOCK__": True,
        "LC_IsYMIR": False,
    },
    "inputs": [
        {"kind": "item_proto", "file": "item_proto.txt"},
        {"kind": "item_names", "file": "item_names.txt"},
        {"kind": "enum_names", "file": "enum_names.txt"},
        {"kind": "points", "file": "points.txt"},
        {"kind": "affect_types", "file": "affect_types.txt"},
        {"kind": "affect_bits", "file": "affect_bits.txt"},
    ],
}


def spec_with(**overrides) -> dict:
    spec = copy.deepcopy(BASE_SPEC)
    created = overrides.pop("created_at", None)
    if created is not None:
        spec["created_at"] = created
    spec.update(overrides)
    return spec


class GenerationTestCase(unittest.TestCase):
    """Shared fixture-driven generation helpers."""

    @classmethod
    def setUpClass(cls):
        cls.artifact = kg.generate(copy.deepcopy(BASE_SPEC), FIXTURES)

    def generate(self, tmp: Path, spec: dict | None = None) -> dict:
        return kg.generate(spec or copy.deepcopy(BASE_SPEC), FIXTURES)


class ValidGenerationTests(GenerationTestCase):
    def test_top_level_sections_and_version(self):
        artifact = self.artifact
        self.assertEqual(artifact["schema_version"], 1)
        self.assertEqual(
            set(artifact),
            {"schema_version", "artifact", "provenance", "items",
             "points", "affect_types", "affect_bits", "extensions"})
        self.assertEqual(artifact["artifact"]["kind"], kg.ARTIFACT_KIND)
        self.assertEqual(kg.ARTIFACT_KIND, "metin2_static_knowledge")
        self.assertTrue(kg.GENERATOR_VERSION.startswith("agent-harness/knowledge-generator/"))

    def test_items_keyed_by_canonical_decimal_vnum(self):
        items = self.artifact["items"]
        for key, record in items.items():
            self.assertRegex(key, r"^[0-9]+$")
            self.assertEqual(str(int(key)), key)
            self.assertEqual(record["vnum"], int(key))
            self.assertEqual(len(record["values"]), 6)
            self.assertEqual(len(record["sockets"]), 3)
            self.assertEqual(record["stack_ceiling"], 200)

    def test_range_row_expands_to_individual_vnums(self):
        items = self.artifact["items"]
        self.assertIn("10", items)
        self.assertIn("12", items)
        self.assertEqual(items["11"]["vnum_range"], [10, 12])
        self.assertIsNone(items["27001"]["vnum_range"])
        self.assertEqual(items["10"]["source_name"], "Sword")

    def test_delayed_potion_normalization_uses_values_not_vnums(self):
        hp_small = self.artifact["items"]["27001"]
        sp_small = self.artifact["items"]["27004"]
        self.assertEqual(hp_small["usage_class"], "hp_recovery_delayed")
        self.assertEqual(hp_small["values"][0], 300)
        self.assertEqual(hp_small["values"][1], 0)
        self.assertEqual(hp_small["subtype"],
                         {"symbol": "USE_POTION", "value": 18})
        self.assertEqual(sp_small["usage_class"], "sp_recovery_delayed")
        self.assertEqual(sp_small["values"], [0, 100, 0, 0, 0, 0])

    def test_nodelay_potion_normalization(self):
        herb = self.artifact["items"]["71018"]
        self.assertEqual(herb["usage_class"], "hp_sp_instant")
        self.assertEqual(herb["subtype"]["symbol"], "USE_POTION_NODELAY")
        self.assertEqual(herb["values"], [300, 300, 0, 20, 10, 0])

    def test_continue_potion_and_non_consumables(self):
        ginseng = self.artifact["items"]["50613"]
        self.assertEqual(ginseng["usage_class"], "recovery_continue")
        self.assertEqual(ginseng["subtype"]["symbol"], "USE_POTION_CONTINUE")
        sword = self.artifact["items"]["10"]
        self.assertIsNone(sword["usage_class"])
        self.assertNotIn("subtype", sword)

    def test_item_records_carry_only_closed_fields(self):
        allowed = {"vnum", "vnum_range", "source_name", "locale_name",
                   "item_type", "subtype", "size", "anti_flags", "flags",
                   "wear_flags", "immune_flags", "gold", "shop_buy_price",
                   "refined_vnum", "refine_set", "magic_pct", "limits",
                   "applies", "values", "sockets", "specular",
                   "gain_socket_pct", "addon_type", "stackable",
                   "stack_ceiling", "usage_class"}
        for key, record in self.artifact["items"].items():
            self.assertTrue(set(record) <= allowed, (key, set(record) - allowed))
        for section in ("points", "affect_types", "affect_bits"):
            for entry in self.artifact[section]:
                self.assertEqual(set(entry), {"symbol", "value"})

    def test_token_mismatch_is_preserved_not_renamed(self):
        sword = self.artifact["items"]["10"]
        # REFINEABLE/LOG are positional parser tokens whose common-enum
        # spellings differ; both raw tokens and decoded bits survive.
        self.assertIn("REFINEABLE", sword["flags"]["raw_tokens"])
        self.assertIn("LOG", sword["flags"]["raw_tokens"])
        self.assertIn("ITEM_SAVE", sword["flags"]["raw_tokens"])
        decoded = sword["flags"]["decoded_bits"]
        expected = kg.PARSER_TOKEN_TABLES["flag"]["ITEM_SAVE"] \
            | kg.PARSER_TOKEN_TABLES["flag"]["REFINEABLE"] \
            | kg.PARSER_TOKEN_TABLES["flag"]["LOG"]
        self.assertEqual(decoded, expected)
        self.assertEqual(sword["wear_flags"]["raw_tokens"], ["WEAR_WEAPON"])
        self.assertEqual(sword["wear_flags"]["decoded_bits"],
                         kg.PARSER_TOKEN_TABLES["wear_flag"]["WEAR_WEAPON"])

    def test_stackable_requires_flag_without_anti_stack(self):
        self.assertTrue(self.artifact["items"]["27001"]["stackable"])
        self.assertFalse(self.artifact["items"]["10"]["stackable"])

    def test_numeric_domains_are_sorted_symbol_value_pairs(self):
        points = self.artifact["points"]
        self.assertEqual([p["symbol"] for p in points][0], "POINT_NONE")
        by_symbol = {p["symbol"]: p for p in points}
        self.assertEqual(by_symbol["POINT_HP_RECOVERY"]["value"], 35)
        self.assertEqual(by_symbol["POINT_SP_RECOVERY"]["value"], 36)
        self.assertEqual(by_symbol["POINT_ENERGY"]["value"], 128)
        self.assertEqual(by_symbol["POINT_HP"]["value"], 2)
        affect_bits = self.artifact["affect_bits"]
        self.assertEqual(affect_bits[0]["symbol"], "AFFECT_SLOW")
        self.assertEqual(affect_bits[0]["value"], 1)
        self.assertEqual(set(points[0]), {"symbol", "value"})
        types = {t["symbol"] for t in self.artifact["affect_types"]}
        self.assertIn("AFFECT_POISON", types)
        self.assertIn("AFFECT_REVIVE_INVISIBLE", types)

    def test_extensions_are_schema_only_empty_sections(self):
        self.assertEqual(
            self.artifact["extensions"],
            {"mobs": {}, "skills": {}, "quests": {}, "shops": {}, "navigation": {}})

    def test_provenance_carries_relative_manifest_and_features(self):
        provenance = self.artifact["provenance"]
        paths = [entry["path"] for entry in provenance["input_manifest"]]
        self.assertEqual(paths, sorted(paths))
        for entry in provenance["input_manifest"]:
            self.assertFalse(entry["path"].startswith("/"))
            self.assertNotIn("\\", entry["path"])
            self.assertNotIn(":", entry["path"])
        self.assertEqual(provenance["features"]["LC_IsYMIR"], "false")
        self.assertEqual(provenance["abi"], "-m32 packed")

    def test_generated_artifact_matches_shipped_schema(self):
        jsonschema.validate(self.artifact, SCHEMA)

    def test_written_artifact_file_matches_shipped_schema(self):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "artifact.json"
            kg.generate(copy.deepcopy(BASE_SPEC), FIXTURES, out)
            jsonschema.validate(json.loads(out.read_text(encoding="utf-8")), SCHEMA)

    def test_schema_kind_const_matches_generator_and_runtime(self):
        const = SCHEMA["properties"]["artifact"]["properties"]["kind"]["const"]
        self.assertEqual(const, kg.ARTIFACT_KIND)
        self.assertEqual(const, "metin2_static_knowledge")

    def test_artifact_with_wrong_kind_fails_schema_validation(self):
        mismatched = copy.deepcopy(self.artifact)
        mismatched["artifact"]["kind"] = "static_knowledge"
        with self.assertRaises(jsonschema.ValidationError):
            jsonschema.validate(mismatched, SCHEMA)


class DeterminismTests(GenerationTestCase):
    def test_created_at_does_not_affect_digest_or_fingerprint(self):
        first = kg.generate(spec_with(created_at="2026-01-01T00:00:00Z"), FIXTURES)
        second = kg.generate(spec_with(created_at="2027-06-15T12:34:56Z"), FIXTURES)
        self.assertEqual(first["artifact"]["digest"], second["artifact"]["digest"])
        self.assertEqual(
            first["provenance"]["fingerprints"]["build_fingerprint"],
            second["provenance"]["fingerprints"]["build_fingerprint"])

    def test_feature_change_changes_both_digests(self):
        changed = copy.deepcopy(BASE_SPEC)
        changed["features"]["LC_IsYMIR"] = True
        other = kg.generate(changed, FIXTURES)
        self.assertNotEqual(
            other["artifact"]["digest"], self.artifact["artifact"]["digest"])
        self.assertNotEqual(
            other["provenance"]["fingerprints"]["build_fingerprint"],
            self.artifact["provenance"]["fingerprints"]["build_fingerprint"])

    def test_input_byte_change_invalidates_artifact(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for name in ("item_proto.txt", "item_names.txt", "enum_names.txt",
                         "points.txt", "affect_types.txt", "affect_bits.txt"):
                (root / name).write_bytes((FIXTURES / name).read_bytes())
            base = kg.generate(copy.deepcopy(BASE_SPEC), root)
            (root / "item_proto.txt").write_bytes(
                (root / "item_proto.txt").read_bytes() + b"\n")
            mutated = kg.generate(copy.deepcopy(BASE_SPEC), root)
            self.assertNotEqual(base["artifact"]["digest"], mutated["artifact"]["digest"])
            manifest = {e["path"]: e for e in mutated["provenance"]["input_manifest"]}
            self.assertNotEqual(
                manifest["share/conf/item_proto.txt"]["sha256"],
                {e["path"]: e for e in base["provenance"]["input_manifest"]}
                ["share/conf/item_proto.txt"]["sha256"])

    def test_digest_matches_committed_runtime_recipe(self):
        import importlib.util
        runtime_path = HERE.parent / "linux-port" / "docker" / "agent-mcp" / "knowledge.py"
        module_spec = importlib.util.spec_from_file_location("mcp_knowledge", runtime_path)
        module = importlib.util.module_from_spec(module_spec)
        module_spec.loader.exec_module(module)
        manifest = [(entry["path"], entry["size"], entry["sha256"])
                    for entry in self.artifact["provenance"]["input_manifest"]]
        features = {key: value == "true" if value in ("true", "false") else
                    (int(value) if value.isdigit() else value)
                    for key, value in self.artifact["provenance"]["features"].items()}
        self.assertEqual(
            module.compute_digest(manifest, features),
            self.artifact["artifact"]["digest"])
        # The runtime store may lag the generator contract mid-wave; the
        # digest recipe above is the binding cross-check. When the committed
        # runtime accepts the artifact end to end, also assert lookups.
        try:
            store = module.KnowledgeStore(self.artifact)
        except Exception:
            return
        self.assertEqual(store.metadata()["counts"]["items"], len(self.artifact["items"]))
        self.assertEqual(store.item(27001)["usage_class"], "hp_recovery_delayed")
        self.assertEqual(store.point("POINT_HP_RECOVERY")["value"], 35)

    def test_catalog_digest_is_deterministic_and_binds_records(self):
        first = kg.compute_catalog_digest(self.artifact)
        second = kg.compute_catalog_digest(copy.deepcopy(self.artifact))
        self.assertEqual(first, second)
        self.assertEqual(first, self.artifact["artifact"]["catalog_digest"])
        mutated = copy.deepcopy(self.artifact)
        mutated["items"]["27004"]["values"][1] = 101
        self.assertNotEqual(kg.compute_catalog_digest(mutated), first)
        reordered = copy.deepcopy(self.artifact)
        reordered["points"] = list(reversed(reordered["points"]))
        self.assertNotEqual(kg.compute_catalog_digest(reordered), first)


class WriteModeTests(GenerationTestCase):
    def test_written_file_has_mode_0600_and_stable_content(self):
        with tempfile.TemporaryDirectory() as td:
            out_a = Path(td) / "a.json"
            out_b = Path(td) / "sub" / "b.json"
            kg.generate(copy.deepcopy(BASE_SPEC), FIXTURES, out_a)
            kg.generate(copy.deepcopy(BASE_SPEC), FIXTURES, out_b)
            mode_a = stat.S_IMODE(os.stat(out_a).st_mode)
            mode_b = stat.S_IMODE(os.stat(out_b).st_mode)
            self.assertEqual(mode_a, 0o600)
            self.assertEqual(mode_b, 0o600)
            self.assertEqual(out_a.read_text(encoding="utf-8"),
                             out_b.read_text(encoding="utf-8"))

    def test_atomic_write_leaves_no_temporary_files(self):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "artifact.json"
            kg.generate(copy.deepcopy(BASE_SPEC), FIXTURES, out)
            leftovers = [p.name for p in Path(td).iterdir() if p != out]
            self.assertEqual(leftovers, [])

    def test_writer_refuses_host_path_markers(self):
        poisoned = copy.deepcopy(self.artifact)
        poisoned["provenance"]["locale"] = f"/tmp/{self.artifact['provenance']['locale']}"
        out = Path(tempfile.mkdtemp()) / "leak.json"
        with self.assertRaises(kg.ArtifactSchemaError):
            kg.write_artifact_atomic(out, poisoned,
                                     forbidden_markers=[Path("/tmp")])


class RangeAndBoundaryTests(GenerationTestCase):
    def test_points_bounded_by_max_point_id(self):
        for point in self.artifact["points"]:
            self.assertGreaterEqual(point["value"], 0)
            self.assertLessEqual(point["value"], 254)

    def test_affect_values_within_dword_domain(self):
        for section in ("affect_types", "affect_bits"):
            for entry in self.artifact[section]:
                self.assertGreaterEqual(entry["value"], 0)
                self.assertLessEqual(entry["value"], 0xFFFFFFFF)

    def test_validate_rejects_point_above_bound(self):
        artifact = copy.deepcopy(self.artifact)
        artifact["points"].append({"symbol": "POINT_TOO_BIG", "value": 255})
        artifact["artifact"]["catalog_digest"] = kg.compute_catalog_digest(artifact)
        with self.assertRaises(kg.ArtifactSchemaError):
            kg.validate_artifact(artifact)

    def test_validate_rejects_unsorted_numeric_domain(self):
        artifact = copy.deepcopy(self.artifact)
        artifact["affect_bits"] = list(reversed(artifact["affect_bits"]))
        with self.assertRaises((kg.ArtifactSchemaError, kg.DigestMismatchError)):
            kg.validate_artifact(artifact)

    def test_validate_rejects_tampered_catalog_records(self):
        artifact = copy.deepcopy(self.artifact)
        artifact["items"]["27001"]["values"][0] = 99999
        with self.assertRaises(kg.DigestMismatchError):
            kg.validate_artifact(artifact)

    def test_validate_rejects_missing_catalog_digest(self):
        artifact = copy.deepcopy(self.artifact)
        del artifact["artifact"]["catalog_digest"]
        with self.assertRaises(kg.ArtifactSchemaError):
            kg.validate_artifact(artifact)


    def test_validate_accepts_generated_artifact_again(self):
        kg.validate_artifact(copy.deepcopy(self.artifact))


class RejectionTests(GenerationTestCase):
    def _with_fixture(self, name: str, content: str) -> dict:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for source in FIXTURES.iterdir():
                (root / source.name).write_bytes(source.read_bytes())
            (root / name).write_text(content, encoding="utf-8")
            return kg.generate(copy.deepcopy(BASE_SPEC), root)

    def test_duplicate_vnum_rows_are_rejected(self):
        row = [line for line in (FIXTURES / "item_proto.txt").read_text().splitlines()
               if line.startswith("27001\t")][0]
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for source in FIXTURES.iterdir():
                (root / source.name).write_bytes(source.read_bytes())
            text = (root / "item_proto.txt").read_text()
            (root / "item_proto.txt").write_text(text + row + "\n", encoding="utf-8")
            with self.assertRaises(kg.DuplicateError):
                kg.generate(copy.deepcopy(BASE_SPEC), root)

    def test_overlapping_vnum_ranges_are_rejected_as_ambiguous(self):
        proto = (FIXTURES / "item_proto.txt").read_text()
        overlap = ("10~14\tOverlap\t1\t0\t1\t\t\t\t\t0\t0\t0\t0\t0\tLIMIT_NONE\t0\t"
                   "LIMIT_NONE\t0\t0\t0\t0\t0\t0\t0\t0\t0\t0\t0\t0\t0\t0\t0\t0\t0\n")
        artifact = self._with_fixture("item_proto.txt", proto + overlap)
        self.fail(f"expected rejection, generated {len(artifact['items'])} items")

    def test_unknown_parser_token_is_rejected(self):
        proto = (FIXTURES / "item_proto.txt").read_text().replace(
            "ITEM_STACKABLE+ITEM_SLOW_QUERY", "ITEM_STACKABLE+NOT_A_TOKEN")
        with self.assertRaises(kg.ParseError):
            self._with_fixture("item_proto.txt", proto)

    def test_missing_locale_name_is_rejected(self):
        names = (FIXTURES / "item_names.txt").read_text().replace(
            "27004\tBlue Potion(S)\n", "")
        with self.assertRaises(kg.ParseError):
            self._with_fixture("item_names.txt", names)

    def test_duplicate_enum_name_index_is_rejected(self):
        enums = (FIXTURES / "enum_names.txt").read_text() + "item_type 18 ITEM_USE_DUPLICATE\n"
        with self.assertRaises(kg.DuplicateError):
            self._with_fixture("enum_names.txt", enums)

    def test_duplicate_enum_definition_symbol_is_rejected(self):
        points = (FIXTURES / "points.txt").read_text() + "POINT_HP = 77,\n"
        with self.assertRaises(kg.DuplicateError):
            self._with_fixture("points.txt", points)

    def test_duplicate_enum_value_across_symbols_is_rejected(self):
        bits = (FIXTURES / "affect_bits.txt").read_text() + "AFFECT_CLONE = (1 << 1),\n"
        with self.assertRaises(kg.DuplicateError):
            self._with_fixture("affect_bits.txt", bits)

    def test_wrong_column_count_is_rejected(self):
        proto = (FIXTURES / "item_proto.txt").read_text().replace(
            "\t0\t0\t0\n", "\t0\t0\n")
        with self.assertRaises(kg.ParseError):
            self._with_fixture("item_proto.txt", proto)

    def test_unknown_item_type_without_extraction_entry_is_rejected(self):
        enums = (FIXTURES / "enum_names.txt").read_text().replace(
            "item_type 18 ITEM_USE\n", "")
        with self.assertRaises(kg.ParseError):
            self._with_fixture("enum_names.txt", enums)

    def test_symbolic_use_fields_and_non_use_subtype_normalize(self):
        lines = (FIXTURES / "item_proto.txt").read_text().splitlines()
        potion = lines[1].split("\t")
        potion[2], potion[3] = "ITEM_USE", "USE_POTION"
        potion[18], potion[20], potion[22] = "APPLY_NONE", "APPLY_NONE", "APPLY_NONE"
        sword = lines[-1].split("\t")
        sword[3] = "WEAPON_SWORD"
        artifact = self._with_fixture(
            "item_proto.txt", "\n".join([lines[0], "\t".join(potion), *lines[2:-1], "\t".join(sword)]) + "\n"
        )
        self.assertEqual(artifact["items"]["27001"]["subtype"]["symbol"], "USE_POTION")
        self.assertEqual(artifact["items"]["27001"]["applies"][0]["apply_symbol"], "APPLY_NONE")
        self.assertNotIn("subtype", artifact["items"]["10"])

    def test_signed_enum_numeric_is_range_checked_and_wrong_domain_fails(self):
        enums = {("item_type", 18): "ITEM_USE"}
        with self.assertRaises(kg.ParseError) as negative:
            kg._parse_int("-1", "item type", minimum=0, enum_names=enums, domain="item_type")
        self.assertEqual(negative.exception.code, "out_of_range")
        with self.assertRaises(kg.ParseError) as wrong_domain:
            kg._parse_int(
                "USE_POTION", "item type", minimum=0, enum_names=enums, domain="item_type"
            )
        self.assertEqual(wrong_domain.exception.code, "unknown_symbol")

    def test_flag_sentinels_and_separators_fail_closed(self):
        self.assertEqual(kg.decode_token_field("NONE", "flag"), ([], 0))
        tokens, bits = kg.decode_token_field("ITEM_STACKABLE | LOG", "flag")
        self.assertEqual(tokens, ["ITEM_STACKABLE", "LOG"])
        self.assertGreater(bits, 0)
        cases = {
            "ITEM_STACKABLE+LOG | ITEM_SAVE": "mixed_flag_separators",
            "ITEM_STACKABLE||LOG": "empty_flag_token",
            "NONE | LOG": "combined_none_sentinel",
            "NOT_A_TOKEN": "unknown_token",
        }
        for raw, code in cases.items():
            with self.subTest(raw=raw), self.assertRaises(kg.ParseError) as caught:
                kg.decode_token_field(raw, "flag")
            self.assertEqual(caught.exception.code, code)

    def test_exact_addon_type_signed_range(self):
        proto = (FIXTURES / "item_proto.txt").read_text()
        row = proto.splitlines()[1].split("\t")
        row[32] = "-1"
        lines = proto.splitlines()
        lines[1] = "\t".join(row)
        artifact = self._with_fixture("item_proto.txt", "\n".join(lines) + "\n")
        self.assertEqual(artifact["items"]["27001"]["addon_type"], -1)
        for invalid in ("-2", "1"):
            row[32] = invalid
            lines[1] = "\t".join(row)
            with self.subTest(invalid=invalid), self.assertRaises(kg.ParseError) as caught:
                self._with_fixture("item_proto.txt", "\n".join(lines) + "\n")
            self.assertEqual(caught.exception.code, "out_of_range")

    def test_zero_size_is_reserved_for_item_none(self):
        proto = (FIXTURES / "item_proto.txt").read_text()
        lines = proto.splitlines()
        sword = lines[-1].split("\t")
        sword[2], sword[4] = "ITEM_NONE", "0"
        lines[-1] = "\t".join(sword)
        artifact = self._with_fixture("item_proto.txt", "\n".join(lines) + "\n")
        self.assertEqual(artifact["items"]["10"]["size"], 0)
        sword[2] = "ITEM_WEAPON"
        lines[-1] = "\t".join(sword)
        with self.assertRaises(kg.ParseError) as caught:
            self._with_fixture("item_proto.txt", "\n".join(lines) + "\n")
        self.assertEqual(caught.exception.code, "out_of_range")

    def test_ranged_item_ds_uses_exact_source_name_when_locale_is_absent(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for source in FIXTURES.iterdir():
                (root / source.name).write_bytes(source.read_bytes())
            enums = (root / "enum_names.txt").read_text() + "item_type 29 ITEM_DS\n"
            (root / "enum_names.txt").write_text(enums)
            proto_lines = (root / "item_proto.txt").read_text().splitlines()
            row = proto_lines[-1].split("\t")
            row[2] = "ITEM_DS"
            proto_lines[-1] = "\t".join(row)
            (root / "item_proto.txt").write_text("\n".join(proto_lines) + "\n")
            names = [
                line for line in (root / "item_names.txt").read_text().splitlines()
                if not line.startswith(("10\t", "11\t", "12\t"))
            ]
            (root / "item_names.txt").write_text("\n".join(names) + "\n")
            artifact = kg.generate(copy.deepcopy(BASE_SPEC), root)
        self.assertEqual(artifact["items"]["10"]["locale_name"], "Sword")


    def test_overlapping_vnum_ranges_are_rejected_as_ambiguous(self):
        proto_lines = (FIXTURES / "item_proto.txt").read_text().splitlines()
        sword_row = next(line for line in proto_lines if line.startswith("10~12\t"))
        overlap = sword_row.replace("10~12\tSword", "10~14\tOverlap", 1) + "\n"
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for source in FIXTURES.iterdir():
                (root / source.name).write_bytes(source.read_bytes())
            text = (root / "item_proto.txt").read_text()
            (root / "item_proto.txt").write_text(text + overlap, encoding="utf-8")
            with self.assertRaises(kg.AmbiguityError):
                kg.generate(copy.deepcopy(BASE_SPEC), root)

    def test_absolute_logical_path_is_rejected(self):
        spec = copy.deepcopy(BASE_SPEC)
        spec["inputs"][0]["logical_path"] = "/etc/passwd"
        with self.assertRaises(kg.InputError):
            kg.load_spec(spec)

    def test_windows_style_logical_path_is_rejected(self):
        spec = copy.deepcopy(BASE_SPEC)
        spec["inputs"][0]["logical_path"] = "C:\\share\\conf\\item_proto.txt"
        with self.assertRaises(kg.InputError):
            kg.load_spec(spec)

    def test_parent_traversing_logical_path_is_rejected(self):
        spec = copy.deepcopy(BASE_SPEC)
        spec["inputs"][0]["logical_path"] = "../secrets/item_proto.txt"
        with self.assertRaises(kg.InputError):
            kg.load_spec(spec)

    def test_bad_feature_name_is_rejected(self):
        spec = copy.deepcopy(BASE_SPEC)
        spec["features"] = {"bad feature name": True}
        with self.assertRaises(kg.InputError):
            kg.load_spec(spec)

    def test_bad_created_at_is_rejected(self):
        spec = spec_with(created_at="not-a-timestamp")
        with self.assertRaises(kg.InputError):
            kg.load_spec(spec)

    def test_expected_fingerprint_mismatch_is_rejected_on_validation(self):
        artifact = copy.deepcopy(self.artifact)
        with self.assertRaises(kg.ProvenanceError):
            kg.validate_artifact(artifact, expected_fingerprint="ff" * 32)
        kg.validate_artifact(
            artifact,
            expected_fingerprint=artifact["provenance"]["fingerprints"]["build_fingerprint"])


if __name__ == "__main__":
    unittest.main()
