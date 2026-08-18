import importlib.util
import json
import tempfile
import threading
import time
import unittest
from unittest import mock
from pathlib import Path

MODULE_PATH = Path(__file__).with_name("server.py")
SPEC = importlib.util.spec_from_file_location("metin_agent_server", MODULE_PATH)
server = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(server)


class FakeClient:
    def __init__(self, result):
        self.result = result
        self.calls = []

    def call(self, character, command, arguments):
        self.calls.append((character, command, arguments))
        return self.result


class FakeM2Client:
    def __init__(self):
        self.calls = []

    def create(self, login, password):
        self.calls.append(("create", login, password))
        return {"ok": True, "characters": [{"name": "M2B1234ABCD"}]}

    def list_characters(self):
        self.calls.append(("list",))
        return {"ok": True, "characters": [{"name": "M2B1234ABCD"}]}

    def login_with_character(self, character):
        self.calls.append(("login", character))
        return {"ok": True, "ready": True, "character": character}

    def close(self):
        self.calls.append(("close",))
        return {"ok": True, "closed": True}

    def grind(self, character, target_level, max_seconds, max_monster_level):
        self.calls.append(("grind", character, target_level, max_seconds, max_monster_level))
        return {"ok": True, "outcome": "target_level_reached"}

    def action(self, character, command, arguments, state=None):
        self.calls.append(("action", character, command, arguments))
        return {
            "ok": True,
            "action": {
                "name": command,
                "sent": True,
                "transport": "client-protocol-unverified",
            },
        }


def modern_request(request_id, method, params=None, protocol=None):
    body = dict(params or {})
    body["_meta"] = {
        "io.modelcontextprotocol/protocolVersion": protocol or server.MODERN_PROTOCOL,
        "io.modelcontextprotocol/clientInfo": {"name": "test", "version": "1"},
        "io.modelcontextprotocol/clientCapabilities": {},
    }
    return {"jsonrpc": "2.0", "id": request_id, "method": method, "params": body}


