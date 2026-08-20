from __future__ import annotations

import importlib.util
import tempfile
import unittest
from pathlib import Path


SCRIPT = Path(__file__).with_name("compare-client-protocol.py")
SPEC = importlib.util.spec_from_file_location("compare_client_protocol", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


class ClientProtocolComparisonTests(unittest.TestCase):
    def write_header(self, contents: str) -> Path:
        temporary = tempfile.NamedTemporaryFile(mode="w", suffix=".h", delete=False, encoding="utf-8")
        temporary.write(contents)
        temporary.close()
        self.addCleanup(Path(temporary.name).unlink, missing_ok=True)
        return Path(temporary.name)

    def test_headers_accept_enum_and_define_forms(self) -> None:
        header = self.write_header(
            "enum {\n"
            " HEADER_CG_ENUM = 7,\n"
            " HEADER_GC_ENUM = 0x08\n"
            "};\n"
            "#define HEADER_CG_DEFINE 9\n"
        )
        by_name, by_direction = MODULE.parse_headers(header)
        self.assertEqual(by_name["HEADER_CG_ENUM"], {7})
        self.assertEqual(by_name["HEADER_GC_ENUM"], {8})
        self.assertEqual(by_name["HEADER_CG_DEFINE"], {9})
        self.assertEqual(by_direction["cg"], {"HEADER_CG_ENUM", "HEADER_CG_DEFINE"})

    def test_structs_use_packed_wire_layout_and_resolve_array_constants(self) -> None:
        header = self.write_header(
            "enum {\n"
            " ID_MAX_NUM = 30,\n"
            " PASS_MAX_NUM = 16\n"
            "};\n"
            "typedef struct command_attack {\n"
            " BYTE header;\n"
            " BYTE bType;\n"
            " DWORD dwVictimVID;\n"
            " BYTE tail;\n"
            " BYTE tail2;\n"
            "} TPacketCGAttack;\n"
            "typedef struct command_login2 {\n"
            " BYTE header;\n"
            " char name[ID_MAX_NUM + 1];\n"
            " DWORD login_key;\n"
            " DWORD adwClientKey[4];\n"
            "} TPacketCGLogin2;\n"
        )
        constants = MODULE.parse_integer_constants(header.read_text())
        structs = MODULE.parse_structs(header, constants)
        attack = structs["TPacketCGAttack"]
        login = structs["TPacketCGLogin2"]
        self.assertTrue(attack["layout_complete"])
        self.assertEqual(attack["struct_size"], 8)
        self.assertEqual(attack["fields"][2]["offset"], 2)
        self.assertEqual(login["struct_size"], 52)
        self.assertEqual(login["fields"][1]["size"], 31)
        self.assertEqual(login["fields"][2]["offset"], 32)

    def test_header_comparison_excludes_unsupported_server_packets(self) -> None:
        result = MODULE.compare_headers(
            [
                {"direction": "cg", "header": 1, "name": "Unsupported", "supported": False},
                {"direction": "gc", "header": 2, "name": "Required", "supported": True},
            ],
            {"HEADER_CG_UNUSED": {1}, "HEADER_GC_OTHER": {3}},
        )
        self.assertEqual(result["skipped_unsupported_packets"][0]["header"], 1)
        self.assertEqual(result["missing_server_headers"][0]["header"], 2)

    def test_header_comparison_accepts_audited_character_update_alias(self) -> None:
        result = MODULE.compare_headers(
            [{"direction": "gc", "header": 24, "name": "character-update"}],
            {"HEADER_GC_CHARACTER_UPDATE2": {117}},
        )
        self.assertEqual(result["missing_server_headers"], [])
        self.assertEqual(result["aliased_server_headers"][0]["candidate_headers"], [117])


if __name__ == "__main__":
    unittest.main()
