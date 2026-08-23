import importlib.util
import os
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


class FakeSemanticLayer:
    def __init__(self, parent):
        self.parent = parent

    def move_to(self, destination):
        self.parent.calls.append(("semantic_move_to", destination))
        return {"ok": True, "action": "move_to"}

    def attack_once(self, target):
        self.parent.calls.append(("semantic_attack_once", target))
        return {"ok": True, "action": "attack_once"}

    def pickup(self, item):
        self.parent.calls.append(("semantic_pickup", item))
        return {"ok": True, "action": "pickup"}

    def use_item(self, slot):
        self.parent.calls.append(("semantic_use_item", slot))
        return {"ok": True, "action": "use_item"}

    def stop(self):
        self.parent.calls.append(("semantic_stop",))
        return {"ok": True, "action": "stop"}

    def revive(self):
        self.parent.calls.append(("semantic_revive",))
        return {"ok": True, "action": "revive"}

    def set_riding(self, riding):
        self.parent.calls.append(("semantic_set_riding", riding))
        return {"ok": True, "action": "set_riding", "riding": riding}

    def status(self):
        return {"session_id": "fake", "busy": False, "owner": None}


class FakeAutoHunt:
    def __init__(self, parent):
        self.parent = parent

    def start(self, config, recovery_executor=None):
        self.parent.calls.append(("autohunt_start", config, recovery_executor))
        return {"ok": True, "job_id": "autohunt-fake", "state": "created"}

    def status(self, job_id=None):
        self.parent.calls.append(("autohunt_status", job_id))
        return {"ok": True, "active": False}

    def cancel(self, job_id=None):
        self.parent.calls.append(("autohunt_cancel", job_id))
        return {"ok": True, "cancelled": True}


class FakeM2Client:
    def __init__(self):
        self.calls = []
        self.semantic = FakeSemanticLayer(self)
        self.autohunt = FakeAutoHunt(self)
        self.startup_status = {"configured": False, "state": "disabled"}

    def semantic_for(self, character):
        self.calls.append(("semantic_for", character))
        return self.semantic

    def create(self, login, password):
        self.calls.append(("create", login, password))
        return {"ok": True, "characters": [{"name": "M2B1234ABCD"}]}

    def list_characters(self):
        self.calls.append(("list",))
        return {"ok": True, "characters": [{"name": "M2B1234ABCD"}]}

    def attack_status(self):
        self.calls.append(("attack_status",))
        return {"ok": True, "attack_crc": {"status": "blocked", "source": "unconfigured"}}

    def login_with_character(self, character):
        self.calls.append(("login", character))
        return {"ok": True, "ready": True, "character": character}

    def close(self):
        self.calls.append(("close",))
        return {"ok": True, "closed": True}

    def session_status(self):
        return {
            "running": True,
            "character": "M2B1234ABCD",
            "startup": dict(self.startup_status),
        }

    def state(self, character, domains=None):
        self.calls.append(("state", character, domains))
        return {
            "ok": True,
            "schema_version": 1,
            "view_revision": 3,
            "sequence": 3,
            "player": {"name": character, "x": 0, "y": 0, "level": 1},
            "entities": [],
            "inventory": [],
            "equipment": [],
            "ground_items": [],
            "cursor": {
                "schema_version": 1,
                "client_instance_id": "fake-client",
                "session_generation": 1,
                "map_generation": 1,
                "last_event_id": 0,
            },
        }

    def changes(self, character, **options):
        self.calls.append(("changes", character, options))
        return {"ok": True, "events": [], "next_cursor": options.get("cursor")}

    def wait_for(self, character, condition, timeout_ms, poll_interval_ms=None):
        self.calls.append(("wait_for", character, condition, timeout_ms, poll_interval_ms))
        return {"ok": True, "terminal_reason": "completed"}

    def item_action(self, character, operation, handle, **options):
        self.calls.append(("item_action", character, operation, handle, options))
        return {"ok": True, "terminal_reason": "completed"}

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

class StartupFixtureTests(unittest.TestCase):
    def test_starts_configured_native_fixture(self):
        native = FakeM2Client()
        password = "unit-" + "fixture"
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary, "fixture.json")
            path.write_text(
                json.dumps(
                    {
                        "login": "fixture-account",
                        "password": password,
                        "character": "M2B1234ABCD",
                    }
                )
            )
            path.chmod(0o600)
            with mock.patch.dict(
                os.environ,
                {"M2_AGENT_FIXTURE_FILE": str(path), "M2_AGENT_FIXTURE_RETRIES": "1"},
                clear=False,
            ):
                status = server.start_configured_fixture(native)

        self.assertEqual(status["state"], "ready")
        self.assertEqual(status["character"], "M2B1234ABCD")
        self.assertEqual(
            native.calls,
            [
                ("create", "fixture-account", password),
                ("login", "M2B1234ABCD"),
            ],
        )

    def test_rejects_permissive_fixture_credentials(self):
        native = FakeM2Client()
        password = "unit-" + "permission-only"
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary, "fixture.json")
            path.write_text(json.dumps({
                "login": "fixture", "password": password, "character": "M2B1234ABCD"
            }))
            path.chmod(0o640)
            with mock.patch.dict(
                os.environ, {"M2_AGENT_FIXTURE_FILE": str(path)}, clear=False
            ):
                status = server.start_configured_fixture(native)

        self.assertEqual(status["state"], "error")
        self.assertIn("mode 0600", status["message"])
        self.assertEqual(native.calls, [])