class ToolTests(unittest.TestCase):
    def test_move_maps_to_native_client_command(self):
        bridge = FakeClient({"ok": True})
        native = FakeM2Client()
        result = server.tool_call(
            bridge,
            "metin_move_to",
            {"character": "M2B1234ABCD", "x": 459900, "y": 953800},
            native,
        )
        self.assertTrue(result["action"]["sent"])
        self.assertEqual(
            native.calls,
            [("action", "M2B1234ABCD", "move_to", [459900, 953800])],
        )
        self.assertEqual(bridge.calls, [("M2B1234ABCD", "state", [])])

    def test_state_remains_read_only_bridge_telemetry(self):
        bridge = FakeClient({"ok": True, "player": {"level": 1}})
        native = FakeM2Client()
        result = server.tool_call(
            bridge,
            "metin_state",
            {"character": "M2B1234ABCD"},
            native,
        )
        self.assertEqual(result["player"]["level"], 1)
        self.assertEqual(bridge.calls, [("M2B1234ABCD", "state", [])])
        self.assertEqual(native.calls, [])
    def test_rejects_boolean_as_integer(self):
        with self.assertRaisesRegex(server.BridgeError, "target_vid must be an integer"):
            server.tool_call(
                FakeClient({"ok": True}),
                "metin_attack",
                {"character": "M2B1234ABCD", "target_vid": True},
            )

    def test_headless_lifecycle_maps_to_m2_client(self):
        native = FakeM2Client()
        created = server.tool_call(
            FakeClient({"ok": True}),
            "metin_client_create",
            {"login": "account", "password": "secret"},
            native,
        )
        listed = server.tool_call(
            FakeClient({"ok": True}), "metin_list_characters", {}, native
        )
        entered = server.tool_call(
            FakeClient({"ok": True}),
            "metin_login_with_character",
            {"character": "M2B1234ABCD"},
            native,
        )
        ground = server.tool_call(
            FakeClient({"ok": True}),
            "metin_grind",
            {"character": "M2B1234ABCD", "target_level": 2, "max_seconds": 90},
            native,
        )
        self.assertTrue(created["ok"])
        self.assertTrue(listed["ok"])
        self.assertEqual(ground["outcome"], "target_level_reached")
        self.assertEqual(
            native.calls,
            [
                ("create", "account", "secret"),
                ("list",),
                ("login", "M2B1234ABCD"),
                ("grind", "M2B1234ABCD", 2, 90, 1),
            ],
        )

    def test_close_waits_for_native_disconnect_before_terminating_process(self):
        events = []

        class Process:
            terminated = False

            def poll(self):
                return 0 if self.terminated else None

            def terminate(self):
                events.append("terminate")
                self.terminated = True

            def wait(self, timeout=None):
                events.append(("wait", timeout))

        client = server.M2Client(FakeClient({"ok": True}))
        client.process = Process()
        client._characters = [{"name": "M2B1234ABCD"}]
        client._selected = "M2B1234ABCD"

        def close_command(command, timeout):
            events.append((command, timeout))
            return {"ok": True, "closed": True}

        with mock.patch.object(client, "_command", side_effect=close_command):
            result = client.close()

        self.assertEqual(result, {"ok": True, "closed": True})
        self.assertEqual(events, [("close", 3), "terminate", ("wait", 3)])
        self.assertIsNone(client.process)
        self.assertEqual(client._characters, [])
        self.assertIsNone(client._selected)

    def test_initialize_and_tools_list_are_mcp_jsonrpc(self):
        initialize = server.dispatch(
            FakeClient({"ok": True}),
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-06-18"},
            },
        )
        self.assertEqual(initialize["result"]["protocolVersion"], "2025-06-18")
        listed = server.dispatch(
            FakeClient({"ok": True}),
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        )
        self.assertEqual(
            [tool["name"] for tool in listed["result"]["tools"]],
            [
                "metin_client_create",
                "metin_list_characters",
                "metin_login_with_character",
                "metin_client_close",
                "metin_state",
                "metin_move_to",
                "metin_attack",
                "metin_pickup",
                "metin_use_item",
                "metin_revive",
                "metin_grind",
                "metin_stop",
            ],
        )

    def test_modern_discovery_and_tools_have_typed_results(self):
        client = FakeClient({"ok": True})
        discovered = server.dispatch(client, modern_request(1, "server/discover"))
        self.assertEqual(discovered["result"]["resultType"], "complete")
        self.assertEqual(
            discovered["result"]["supportedVersions"],
            ["2026-07-28", "2025-11-25"],
        )
        listed = server.dispatch(client, modern_request(2, "tools/list"))
        self.assertEqual(listed["result"]["resultType"], "complete")
        self.assertEqual(len(listed["result"]["tools"]), 12)

    def test_modern_request_rejects_unsupported_protocol(self):
        response = server.dispatch(
            FakeClient({"ok": True}),
            modern_request(1, "tools/list", protocol="2099-01-01"),
        )
        self.assertEqual(response["error"]["code"], -32022)
        self.assertEqual(response["error"]["data"]["requested"], "2099-01-01")


