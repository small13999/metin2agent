import re
import subprocess
import tempfile
import unittest
from pathlib import Path

import check_shell_syntax


class ShellDialectTests(unittest.TestCase):
    def test_selects_declared_shell(self):
        cases = {
            "#!/bin/sh\n": "sh",
            "#!/bin/bash\n": "bash",
            "#!/usr/bin/env sh\n": "sh",
            "#!/usr/bin/env -S bash -eu\n": "bash",
        }
        for shebang, expected in cases.items():
            with self.subTest(shebang=shebang):
                self.assertEqual(check_shell_syntax.shell_dialect("script", shebang.encode()), expected)

    def test_rejects_shell_extension_without_shell_shebang(self):
        with self.assertRaisesRegex(ValueError, "no supported"):
            check_shell_syntax.shell_dialect("script.sh", b"echo nope\n")

    def test_public_ci_third_party_actions_use_full_commit_ids(self):
        workflow = (Path(__file__).parents[1] / ".github" / "workflows" / "public-ci.yml").read_text(encoding="utf-8")
        action_refs = re.findall(r"(?m)^\s*uses:\s*[^@\s]+@([^\s#]+)", workflow)
        self.assertTrue(action_refs)
        for reference in action_refs:
            self.assertRegex(reference, r"^[0-9a-f]{40}$")


class ShellIndexTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)

    def stage(self, relative, content):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        subprocess.run(["git", "add", "--", relative], cwd=self.root, check=True)
        return path

    def test_checks_extensionless_shell_program(self):
        self.stage("bin/exceptional", "#!/bin/sh\nif then\n")
        failures = check_shell_syntax.check(self.root)
        self.assertTrue(any("bin/exceptional (sh -n)" in failure for failure in failures))

    def test_uses_staged_blob_not_worktree_copy(self):
        path = self.stage("script.sh", "#!/usr/bin/env bash\nif then\n")
        path.write_text("#!/usr/bin/env bash\ntrue\n", encoding="utf-8")
        failures = check_shell_syntax.check(self.root)
        self.assertTrue(any("script.sh (bash -n)" in failure for failure in failures))


if __name__ == "__main__":
    unittest.main()
