import re
import unittest
from pathlib import Path


COMPOSE = Path(__file__).parent / "docker" / "docker-compose.yml"


class ComposeIsolationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = COMPOSE.read_text(encoding="utf-8")

    def service_block(self, name):
        match = re.search(rf"^  {re.escape(name)}:\n(?P<body>.*?)(?=^  [a-zA-Z0-9_-]+:\n|^volumes:\n)", self.text, re.M | re.S)
        self.assertIsNotNone(match)
        return match.group("body")

    def test_agent_has_only_dedicated_internal_network(self):
        agent = self.service_block("agent-mcp")
        self.assertIn("networks: [agent-client]", agent)
        self.assertNotIn("networks: [backend]", agent)
        network = self.text.split("networks:\n", 1)[-1]
        self.assertRegex(network, r"(?s)agent-client:\n\s+driver: bridge\n\s+internal: true")

    def test_only_game_and_agent_join_agent_network(self):
        self.assertEqual(self.text.count("agent-client]"), 2)
        self.assertIn("networks: [backend, agent-client]", self.service_block("game"))

    def test_agent_uses_network_resolvable_game_name(self):
        agent = self.service_block("agent-mcp")
        self.assertIn("M2_GAME_HOST: metin2-game", agent)

    def test_agent_is_read_only_unprivileged_and_capability_free(self):
        agent = self.service_block("agent-mcp")
        for fragment in ("user: \"2001:2050\"", "read_only: true", "no-new-privileges:true", "cap_drop:\n      - ALL", "/tmp:rw,noexec,nosuid"):
            self.assertIn(fragment, agent)

    def test_private_fixture_and_map_inputs_are_read_only(self):
        agent = self.service_block("agent-mcp")
        self.assertIn("./.agent-private:/run/m2agent-private:ro", agent)
        self.assertIn('M2_AGENT_FIXTURE_FILE: "${M2_AGENT_FIXTURE_FILE:-}"', agent)
        self.assertIn('M2_CLIENT_MAP_MANIFEST: "${M2_CLIENT_MAP_MANIFEST:-}"', agent)
        self.assertIn(
            'M2_CLIENT_NAVIGATION_MANIFEST: "${M2_CLIENT_NAVIGATION_MANIFEST:-}"',
            agent,
        )
        self.assertIn(
            'M2_CLIENT_NAVIGATION_FINGERPRINT: "${M2_CLIENT_NAVIGATION_FINGERPRINT:-}"',
            agent,
        )


if __name__ == "__main__":
    unittest.main()