class ToolTests(unittest.TestCase):
    def test_move_uses_semantic_action_layer(self):
        bridge = FakeClient({"ok": True})
        native = FakeM2Client()
        result = server.tool_call(
            bridge,
            "metin_move_to",
            {"character": "M2B1234ABCD", "x": 459900, "y": 953800},
            native,
        )
        self.assertEqual(result["action"], "move_to")
        self.assertEqual(
            native.calls,
            [
                ("semantic_for", "M2B1234ABCD"),
                ("semantic_move_to", {"x": 459900, "y": 953800}),
            ],
        )
        self.assertEqual(bridge.calls, [])

    def test_revive_uses_semantic_action_layer(self):
        native = FakeM2Client()
        result = server.tool_call(
            FakeClient({"ok": True}),
            "metin_revive",
            {"character": "M2B1234ABCD"},
            native,
        )
        self.assertEqual(result["action"], "revive")
        self.assertEqual(
            native.calls,
            [
                ("semantic_for", "M2B1234ABCD"),
                ("semantic_revive",),
            ],
        )

    def test_set_riding_uses_semantic_action_layer(self):
        native = FakeM2Client()
        result = server.tool_call(
            FakeClient({"ok": True}),
            "metin_set_riding",
            {"character": "M2B1234ABCD", "riding": True},
            native,
        )
        self.assertEqual(result["action"], "set_riding")
        self.assertEqual(
            native.calls,
            [
                ("semantic_for", "M2B1234ABCD"),
                ("semantic_set_riding", True),
            ],
        )

    def test_state_comes_from_client_player_view(self):
        bridge = FakeClient({"ok": True, "player": {"level": 99}})
        native = FakeM2Client()
        result = server.tool_call(
            bridge,
            "metin_state",
            {"character": "M2B1234ABCD"},
            native,
        )
        self.assertEqual(result["player"]["level"], 1)
        self.assertEqual(bridge.calls, [])
        self.assertEqual(native.calls, [("state", "M2B1234ABCD", None)])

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
        autohunt = server.tool_call(
            FakeClient({"ok": True}),
            "metin_autohunt_start",
            {
                "character": "M2B1234ABCD",
                "config": {"area": {"center": {"x": 0, "y": 0}, "radius": 100}},
            },
            native,
        )
        self.assertTrue(autohunt["ok"])
        self.assertEqual(autohunt["job_id"], "autohunt-fake")
        self.assertEqual(
            native.calls,
            [
                ("create", "account", "secret"),
                ("list",),
                ("login", "M2B1234ABCD"),
                ("semantic_for", "M2B1234ABCD"),
                ("autohunt_start", {"area": {"center": {"x": 0, "y": 0}, "radius": 100}}, None),
            ],
        )

    def test_attack_status_uses_native_client_without_server_bridge(self):
        native = FakeM2Client()
        result = server.tool_call(
            FakeClient({"ok": True}),
            "metin_attack_status",
            {},
            native,
        )
        self.assertEqual(result["attack_crc"]["status"], "blocked")
        self.assertEqual(native.calls, [("attack_status",)])

    def test_native_process_login_and_enter_game_round_trip(self):
        with tempfile.TemporaryDirectory() as temporary:
            executable = Path(temporary) / "fake-headless-client"
            executable.write_text(
                """#!/usr/bin/env python3
import json
import sys

character = {"index": 0, "id": 7, "name": "M2B1234ABCD", "port": 13000}
view = {
    "ok": True,
    "view_source": "client_packets",
    "sequence": 1,
    "map_generation": 1,
    "player": {"name": character["name"], "x": 10, "y": 20, "level": 1},
    "entities": [],
    "inventory": [],
    "equipment": [],
    "ground_items": [],
}
for line in sys.stdin:
    command = line.rstrip("\\n").split("\\t")[0]
    if command in ("create", "list"):
        response = {"ok": True, "characters": [character]}
    elif command == "select":
        response = {"ok": True, "ready": True, "character": character["name"]}
    elif command == "view":
        response = view
    elif command == "close":
        response = {"ok": True, "closed": True}
    else:
        response = {"ok": True}
    print(json.dumps(response), flush=True)
    if command == "close":
        break
""",
                encoding="utf-8",
            )
            executable.chmod(0o755)
            client = server.M2Client(FakeClient({"ok": True}))
            with mock.patch.dict(os.environ, {"M2_HEADLESS_CLIENT": str(executable)}):
                created = client.create("account", "secret")
                entered = client.login_with_character("M2B1234ABCD")
                closed = client.close()
            self.assertEqual(created["characters"][0]["name"], "M2B1234ABCD")
            self.assertTrue(entered["ready"])
            self.assertEqual(entered["player"]["x"], 10)
            self.assertTrue(closed["closed"])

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
                "metin_changes",
                "metin_wait_for",
                "metin_item_action",
                "metin_move_to",
                "metin_attack",
                "metin_npc_click",
                "metin_attack_status",
                "metin_pickup",
                "metin_use_item",
                "metin_revive",
                "metin_set_riding",
                "metin_autohunt_start",
                "metin_autohunt_status",
                "metin_autohunt_cancel",
                "metin_control_status",
                "metin_stop",
                "metin_knowledge_metadata",
                "metin_knowledge_item",
                "metin_knowledge_search_items",
                "metin_knowledge_point",
                "metin_knowledge_affect",
                "metin_use_consumable",
                "metin_recovery_run",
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
        self.assertEqual(len(listed["result"]["tools"]), 28)

    def test_modern_request_rejects_unsupported_protocol(self):
        response = server.dispatch(
            FakeClient({"ok": True}),
            modern_request(1, "tools/list", protocol="2099-01-01"),
        )
        self.assertEqual(response["error"]["code"], -32022)
        self.assertEqual(response["error"]["data"]["requested"], "2099-01-01")




    def test_benchmark_discovery_hides_lifecycle_tools(self):
        native = server.M2Client(FakeClient({"ok": True}), server.BENCHMARK_MODE)
        listed = server.dispatch(
            FakeClient({"ok": True}),
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            native,
        )
        names = {tool["name"] for tool in listed["result"]["tools"]}
        self.assertNotIn("metin_client_create", names)
        self.assertNotIn("metin_login_with_character", names)
        self.assertIn("metin_state", names)

    def test_benchmark_mode_rejects_direct_lifecycle_call(self):
        native = server.M2Client(FakeClient({"ok": True}), server.BENCHMARK_MODE)
        with self.assertRaisesRegex(server.BridgeError, "unavailable in benchmark mode"):
            server.tool_call(FakeClient({"ok": True}), "metin_client_close", {}, native)

    def test_operator_mode_keeps_existing_tool_surface(self):
        self.assertEqual(server.tools_for_mode(server.OPERATOR_MODE), server.TOOLS)

    def test_fixture_startup_never_serializes_password(self):
        native = FakeM2Client()
        password = "unit-" + "sentinel-secret"
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary, "fixture.json")
            path.write_text(json.dumps({
                "login": "m2b1234abcd", "password": password, "character": "M2B1234ABCD"
            }), encoding="utf-8")
            path.chmod(0o600)
            with mock.patch.dict(os.environ, {"M2_AGENT_FIXTURE_FILE": str(path)}, clear=False):
                status = server.start_configured_fixture(native)
        self.assertNotIn(password, json.dumps(status))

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


HANDLE = {
    "window": "inventory",
    "cell": 1,
    "generation": 1,
    "first_seen_revision": 1,
    "view_revision": 1,
    "session_generation": 1,
    "signature": "a" * 16,
}

CURSOR = {
    "schema_version": 1,
    "client_instance_id": "fake-client",
    "session_generation": 1,
    "map_generation": 1,
    "last_event_id": 4,
}