class CombatLoopTests(unittest.TestCase):
    @staticmethod
    def state(level, exp, entities):
        return {
            "ok": True,
            "player": {
                "name": "M2B1234ABCD",
                "level": level,
                "exp": exp,
                "next_exp": 300,
                "hp": 770,
                "max_hp": 770,
                "sp": 300,
                "max_sp": 300,
                "map_index": 41,
                "x": 957300,
                "y": 255200,
                "dead": False,
            },
            "entities": entities,
            "inventory": [],
        }

    def test_target_selection_prefers_nearest_low_level_monster(self):
        state = self.state(
            1,
            0,
            [
                {"vid": 1, "kind": "monster", "level": 1, "hp": 100, "dead": False, "distance": 500, "x": 0, "y": 0},
                {"vid": 2, "kind": "monster", "level": 1, "hp": 100, "dead": False, "distance": 300, "x": 2000, "y": 0},
                {"vid": 3, "kind": "monster", "level": 5, "hp": 100, "dead": False, "distance": 100, "x": 4000, "y": 0},
                {"vid": 4, "kind": "player", "level": 1, "hp": 100, "dead": False, "distance": 50, "x": 5000, "y": 0},
            ],
        )
        targets = server.combat_targets(state, 1)
        self.assertEqual([target["vid"] for target in targets], [2, 1])

    def test_grind_reaches_target_with_normal_attack_and_compact_result(self):
        monster = {
            "vid": 7,
            "kind": "monster",
            "level": 1,
            "hp": 100,
            "dead": False,
            "distance": 100,
            "x": 957350,
            "y": 255200,
        }
        bridge = FakeClient(self.state(1, 0, [monster]))
        responses = iter(
            [
                self.state(1, 0, [monster]),
                self.state(2, 1, []),
            ]
        )
        bridge.call = lambda character, command, arguments: (
            bridge.calls.append((character, command, arguments)) or next(responses)
        )
        client = server.M2Client(bridge)
        client._selected = "M2B1234ABCD"
        with (
            mock.patch.object(server.time, "sleep", return_value=None),
            mock.patch.object(
                client,
                "_command",
                return_value={
                    "ok": True,
                    "action": {
                        "name": "attack",
                        "sent": True,
                        "transport": "client-protocol-unverified",
                    },
                },
            ) as command,
        ):
            result = client.grind("M2B1234ABCD", 2, 30, 1)
        self.assertEqual(result["outcome"], "target_level_reached")
        self.assertEqual(result["player"]["level"], 2)
        self.assertEqual(result["actions"]["attacks_sent"], 1)
        self.assertNotIn("entities", result)
        self.assertEqual([call[1] for call in bridge.calls], ["state", "state"])
        self.assertEqual(
            command.call_args_list,
            [
                mock.call("sync", "957300", "255200"),
                mock.call("attack", "7", "957350", "255200"),
            ],
        )

    def test_grind_reports_confirmed_consumption_despite_inventory_gains(self):
        monster = {
            "vid": 7,
            "kind": "monster",
            "level": 1,
            "hp": 100,
            "dead": False,
            "distance": 100,
            "x": 957350,
            "y": 255200,
        }
        initial = self.state(1, 0, [monster])
        initial["player"]["hp"] = 300
        initial["inventory"] = [
            {"vnum": 27001, "slot": 0, "count": 10},
            {"vnum": 27051, "slot": 3, "count": 10},
        ]
        consumed = self.state(1, 1, [monster])
        consumed["inventory"] = [
            {"vnum": 27001, "slot": 0, "count": 9},
            {"vnum": 27051, "slot": 3, "count": 10},
        ]
        final = self.state(2, 1, [])
        final["inventory"] = [
            {"vnum": 27001, "slot": 0, "count": 11},
            {"vnum": 27051, "slot": 3, "count": 10},
        ]
        bridge = FakeClient(initial)
        responses = iter([initial, consumed, final])
        bridge.call = lambda character, command, arguments: (
            bridge.calls.append((character, command, arguments)) or next(responses)
        )
        client = server.M2Client(bridge)
        client._selected = "M2B1234ABCD"
        with (
            mock.patch.object(server.time, "sleep", return_value=None),
            mock.patch.object(
                client,
                "_command",
                return_value={
                    "ok": True,
                    "action": {
                        "sent": True,
                        "transport": "client-protocol-unverified",
                    },
                },
            ),
        ):
            result = client.grind("M2B1234ABCD", 2, 30, 1)
        actions = result["actions"]
        self.assertEqual(actions["potions_sent"], 1)
        self.assertEqual(actions["potions_consumed"], 1)
        self.assertEqual(actions["red_potions_start"], 20)
        self.assertEqual(actions["red_potions_end"], 21)
        self.assertEqual(actions["red_potions_net_change"], 1)


class SpoolTests(unittest.TestCase):
    def test_round_trip_uses_atomic_request_and_consumes_response(self):
        with tempfile.TemporaryDirectory() as temporary:
            spool = Path(temporary)
            requests = spool / "requests"
            responses = spool / "responses"
            requests.mkdir()
            responses.mkdir()

            def game_core():
                deadline = time.monotonic() + 2
                while time.monotonic() < deadline:
                    found = list(requests.glob("*.req"))
                    if found:
                        request = found[0]
                        request_id, character, command = request.read_text().strip().split("\t")
                        self.assertEqual((character, command), ("M2B1234ABCD", "state"))
                        (responses / f"{request_id}.json").write_text(
                            json.dumps({"ok": True, "player": {"name": character}})
                        )
                        return
                    time.sleep(0.01)
                self.fail("request was not published")

            worker = threading.Thread(target=game_core)
            worker.start()
            result = server.SpoolClient(spool, timeout=2).call("M2B1234ABCD", "state", [])
            worker.join()
            self.assertEqual(result["player"]["name"], "M2B1234ABCD")
            self.assertEqual(list(requests.iterdir()), [])
            self.assertEqual(list(responses.iterdir()), [])

    def test_timeout_removes_request(self):
        with tempfile.TemporaryDirectory() as temporary:
            spool = Path(temporary)
            (spool / "requests").mkdir()
            (spool / "responses").mkdir()
            with self.assertRaisesRegex(server.BridgeError, "timed out"):
                server.SpoolClient(spool, timeout=0.03).call("M2B1234ABCD", "state", [])
            self.assertEqual(list((spool / "requests").iterdir()), [])


if __name__ == "__main__":
    unittest.main()
