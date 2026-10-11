import asyncio
import base64
import hashlib
import json
import struct
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import jwt
from fastapi.testclient import TestClient
from fastapi import WebSocketDisconnect

from phone_platform.app import create_app
from phone_platform.config import Config
from phone_platform.speech_engine import (ISSUER, SUBJECT, PROVIDER, SpeechEngine,
    SessionReply, verify_request, validate_config)
from phone_platform.speech_engine_media import EngineCall, packet, AudioSocketServer
from phone_platform.speech import SpeechError
from phone_platform.store import Store


KEY = "test-only-provider-key"


def auth(**changes):
    claims = dict(iss=ISSUER, sub=SUBJECT, exp=time.time()+60, iat=time.time())
    claims.update(changes)
    token = jwt.encode(claims, hashlib.sha256(KEY.encode()).digest(), algorithm="HS256")
    return {"x-elevenlabs-speech-engine-authorization": token}


class Connector:
    def __init__(self):
        self.inputs, self.answers, self.cancellations = [], [], []
        self.state = dict(id=42, extension="611042", kind="managed", state="idle", last_reply="", progress="", questions=[])

    async def get_session(self, number):
        if str(number) not in {"42", "codex:42"}:
            raise ValueError("Unknown session")
        return dict(self.state)

    async def send_input(self, number, text):
        self.inputs.append((number, text))
        self.state.update(state="running", last_reply="I heard: " + text)
        return {}

    async def answer_question(self, *args):
        self.answers.append(args)
        self.state["questions"] = []
        return {}

    async def cancel(self, number):
        self.cancellations.append(number)
        return {"message": "Task stopped."}

    async def health(self):
        return {"healthy": True, "status": "connected", "detail": "Test", "capabilities": {}}


class Socket:
    def __init__(self, headers=None):
        self.headers = auth() if headers is None else headers
        self.incoming, self.outgoing = asyncio.Queue(), asyncio.Queue()
        self.accepted = False
        self.closed = False

    async def accept(self):
        self.accepted = True

    async def close(self, code=1000):
        self.closed = code

    async def receive_json(self):
        return await self.incoming.get()

    async def send_json(self, value):
        await self.outgoing.put(value)


class CloudSocket:
    def __init__(self):
        self.incoming, self.sent = asyncio.Queue(), asyncio.Queue()

    async def send(self, data):
        await self.sent.put(json.loads(data))

    def __aiter__(self):
        return self

    async def __anext__(self):
        value = await self.incoming.get()
        if value is None:
            raise StopAsyncIteration
        return json.dumps(value)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass


class Writer:
    def __init__(self):
        self.data = asyncio.Queue()
        self.closed = False

    def write(self, data):
        self.data.put_nowait(data)

    async def drain(self):
        pass

    def close(self):
        self.closed = True

    async def wait_closed(self):
        pass


async def wait_for(predicate):
    async with asyncio.timeout(2):
        while not predicate():
            await asyncio.sleep(.005)


class EngineTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name))
        config = self.store.get("integrations", PROVIDER)
        config["enabled"] = True
        config["config"].update(engine_id="seng_test", upstream_url="wss://example.com/speech-engine/upstream", voice_id="voice_test")
        self.store.put("integrations", PROVIDER, config)
        self.store.set_credential(PROVIDER, KEY)
        self.connector = Connector()
        self.engine = SpeechEngine(self.store, self.connector)

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def test_jwt_validation(self):
        self.assertTrue(verify_request(auth(), KEY))
        self.assertFalse(verify_request(auth(), "wrong-key"))
        self.assertFalse(verify_request({}, KEY))
        for claims in ({"iss": "other"}, {"sub": "other"}, {"exp": time.time()-120}, {"iat": time.time()+120}, {"exp": None}):
            self.assertFalse(verify_request(auth(**claims), KEY))
        self.assertFalse(verify_request({"x-elevenlabs-speech-engine-authorization": "bad"}, KEY))

    def test_nonfinite_jwt_dates_are_rejected(self):
        for name in ("exp", "iat"):
            for value in (float("inf"), -float("inf"), float("nan")):
                with self.subTest(claim=name, value=value):
                    self.assertFalse(verify_request(auth(**{name: value}), KEY))

    def test_config_validation(self):
        validate_config({"engine_id": "seng_test", "upstream_url": "wss://example.com/speech-engine/upstream"})
        for config in ({"engine_id": "agent_not_engine"}, {"upstream_url": "http://example.com"}, {"upstream_url": "wss://user:secret@example.com/speech-engine/upstream"}, {"secret": "bad"}):
            with self.assertRaises(ValueError):
                validate_config(config)

    async def test_unauthorized_upstream_denied_before_accept(self):
        ws = Socket({})
        await self.engine.upstream(ws)
        self.assertFalse(ws.accepted)
        self.assertEqual(ws.closed, 1008)

    async def test_streaming_transcript_duplicates_and_ping(self):
        ws = Socket()
        self.engine.bind("conv_test", SessionReply(self.connector, 42, .005))
        await ws.incoming.put({"type": "init", "conversation_id": "conv_test"})
        task = asyncio.create_task(self.engine.upstream(ws))
        transcript = {"type": "user_transcript", "event_id": 1, "user_transcript": [{"role": "user", "content": "Hello"}]}
        await ws.incoming.put(transcript)
        response = await asyncio.wait_for(ws.outgoing.get(), 2)
        self.assertEqual(response["content"], "I heard: Hello ")
        self.assertFalse(response["is_final"])
        await ws.incoming.put(transcript)
        await ws.incoming.put({"type": "ping"})
        self.assertEqual(await asyncio.wait_for(ws.outgoing.get(), 2), {"type": "pong"})
        self.assertEqual(self.connector.inputs, [(42, "Hello")])
        await ws.incoming.put({"type": "close"})
        await task
        self.assertEqual(self.connector.cancellations, [])

    async def test_interruption_cancels_delivery_not_task(self):
        ws = Socket()
        self.engine.bind("conv_test", SessionReply(self.connector, 42, .005))
        await ws.incoming.put({"type": "init", "conversation_id": "conv_test"})
        task = asyncio.create_task(self.engine.upstream(ws))
        for event, text in [(1, "First"), (2, "Correction")]:
            await ws.incoming.put({"type": "user_transcript", "event_id": event, "user_transcript": [{"role": "user", "content": text}]})
            response = await asyncio.wait_for(ws.outgoing.get(), 2)
            self.assertEqual(response["event_id"], event)
        await ws.incoming.put({"type": "close"})
        await task
        self.assertEqual(self.connector.inputs, [(42, "First"), (42, "Correction")])
        self.assertEqual(self.connector.cancellations, [])

    async def test_stop_speech_and_stop_task_are_distinct(self):
        reply = SessionReply(self.connector, 42)
        chunks = [s async for s in reply.respond([{"role": "user", "content": "stop talking"}])]
        self.assertEqual(chunks, [])
        self.assertEqual(self.connector.cancellations, [])
        chunks = [s async for s in reply.respond([{"role": "user", "content": "stop the task"}])]
        self.assertEqual(chunks, ["Task stopped."])
        self.assertEqual(self.connector.cancellations, [42])
        self.assertEqual(self.connector.inputs, [])

    async def test_answer_routes_to_pending_question(self):
        self.connector.state["questions"] = [{"id": "q1", "questions": [{"id": "choice", "question": "Choose", "options": [{"label": "First"}, {"label": "Second"}]}], "answers": {}}]
        reply = SessionReply(self.connector, 42, .005)
        async def read():
            async for _ in reply.respond([{"role": "user", "content": "option two"}]):
                pass
        task = asyncio.create_task(read())
        await wait_for(lambda: self.connector.answers)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(self.connector.answers, [(42, "q1", "Second", "choice")])
        self.assertEqual(self.connector.inputs, [])

    async def test_provision_uses_engine_api_and_pcm(self):
        requests = []
        def handle(request):
            requests.append(request)
            return httpx.Response(200, json={"speech_engine_id": "seng_test"})
        self.engine.transport = httpx.MockTransport(handle)
        self.assertEqual(await self.engine.provision(), {"engine_id": "seng_test"})
        request = requests[0]
        self.assertEqual(request.method, "PATCH")
        self.assertEqual(request.url.path, "/v1/speech-engine/seng_test")
        body = json.loads(request.content)
        self.assertEqual(body["tts"]["agent_output_audio_format"], "pcm_16000")
        self.assertFalse(body["privacy"]["record_voice"])
        self.assertEqual(body["overrides"], {"first_message": True})
        self.assertIn("agent_response_complete", body["conversation"]["client_events"])
        self.assertEqual(request.headers["xi-api-key"], KEY)

    async def test_sdk_creation_saves_resource_and_clears_pending_marker(self):
        record = self.store.get("integrations", PROVIDER)
        record["config"]["engine_id"] = ""
        self.store.put("integrations", PROVIDER, record)
        requests = []
        def handle(request):
            requests.append(request)
            return httpx.Response(200, json={"speech_engine_id": "seng_created"})
        self.engine.transport = httpx.MockTransport(handle)
        self.assertEqual(await self.engine.provision(), {"engine_id": "seng_created"})
        self.assertEqual(requests[0].method, "POST")
        self.assertEqual(json.loads(requests[0].content)["overrides"], {"first_message": True})
        self.assertEqual(self.store.get("integrations", PROVIDER)["config"]["engine_id"], "seng_created")
        self.assertFalse(self.store.get("speech-engine", "provision-pending"))

    async def test_sdk_http_failure_is_sanitized_and_not_retried(self):
        requests = []
        def handle(request):
            requests.append(request)
            return httpx.Response(503, json={"detail": KEY})
        self.engine.transport = httpx.MockTransport(handle)
        with self.assertRaises(SpeechError) as caught:
            await self.engine.provision()
        self.assertNotIn(KEY, str(caught.exception))
        self.assertEqual(len(requests), 1)

    async def test_server_error_during_creation_keeps_pending_marker_without_retry(self):
        record = self.store.get("integrations", PROVIDER)
        record["config"]["engine_id"] = ""
        self.store.put("integrations", PROVIDER, record)
        requests = []
        def handle(request):
            requests.append(request)
            return httpx.Response(500, text="Internal Server Error " + KEY)
        self.engine.transport = httpx.MockTransport(handle)
        with self.assertRaisesRegex(SpeechError, r"server error \(HTTP 500\)") as caught:
            await self.engine.provision()
        self.assertNotIn(KEY, str(caught.exception))
        self.assertTrue(self.store.get("speech-engine", "provision-pending"))
        self.assertFalse(self.store.get("integrations", PROVIDER)["config"]["engine_id"])
        with self.assertRaisesRegex(SpeechError, "prior creation could not be confirmed"):
            await self.engine.provision()
        self.assertEqual(len(requests), 1)

    async def test_sdk_quota_failure_identifies_exhausted_credits_without_payload(self):
        self.engine.transport = httpx.MockTransport(lambda request: httpx.Response(401,
            json={"detail": {"status": "quota_exceeded", "message": KEY}}))
        with self.assertRaisesRegex(SpeechError, "credits are exhausted") as caught:
            await self.engine.signed_url()
        self.assertNotIn(KEY, str(caught.exception))

    async def test_sdk_signed_url_uses_saved_engine_and_key(self):
        requests = []
        url = "wss://api.elevenlabs.io/v1/convai/conversation?token=test"
        def handle(request):
            requests.append(request)
            return httpx.Response(200, json={"signed_url": url})
        self.engine.transport = httpx.MockTransport(handle)
        self.assertEqual(await self.engine.signed_url(), url)
        self.assertEqual(requests[0].url.params["agent_id"], "seng_test")
        self.assertEqual(requests[0].headers["xi-api-key"], KEY)

    async def test_signed_url_rejects_unexpected_host(self):
        self.engine.transport = httpx.MockTransport(lambda r: httpx.Response(200, json={"signed_url": "wss://evil.example/steal"}))
        with self.assertRaises(SpeechError):
            await self.engine.signed_url()

    async def test_full_phone_audio_and_upstream_without_cloud(self):
        self.engine.transport = httpx.MockTransport(lambda r: httpx.Response(200, json={"signed_url": "wss://api.elevenlabs.io/v1/convai/conversation?token=test"}))
        cloud = CloudSocket()
        reader, writer = asyncio.StreamReader(), Writer()
        reader.feed_data(packet(1, uuid.UUID("04200000-0000-0000-0000-000000000001").bytes))
        call = EngineCall(self.engine, reader, writer, connect_audio=lambda *a, **kw: cloud)
        phone_task = asyncio.create_task(call.run())
        greeting = await asyncio.wait_for(cloud.sent.get(), 2)
        self.assertEqual(greeting["type"], "conversation_initiation_client_data")
        upstream = Socket()
        await upstream.incoming.put({"type": "init", "conversation_id": "conv_full"})
        upstream_task = asyncio.create_task(self.engine.upstream(upstream))
        await cloud.incoming.put({"type": "conversation_initiation_metadata", "conversation_initiation_metadata_event": {"conversation_id": "conv_full", "user_input_audio_format": "pcm_16000", "agent_output_audio_format": "pcm_16000"}})
        await wait_for(lambda: call.ready.is_set())
        bootstrap = await asyncio.wait_for(cloud.sent.get(), 2)
        self.assertEqual(bootstrap["type"], "user_message")
        await upstream.incoming.put({"type": "user_transcript", "event_id": 1, "user_transcript": [{"role": "user", "content": "Build it"}]})
        spoken = await asyncio.wait_for(upstream.outgoing.get(), 2)
        self.assertEqual(spoken["content"], "I heard: Build it ")
        reader.feed_data(packet(0x10, struct.pack("<h", 1000)*160))
        outgoing = await asyncio.wait_for(cloud.sent.get(), 2)
        self.assertIn("user_audio_chunk", outgoing)
        await cloud.incoming.put({"type": "audio", "audio_event": {"event_id": 1, "audio_base_64": base64.b64encode(struct.pack("<h", 1200)*640).decode()}})
        frame = await asyncio.wait_for(writer.data.get(), 2)
        self.assertEqual(frame[:3], struct.pack("!BH", 0x10, 320))
        self.assertEqual(len(frame), 323)
        reader.feed_data(packet(0))
        await asyncio.wait_for(phone_task, 2)
        await upstream.incoming.put({"type": "close"})
        await asyncio.wait_for(upstream_task, 2)
        self.assertEqual(self.engine.bindings, {})
        self.assertEqual(self.connector.cancellations, [])

    async def test_interruption_drops_queued_and_stale_audio(self):
        cloud = CloudSocket()
        call = EngineCall(self.engine, asyncio.StreamReader(), Writer())
        call.ready.set()
        audio = {"type": "audio", "audio_event": {"event_id": 1, "audio_base_64": base64.b64encode(bytes(1280)).decode()}}
        await cloud.incoming.put(audio)
        await cloud.incoming.put({"type": "interruption", "interruption_event": {"event_id": 1}})
        await cloud.incoming.put(audio)
        await cloud.incoming.put(None)
        await call.provider_input(cloud)
        self.assertTrue(call.audio.empty())
        self.assertEqual(call.output_remainder, b"")

    async def test_response_completion_flushes_short_final_phone_frame(self):
        cloud = CloudSocket()
        call = EngineCall(self.engine, asyncio.StreamReader(), Writer())
        call.ready.set()
        await cloud.incoming.put({"type": "audio", "audio_event": {
            "event_id": 1, "audio_base_64": base64.b64encode(struct.pack("<h", 1200) * 20).decode()}})
        await cloud.incoming.put({"type": "agent_response_complete", "agent_response_complete_event": {"event_id": 1}})
        await cloud.incoming.put(None)
        await call.provider_input(cloud)
        generation, frame = call.audio.get_nowait()
        self.assertEqual(generation, call.generation)
        self.assertEqual(len(frame), 320)
        self.assertEqual(frame[:2], struct.pack("<h", 1200))
        self.assertEqual(call.output_remainder, b"")

    async def test_new_phone_call_creates_amp_and_hangup_preserves_task(self):
        self.engine.transport = httpx.MockTransport(lambda request: httpx.Response(200,
            json={"signed_url": "wss://api.elevenlabs.io/v1/convai/conversation?token=test"}))
        settings = self.store.get("settings", "main")
        settings.update(default_engine="amp", default_host="proxmox")
        self.store.put("settings", "main", settings)
        self.connector.state.update(engine="amp")
        self.connector.request = AsyncMock(return_value=self.connector.state)
        cloud = CloudSocket()
        reader = asyncio.StreamReader()
        reader.feed_data(packet(1, uuid.UUID("00000000-0000-0000-0000-000000000001").bytes))
        call = EngineCall(self.engine, reader, Writer(), connect_audio=lambda *args, **kwargs: cloud)
        task = asyncio.create_task(call.run())
        await asyncio.wait_for(cloud.sent.get(), 2)
        await cloud.incoming.put({"type": "conversation_initiation_metadata",
            "conversation_initiation_metadata_event": {"conversation_id": "conv_amp",
                "user_input_audio_format": "pcm_16000", "agent_output_audio_format": "pcm_16000"}})
        await asyncio.wait_for(cloud.sent.get(), 2)
        self.connector.request.assert_awaited_once_with("create", title="Phone task", host="proxmox", engine="amp")
        self.assertIn("This is Amp.", self.engine.bindings["conv_amp"].greeting)
        reader.feed_data(packet(0))
        await asyncio.wait_for(task, 2)
        self.assertEqual(self.connector.cancellations, [])
        self.assertEqual(self.engine.bindings, {})

    async def test_bad_pcm_negotiation_fails_closed(self):
        cloud = CloudSocket()
        await cloud.incoming.put({"type": "conversation_initiation_metadata", "conversation_initiation_metadata_event": {"conversation_id": "conv_bad", "user_input_audio_format": "ulaw_8000", "agent_output_audio_format": "mp3_44100"}})
        call = EngineCall(self.engine, asyncio.StreamReader(), Writer())
        with self.assertRaises(SpeechError):
            await call.provider_input(cloud)
        self.assertEqual(self.engine.bindings, {})

    async def test_bootstrap_greets_and_watches_without_submitting_a_task(self):
        reply = SessionReply(self.connector, 42, .005, bootstrap_token="private-start", greeting="Welcome back.")
        stream = reply.respond([{"role": "user", "content": "private-start"}])
        self.assertEqual(await anext(stream), "Welcome back.")
        self.connector.state.update(state="done", last_reply="Your task is finished.")
        self.assertEqual(await asyncio.wait_for(anext(stream), 2), "Your task is finished.")
        await stream.aclose()
        self.assertEqual(self.connector.inputs, [])

    async def test_reconnect_does_not_replay_an_instruction(self):
        self.engine.bind("conv_replay", SessionReply(self.connector, 42, .005))
        event = {"type": "user_transcript", "event_id": 7, "user_transcript": [{"role": "user", "content": "Only once"}]}
        for index in range(2):
            socket = Socket()
            await socket.incoming.put({"type": "init", "conversation_id": "conv_replay"})
            task = asyncio.create_task(self.engine.upstream(socket))
            await socket.incoming.put(event)
            if index == 0:
                await asyncio.wait_for(socket.outgoing.get(), 2)
            await socket.incoming.put({"type": "ping"})
            self.assertEqual(await asyncio.wait_for(socket.outgoing.get(), 2), {"type": "pong"})
            await socket.incoming.put({"type": "close"})
            await task
        self.assertEqual(self.connector.inputs, [(42, "Only once")])

    async def test_interrupted_submission_finishes_once_in_order(self):
        started, release = asyncio.Event(), asyncio.Event()
        original = self.connector.send_input
        async def slow(number, text):
            if text == "First":
                started.set()
                await release.wait()
            return await original(number, text)
        self.connector.send_input = slow
        reply = SessionReply(self.connector, 42, .005)
        first = reply.respond([{"role": "user", "content": "First"}])
        task = asyncio.create_task(anext(first))
        await started.wait()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        second = reply.respond([{"role": "user", "content": "Second"}])
        next_task = asyncio.create_task(anext(second))
        release.set()
        await asyncio.wait_for(next_task, 2)
        await second.aclose()
        self.assertEqual(self.connector.inputs, [(42, "First"), (42, "Second")])
        self.assertEqual(self.connector.cancellations, [])

    async def test_uncertain_creation_is_not_blindly_retried(self):
        record = self.store.get("integrations", PROVIDER)
        record["config"]["engine_id"] = ""
        self.store.put("integrations", PROVIDER, record)
        requests = []
        def fail(request):
            requests.append(request)
            raise httpx.ReadTimeout("uncertain")
        self.engine.transport = httpx.MockTransport(fail)
        for _ in range(2):
            with self.assertRaises(SpeechError):
                await self.engine.provision()
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0].method, "POST")

    async def test_disabled_route_never_opens_cloud_audio(self):
        record = self.store.get("routes", "codex")
        record["enabled"] = False
        self.store.put("routes", "codex", record)
        reader = asyncio.StreamReader()
        reader.feed_data(packet(1, uuid.UUID("04200000-0000-0000-0000-000000000001").bytes))
        with self.assertRaises(SpeechError):
            await EngineCall(self.engine, reader, Writer()).run()
        self.assertEqual(self.engine.bindings, {})

    async def test_audio_listener_rejects_non_pbx_peers(self):
        server = AudioSocketServer(self.engine, "127.0.0.1", 0, ["127.0.0.1"])
        writer = Writer()
        writer.get_extra_info = lambda name: ("192.0.2.5", 1234)
        await server.accept(asyncio.StreamReader(), writer)
        self.assertTrue(writer.closed)
        self.assertFalse(server.busy)

    async def test_existing_settings_are_preserved(self):
        self.assertEqual(self.store.get("settings", "main")["default_tts"], "piper")
        self.assertEqual(Config().speech_engine_port, 0)


class EndpointTests(unittest.TestCase):
    def test_auth_and_dashboard_configuration(self):
        with tempfile.TemporaryDirectory() as directory:
            app = create_app(Config(state_dir=Path(directory)), connector=Connector())
            client = TestClient(app)
            self.assertEqual(client.post("/api/v1/speech/engine/provision").status_code, 401)
            with self.assertRaises(WebSocketDisconnect):
                with client.websocket_connect("/speech-engine/upstream"):
                    self.fail("Unauthenticated socket accepted")
            headers = {"Authorization": "Bearer " + app.state.store.admin_token}
            response = client.put("/api/v1/integrations/"+PROVIDER, headers=headers,
                json={"enabled": True, "api_key": KEY, "config": {"upstream_url": "wss://example.com/speech-engine/upstream", "engine_id": "seng_test"}})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertNotIn(KEY, response.text)
            self.assertEqual(response.json()["status"], "configured")
            response = client.put("/api/v1/integrations/"+PROVIDER, headers=headers,
                json={"config": {"upstream_url": "http://bad.example"}})
            self.assertEqual(response.status_code, 400)
            app.state.store.close()


if __name__ == "__main__":
    unittest.main()