class ItemActionSchemaTests(unittest.TestCase):
    def call(self, arguments, native=None):
        native = native or FakeM2Client()
        result = server.tool_call(
            FakeClient({"ok": True}),
            "metin_item_action",
            {"character": "M2B1234ABCD", **arguments},
            native,
        )
        return native, result

    def test_each_operation_enforces_its_own_argument_contract(self):
        cases = [
            ({"operation": "move", "handle": HANDLE},
             "requires: destination"),
            ({"operation": "move", "handle": HANDLE, "destination": {"window": "inventory", "cell": 2}, "slot": 3},
             "rejects: slot"),
            ({"operation": "move", "handle": HANDLE, "destination": {"window": "inventory", "cell": 2}, "destination_cell": 3},
             "rejects: destination_cell"),
            ({"operation": "equip", "handle": HANDLE},
             "requires: slot"),
            ({"operation": "equip", "handle": HANDLE, "slot": 4, "quantity": 1},
             "rejects: quantity"),
            ({"operation": "equip", "handle": HANDLE, "slot": 4, "destination": {"window": "inventory", "cell": 2}},
             "rejects: destination"),
            ({"operation": "equip", "handle": HANDLE, "slot": 4, "destination_cell": 2},
             "rejects: destination_cell"),
            ({"operation": "unequip", "handle": HANDLE, "slot": 4},
             "rejects: slot"),
            ({"operation": "unequip", "handle": HANDLE, "quantity": 1},
             "rejects: quantity"),
            ({"operation": "unequip", "handle": HANDLE, "destination": {"window": "inventory", "cell": 2}},
             "rejects: destination"),
            ({"operation": "split", "handle": HANDLE, "destination": {"window": "inventory", "cell": 2}},
             "requires: quantity"),
            ({"operation": "split", "handle": HANDLE, "quantity": 5},
             "requires: destination"),
            ({"operation": "split", "handle": HANDLE, "quantity": 5, "destination": {"window": "inventory", "cell": 2}, "slot": 1},
             "rejects: slot"),
            ({"operation": "merge", "handle": HANDLE},
             "requires: destination"),
            ({"operation": "merge", "handle": HANDLE, "destination": {"window": "inventory", "cell": 2}, "destination_cell": 9},
             "rejects: destination_cell"),
        ]
        for arguments, message in cases:
            with self.subTest(arguments=arguments):
                native = FakeM2Client()
                with self.assertRaisesRegex(server.BridgeError, message):
                    self.call(arguments, native)
                self.assertEqual(native.calls, [])

    def test_operation_must_be_one_of_the_five_supported(self):
        with self.assertRaisesRegex(server.BridgeError, "operation must be one of move, equip, unequip, split, merge"):
            self.call({"operation": "drop", "handle": HANDLE})

    def test_handle_must_be_a_structured_object(self):
        with self.assertRaisesRegex(server.BridgeError, "handle must be a generation-safe item handle object"):
            self.call({"operation": "move", "handle": "inventory:1", "destination": {"window": "inventory", "cell": 2}})

    def test_unexpected_arguments_are_rejected(self):
        with self.assertRaisesRegex(server.BridgeError, "unexpected arguments: vnum"):
            self.call({"operation": "move", "handle": HANDLE, "vnum": 19,
                       "destination": {"window": "inventory", "cell": 2}})

    def test_move_dispatch_forwards_the_exact_operation_contract(self):
        native, result = self.call({
            "operation": "move",
            "handle": HANDLE,
            "destination": {"window": "inventory", "cell": 5},
            "quantity": 3,
            "timeout_ms": 1500,
        })
        self.assertEqual(result["terminal_reason"], "completed")
        self.assertEqual(
            native.calls,
            [(
                "item_action",
                "M2B1234ABCD",
                "move",
                HANDLE,
                {
                    "destination": {"window": "inventory", "cell": 5},
                    "slot": None,
                    "quantity": 3,
                    "destination_cell": None,
                    "timeout_ms": 1500,
                },
            )],
        )

    def test_unequip_dispatch_passes_optional_destination_cell(self):
        native, _ = self.call({
            "operation": "unequip",
            "handle": dict(HANDLE, window="equipment"),
            "destination_cell": 8,
        })
        self.assertEqual(
            native.calls,
            [(
                "item_action",
                "M2B1234ABCD",
                "unequip",
                dict(HANDLE, window="equipment"),
                {
                    "destination": None,
                    "slot": None,
                    "quantity": None,
                    "destination_cell": 8,
                    "timeout_ms": None,
                },
            )],
        )


class ObservationDispatchTests(unittest.TestCase):
    def test_changes_validates_cursor_limit_and_map_flag(self):
        native = FakeM2Client()
        with self.assertRaisesRegex(server.BridgeError, "cursor must be a structured cursor object"):
            server.tool_call(FakeClient({"ok": True}), "metin_changes",
                             {"character": "M2B1234ABCD", "cursor": "0"}, native)
        with self.assertRaisesRegex(server.BridgeError, "limit must be an integer"):
            server.tool_call(FakeClient({"ok": True}), "metin_changes",
                             {"character": "M2B1234ABCD", "limit": True}, native)
        with self.assertRaisesRegex(server.BridgeError, "require_map_generation must be a boolean"):
            server.tool_call(FakeClient({"ok": True}), "metin_changes",
                             {"character": "M2B1234ABCD", "require_map_generation": "yes"}, native)
        with self.assertRaisesRegex(server.BridgeError, "unexpected arguments: since"):
            server.tool_call(FakeClient({"ok": True}), "metin_changes",
                             {"character": "M2B1234ABCD", "since": 4}, native)
        self.assertEqual(native.calls, [])

    def test_changes_forwards_the_full_option_set(self):
        native = FakeM2Client()
        result = server.tool_call(
            FakeClient({"ok": True}),
            "metin_changes",
            {
                "character": "M2B1234ABCD",
                "cursor": dict(CURSOR),
                "domains": ["player"],
                "limit": 5,
                "require_map_generation": True,
            },
            native,
        )
        self.assertTrue(result["ok"])
        self.assertEqual(
            native.calls,
            [(
                "changes",
                "M2B1234ABCD",
                {
                    "cursor": CURSOR,
                    "domains": ["player"],
                    "limit": 5,
                    "require_map_generation": True,
                },
            )],
        )

    def test_state_domain_selection_is_validated(self):
        native = FakeM2Client()
        with self.assertRaisesRegex(server.BridgeError, "unknown state domains: underworld"):
            server.tool_call(FakeClient({"ok": True}), "metin_state",
                             {"character": "M2B1234ABCD", "domains": ["underworld"]}, native)
        with self.assertRaisesRegex(server.BridgeError, "non-empty array"):
            server.tool_call(FakeClient({"ok": True}), "metin_state",
                             {"character": "M2B1234ABCD", "domains": []}, native)
        with self.assertRaisesRegex(server.BridgeError, "non-empty array"):
            server.tool_call(FakeClient({"ok": True}), "metin_state",
                             {"character": "M2B1234ABCD", "domains": "player"}, native)
        self.assertEqual(native.calls, [])
        server.tool_call(FakeClient({"ok": True}), "metin_state",
                         {"character": "M2B1234ABCD", "domains": ["player", "recent_changes"]}, native)
        self.assertEqual(native.calls, [("state", "M2B1234ABCD", ["player", "recent_changes"])])


