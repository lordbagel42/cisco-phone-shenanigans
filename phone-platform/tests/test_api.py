"""API contract checks with real persistence and no telephone/cloud side effects."""
import asyncio
import base64
from concurrent.futures import ThreadPoolExecutor
import copy
import importlib
import io
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlsplit
import uuid
import wave
import xml.etree.ElementTree as ET

from fastapi.testclient import TestClient

from phone_platform.app import create_app
from phone_platform.config import Config
from phone_platform.connectors import ConnectorError
from phone_platform.speech import SpeechError
from phone_platform.store import Store


API = "/api/v1"


class FakeCodex:
    def __init__(self):
        self.sessions = {}
        self.questions = {}
        self.calls = []
        self.keys = {}
        self.operator_count = 0
        self.fail = False
        self.fail_create = False

    def new(self, title, kind="managed", host="proxmox"):
        number = len(self.sessions) + 1
        result = {"id": number, "title": title, "state": "idle", "extension": f"611{number:03d}",
                  "host": host, "kind": kind, "created": time.time(), "updated": time.time(),
                  "progress": "", "last_reply": "", "questions": []}
        self.sessions[number] = result
        return copy.deepcopy(result)

    @staticmethod
    def number(value):
        return int(str(value).removeprefix("codex:"))

    async def list_sessions(self):
        if self.fail:
            raise ConnectorError("Phone bridge is unavailable", 503)
        return copy.deepcopy(list(self.sessions.values()))

    async def get_session(self, id):
        return copy.deepcopy(self.sessions[self.number(id)])

    async def health(self):
        return {"healthy": not self.fail, "status": "offline" if self.fail else "connected",
                "detail": "Unavailable" if self.fail else "Connected", "capabilities": {
                    "default_engine": "amp", "backends": [{"engine": "amp", "host": "proxmox", "executor": "runner:homelab-amp", "configured": True}]}}

    async def create_operator(self, title, prompt, host="proxmox", cwd=None, engine=None):
        self.operator_count += 1
        self.calls.append(("create", title, prompt, host, cwd, engine))
        await asyncio.sleep(.025)
        result = self.new(title, host=host)
        self.sessions[result["id"]]["engine"] = result["engine"] = engine or "amp"
        if result["engine"] == "amp":
            details = {"executor": "runner:homelab-amp", "thread_id": "T-audit-test", "thread_url": "https://ampcode.com/threads/T-audit-test"}
            self.sessions[result["id"]].update(details)
            result.update(details)
        if self.fail_create:
            raise ConnectorError("Bridge reply lost; check sessions before retrying", 504)
        return result

    async def register_session(self, key, title, cwd=""):
        if key not in self.keys:
            self.keys[key] = self.new(title, "external")["id"]
        return copy.deepcopy(self.sessions[self.keys[key]])

    async def send_input(self, id, text):
        self.calls.append(("input", id, text))
        self.sessions[self.number(id)]["state"] = "running"
        return {"message": "Instruction delivered"}

    async def cancel(self, id):
        self.calls.append(("cancel", id))
        self.sessions[self.number(id)]["state"] = "interrupted"
        return {"message": "Task stopped"}

    async def update_session(self, id, summary, state="running"):
        self.sessions[self.number(id)].update(state=state, progress=summary)
        return await self.get_session(id)

    async def inbox(self, id, acknowledge=False):
        self.calls.append(("inbox", id, acknowledge))
        return []

    async def ask_question(self, id, questions, request_key=None):
        record = {"id": str(uuid.uuid4()), "session_id": self.number(id), "state": "pending",
                  "questions": questions, "answers": {}, "request_key": request_key}
        self.questions[record["id"]] = record
        self.calls.append(("ask", id, questions))
        return copy.deepcopy(record)

    async def request_callback(self, id):
        self.calls.append(("ring", id))
        return {"extension": self.sessions[self.number(id)]["extension"]}

    async def answer_question(self, id, question_id, text, item_id=None):
        record = self.questions[question_id]
        record["answers"][item_id or "answer"] = {"answers": [text]}
        record["state"] = "answered"
        return copy.deepcopy(record)

    async def request(self, method, **params):
        self.calls.append(("rpc", method, params))
        if method == "sessions":
            return await self.list_sessions()
        if method == "register":
            return await self.register_session(params["session_key"], params.get("title", "Task"))
        if method == "question":
            return copy.deepcopy(self.questions[params["question_id"]])
        if method == "questions":
            return list(self.questions.values())
        return {"method": method, "params": params}


