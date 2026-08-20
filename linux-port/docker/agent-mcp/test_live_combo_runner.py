import unittest
from unittest import mock

import live_combo_runner


class FakeProcess:
    stdin = None
    stdout = None
    stderr = None

    def poll(self):
        return None


class LiveSessionIsolationTests(unittest.TestCase):
    @mock.patch.object(live_combo_runner.time, "sleep")
    @mock.patch.object(live_combo_runner.subprocess, "Popen")
    def test_docker_runner_reproduces_agent_isolation(self, popen, _sleep):
        popen.return_value = FakeProcess()
        session = live_combo_runner.LiveSession("run-id", "docker")
        session.start(trace_name="trace.jsonl")
        command = popen.call_args.args[0]
        self.assertEqual(command[:2], ["docker", "run"])
        self.assertIn("metin2_agent-client", command)
        self.assertNotIn("metin2_backend", command)
        for required in ("--read-only", "--cap-drop", "ALL", "no-new-privileges", "2001:2050"):
            self.assertIn(required, command)
        self.assertIn("metin2_agent-spool:/opt/m2agent", command)
        self.assertEqual(command[command.index("--entrypoint") + 2], "metin2/agent-mcp:40250")

    @mock.patch.object(live_combo_runner.time, "sleep")
    @mock.patch.object(live_combo_runner.subprocess, "Popen")
    def test_podman_uses_local_image_name(self, popen, _sleep):
        popen.return_value = FakeProcess()
        session = live_combo_runner.LiveSession("run-id", "podman")
        session.start(trace_name="trace.jsonl")
        command = popen.call_args.args[0]
        self.assertEqual(command[command.index("--entrypoint") + 2], "localhost/metin2/agent-mcp:40250")


if __name__ == "__main__":
    unittest.main()