class PublicSurfaceTests(unittest.TestCase):
    def test_benchmark_mode_exposes_exactly_the_non_lifecycle_surface(self):
        operator_names = [tool["name"] for tool in server.TOOLS]
        benchmark_names = {tool["name"] for tool in server.tools_for_mode(server.BENCHMARK_MODE)}
        self.assertEqual(len(operator_names), 28)
        self.assertEqual(len(set(operator_names)), 28)
        self.assertEqual(
            benchmark_names,
            set(operator_names) - server.CLIENT_TOOL_NAMES,
        )
        self.assertEqual(len(benchmark_names), 23)
        for lifecycle in ("metin_client_create", "metin_list_characters",
                          "metin_login_with_character", "metin_client_close",
                          "metin_attack_status"):
            self.assertNotIn(lifecycle, benchmark_names)

    def test_public_registry_has_no_lab_or_verifier_tools(self):
        names = {tool["name"] for tool in server.TOOLS}
        for name in names:
            self.assertTrue(name.startswith("metin_"), name)
            self.assertNotIn("lab", name)
            self.assertNotIn("verif", name)
        for group in (server.TOOL_COMMANDS, server.AUTOMATION_TOOL_NAMES,
                      server.OBSERVATION_TOOL_NAMES, server.CLIENT_TOOL_NAMES):
            self.assertLessEqual(set(group), names)
        self.assertIn(server.ITEM_ACTION_TOOL_NAME, names)
        serialized = json.dumps(server.TOOLS).lower()
        self.assertNotIn('"metin_lab_', serialized)
        self.assertNotIn('"metin_verifier_', serialized)


class SessionResetTests(unittest.TestCase):
    def test_close_cancels_autohunt_and_resets_all_session_state(self):
        class Process:
            terminated = False

            def poll(self):
                return 0 if self.terminated else None

            def terminate(self):
                self.terminated = True

            def wait(self, timeout=None):
                pass

        autohunt_calls = []

        class FakeController:
            def cancel(self):
                autohunt_calls.append("cancel")
                return {"ok": True, "cancelled": True}

            def wait(self, timeout=None):
                autohunt_calls.append(("wait", timeout))

        client = server.M2Client(FakeClient({"ok": True}))
        client.process = Process()
        client._characters = [{"name": "M2B1234ABCD"}]
        client._selected = "M2B1234ABCD"
        client._session_generation = 2
        client.observatory = object()
        client.item_actions = object()
        client.semantic = object()
        client.autohunt = FakeController()

        def close_command(command, *fields, **kwargs):
            return {"ok": True, "closed": True}

        with mock.patch.object(client, "_command", side_effect=close_command):
            result = client.close()

        self.assertEqual(result, {"ok": True, "closed": True})
        self.assertEqual(autohunt_calls[0], "cancel")
        self.assertEqual(autohunt_calls[1], ("wait", 3.0))
        self.assertIsNone(client.process)
        self.assertEqual(client._characters, [])
        self.assertIsNone(client._selected)
        self.assertEqual(client._session_generation, 0)
        self.assertIsNone(client.observatory)
        self.assertIsNone(client.item_actions)
        self.assertIsNone(client.semantic)
        self.assertIsNone(client.autohunt)

    def test_reset_session_rejects_character_scoped_access(self):
        client = server.M2Client(FakeClient({"ok": True}))
        client._selected = None
        client.observatory = None
        client.item_actions = None
        client.semantic = None
        for accessor in (client.observatory_for, client.item_actions_for, client.semantic_for):
            with self.assertRaisesRegex(server.BridgeError, "not in the world"):
                accessor("M2B1234ABCD")
        self.assertEqual(client.close(), {"ok": True, "closed": True})


class ObservationRefreshTests(unittest.TestCase):
    def test_state_and_changes_capture_a_fresh_view_before_reporting(self):
        script = """#!/usr/bin/env python3
import json
import sys

state = {"sequence": 0, "gold": 100}
character = {"index": 0, "id": 7, "name": "M2B1234ABCD", "port": 13000}


def view():
    state["sequence"] += 1
    if state["sequence"] > 1:
        state["gold"] = 250
    return {
        "ok": True,
        "view_source": "client_packets",
        "sequence": state["sequence"],
        "map_generation": 1,
        "player": {"name": character["name"], "x": 10, "y": 20, "level": 1,
                   "gold": state["gold"], "hp": 100, "max_hp": 100},
        "entities": [],
        "inventory": [],
        "equipment": [],
        "ground_items": [],
    }


for line in sys.stdin:
    command = line.rstrip("\\n").split("\\t")[0]
    if command in ("create", "list"):
        response = {"ok": True, "characters": [character]}
    elif command == "select":
        response = {"ok": True, "ready": True, "character": character["name"]}
    elif command == "view":
        response = view()
    elif command == "close":
        response = {"ok": True, "closed": True}
    else:
        response = {"ok": True}
    print(json.dumps(response), flush=True)
    if command == "close":
        break
"""
        with tempfile.TemporaryDirectory() as temporary:
            executable = Path(temporary) / "fake-headless-client"
            executable.write_text(script, encoding="utf-8")
            executable.chmod(0o755)
            client = server.M2Client(FakeClient({"ok": True}))
            with mock.patch.dict(os.environ, {"M2_HEADLESS_CLIENT": str(executable)}):
                client.create("account", "secret")
                client.login_with_character("M2B1234ABCD")
                try:
                    baseline = client.state("M2B1234ABCD")
                    self.assertTrue(
                        any(event["type"] == "yang_changed" for event in baseline["recent_changes"])
                    )
                    cursor = baseline["cursor"]
                    self.assertEqual(set(cursor), set(CURSOR))
                    self.assertGreaterEqual(cursor["last_event_id"], 1)

                    filtered = client.state("M2B1234ABCD", domains=["recent_changes"])
                    self.assertNotIn("player", filtered)
                    self.assertIn("recent_changes", filtered)
                    self.assertIn("cursor", filtered)

                    page = client.changes("M2B1234ABCD")
                    self.assertTrue(page["ok"])
                    self.assertTrue(
                        any(event["type"] == "yang_changed" for event in page["events"])
                    )
                    self.assertEqual(set(page["next_cursor"]), set(CURSOR))
                finally:
                    client.close()