class FakeHuddle:
    def __init__(self):
        self.calls = []
        self.phase = "preparing"
        self.history = []
        self.fail_lookup = False

    async def health(self):
        return {"healthy": True, "status": "connected", "detail": "Connected", "control_configured": True}

    async def lookup(self, query):
        self.calls.append(("lookup", query))
        if self.fail_lookup:
            raise ConnectorError("Directory unavailable",503)
        return {"users": [{"id": "U123", "name": "Alex & Pat", "username": "alex"}], "more": False}

    async def recent(self):
        return {"contacts":self.history}

    async def dial(self, user_id, request_id=None, mode="ring"):
        self.calls.append(("dial", user_id, request_id, mode))
        return {"request_id": request_id or str(uuid.uuid4()), "user_id": user_id, "phase": self.phase}

    async def command(self, command, **params):
        self.calls.append((command, params))
        return {"request_id": params["request_id"], "phase": self.phase}

    async def status(self, request_id):
        return await self.command("status", request_id=request_id)


class FakeSpeech:
    def __init__(self):
        self.calls = []
        self.fail = False

    async def transcribe(self, audio, filename="audio.wav", provider=None, language=None, route=None, prompt=None):
        self.calls.append(("transcribe", audio, filename, provider, language, route, prompt))
        if self.fail:
            raise SpeechError("Speech provider unavailable")
        return {"text": "Turn on the lights", "provider": provider or "whisper"}

    async def synthesize(self, text, provider=None, route=None):
        self.calls.append(("synthesize", text, provider, route))
        if self.fail:
            raise SpeechError("Speech provider unavailable")
        output = io.BytesIO()
        with wave.open(output, "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(8000)
            wav.writeframes(b"\0\0" * 160)
        return output.getvalue(), "audio/wav"


class ApiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.config = Config(state_dir=root / "state", voice_socket=root / "voice.sock",
            models_dir=root / "models", huddle_config=root / "huddle.json",
            home_assistant_config=root / "ha.json", web_dir=root / "web")
        self.codex, self.huddle, self.speech = FakeCodex(), FakeHuddle(), FakeSpeech()
        self.patch = patch("phone_platform.app.HuddleConnector", return_value=self.huddle)
        self.patch.start()
        self.app = create_app(self.config, self.codex, self.speech)
        self.store = self.app.state.store
        self.auth = {"Authorization": "Bearer " + self.store.admin_token}
        self.client = TestClient(self.app)
        self.client.__enter__()

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.patch.stop()
        self.tmp.cleanup()

    def request(self, method, path, **kwargs):
        kwargs["headers"] = {**self.auth, **kwargs.get("headers", {})}
        return self.client.request(method, API + path, **kwargs)

    def test_auth_cookie_bearer_logout_and_csrf(self):
        self.assertEqual(401, self.client.get(API + "/sessions").status_code)
        self.assertEqual(200, self.request("GET", "/sessions").status_code)
        login = self.client.post(API + "/auth/login", json={"token": self.store.admin_token})
        self.assertEqual(200, login.status_code)
        self.assertIn("HttpOnly", login.headers["set-cookie"])
        self.assertIn("SameSite=strict", login.headers["set-cookie"])
        self.assertEqual(200, self.client.get(API + "/auth/session").status_code)
        rejected = self.client.patch(API + "/settings", json={"name": "Injected"}, headers={"Origin": "https://elsewhere.invalid"})
        self.assertEqual(403, rejected.status_code)
        self.assertEqual("Switchboard", self.store.get("settings", "main")["name"])
        self.assertEqual(200, self.client.post(API + "/auth/logout").status_code)
        self.assertEqual(401, self.client.get(API + "/auth/session").status_code)

    def test_sign_in_link_is_single_use_and_validation_never_echoes_token(self):
        token = self.store.login("link", 30)
        self.assertEqual(200, self.client.post(API + "/auth/login", json={"token": token}).status_code)
        self.assertEqual(401, self.client.post(API + "/auth/login", json={"token": token}).status_code)
        invalid = "private-token-" * 100
        result = self.client.post(API + "/auth/login", json={"token": invalid})
        self.assertEqual(422, result.status_code)
        self.assertNotIn(invalid, result.text)

    def test_directory_token_cannot_authenticate_to_the_api(self):
        response = self.client.get(API + "/sessions", headers={"Authorization": "Bearer " + self.store.phone_token})
        self.assertEqual(401, response.status_code)
        self.assertEqual(401, self.client.get("/phone/directories").status_code)
        self.assertEqual(401, self.client.get("/phone/directories", params={"token": self.store.admin_token}).status_code)
        response = self.client.get("/phone/directories", params={"token": self.store.phone_token})
        self.assertEqual(200, response.status_code)
        self.assertEqual("CiscoIPPhoneMenu", ET.fromstring(response.content).tag)

    def test_non_ascii_credentials_are_rejected_without_server_error(self):
        self.assertEqual(401, self.client.post(API + "/auth/login", json={"token": "你好"}).status_code)
        self.assertEqual(401, self.client.get("/phone/directories", params={"token": "你好"}).status_code)

    def test_event_cursor_does_not_skip_backlogged_events(self):
        ids = [self.store.event("test.event", str(index))["id"] for index in range(10)]
        result = self.request("GET", "/events", params={"after": ids[0], "limit": 3}).json()["events"]
        self.assertEqual(ids[1:4], [event["id"] for event in result])

    def test_external_registration_reuses_callback_number_and_optional_directory(self):
        data = {"title": "Build something", "integration": "my-app", "external_key": "thread-1", "metadata": {"feature": "example"}}
        first = self.request("POST", "/sessions", json=data).json()
        second = self.request("POST", "/sessions", json=data).json()
        self.assertEqual("codex:1", first["id"])
        self.assertEqual(first["extension"], second["extension"])
        self.assertEqual("my-app", first["integration"])
        self.assertEqual(1, len(self.codex.sessions))
        directories = self.request("GET", "/directories").json()["directories"]
        self.assertNotIn("my-app", {item["id"] for item in directories})
        self.assertEqual([], next(item for item in directories if item["id"] == "codex")["entries"])

    def test_operator_create_input_stop_and_non_acknowledging_inbox(self):
        record = self.request("POST", "/operators", json={"title": "Operator", "prompt": "Find a contact", "instructions": "Ask when unclear", "host": "workstation"}).json()
        self.assertEqual("codex:1", record["id"])
        self.assertEqual("amp", record["engine"])
        self.assertEqual("amp", record["integration"])
        self.assertEqual("runner:homelab-amp", record["executor"])
        self.assertEqual("https://ampcode.com/threads/T-audit-test", record["thread_url"])
        self.assertEqual("amp", self.codex.calls[0][5])
        self.assertIn("Ask when unclear", self.codex.calls[0][2])
        self.assertEqual("workstation", self.codex.calls[0][3])
        self.assertEqual(200, self.request("POST", "/sessions/codex:1/input", json={"text": "Use Alex"}).status_code)
        result = self.request("GET", "/sessions/codex:1").json()
        self.assertEqual("running", result["state"])
        self.assertIn(("inbox", "codex:1", False), self.codex.calls)
        self.assertEqual(200, self.request("POST", "/sessions/codex:1/cancel").status_code)
        self.assertEqual("interrupted", self.codex.sessions[1]["state"])

    def test_legacy_sessions_keep_engine_and_separate_phone_directory(self):
        legacy = self.codex.new("Existing Codex conversation")
        amp = self.request("POST", "/operators", json={"title": "Amp task", "prompt": "Review project"}).json()
        current = self.request("GET", "/sessions").json()["sessions"]
        self.assertEqual("codex", current[0]["engine"])
        self.assertEqual("codex", current[0]["integration"])
        self.assertEqual("codex:1", current[0]["id"])
        directories = {d["id"]:d for d in self.request("GET", "/directories").json()["directories"]}
        self.assertEqual([legacy["extension"]], [e["number"] for e in directories["codex"]["entries"]])
        self.assertEqual([amp["extension"]], [e["number"] for e in directories["amp"]["entries"]])

    def test_amp_does_not_depend_on_enabled_legacy_codex_integration(self):
        self.request("PUT", "/integrations/codex", json={"enabled": False})
        created = self.request("POST", "/operators", json={"prompt": "New Amp work"})
        self.assertEqual(201, created.status_code)
        self.assertEqual(200, self.request("POST", "/sessions/codex:1/input", json={"text":"Continue"}).status_code)
        self.assertEqual(409, self.request("POST", "/operators", json={"prompt":"Legacy work", "integration":"codex"}).status_code)
        self.request("PUT", "/integrations/amp", json={"enabled": False})
        self.assertEqual(409, self.request("POST", "/operators", json={"prompt":"New work"}).status_code)
        self.assertEqual(409, self.request("POST", "/sessions/codex:1/input", json={"text":"Continue"}).status_code)

    def test_explicit_legacy_engine_and_custom_operator_context(self):
        legacy = self.request("POST", "/operators", json={"prompt":"Old backend", "engine":"codex"}).json()
        self.assertEqual("codex", legacy["engine"])
        self.assertEqual("codex", legacy["integration"])
        custom = self.request("POST", "/operators", json={"prompt":"App task", "integration":"my-app"}).json()
        self.assertEqual("amp", custom["engine"])
        self.assertEqual("my-app", custom["integration"])
        self.assertEqual(422, self.request("POST", "/operators", json={"prompt":"Task", "engine":"other"}).status_code)

    def test_amp_runner_control_polls_are_forwarded_without_event_noise(self):
        before = len(self.store.events())
        payload = {"method":"amp_poll", "params":{"thread_ids":["T-test"], "client_id":"runner:test"}}
        response = self.request("POST", "/phone/rpc", json=payload)
        self.assertEqual(200, response.status_code)
        self.assertEqual(payload["params"], response.json()["result"]["params"])
        self.assertEqual(before, len(self.store.events()))
        self.assertEqual(200, self.request("POST", "/phone/rpc", json={"method":"amp_ack", "params":{"id":"command-1", "result":{}}}).status_code)
        self.assertEqual("phone.amp_ack", self.store.events()[-1]["type"])

    def test_amp_status_reports_configuration_separately_from_bridge_health(self):
        integrations = self.request("GET", "/integrations").json()["integrations"]
        amp = next(i for i in integrations if i["id"] == "amp")
        self.assertEqual("configured", amp["status"])
        self.assertEqual("runner:homelab-amp", amp["backends"][0]["executor"])
        # An old bridge can be healthy without being able to run Amp.
        self.codex.health = AsyncMock(return_value={"healthy":True, "status":"connected", "detail":"Connected"})
        self.request("PUT", "/integrations/amp", json={"enabled":True})
        integrations = self.request("GET", "/integrations").json()["integrations"]
        self.assertEqual("needs_configuration", next(i for i in integrations if i["id"] == "amp")["status"])

    def test_operator_idempotency_covers_parallel_requests_and_payload_conflicts(self):
        payload = {"title": "Only once", "prompt": "Do the task"}
        def create():
            return self.request("POST", "/operators", json=payload, headers={"Idempotency-Key": "same-operation"})
        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(lambda _: create(), range(2)))
        self.assertEqual([201, 201], [response.status_code for response in responses])
        self.assertEqual(responses[0].json()["id"], responses[1].json()["id"])
        self.assertEqual(1, self.codex.operator_count)
        conflict = self.request("POST", "/operators", json={**payload, "prompt": "A different task"}, headers={"Idempotency-Key": "same-operation"})
        self.assertEqual(409, conflict.status_code)
        self.assertEqual(1, self.codex.operator_count)

    def test_ambiguous_creation_failure_is_truthful_and_never_replayed(self):
        self.codex.fail_create = True
        payload = {"title": "Do once", "prompt": "Make something"}
        response = self.request("POST", "/operators", json=payload, headers={"Idempotency-Key": "lost-reply"})
        self.assertEqual(504, response.status_code)
        self.assertEqual("unconfirmed", self.store.get("requests", "lost-reply")["state"])
        repeated = self.request("POST", "/operators", json=payload, headers={"Idempotency-Key": "lost-reply"})
        self.assertEqual(409, repeated.status_code)
        self.assertEqual(1, self.codex.operator_count)
        self.assertEqual(1, len(self.codex.sessions))

    def test_slack_operator_uses_generic_operator_and_durable_cli_arguments(self):
        response = self.request("POST", "/integrations/slack-huddles/operator", json={"title": "Slack task", "prompt": "Call Alex"})
        self.assertEqual(201, response.status_code)
        self.assertEqual("slack-huddles", response.json()["integration"])
        prompt = self.codex.calls[0][2]
        self.assertIn("--request-id REQUEST_ID", prompt)
        self.assertIn("bin/switchboard", prompt)
        self.assertNotIn(self.store.admin_token, prompt)

    def test_live_operator_handoff_and_hangup_are_bound_to_one_call(self):
        call_id, request_id = str(uuid.uuid4()), str(uuid.uuid4())
        result = self.request("POST", "/operators", json={"title": "Live call", "prompt": "Call Alex",
            "integration": "slack-huddles", "call_id": call_id})
        self.assertEqual(201, result.status_code)
        self.assertIn("--operator-call-id " + call_id, self.codex.calls[0][2])
        path = "/operators/calls/" + call_id
        self.assertEqual("active", self.request("GET", path).json()["state"])
        dial = {"command": "dial", "user_id": "U123", "request_id": request_id,
                "mode": "operator", "operator_call_id": call_id}
        self.assertEqual(200, self.request("POST", "/integrations/slack-huddles/control", json=dial).status_code)
        self.assertEqual(request_id, self.request("GET", path).json()["request_id"])
        self.assertEqual(409, self.request("POST", "/integrations/slack-huddles/control", json={**dial, "request_id": str(uuid.uuid4())}).status_code)
        self.assertEqual(200, self.request("DELETE", path).status_code)
        self.assertIn(("cancel", "codex:1"), self.codex.calls)
        self.assertIn(("cancel", {"request_id": request_id}), self.huddle.calls)
        self.assertEqual(409, self.request("POST", "/integrations/slack-huddles/control", json=dial).status_code)

    def test_hangup_before_delayed_operator_creation_prevents_late_task(self):
        call_id = str(uuid.uuid4())
        self.assertEqual(200, self.request("DELETE", "/operators/calls/" + call_id).status_code)
        result = self.request("POST", "/operators", json={"title": "Ended call", "prompt": "Call Alex",
            "integration": "slack-huddles", "call_id": call_id})
        self.assertEqual(409, result.status_code)
        self.assertEqual(0, self.codex.operator_count)

    def test_home_assistant_api_forwards_private_config_without_exposing_token(self):
        from unittest.mock import AsyncMock
        token = "private-ha-token"
        self.config.home_assistant_config.write_text(json.dumps({"url": "http://home.invalid:8123", "token": token,
                                                                "agent_id": "conversation.chatgpt"}))
        native = {"conversation_id": "ha-conversation", "response": {"speech": {"plain": {"speech": "The lights are on"}}}}
        http = AsyncMock()
        response = unittest.mock.Mock()
        response.json.return_value = native
        http.post.return_value = response
        with patch("phone_platform.app.httpx.AsyncClient") as factory:
            factory.return_value.__aenter__.return_value = http
            result = self.request("POST", "/integrations/home-assistant/conversation",
                json={"text": "Check the lights", "conversation_id": "existing-id"})
        self.assertEqual(200, result.status_code)
        self.assertEqual(native, result.json())
        self.assertNotIn(token, result.text)
        http.post.assert_awaited_once_with("http://home.invalid:8123/api/conversation/process",
            json={"text": "Check the lights", "language": "en", "conversation_id": "existing-id", "agent_id": "conversation.chatgpt"},
            headers={"Authorization": "Bearer " + token})

    def test_callbacks_and_answers_preserve_actual_words(self):
        self.codex.new("Question")
        response = self.request("POST", "/sessions/codex:1/callback", json={"question": "Which room?", "options": ["Kitchen", "Office"]})
        self.assertEqual(200, response.status_code)
        question = response.json()
        self.assertEqual("pending", question["state"])
        self.assertEqual("Kitchen", question["questions"][0]["options"][0]["label"])
        answer = self.request("POST", "/questions/" + question["id"] + "/answer", json={"text": "Actually both rooms"})
        self.assertEqual({"answer": {"answers": ["Actually both rooms"]}}, answer.json()["answers"])
        self.assertEqual("answered", self.request("GET", "/questions/" + question["id"]).json()["state"])
        self.assertFalse(any(call[0] == "ring" for call in self.codex.calls))

    def test_native_mcp_transport_preserves_result_shape_and_restricts_methods(self):
        result = self.request("POST", "/phone/rpc", json={"method": "register", "params": {"session_key": "mcp-thread", "title": "MCP session"}})
        self.assertEqual(1, result.json()["result"]["id"])
        self.assertEqual("611001", result.json()["result"]["extension"])
        self.assertEqual(400, self.request("POST", "/phone/rpc", json={"method": "shell", "params": {}}).status_code)
        self.assertEqual(400, self.request("POST", "/phone/rpc", json={"method": "sessions", "params": []}).status_code)

    def test_external_app_session_does_not_opt_into_a_directory(self):
        native = self.codex.new("Codex task")
        response = self.request("POST", "/sessions", json={"title":"Another app task","integration":"my-app","external_key":"stable-task"})
        self.assertEqual(201,response.status_code)
        directories = self.request("GET", "/directories").json()["directories"]
        codex = next(d for d in directories if d["id"] == "codex")
        self.assertEqual([native["extension"]],[e["number"] for e in codex["entries"]])
        self.assertFalse(any(d["integration"] == "my-app" for d in directories))

    def test_optional_directory_registration_xml_escape_pagination_and_disable(self):
        data = {"id": "my-app", "name": "Team <A> & B", "integration": "my-app"}
        self.assertEqual(201, self.request("POST", "/directories", json=data).status_code)
        entries = [{"id": str(i), "name": f"Person <{i}> & Friend", "number": str(7000 + i)} for i in range(30)]
        response = self.request("PUT", "/directories/my-app/entries", json={"entries": entries})
        self.assertEqual(200, response.status_code)
        query = {"token": self.store.phone_token, "directory": "my-app"}
        response = self.client.get("/phone/directories", params=query)
        document = ET.fromstring(response.content)
        self.assertEqual("Team <A> & B", document.findtext("Title"))
        self.assertEqual(25, len(document.findall("DirectoryEntry")))
        self.assertEqual("Person <0> & Friend", document.findtext("DirectoryEntry/Name"))
        next_url = next(key.findtext("URL") for key in document.findall("SoftKeyItem") if key.findtext("Name") == "Next")
        self.assertEqual(["25"], parse_qs(urlsplit(next_url).query)["offset"])
        second = ET.fromstring(self.client.get(next_url).content)
        self.assertEqual(5, len(second.findall("DirectoryEntry")))
        self.assertEqual("7025", second.findtext("DirectoryEntry/Telephone"))
        self.request("PUT", "/directories/my-app", json={"enabled": False})
        self.assertEqual(404, self.client.get("/phone/directories", params=query).status_code)
        self.assertEqual(200, self.request("DELETE", "/directories/my-app").status_code)

    def test_builtin_directories_cannot_be_overwritten_and_entries_are_unique(self):
        self.assertEqual(409, self.request("PUT", "/directories/codex/entries", json={"entries": []}).status_code)
        self.assertEqual(409, self.request("DELETE", "/directories/codex").status_code)
        self.request("POST", "/directories", json={"id": "custom", "name": "Custom"})
        entry = {"id": "a", "name": "One", "number": "123"}
        self.assertEqual(400, self.request("PUT", "/directories/custom/entries", json={"entries": [entry, entry]}).status_code)

    def test_recent_huddles_resolve_only_recorded_contacts(self):
        request_id = str(uuid.uuid4())
        self.request("POST", "/integrations/slack-huddles/control", json={"command": "lookup", "query": "Alex"})
        self.request("POST", "/integrations/slack-huddles/control", json={"command": "dial", "user_id": "U123", "request_id": request_id})
        self.assertEqual([], self.store.contacts(), "A lookup or queued call must not count as an actual previous huddle")
        self.assertIsNotNone(self.store.get("pending-huddles", request_id))
        self.store.contact("U123", "Alex & Pat", "alex")
        result = self.request("POST", "/directories/resolve", json={"number": "880001"})
        self.assertEqual("U123", result.json()["target"]["user_id"])
        self.assertEqual(400, self.request("POST", "/directories/resolve", json={"number": "611001"}).status_code)
        self.request("PUT", "/directories/slack-recent", json={"enabled": False})
        self.assertEqual(404, self.request("POST", "/directories/resolve", json={"number": "880001"}).status_code)

    def test_operator_display_uses_stable_dialable_contact_number_after_connection(self):
        body = {"command": "status", "request_id": str(uuid.uuid4())}
        state = {"user_id": "U1234567890", "phase": "joining", "display_name": "Slack Nickname",
                 "connected_at": None, "request_id": body["request_id"]}
        with patch.object(self.huddle, "command", new=AsyncMock(side_effect=lambda *a, **kw: dict(state))):
            preparing = self.request("POST", "/integrations/slack-huddles/control", json=body)
            self.assertNotIn("display", preparing.json())
            self.assertEqual([], self.store.contacts())
            state.update(phase="connected", connected_at=1000.0)
            for _ in range(2):
                result = self.request("POST", "/integrations/slack-huddles/control", json=body)
                self.assertEqual({"name": "Slack Nickname", "number": "880001"}, result.json()["display"])
            resolved = self.request("POST", "/directories/resolve", json={"number": "880001"})
            self.assertEqual(state["user_id"], resolved.json()["target"]["user_id"])
            self.assertEqual(1, len(self.store.contacts()))
            self.assertEqual(1000.0, self.store.contacts()[0]["updated"])

    def test_native_huddle_sync_recovers_history_and_preserves_connection_time(self):
        self.huddle.history = [{"user_id":"U123","connected_at":1000.0}]
        self.client.portal.call(self.app.state.sync_recent_huddles)
        contact = self.store.contacts()[0]
        self.assertEqual(("U123","Alex & Pat",1000.0),(contact["user_id"],contact["name"],contact["updated"]))
        first_id = contact["id"]
        self.client.portal.call(self.app.state.sync_recent_huddles)
        self.assertEqual(1000.0,self.store.contacts()[0]["updated"])
        self.assertEqual(1,len([call for call in self.huddle.calls if call[0] == "lookup"]))
        self.store.contact("U123","Older value",updated=500.0)
        self.assertEqual("Alex & Pat",self.store.contacts()[0]["name"])
        self.huddle.history[0]["connected_at"] = 2000.0
        self.client.portal.call(self.app.state.sync_recent_huddles)
        self.assertEqual(first_id,self.store.contacts()[0]["id"])
        self.assertEqual(2000.0,self.store.contacts()[0]["updated"])

    def test_recent_contact_lookup_failure_remains_visible_and_metadata_can_refresh(self):
        self.huddle.fail_lookup = True
        self.huddle.history = [{"user_id":"U123","connected_at":1234.0}]
        self.client.portal.call(self.app.state.sync_recent_huddles)
        self.assertEqual("U123",self.store.contacts()[0]["name"])
        self.store.put("slack-users","U123",{"id":"U123","name":"Resolved name","username":"resolved"})
        self.client.portal.call(self.app.state.sync_recent_huddles)
        contact = self.store.contacts()[0]
        self.assertEqual("Resolved name",contact["name"])
        self.assertEqual(1234.0,contact["updated"])
        self.assertEqual("880001",next(item for item in self.request("GET","/directories").json()["directories"]
                                      if item["id"] == "slack-recent")["entries"][0]["number"])

    def test_provider_secrets_are_private_and_validation_does_not_echo_them(self):
        token = "test-elevenlabs-private-key"
        response = self.request("PUT", "/integrations/elevenlabs-stt", json={"enabled": True, "api_key": token, "config": {"model_id": "scribe_v2", "language": "en"}})
        self.assertEqual(200, response.status_code)
        self.assertTrue(response.json()["key_configured"])
        self.assertEqual(token, self.store.credential("elevenlabs-stt"))
        self.assertNotIn(token, response.text)
        self.assertNotIn(token, self.request("GET", "/integrations").text)
        self.assertNotIn(token, self.request("GET", "/events").text)
        invalid = self.request("PUT", "/integrations/elevenlabs-stt", json={"config": {"api_key": token}})
        self.assertEqual(400, invalid.status_code)
        self.assertNotIn(token, invalid.text)
        self.assertEqual(400, self.request("PUT", "/integrations/whisper", json={"config": {"model": "../../secret"}}).status_code)

    def test_codex_speech_configuration_and_routes(self):
        self.assertEqual(409, self.request("PATCH", "/settings", json={"default_stt": "codex-stt"}).status_code)
        response = self.request("PUT", "/integrations/codex-stt", json={"enabled": True})
        self.assertEqual(200, response.status_code)
        self.assertNotEqual("ready", response.json()["status"], "Enabling a provider is not a live readiness check")
        self.assertEqual(200, self.request("PATCH", "/settings", json={"default_stt": "codex-stt"}).status_code)
        route = copy.deepcopy(self.store.get("routes", "codex"))
        changed = self.request("PUT", "/routes/codex", json={**route, "stt": "codex-stt"})
        self.assertEqual(200, changed.status_code)
        self.assertEqual("codex-stt", changed.json()["stt"])
        # Neither command paths nor subscription secrets belong in the dashboard.
        self.assertEqual(400, self.request("PUT", "/integrations/codex-stt", json={"api_key": "secret"}).status_code)
        self.assertEqual(400, self.request("PUT", "/integrations/codex-stt", json={"config": {"command": "anything"}}).status_code)
        self.assertEqual(400, self.request("PUT", "/integrations/codex-tts", json={"config": {"allow_non_verbatim": "true"}}).status_code)
        self.assertEqual(400, self.request("PUT", "/integrations/codex-tts", json={"enabled": True}).status_code)
        response = self.request("PUT", "/integrations/codex-tts", json={"enabled": True,
            "config": {"voice": "cove", "allow_non_verbatim": True}})
        self.assertEqual(200, response.status_code)
        self.assertIn("non-verbatim", response.json()["detail"])

    def test_disabled_provider_cannot_become_default_and_routes_respect_reservations(self):
        response = self.request("PATCH", "/settings", json={"default_stt": "elevenlabs-stt"})
        self.assertEqual(409, response.status_code)
        self.assertEqual("whisper", self.store.get("settings", "main")["default_stt"])
        route = copy.deepcopy(self.store.get("routes", "codex"))
        self.assertEqual(409, self.request("PUT", "/routes/codex", json={**route, "extension": "911"}).status_code)
        self.assertEqual(409, self.request("PUT", "/routes/codex", json={**route, "extension": "123"}).status_code)
        changed = self.request("PUT", "/routes/codex", json={**route, "name": "My Codex"})
        self.assertEqual(200, changed.status_code)
        self.assertEqual("611", changed.json()["extension"])

    def test_legacy_route_client_keeps_speech_profile_and_amp_mapping(self):
        route = copy.deepcopy(self.store.get("routes", "codex"))
        route.update(speech_mode="speech-engine", speech_engine={"engine_id":"seng_existing", "voice_id":"saved_voice", "personality":"Be concise."})
        self.store.put("routes", "codex", route)
        request = {key:value for key,value in route.items() if key not in {"speech_mode", "speech_engine"}}
        response = self.request("PUT", "/routes/codex", json={**request, "integration":"codex", "name":"My operator"})
        self.assertEqual(200, response.status_code)
        self.assertEqual("amp", response.json()["integration"])
        self.assertEqual("speech-engine", response.json()["speech_mode"])
        self.assertEqual("saved_voice", response.json()["speech_engine"]["voice_id"])

    def test_speech_upload_and_telephone_audio_keep_provider_and_route(self):
        response = self.request("POST", "/speech/transcribe", files={"file": ("clip.wav", b"example", "audio/wav")}, data={"provider": "whisper", "route": "codex"})
        self.assertEqual(200, response.status_code)
        self.assertEqual("whisper", response.json()["provider"])
        self.assertEqual("codex", self.speech.calls[-1][5])
        encoded = base64.b64encode(b"\0\0" * 160).decode()
        self.assertEqual(200, self.request("POST", "/speech/phone/transcribe", json={"audio": encoded, "route": "slack-operator"}).status_code)
        self.assertEqual("slack-operator", self.speech.calls[-1][5])
        self.assertEqual(400, self.request("POST", "/speech/phone/transcribe", json={"audio": "%%%"}).status_code)
        response = self.request("POST", "/speech/phone/synthesize", json={"text": "Hello", "route": "codex"})
        self.assertEqual(200, response.status_code)
        with wave.open(io.BytesIO(response.content)) as wav:
            self.assertEqual((8000, 1, 2), (wav.getframerate(), wav.getnchannels(), wav.getsampwidth()))

    def test_parallel_route_edits_preserve_each_other(self):
        self.config.route_reload = True
        class Process:
            returncode = None
            async def communicate(self):
                await asyncio.sleep(.025)
                self.returncode = 0
                return b"Dialplan reloaded", b""
        async def spawn(*args, **kwargs):
            return Process()
        codex = {**self.store.get("routes", "codex"), "extension": "123"}
        home = {**self.store.get("routes", "home-assistant"), "extension": "124"}
        with patch("phone_platform.app.asyncio.create_subprocess_exec", side_effect=spawn):
            with ThreadPoolExecutor(max_workers=2) as pool:
                calls = [pool.submit(self.request, "PUT", "/routes/codex", json=codex),
                         pool.submit(self.request, "PUT", "/routes/home-assistant", json=home)]
                self.assertEqual([200, 200], [call.result().status_code for call in calls])
        routes = (self.config.state_dir / "asterisk/routes.conf").read_text()
        self.assertIn("exten => 123,1,Goto(sccp-internal,611,1)", routes)
        self.assertIn("exten => 124,1,Goto(sccp-internal,555,1)", routes)
        self.assertEqual("123", self.store.get("routes", "codex")["extension"])
        self.assertEqual("124", self.store.get("routes", "home-assistant")["extension"])

    def test_route_reload_failure_restores_file_and_persisted_config(self):
        self.config.route_reload = True
        directory = self.config.state_dir / "asterisk"
        directory.mkdir()
        original = "[switchboard-routes]\n; Previous contents\n"
        path = directory / "routes.conf"
        path.write_text(original)
        record = {**self.store.get("routes", "codex"), "extension": "123"}
        with patch("phone_platform.app.asyncio.create_subprocess_exec", side_effect=OSError("Cannot launch")):
            response = self.request("PUT", "/routes/codex", json=record)
        self.assertEqual(503, response.status_code)
        self.assertEqual(original, path.read_text())
        self.assertEqual("611", self.store.get("routes", "codex")["extension"])

    def test_provider_and_connector_failure_are_not_reported_as_success(self):
        self.codex.fail = True
        self.assertEqual(503, self.request("GET", "/sessions").status_code)
        overview = self.request("GET", "/overview").json()
        self.assertEqual([], overview["sessions"])
        self.assertEqual("offline", next(item for item in overview["integrations"] if item["id"] == "codex")["status"])
        self.speech.fail = True
        response = self.request("POST", "/speech/synthesize", json={"text": "Hello"})
        self.assertEqual(503, response.status_code)
        self.assertEqual("Speech provider unavailable", response.json()["detail"])

    def test_api_docs_and_schema_are_authenticated_and_describe_core_contract(self):
        self.assertEqual(401, self.client.get("/api/docs").status_code)
        response = self.client.get("/api/docs", headers=self.auth)
        self.assertEqual(200, response.status_code)
        self.assertIn("/api/v1/operators", response.text)
        schema = self.client.get("/api/openapi.json", headers=self.auth).json()
        self.assertIn("/api/v1/sessions/{id}/callback", schema["paths"])
        self.assertIn("/api/v1/directories", schema["paths"])


class StoreMigrationTests(unittest.TestCase):
    def test_amp_migration_preserves_route_choices_and_legacy_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory))
            old = {"id":"codex", "name":"My phone helper", "extension":"123", "integration":"codex", "stt":"elevenlabs-stt", "tts":"piper", "enabled":False, "speech_mode":"speech-engine", "speech_engine":{"engine_id":"seng_saved", "voice_id":"my_voice"}}
            store.put("routes", "codex", old)
            legacy_directory = store.get("directories", "codex")
            legacy_directory.update(name="Past work", enabled=False)
            store.put("directories", "codex", legacy_directory)
            store.close()
            migrated = Store(Path(directory))
            self.assertEqual({**old, "integration":"amp"}, migrated.get("routes", "codex"))
            self.assertEqual(legacy_directory, migrated.get("directories", "codex"))
            self.assertTrue(migrated.get("integrations", "amp")["enabled"])
            self.assertEqual("Amp sessions", migrated.get("directories", "amp")["name"])
            migrated.close()


if __name__ == "__main__":
    unittest.main()
