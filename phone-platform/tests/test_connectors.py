import asyncio
import importlib
import json
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import patch
import uuid

import httpx

from phone_platform.connectors import CodexConnector, ConnectorError, HuddleConnector


class PhoneConnectorTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "control.sock"
        self.calls = []
        self.reply = lambda method, params: {"result": {}}
        self.server = await asyncio.start_unix_server(self.receive, str(self.path))
        self.connector = CodexConnector(self.path, timeout=.2)

    async def asyncTearDown(self):
        self.server.close()
        await self.server.wait_closed()
        self.tmp.cleanup()

    async def receive(self, reader, writer):
        try:
            body = json.loads(await reader.readline())
            self.calls.append(body)
            reply = self.reply(body["method"], body["params"])
            encoded = json.dumps(reply).encode() + b"\n"
            # Framing must survive a reply split across transport packets.
            writer.write(encoded[:3])
            await writer.drain()
            writer.write(encoded[3:])
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async def test_session_ids_keep_existing_callback_numbers(self):
        self.reply = lambda method, params: {"result": {"id": params["session_id"], "extension": "611007"}
            if method == "session" else [{"id": "question-1", "state": "pending"}]}
        result = await self.connector.get_session("codex:7")
        self.assertEqual("611007", result["extension"])
        self.assertTrue(result["questions_available"])
        self.assertEqual("question-1", result["questions"][0]["id"])
        self.assertEqual(["session", "questions"], [call["method"] for call in self.calls])
        await self.connector.send_input("611-007", " Continue ")
        self.assertEqual({"session_id": 7, "text": "Continue"}, self.calls[-1]["params"])

    async def test_older_bridge_can_still_return_session(self):
        self.reply = lambda method, params: {"result": {"id": 1}} if method == "session" else {"error": "Unknown control method"}
        result = await self.connector.get_session(1)
        self.assertFalse(result["questions_available"])
        self.assertEqual([], result["questions"])

    async def test_create_operator_submits_to_the_same_durable_session(self):
        def reply(method, params):
            return {"result": [] if method == "questions" else {"id": 12, "extension": "611012"}}
        self.reply = reply
        result = await self.connector.create_operator("Slack helper", "Find Alex", host="workstation")
        self.assertEqual(12, result["id"])
        self.assertEqual(["create", "submit", "session", "questions"], [call["method"] for call in self.calls])
        self.assertEqual("workstation", self.calls[0]["params"]["host"])
        self.assertEqual(12, self.calls[1]["params"]["session_id"])

    async def test_invalid_operator_prompt_does_not_allocate_an_extension(self):
        with self.assertRaises(ValueError):
            await self.connector.create_operator("Task", " ")
        self.assertEqual([], self.calls)

    async def test_amp_operator_selects_engine_before_submitting(self):
        self.reply = lambda method, params: {"result": [] if method == "questions" else {"id": 8, "engine":"amp"}}
        await self.connector.create_operator("Amp task", "Review changes", engine="amp")
        self.assertEqual("amp", self.calls[0]["params"]["engine"])
        self.assertEqual(["create", "submit", "session", "questions"], [c["method"] for c in self.calls])

    async def test_amp_task_is_not_submitted_to_an_old_codex_bridge(self):
        self.reply = lambda method, params: {"result": {"id": 8}}
        with self.assertRaisesRegex(ConnectorError, "did not confirm Amp"):
            await self.connector.create_operator("Amp task", "Review changes", engine="amp")
        self.assertEqual(["create"], [c["method"] for c in self.calls])

    async def test_invalid_engine_does_not_allocate_an_extension(self):
        with self.assertRaises(ValueError):
            await self.connector.create_operator("Task", "Review", engine="unknown")
        self.assertEqual([], self.calls)

    async def test_health_includes_runner_capabilities(self):
        capabilities = {"default_engine":"amp", "backends":[{"engine":"amp", "configured":True}]}
        self.reply = lambda method, params: {"result": [] if method == "sessions" else capabilities}
        self.assertEqual(capabilities, (await self.connector.health())["capabilities"])

    async def test_older_bridge_health_does_not_invent_amp_capabilities(self):
        self.reply = lambda method, params: {"result": []} if method == "sessions" else {"error":"Unknown control method"}
        result = await self.connector.health()
        self.assertTrue(result["healthy"])
        self.assertEqual({}, result["capabilities"])

    async def test_submission_failure_does_not_create_a_second_task(self):
        self.reply = lambda method, params: {"result": {"id": 9}} if method == "create" else {"error": "Busy"}
        with self.assertRaisesRegex(ConnectorError, "Session 9 was created"):
            await self.connector.create_operator("Task", "Do this")
        self.assertEqual(["create", "submit"], [call["method"] for call in self.calls])

    async def test_callback_message_uses_durable_queue_not_manual_ring(self):
        await self.connector.request_callback(3, "Which room?", "task:q1")
        self.assertEqual("ask", self.calls[0]["method"])
        self.assertEqual("task:q1", self.calls[0]["params"]["request_key"])
        self.assertEqual("Which room?", self.calls[0]["params"]["questions"][0]["question"])
        await self.connector.request_callback(3)
        self.assertEqual("ring", self.calls[-1]["method"])

    async def test_answer_rejects_a_question_owned_by_another_session(self):
        self.reply = lambda method, params: {"result": {"session_id": 2}}
        with self.assertRaisesRegex(ValueError, "another session"):
            await self.connector.answer_question(1, "question", "Blue")
        self.assertEqual(["question"], [call["method"] for call in self.calls])

    async def test_answer_selects_the_single_unanswered_item(self):
        self.reply = lambda method, params: {"result": {"session_id": 1,
            "questions": [{"id": "room"}, {"id": "color"}], "answers": {"room": {"answers": ["Kitchen"]}}}}
        await self.connector.answer_question(1, "question", "Blue")
        self.assertEqual({"question_id": "question", "item_id": "color", "text": "Blue"}, self.calls[-1]["params"])

    async def test_inbox_reads_do_not_acknowledge_by_default(self):
        await self.connector.inbox(2)
        self.assertIs(False, self.calls[-1]["params"]["acknowledge"])

    async def test_unavailable_bridge_has_actionable_health(self):
        self.connector.socket_path = Path(self.tmp.name) / "missing.sock"
        self.assertEqual("offline", (await self.connector.health())["status"])
        with self.assertRaises(ConnectorError) as caught:
            await self.connector.cancel(1)
        self.assertEqual(503, caught.exception.status_code)


