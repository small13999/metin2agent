from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path


SCRIPT = Path(__file__).with_name("resolve-client-source.py")


class ClientSourceResolverTests(unittest.TestCase):
    def run_tool(self, *arguments: str, expect: int = 0) -> dict:
        result = subprocess.run(
            [sys.executable, str(SCRIPT), *arguments],
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, expect, result.stderr)
        stream = result.stdout if expect == 0 else result.stderr
        return json.loads(stream)

    def make_archive(self, root: Path, *, unsafe: bool = False) -> Path:
        archive = root / "ClientVS22.zip"
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as output:
            if unsafe:
                output.writestr("../escape.txt", "must not extract")
                return archive
            prefix = "Reference/Source/UserInterface/"
            files = {
                f"{prefix}Packet.h": "packet",
                f"{prefix}PythonNetworkStream.h": "stream",
                f"{prefix}PythonNetworkStream.cpp": "stream impl",
                f"{prefix}PythonNetworkStreamPhaseHandShake.cpp": "handshake",
                f"{prefix}PythonNetworkStreamPhaseGame.cpp": "game",
                f"{prefix}PythonPlayer.cpp": "player",
                f"{prefix}PythonPlayerEventHandler.cpp": "events",
                f"{prefix}PythonPlayerInput.cpp": "input",
                f"{prefix}PythonPlayerInputKeyboard.cpp": "keyboard",
                "Reference/Source/GameLib/GameLib.h": "game lib",
                "Reference/Source/EterBase/EterBase.h": "eter base",
                "Reference/client.sln": (
                    "Microsoft Visual Studio Solution File, Format Version 12.00\n"
                    'Project = "UserInterface", "vs_files\\UserInterface\\UserInterface.vcxproj"\n'
                ),
                "Reference/vs_files/UserInterface/UserInterface.vcxproj": "<Project></Project>",
            }
            for name, contents in files.items():
                output.writestr(name, contents)
            output.writestr("Reference/Source/README.txt", "owned reference")
        return archive
    def make_source_dir(self, root: Path) -> Path:
        source = root / "external"
        files = {
            "source/UserInterface/Packet.h": "packet",
            "source/UserInterface/PythonNetworkStream.h": "stream",
            "source/UserInterface/PythonNetworkStream.cpp": "stream impl",
            "source/UserInterface/PythonNetworkStreamPhaseHandShake.cpp": "handshake",
            "source/UserInterface/PythonNetworkStreamPhaseGame.cpp": "game",
            "source/UserInterface/PythonPlayer.cpp": "player",
            "source/UserInterface/PythonPlayerEventHandler.cpp": "events",
            "source/UserInterface/PythonPlayerInput.cpp": "input",
            "source/UserInterface/PythonPlayerInputKeyboard.cpp": "keyboard",
            "source/GameLib/GameLib.h": "game lib",
            "source/EterBase/EterBase.h": "eter base",
            "client.sln": (
                "Microsoft Visual Studio Solution File, Format Version 12.00\n"
                'Project = "UserInterface", "vs_files\\UserInterface\\UserInterface.vcxproj"\n'
            ),
            "vs_files/UserInterface/UserInterface.vcxproj": "<Project></Project>",
        }
        for relative, contents in files.items():
            target = source / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(contents, encoding="utf-8")
        return source

    def test_import_status_and_source_change(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            archive = self.make_archive(root)
            cache = root / "cache"
            imported = self.run_tool("import", "--archive", str(archive), "--cache", str(cache))
            self.assertEqual(imported["status"], "candidate")
            self.assertEqual(
                imported["status_dimensions"],
                {
                    "artifact": "present",
                    "integrity": "verified",
                    "provenance": "unpinned",
                    "source": "valid",
                    "compatibility": "untested",
                },
            )
            self.assertEqual(imported["blockers"], ["provenance_unpinned"])
            status = self.run_tool("status", "--cache", str(cache))
            self.assertEqual(status["status"], "candidate")
            self.assertEqual(status["status_dimensions"]["source"], "valid")
            marker = cache / "source/Reference/Source/UserInterface/Packet.h"
            marker.write_text("changed", encoding="utf-8")
            changed = self.run_tool("status", "--cache", str(cache))
            self.assertEqual(changed["status"], "source-changed")
            self.assertEqual(changed["status_dimensions"]["source"], "changed")
            self.assertIn("source_changed", changed["blockers"])
            self.run_tool("verify", "--cache", str(cache), expect=2)

    def test_absent_status_exposes_missing_artifact_dimension(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            status = self.run_tool("status", "--cache", str(Path(temporary) / "missing"))
            self.assertEqual(status["status"], "absent")
            self.assertEqual(status["status_dimensions"]["artifact"], "absent")
            self.assertEqual(status["status_dimensions"]["compatibility"], "untested")
            self.assertEqual(status["blockers"], ["source_absent"])


    def test_expected_digest_and_unsafe_archive_fail(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            archive = self.make_archive(root)
            cache = root / "cache"
            self.run_tool(
                "import",
                "--archive",
                str(archive),
                "--cache",
                str(cache),
                "--sha256",
                "0" * 64,
                expect=2,
            )
            unsafe_root = root / "unsafe"
            unsafe_root.mkdir()
            unsafe_archive = self.make_archive(unsafe_root, unsafe=True)
            self.run_tool("import", "--archive", str(unsafe_archive), "--cache", str(root / "unsafe-cache"), expect=2)

    def test_external_source_dir_is_not_deleted_by_clean(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            archive = self.make_archive(root)
            source = self.make_source_dir(root)
            cache = root / "cache"
            self.run_tool(
                "import",
                "--archive",
                str(archive),
                "--source-dir",
                str(source),
                "--cache",
                str(cache),
            )
            self.run_tool("clean", "--cache", str(cache))
            self.assertTrue(source.exists())
            self.assertFalse(cache.exists())

    def test_symlink_inputs_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            archive = self.make_archive(root)
            archive_link = root / "archive-link.zip"
            archive_link.symlink_to(archive)
            self.run_tool(
                "import",
                "--archive",
                str(archive_link),
                "--cache",
                str(root / "archive-cache"),
                expect=2,
            )

            source = self.make_source_dir(root)
            source_link = root / "source-link"
            source_link.symlink_to(source, target_is_directory=True)
            self.run_tool(
                "import",
                "--archive",
                str(archive),
                "--source-dir",
                str(source_link),
                "--cache",
                str(root / "source-cache"),
                expect=2,
            )

            clean_target = root / "clean-target"
            clean_target.mkdir()
            clean_link = root / "clean-link"
            clean_link.symlink_to(clean_target, target_is_directory=True)
            self.run_tool("clean", "--cache", str(clean_link), expect=2)
            self.assertTrue(clean_target.exists())


if __name__ == "__main__":
    unittest.main()
