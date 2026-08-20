import importlib.util
import subprocess
import tempfile
import unittest
from pathlib import Path


MODULE_PATH = Path(__file__).with_name("public_tree_secret_check.py")
SPEC = importlib.util.spec_from_file_location("public_tree_secret_check", MODULE_PATH)
CHECK = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(CHECK)


class PublicTreeSecretCheckTests(unittest.TestCase):
    def test_rejects_deployment_password_assignment(self):
        violations = CHECK.text_violations("deploy.env.example", "M2_DB_PASSWORD=not-a-placeholder")
        self.assertTrue(any("literal value" in item for item in violations))

    def test_rejects_fixture_password_assignment_even_in_test_source(self):
        source = "bot_" + "password=" + repr("live-looking-value")
        violations = CHECK.text_violations("test_fixture.py", source)
        self.assertTrue(any("literal fixture password" in item for item in violations))

    def test_allows_empty_templates_and_generated_references(self):
        text = "M2_DB_PASSWORD=\nM2_PANEL_PASSWORD=${M2_PANEL_PASSWORD:-}\n"
        self.assertEqual(CHECK.text_violations(".env.example", text), [])

    def test_demo_allowance_is_exact_and_path_scoped(self):
        demo = "Both demo users have password `" + ("123" + "456789") + "`."
        self.assertEqual(CHECK.text_violations("TUTORIAL.md", demo), [])
        self.assertNotEqual(CHECK.text_violations("deployment.md", demo), [])

    def test_rejects_generated_secret_paths(self):
        self.assertTrue(CHECK.path_violations("agent-harness/runs/example/secrets.json"))
        self.assertTrue(CHECK.path_violations("linux-port/docker/agent-mcp/.fixture-credentials.json"))


class PublicTreeIndexRegressionTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.git("init", "-q")
        self.git("config", "user.email", "scanner@example.invalid")
        self.git("config", "user.name", "Scanner Test")
        self.write(
            ".gitignore",
            "\n".join((
                "agent-harness/runs/",
                "linux-port/reference-harness/runs/",
                "linux-port/docker/.agent-private/",
                "linux-port/docker/agent-mcp/.fixture-credentials.json",
                "linux-port/docker/agent-mcp/*.trace.jsonl",
            )) + "\n",
        )
        self.write("README.txt", "public fixture\n")
        self.git("add", "--", ".gitignore", "README.txt")
        self.git("commit", "-qm", "fixture")

    def git(self, *arguments):
        return subprocess.run(
            ["git", *arguments],
            cwd=self.root,
            check=True,
            capture_output=True,
        )

    def write(self, relative, content):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path

    def stage(self, relative, content):
        path = self.write(relative, content)
        self.git("add", "--", relative)
        return path

    def test_clean_committed_repository_passes(self):
        self.assertEqual(CHECK.scan(self.root), [])

    def test_staged_private_key_sentinel_is_rejected_from_index(self):
        path = self.stage("fixture.txt", "-----BEGIN " + "PRIVATE KEY-----\n")
        path.write_text("working tree is clean\n", encoding="utf-8")
        self.assertTrue(any("private key material" in item for item in CHECK.scan(self.root)))

    def test_staged_fixture_password_literal_is_rejected(self):
        literal = "bot_" + "password=" + repr("scanner-" + "candidate-value")
        self.stage("test_fixture.py", literal + "\n")
        self.assertTrue(any("literal fixture password" in item for item in CHECK.scan(self.root)))

    def test_staged_generated_artifact_path_is_rejected(self):
        self.stage("output/traces/session.txt", "sanitized\n")
        self.assertTrue(any("dangerous tracked path" in item for item in CHECK.scan(self.root)))

    def test_published_demo_value_is_path_scoped(self):
        demo = "Both demo users have password `" + ("123" + "456789") + "`.\n"
        self.stage("TUTORIAL.md", demo)
        self.assertEqual(CHECK.scan(self.root), [])
        self.stage("deployment.txt", demo)
        self.assertTrue(any("outside its path-scoped" in item for item in CHECK.scan(self.root)))

    def test_untracked_unrelated_user_file_is_not_scanned(self):
        literal = "bot_" + "password=" + repr("scanner-" + "untracked-value")
        self.write("user-notes.txt", literal + "\n")
        self.assertEqual(CHECK.scan(self.root), [])


if __name__ == "__main__":
    unittest.main()