class HuddleConnectorTests(unittest.IsolatedAsyncioTestCase):
    async def test_outgoing_call_keeps_request_id_and_bearer_off_url(self):
        requests = []
        async def handle(request):
            requests.append(request)
            return httpx.Response(200, json={"phase": "preparing", "user_id": "U123"})
        client = HuddleConnector("http://127.0.0.1:8099", "test-secret", transport=httpx.MockTransport(handle))
        request_id = str(uuid.uuid4())
        result = await client.dial("U123", request_id)
        self.assertEqual("preparing", result["phase"])
        self.assertEqual(request_id, result["request_id"])
        payload = json.loads(requests[0].content)
        self.assertEqual(request_id, payload["request_id"])
        self.assertEqual("Bearer test-secret", requests[0].headers["Authorization"])
        self.assertNotIn("test-secret", str(requests[0].url))

    async def test_mutations_are_never_retried_and_errors_hide_upstream_body(self):
        requests = []
        async def handle(request):
            requests.append(request)
            return httpx.Response(502, text="private-provider-session-cookie")
        client = HuddleConnector("http://127.0.0.1:8099", "test-secret", transport=httpx.MockTransport(handle))
        with self.assertRaises(ConnectorError) as caught:
            await client.dial("U123")
        self.assertNotIn("private-provider", str(caught.exception))
        self.assertEqual(1, len(requests))

    async def test_redirect_does_not_forward_credentials(self):
        requests = []
        async def handle(request):
            requests.append(request)
            return httpx.Response(302, headers={"Location": "https://elsewhere.invalid/control"})
        client = HuddleConnector("http://127.0.0.1:8099", "test-secret", transport=httpx.MockTransport(handle))
        with self.assertRaises(ConnectorError):
            await client.lookup("Alex")
        self.assertEqual(1, len(requests))

    async def test_degraded_health_preserves_call_phase(self):
        async def handle(request):
            return httpx.Response(503, json={"healthy": False, "call_phase": "joining", "dry_run": False})
        client = HuddleConnector("http://127.0.0.1:8099", "", transport=httpx.MockTransport(handle))
        health = await client.health()
        self.assertEqual("degraded", health["status"])
        self.assertEqual("joining", health["call_phase"])
        self.assertFalse(health["control_configured"])
        with self.assertRaisesRegex(ConnectorError, "token"):
            await client.lookup("Alex")

    async def test_base_url_rejects_embedded_credentials(self):
        with self.assertRaises(ValueError):
            HuddleConnector("http://user:password@localhost:8099", "test-secret")