class _KnowledgeEnv:
    """Builds a minimal valid static-knowledge artifact and configures it."""

    def __enter__(self):
        import hashlib
        manifest = [("src/item.csv", 10, "a" * 64)]
        blob = bytearray()
        for entry_path, size, digest in sorted(manifest):
            blob += f"{entry_path}\0{size}\0{digest}\n".encode()
        artifact_digest = hashlib.sha256(bytes(blob)).hexdigest()

        def item_row(vnum, locale, usage):
            return {
                "vnum": vnum,
                "vnum_range": None,
                "source_name": f"ITEM_{usage.upper()}",
                "locale_name": locale,
                "item_type": {"symbol": "ITEM_USE", "value": 1},
                "subtype": {"symbol": "POTION", "value": 0},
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
                "values": [0, 0, 0, 0, 0, 0],
                "sockets": [0, 0, 0],
                "specular": 0,
                "gain_socket_pct": 0,
                "addon_type": 0,
                "stackable": True,
                "stack_ceiling": 200,
                "usage_class": usage,
            }

        items = {
            "27001": item_row(27001, "Red Potion(HP)", "hp_instant"),
            "27002": item_row(27002, "Blue Potion(SP)", "sp_instant"),
        }
        points = [{"symbol": "POINT_HP_RECOVERY", "value": 35}]
        affect_types = [{"symbol": "AFFECT_SLOW", "value": 1}]
        affect_bits = []
        extensions = {}
        catalog = {
            "items": items,
            "points": points,
            "affect_types": affect_types,
            "affect_bits": affect_bits,
            "extensions": extensions,
        }
        catalog_digest = hashlib.sha256(
            json.dumps(catalog, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()
        ).hexdigest()
        document = {
            "schema_version": 1,
            "artifact": {
                "kind": "metin2_static_knowledge",
                "digest": artifact_digest,
                "catalog_digest": catalog_digest,
            },
            "provenance": {
                "source_category": "exact",
                "locale": "en",
                "abi": "-m32",
                "input_manifest": [
                    {"path": path, "size": size, "sha256": digest}
                    for path, size, digest in manifest
                ],
                "features": {},
                "fingerprints": {"build_fingerprint": "fp123"},
            },
            "items": items,
            "points": points,
            "affect_types": affect_types,
            "affect_bits": affect_bits,
            "extensions": extensions,
        }
        handle = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
        json.dump(document, handle)
        handle.close()
        self.path = handle.name
        self._patcher = mock.patch.dict(os.environ, {"M2_STATIC_KNOWLEDGE_PATH": self.path})
        self._patcher.start()
        return self

    def __exit__(self, *exception):
        self._patcher.stop()
        os.unlink(self.path)


def knowledge_client():
    return server.M2Client(FakeClient({"ok": True}))


class KnowledgeLifecycleTests(unittest.TestCase):
    def test_unconfigured_knowledge_is_typed_unavailable_never_fallback(self):
        client = knowledge_client()
        status = client.knowledge_status()
        self.assertTrue(status["ok"])
        self.assertFalse(status["available"])
        self.assertEqual(status["reason"], "knowledge_unconfigured")
        self.assertIsNone(status["artifact"])
        with self.assertRaisesRegex(server.KnowledgeQueryError, "artifact_unavailable"):
            client._require_knowledge_store()

    def test_missing_path_and_fingerprint_mismatch_are_typed_states(self):
        with _KnowledgeEnv() as environment:
            os.environ["M2_STATIC_KNOWLEDGE_FINGERPRINT"] = "wrong-fingerprint"
            try:
                client = knowledge_client()
                status = client.knowledge_status()
                self.assertFalse(status["available"])
                self.assertEqual(status["reason"], "fingerprint_mismatch")
                with self.assertRaisesRegex(server.BridgeError, "artifact_unavailable"):
                    server.tool_call(None, "metin_knowledge_item",
                                     {"character": "M2B1234ABCD", "vnum": 27001}, client)
            finally:
                del os.environ["M2_STATIC_KNOWLEDGE_FINGERPRINT"]

    def test_configured_store_exposes_bounded_metadata_with_redacted_path(self):
        with _KnowledgeEnv():
            client = knowledge_client()
            result = server.tool_call(None, "metin_knowledge_metadata", {}, client)
            self.assertTrue(result["ok"])
            self.assertTrue(result["available"])
            self.assertIsNone(result["artifact"]["source"])
            self.assertEqual(result["artifact"]["counts"]["items"], 2)
            serialized = json.dumps(result)
            self.assertNotIn(environment_path_hint := ".json", serialized) or self.assertNotIn("/tmp", serialized)

    def test_item_point_affect_queries_return_normalized_facts_only(self):
        with _KnowledgeEnv():
            client = knowledge_client()
            item = server.tool_call(None, "metin_knowledge_item",
                                    {"character": "M2B1234ABCD", "vnum": 27001}, client)
            self.assertTrue(item["ok"])
            self.assertEqual(item["item"]["usage_class"], "hp_instant")
            point = server.tool_call(None, "metin_knowledge_point",
                                     {"character": "M2B1234ABCD", "point": "POINT_HP_RECOVERY"}, client)
            self.assertEqual(point["point"]["value"], 35)
            affect = server.tool_call(None, "metin_knowledge_affect",
                                      {"character": "M2B1234ABCD", "affect": 1}, client)
            self.assertEqual(affect["affect"]["domain"], "affect_type")
            unknown = None
            with self.assertRaises(server.KnowledgeQueryError) as context:
                server.tool_call(None, "metin_knowledge_item",
                                 {"character": "M2B1234ABCD", "vnum": 999999}, client)
            unknown = context.exception
            self.assertEqual(unknown.knowledge_code, "unknown_item")

    def test_search_is_bounded_and_requires_a_selector(self):
        with _KnowledgeEnv():
            client = knowledge_client()
            page = server.tool_call(None, "metin_knowledge_search_items",
                                    {"character": "M2B1234ABCD", "usage_class": "sp_instant"}, client)
            self.assertTrue(page["ok"])
            self.assertEqual([row["vnum"] for row in page["items"]], [27002])
            self.assertFalse(page["truncated"])
            tiny = server.tool_call(None, "metin_knowledge_search_items",
                                    {"character": "M2B1234ABCD", "query": "potion", "limit": 1}, client)
            self.assertEqual(len(tiny["items"]), 1)
            self.assertTrue(tiny["truncated"])
            client._knowledge_store = None
            client._knowledge_unavailable_reason = "knowledge_unconfigured"
            with self.assertRaisesRegex(server.BridgeError, "artifact_unavailable"):
                server.tool_call(None, "metin_knowledge_search_items",
                                 {"character": "c", "query": "potion"}, client)


class KnowledgeSchemaTests(unittest.TestCase):
    def call(self, name, arguments, native=None):
        return server.tool_call(FakeClient({"ok": True}), name, arguments, native)

    def test_query_tools_reject_unknown_arguments(self):
        native = FakeM2Client()
        with self.assertRaisesRegex(server.BridgeError, "requires character and vnum"):
            self.call("metin_knowledge_item", {"character": "c", "vnum": 1, "dump": True}, native)
        with self.assertRaisesRegex(server.BridgeError, "requires character and point"):
            self.call("metin_knowledge_point", {"character": "c", "point": 35, "extra": 0}, native)
        with self.assertRaisesRegex(server.BridgeError, "accepts character, usage_class, query, and limit"):
            self.call("metin_knowledge_search_items",
                      {"character": "c", "usage_class": "x", "dump": True}, native)

    def test_consumable_tool_enforces_slot_xor_handle_contract(self):
        native = FakeM2Client()
        with self.assertRaisesRegex(server.BridgeError, "exactly one of slot or handle"):
            self.call("metin_use_consumable", {"character": "c"}, native)
        with self.assertRaisesRegex(server.BridgeError, "exactly one of slot or handle"):
            self.call("metin_use_consumable",
                      {"character": "c", "slot": 1,
                       "handle": dict(HANDLE)}, native)
        with self.assertRaisesRegex(server.BridgeError, "handle must be a generation-safe item handle object"):
            self.call("metin_use_consumable", {"character": "c", "handle": "cell-3"}, native)
        self.assertEqual(native.calls, [])

    def test_recovery_run_requires_config_object(self):
        native = FakeM2Client()
        with self.assertRaisesRegex(server.BridgeError, "requires character and config"):
            self.call("metin_recovery_run", {"character": "c"}, native)
        with self.assertRaisesRegex(server.BridgeError, "config must be a recovery configuration object"):
            self.call("metin_recovery_run", {"character": "c", "config": "fast"}, native)
        self.assertEqual(native.calls, [])


    def test_invalid_trigger_percent_maps_to_typed_invalid_config(self):
        class Native(FakeM2Client):
            def __init__(self):
                self.reset_calls = 0

            def reset_recovery_cancellation(self):
                self.reset_calls += 1

            def run_recovery(self, character, config, *, owner, cancel=None):
                raise AssertionError("executor must not run for an invalid config")

        native = Native()
        # RecoveryConfig.from_mapping rejects this before any executor run.
        with self.assertRaises(server.RecoveryConfigError) as context:
            self.call("metin_recovery_run",
                      {"character": "c", "config": {"hp_trigger_percent": 101}}, native)
        self.assertEqual(context.exception.recovery_code, "invalid_config")
        self.assertEqual(native.reset_calls, 0)


class ConsumableRecoveryDispatchTests(unittest.TestCase):
    def test_hp_sp_action_dispatch_uses_semantic_consumable_layer(self):
        class Native(FakeM2Client):
            def __init__(self):
                super().__init__()
                self.consumed = []

            def use_consumable(self, character, target, *, timeout_ms=None, settle_timeout_ms=None):
                self.calls.append(("use_consumable", character, target, timeout_ms, settle_timeout_ms))
                return {"ok": False, "terminal_reason": "resource_full"}

        native = Native()
        result = server.tool_call(
            FakeClient({"ok": True}),
            "metin_use_consumable",
            {"character": "M2B1234ABCD", "slot": 4},
            native,
        )
        self.assertEqual(result["terminal_reason"], "resource_full")
        self.assertEqual(
            native.calls,
            [("use_consumable", "M2B1234ABCD", 4, None, None)],
        )

    def test_recovery_dispatch_generates_owner_without_public_cancel(self):
        observed = {}

        class Native(FakeM2Client):
            def __init__(self):
                super().__init__()
                self.reset_calls = 0

            def reset_recovery_cancellation(self):
                self.reset_calls += 1

            def run_recovery(self, character, config, *, owner, cancel=None):
                observed["owner"] = owner
                observed["cancel_arg"] = cancel
                return {"schema_version": 1, "ok": True, "terminal_reason": "not_triggered"}

        native = Native()
        result = server.tool_call(
            FakeClient({"ok": True}),
            "metin_recovery_run",
            {"character": "M2B1234ABCD", "config": {"hp_trigger_percent": 50}},
            native,
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["terminal_reason"], "not_triggered")
        self.assertTrue(observed["owner"].startswith("recovery-"))
        # Dispatch passes no cancel callable of its own; the session-bound
        # M2Client.run_recovery injects the shared flag (tested separately).
        self.assertIsNone(observed["cancel_arg"])
        self.assertNotIn("cancellable", result)
        self.assertEqual(native.reset_calls, 1)

    def test_session_run_recovery_merges_shared_cancellation_flag(self):
        observed = {}

        class Executor:
            def run(self, config, owner=None, cancel=None):
                observed["cancel_callable"] = callable(cancel)
                return {"schema_version": 1, "ok": True, "terminal_reason": "not_triggered"}

        client = knowledge_client()
        client.recovery_executor = Executor()
        client._selected = "M2B1234ABCD"
        client.run_recovery("M2B1234ABCD", None, owner="recovery-test")
        self.assertTrue(observed["cancel_callable"])

    def test_removed_cancel_tool_is_unknown(self):
        native = FakeM2Client()
        with self.assertRaisesRegex(server.BridgeError, "unknown tool: metin_recovery_cancel"):
            server.tool_call(FakeClient({"ok": True}), "metin_recovery_cancel", {}, native)
        self.assertEqual(native.calls, [])

    def test_close_sets_internal_recovery_cancellation(self):
        client = knowledge_client()
        self.assertFalse(client._recovery_cancelled.is_set())
        client.close()
        self.assertTrue(client._recovery_cancelled.is_set())

    def test_login_clears_stale_internal_cancellation_flag(self):
        client = knowledge_client()
        client._recovery_cancelled.set()
        client._selected = None
        client.observatory = None
        client.semantic = None
        client.process = type(
            "_FakeProcess", (), {"poll": lambda self: 0, "wait": lambda self, timeout=None: None}
        )()
        client._characters = [{"name": "M2B1234ABCD", "slot": 0}]

        def fake_command(command, *fields, **kwargs):
            if command == "select":
                return {"ok": True, "character": "M2B1234ABCD"}
            if command == "view":
                return {
                    "ok": True,
                    "sequence": 1,
                    "session_generation": 1,
                    "map_generation": 1,
                    "player": {"name": "M2B1234ABCD", "x": 1, "y": 2},
                    "entities": [], "inventory": [], "equipment": [],
                    "ground_items": [], "affects": [],
                }
            return {"ok": True}

        with mock.patch.object(client, "_command", side_effect=fake_command):
            entered = client.login_with_character("M2B1234ABCD")
        self.assertTrue(entered["ok"])
        self.assertFalse(client._recovery_cancelled.is_set())
        self.assertIsNotNone(client.consumables)
        self.assertIsNotNone(client.recovery_executor)
        client.close()
        self.assertIsNone(client.consumables)
        self.assertIsNone(client.recovery_executor)
        self.assertTrue(client._recovery_cancelled.is_set())

    def test_login_constructs_full_session_including_autohunt(self):
        client = knowledge_client()
        client._selected = None
        client.observatory = None
        client.semantic = None
        client.process = type(
            "_FakeProcess", (), {"poll": lambda self: 0, "wait": lambda self, timeout=None: None}
        )()
        client._characters = [{"name": "M2B1234ABCD", "slot": 0}]

        def fake_command(command, *fields, **kwargs):
            if command == "select":
                return {"ok": True, "character": "M2B1234ABCD"}
            if command == "view":
                return {
                    "ok": True,
                    "sequence": 1,
                    "session_generation": 1,
                    "map_generation": 1,
                    "player": {"name": "M2B1234ABCD", "x": 1, "y": 2},
                    "entities": [], "inventory": [], "equipment": [],
                    "ground_items": [], "affects": [],
                }
            return {"ok": True}

        with mock.patch.object(client, "_command", side_effect=fake_command):
            entered = client.login_with_character("M2B1234ABCD")
        try:
            self.assertTrue(entered["ok"])
            # Every session-bound object is constructed on the sole Observatory.
            for attribute in ("semantic", "observatory", "item_actions",
                              "consumables", "recovery_executor", "autohunt"):
                self.assertIsNotNone(getattr(client, attribute), attribute)
            self.assertIs(client.autohunt.layer, client.semantic)
            self.assertEqual(client._session_generation, 1)
            # The consumable layer shares the semantic layer's control lease.
            self.assertIs(client.consumables.lease, client.semantic.lease)
            self.assertIs(client.recovery_executor._observation._m2_client, client)
        finally:
            client.close()
        for attribute in ("semantic", "observatory", "item_actions",
                          "consumables", "recovery_executor", "autohunt"):
            self.assertIsNone(getattr(client, attribute))

    def test_autohunt_start_with_recovery_routes_session_executor(self):
        class Native(FakeM2Client):
            def __init__(self):
                super().__init__()
                self.executor_sentinel = object()
                self.start_calls = []

                class RoutedAutoHunt:
                    def start(inner_self, config, recovery_executor=None):
                        self.start_calls.append((config, recovery_executor))
                        return {"ok": True, "job_id": "autohunt-fake", "state": "created"}

                self.autohunt = RoutedAutoHunt()

            def recovery_executor_for(self, character):
                return self.executor_sentinel

        native = Native()
        result = server.tool_call(
            FakeClient({"ok": True}),
            "metin_autohunt_start",
            {
                "character": "M2B1234ABCD",
                "config": {"area": {"center": {"x": 0, "y": 0}, "radius": 100},
                           "recovery": {"hp_trigger_percent": 50}},
            },
            native,
        )
        self.assertTrue(result["ok"])
        self.assertEqual(len(native.start_calls), 1)
        self.assertIs(native.start_calls[0][1], native.executor_sentinel)

    def test_autohunt_start_without_recovery_passes_no_executor(self):
        class Native(FakeM2Client):
            def __init__(self):
                super().__init__()
                self.start_calls = []

                class PlainAutoHunt:
                    def start(inner_self, config, recovery_executor=None):
                        self.start_calls.append((config, recovery_executor))
                        return {"ok": True, "job_id": "autohunt-fake", "state": "created"}

                self.autohunt = PlainAutoHunt()

        native = Native()
        result = server.tool_call(
            FakeClient({"ok": True}),
            "metin_autohunt_start",
            {"character": "M2B1234ABCD",
             "config": {"area": {"center": {"x": 0, "y": 0}, "radius": 100}}},
            native,
        )
        self.assertTrue(result["ok"])
        self.assertIsNone(native.start_calls[0][1])


    def test_session_replacement_clears_previous_session_objects(self):
        client = knowledge_client()
        client.observatory = object()
        client.item_actions = object()
        client.consumables = object()
        client.recovery_executor = object()
        client.semantic = object()
        client.autohunt = None
        client.close()
        self.assertIsNone(client.observatory)
        self.assertIsNone(client.item_actions)
        self.assertIsNone(client.consumables)
        self.assertIsNone(client.recovery_executor)
        self.assertIsNone(client.semantic)

    def test_trust_boundary_no_private_fields_in_public_results(self):
        with _KnowledgeEnv():
            client = knowledge_client()
            results = [
                server.tool_call(None, "metin_knowledge_metadata", {}, client),
                server.tool_call(None, "metin_knowledge_item",
                                 {"character": "M2B1234ABCD", "vnum": 27001}, client),
                server.tool_call(None, "metin_knowledge_search_items",
                                 {"character": "M2B1234ABCD", "query": "potion"}, client),
                server.tool_call(None, "metin_knowledge_point",
                                 {"character": "M2B1234ABCD", "point": 35}, client),
                server.tool_call(None, "metin_knowledge_affect",
                                 {"character": "M2B1234ABCD", "affect": "AFFECT_SLOW"}, client),
            ]
            for result in results:
                serialized = json.dumps(result).lower()
                for forbidden in ("password", "sql ", "verifier", "fixture_telemetry",
                                  "database_id", "raw_packet"):
                    self.assertNotIn(forbidden, serialized)
                self.assertNotIn(".json", serialized)


class AffectSurfaceTests(unittest.TestCase):
    """The affects domain and its wait conditions are public player surface."""

    def test_affects_domain_is_public_state_and_change_surface(self):
        self.assertIn("affects", server.PUBLIC_STATE_DOMAINS)
        self.assertIn("affects", server.CHANGE_DOMAINS)
        domains_enum = server.DOMAINS_SCHEMA["items"]["enum"]
        self.assertIn("affects", domains_enum)
        changes_enum = server.CHANGES_SCHEMA["properties"]["domains"]["items"]["enum"]
        self.assertIn("affects", changes_enum)
        # The snapshot schema itself stays unchanged; affects flows through
        # the Observatory envelope like every other domain.
        self.assertNotIn("affects", server.STATE_SCHEMA["properties"])

    def test_affect_wait_condition_branches_match_observatory_contract(self):
        branches = {
            branch["properties"]["kind"]["const"]: branch
            for branch in server.WAIT_CONDITION_SCHEMA["oneOf"]
        }
        present = branches["affect_present"]
        self.assertEqual(
            set(present["required"]), {"kind", "type", "apply_on"}
        )
        self.assertEqual(present["properties"]["type"]["maximum"], 0xFFFFFFFF)
        self.assertEqual(present["properties"]["apply_on"]["maximum"], 255)
        self.assertEqual(present["properties"]["generation"]["minimum"], 1)
        removed = branches["affect_removed"]
        self.assertEqual(set(removed["required"]), {"kind", "type", "apply_on"})
        self.assertNotIn("generation", removed["properties"])

    def test_affect_wait_for_dispatches_to_observatory(self):
        class Native(FakeM2Client):
            def wait_for(self, character, condition, timeout_ms, poll_interval_ms=None):
                self.calls.append(("wait_for", character, condition))
                return {"ok": True, "terminal_reason": "completed"}

        native = Native()
        result = server.tool_call(
            FakeClient({"ok": True}),
            "metin_wait_for",
            {
                "character": "M2B1234ABCD",
                "condition": {"kind": "affect_present", "type": 1, "apply_on": 0},
                "timeout_ms": 1000,
            },
            native,
        )
        self.assertTrue(result["ok"])
        self.assertEqual(
            native.calls,
            [("wait_for", "M2B1234ABCD", {"kind": "affect_present", "type": 1, "apply_on": 0})],
        )

    def test_state_domains_accept_affects(self):
        native = FakeM2Client()
        result = server.tool_call(
            FakeClient({"ok": True}),
            "metin_state",
            {"character": "M2B1234ABCD", "domains": ["player", "affects"]},
            native,
        )
        self.assertTrue(result["ok"])
        self.assertEqual(native.calls, [("state", "M2B1234ABCD", ["player", "affects"])])


class BoundaryDTOTests(unittest.TestCase):
    """CAI-TB-001/007: native identity and transport data never go public."""

    RAW_ROW = {"index": 2, "id": 424242, "name": "M2B1234ABCD", "port": 13000}

    def test_create_and_list_return_allowlisted_dtos_only(self):
        client = knowledge_client()
        client._command = lambda command, *fields, **kwargs: {
            "ok": True, "characters": [dict(self.RAW_ROW)]
        }
        fake_process = type(
            "_FakeProcess", (), {"poll": lambda self: 0, "wait": lambda self, timeout=None: None}
        )()
        with mock.patch.object(server.subprocess, "Popen", return_value=fake_process):
            created = client.create("account", "secret")
        listed = client.list_characters()
        for payload in (created, listed):
            self.assertEqual(payload["characters"], [{"name": "M2B1234ABCD", "slot": 2}])
            serialized = json.dumps(payload)
            for forbidden in ("id", "port", "424242", "13000", "dwID"):
                self.assertNotIn(f'"{forbidden}"', serialized)
        # Raw rows stay private to the session for selection.
        self.assertEqual(client._characters_raw, [dict(self.RAW_ROW)])
        client.close()
        self.assertEqual(client._characters_raw, [])

    def test_m2client_send_use_item_is_the_consumable_driver(self):
        """M2Client satisfies ConsumableDriver via one normal native command;
        no second semantic action path is involved."""
        client = knowledge_client()
        seen = []

        def fake_command(command, *fields, **kwargs):
            seen.append((command, fields))
            return {"ok": True, "packet_summary": {"header": 71}}

        client.process = type(
            "_FakeProcess", (), {"poll": lambda self: 0, "wait": lambda self, timeout=None: None}
        )()
        client._selected = "M2B1234ABCD"
        with mock.patch.object(client, "_command", side_effect=fake_command):
            reply = client.send_use_item(7)
        self.assertEqual(seen, [("use_item", ("7",))])
        self.assertTrue(reply["ok"])
        # The driver contract SemanticConsumables expects.
        self.assertTrue(hasattr(client, "observe_raw"))
        client.close()

    def test_m2client_send_use_item_rejects_bad_slots(self):
        client = knowledge_client()
        client._selected = "M2B1234ABCD"
        for bad in (-1, 90, True, "3"):
            with self.assertRaisesRegex(server.BridgeError, "slot must be an integer"):
                client.send_use_item(bad)
        client._selected = None
        with self.assertRaisesRegex(server.BridgeError, "not in the world"):
            client.send_use_item(0)

    def test_login_selects_by_public_name_and_slot(self):
        client = knowledge_client()
        seen_commands = []

        def fake_command(command, *fields, **kwargs):
            seen_commands.append((command, fields))
            if command == "select":
                return {"ok": True, "character": "M2B1234ABCD"}
            if command == "view":
                return {
                    "ok": True, "sequence": 1, "session_generation": 1,
                    "map_generation": 1,
                    "player": {"name": "M2B1234ABCD", "x": 1, "y": 2},
                    "entities": [], "inventory": [], "equipment": [],
                    "ground_items": [], "affects": [],
                }
            return {"ok": True}

        client.process = type(
            "_FakeProcess", (), {"poll": lambda self: 0, "wait": lambda self, timeout=None: None}
        )()
        client._characters_raw = [dict(self.RAW_ROW)]
        client._characters = server._public_characters(client._characters_raw)
        with mock.patch.object(client, "_command", side_effect=fake_command):
            entered = client.login_with_character("M2B1234ABCD")
        try:
            self.assertTrue(entered["ok"])
            # slot 2 -> native select argument "3"; no raw id/port is sent.
            self.assertIn(("select", ("3",)), seen_commands)
            serialized = json.dumps(seen_commands)
            self.assertNotIn("424242", serialized)
            self.assertNotIn("13000", serialized)
        finally:
            client.close()


class BoundaryErrorSanitizationTests(unittest.TestCase):
    """CAI-TB-012: host paths and native names never serialize in errors."""

    def test_public_error_text_redacts_paths_and_binary_names(self):
        samples = [
            "/opt/m2agent/knowledge.json missing",
            "C:\\private\\trace\\client.log rotated",
            "../secrets/fixture.json unreadable",
            "spawn of /usr/local/bin/m2-headless-client failed",
        ]
        for sample in samples:
            cleaned = server._public_error_text(sample)
            self.assertNotIn("/", cleaned.replace("[redacted]", ""))
            self.assertNotIn("\\", cleaned.replace("[redacted]", ""))
            self.assertNotIn("m2-headless-client", cleaned)
            self.assertNotIn("fixture.json", cleaned)

    def test_dispatch_sanitizes_path_bearing_bridge_errors(self):
        class Native(FakeM2Client):
            def state(self, character, domains=None):
                raise server.BridgeError(
                    "artifact_unavailable: /opt/m2/private/knowledge.json not found"
                )

        native = Native()
        response = server.dispatch(
            FakeClient({"ok": True}),
            modern_request(9, "tools/call", {"name": "metin_state",
                                             "arguments": {"character": "M2B1234ABCD"}}),
            native,
        )
        text = json.dumps(response)
        self.assertNotIn("/opt/m2", text)
        self.assertNotIn("knowledge.json", text)
        self.assertIn("redacted", text)

    def test_knowledge_query_error_details_are_sanitized(self):
        error = server.KnowledgeQueryError(
            "knowledge artifact not found at /opt/m2/secret/artifact.json",
            "artifact_unavailable",
            {"path": "/opt/m2/secret/artifact.json", "attempt": 3},
        )
        self.assertNotIn("/opt/m2", str(error))
        sanitized = error.details["path"]
        self.assertNotIn("/", sanitized.replace("[redacted]", ""))
        self.assertNotIn("artifact.json", sanitized)


if __name__ == "__main__":
    unittest.main()


class NpcClickToolTests(unittest.TestCase):
    """metin_npc_click: in-world enforcement, vid validation, native dispatch."""

    def call(self, arguments, native):
        return server.tool_call(
            FakeClient({"ok": True}),
            "metin_npc_click",
            {"character": "M2B1234ABCD", **arguments},
            native,
        )

    def test_click_dispatches_to_native_with_vid(self):
        class Native(FakeM2Client):
            def raw_view(self, character):
                self.calls.append(("raw_view", character))
                return {"ok": True, "player": {"name": character}}

            def send_action(self, command, arguments):
                self.calls.append(("send_action", command, arguments))
                return {"ok": True, "action": "npc_click"}

        native = Native()
        result = self.call({"vid": 2819}, native)
        self.assertTrue(result["ok"])
        self.assertEqual(native.calls[-2:], [
            ("raw_view", "M2B1234ABCD"),
            ("send_action", "npc_click", [2819]),
        ])

    def test_click_rejects_nonpositive_or_nonint_vid(self):
        for bad in (0, -5, True, "2819"):
            with self.assertRaises(server.BridgeError):
                self.call({"vid": bad}, FakeM2Client())

    def test_click_rejects_unexpected_arguments(self):
        with self.assertRaisesRegex(server.BridgeError, "requires character and vid"):
            self.call({"vid": 5, "extra": 1}, FakeM2Client())

    def test_click_requires_in_world_client(self):
        class Native(FakeM2Client):
            def raw_view(self, character):
                raise server.BridgeError("native client returned an incomplete client PlayerView")

        with self.assertRaises(server.BridgeError):
            self.call({"vid": 7}, Native())