class ExistingControlTests(unittest.IsolatedAsyncioTestCase):
    async def test_pending_questions_rpc_is_scoped_to_session(self):
        voice = str(Path(__file__).resolve().parents[2] / "voice")
        with patch.object(sys, "path", [voice, *sys.path]):
            control = importlib.import_module("control")
            store_module = importlib.import_module("session_store")
        with tempfile.TemporaryDirectory() as tmp:
            store = store_module.Store(Path(tmp) / "sessions.db")
            try:
                one = store.create_session("One", "")
                two = store.create_session("Two", "")
                question = store.add_question(one["id"], [{"id": "answer", "question": "Which color?"}], "mcp")
                store.add_question(two["id"], [{"id": "answer", "question": "Which room?"}], "mcp")
                api = control.Control(types.SimpleNamespace(store=store))
                result = await api.dispatch("questions", {"session_id": one["id"]})
                self.assertEqual([question["id"]], [item["id"] for item in result])
                self.assertEqual(2, len(await api.dispatch("questions", {})))
            finally:
                store.db.close()

    async def test_configured_mcp_transport_uses_platform_without_socket_fallback(self):
        voice = str(Path(__file__).resolve().parents[2] / "voice")
        with patch.object(sys, "path", [voice, *sys.path]):
            control = importlib.import_module("control")
        from unittest.mock import AsyncMock
        with patch.dict("os.environ", {"PHONE_PLATFORM_URL": "http://127.0.0.1:8088"}), \
             patch.object(control, "platform_request", new_callable=AsyncMock) as request, \
             patch.object(control.asyncio, "open_unix_connection", new_callable=AsyncMock) as unix:
            request.return_value = {"result": {"id": 4, "extension": "611004"}}
            self.assertEqual(4, (await control.request("register", session_key="thread-1"))["id"])
            request.assert_awaited_once_with("/api/v1/phone/rpc", {"method": "register", "params": {"session_key": "thread-1"}})
            unix.assert_not_awaited()
            request.side_effect = RuntimeError("API unavailable")
            with self.assertRaises(RuntimeError):
                await control.request("ring", session_id=4)
            unix.assert_not_awaited()


class OperatorClientTests(unittest.TestCase):
    def test_huddle_cli_requires_a_stable_request_id(self):
        from phone_platform.client import main
        with patch("phone_platform.client.Client") as client, patch("builtins.print"):
            client.return_value.huddle.return_value = {"phase": "preparing"}
            request_id = str(uuid.uuid4())
            self.assertEqual(0, main(["huddle", "dial", "U123", "--request-id", request_id]))
            client.return_value.huddle.assert_called_once_with(
                "dial", user_id="U123", request_id=request_id, mode="ring")

    def test_generic_operator_cli_keeps_integration_context(self):
        from phone_platform.client import main
        with patch("phone_platform.client.Client") as client, patch("builtins.print"):
            client.return_value.operator.return_value = {"id": "codex:1"}
            self.assertEqual(0, main(["operator", "Slack helper", "Find Alex", "--integration", "slack-huddles",
                                     "--instructions", "Ask if there are multiple matches"]))
            client.return_value.operator.assert_called_once_with(
                "Slack helper", "Find Alex", host="proxmox", cwd=None,
                instructions="Ask if there are multiple matches", integration="slack-huddles", engine=None)


if __name__ == "__main__":
    unittest.main()
