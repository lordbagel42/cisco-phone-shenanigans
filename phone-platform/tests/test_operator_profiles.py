import asyncio
import json
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
from fastapi.testclient import TestClient

from phone_platform.app import create_app
from phone_platform.config import Config
from phone_platform.operator_profiles import OperatorProfile
from phone_platform.speech import SpeechError
from phone_platform.speech_engine import PROVIDER, SessionReply, SpeechEngine
from phone_platform.speech_engine_media import AudioSocketServer, EngineCall, packet
from phone_platform.store import Store
from test_speech_engine import Connector, CloudSocket, Writer, wait_for, KEY


class ProfileTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name))
        self.connector = Connector()
        self.connector.request = AsyncMock(return_value=self.connector.state)
        record = self.store.get('integrations', PROVIDER)
        record['enabled'] = True
        record['config'].update(upstream_url='wss://example.com/speech-engine/upstream', voice_id='voice_default')
        self.store.put('integrations', PROVIDER, record)
        self.store.set_credential(PROVIDER, KEY)
        self.engine = SpeechEngine(self.store, self.connector)

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def route(self, name, **profile):
        route = self.store.get('routes', name)
        route.update(speech_mode='speech-engine', speech_engine=OperatorProfile(**profile).model_dump())
        self.store.put('routes', name, route)
        return route

    def test_invalid_options(self):
        for profile in [dict(speed=2), dict(stability=-1), dict(turn={'turn_timeout':float('nan')}),
                        dict(tts={'agent_output_audio_format':'mp3_44100'}),
                        dict(conversation={'client_events':[]}), dict(asr={'api_key':'secret'}),
                        dict(turn={'typo':True}), dict(conversation={'max_duration_seconds':-1})]:
            with self.subTest(profile=profile), self.assertRaises(ValueError):
                OperatorProfile(**profile)

    async def test_independent_resources_and_options(self):
        self.route('codex', voice_id='voice_codex', personality='Precise.', speed=1.1,
                   turn={'turn_eagerness':'patient'}, asr={'keywords':['Codex']})
        self.route('slack-operator', voice_id='voice_slack', greeting='Hello Slack.', stability=.3)
        requests = []
        def handle(request):
            requests.append(request)
            return httpx.Response(200, json={'speech_engine_id':'seng_' + str(len(requests))})
        self.engine.transport = httpx.MockTransport(handle)
        await self.engine.provision('codex')
        await self.engine.provision('slack-operator')
        bodies = [json.loads(r.content) for r in requests]
        self.assertEqual(bodies[0]['tts']['voice_id'], 'voice_codex')
        self.assertEqual(bodies[1]['tts']['voice_id'], 'voice_slack')
        self.assertEqual(bodies[0]['tts']['speed'], 1.1)
        self.assertEqual(bodies[0]['turn']['turn_eagerness'], 'patient')
        self.assertNotIn('personality', bodies[0])
        self.assertEqual(self.engine.settings(route='codex')[0]['engine_id'], 'seng_1')
        self.assertEqual(self.engine.settings(route='slack-operator')[0]['engine_id'], 'seng_2')
        self.assertEqual(bodies[1]['asr']['user_input_audio_format'], 'pcm_16000')

    async def test_duplicate_engine_rejected(self):
        self.route('codex', engine_id='seng_shared')
        self.route('slack-operator', engine_id='seng_shared')
        with self.assertRaises(ValueError):
            await self.engine.provision('codex')

    async def test_failed_creation_is_isolated_to_its_route(self):
        self.route('codex')
        self.route('slack-operator')
        requests = []
        def handle(request):
            requests.append(request)
            if len(requests) == 1:
                raise httpx.ReadTimeout('unknown creation result')
            return httpx.Response(200, json={'speech_engine_id':'seng_slack'})
        self.engine.transport = httpx.MockTransport(handle)
        with self.assertRaises(SpeechError):
            await self.engine.provision('codex')
        with self.assertRaises(SpeechError):
            await self.engine.provision('codex')
        await self.engine.provision('slack-operator')
        self.assertEqual(len(requests), 2)
        self.assertTrue(self.store.get('speech-engine', 'provision-pending:codex'))
        self.assertFalse(self.store.get('speech-engine', 'provision-pending:slack-operator'))

    async def test_personality_reaches_task_but_not_answer(self):
        reply = SessionReply(self.connector, 42, .001, instructions='Warm and funny.')
        stream = reply.respond([{'role':'user','content':'Help me'}])
        await asyncio.wait_for(anext(stream), 2)
        await stream.aclose()
        self.assertIn('Warm and funny.', self.connector.inputs[0][1])
        self.connector.state['questions'] = [{'id':'q1','questions':[{'id':'a','question':'Which?'}],'answers':{}}]
        stream = reply.respond([{'role':'user','content':'The first one'}])
        task = asyncio.create_task(anext(stream))
        await wait_for(lambda: self.connector.answers)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await stream.aclose()
        self.assertEqual(self.connector.answers[0][-2], 'The first one')

    async def test_existing_host_choice_does_not_submit_another_task(self):
        self.connector.state['host'] = 'choose'
        reply = SessionReply(self.connector, 42)
        stream = reply.respond([{'role':'user','content':'option two'}])
        result = await anext(stream)
        await stream.aclose()
        self.connector.request.assert_awaited_once_with('select_host', session_id=42, host='workstation')
        self.assertEqual(self.connector.inputs, [])
        self.assertIn('workstation', result)

    async def test_legacy_route_relays(self):
        writer = Writer()
        writer.get_extra_info = lambda name: ('127.0.0.1', 1234)
        reader = asyncio.StreamReader()
        handshake = packet(1, uuid.UUID('04200000-0000-0000-0000-000000000001').bytes)
        reader.feed_data(handshake)
        server = AudioSocketServer(self.engine, '127.0.0.1', 0, ['127.0.0.1'])
        with patch('phone_platform.speech_engine_media.relay', new_callable=AsyncMock) as relay:
            await server.accept(reader, writer)
        self.assertEqual(relay.call_args.args[3:], (9092, handshake))

    async def test_deployed_relay_preserves_legacy_entry_points(self):
        cases = [("00000000", 9092), ("04200000", 9092), ("f1000000", 9095), ("d1000042", 9095)]
        # Recent-contact dialing must still go directly to its existing operator
        # even when the conversational Slack route selects cloud speech.
        for prefix, port in cases:
            with self.subTest(prefix=prefix):
                if prefix.startswith("d100"):
                    self.route('slack-operator', engine_id='seng_slack')
                writer = Writer()
                writer.get_extra_info = lambda name: ('127.0.0.1', 1234)
                reader = asyncio.StreamReader()
                handshake = packet(1, uuid.UUID(prefix + '-0000-0000-0000-000000000001').bytes)
                reader.feed_data(handshake)
                server = AudioSocketServer(self.engine, '127.0.0.1', 9096, ['127.0.0.1'])
                with patch('phone_platform.speech_engine_media.relay', new_callable=AsyncMock) as relayed:
                    await server.accept(reader, writer)
                self.assertEqual(relayed.call_args.args[2:], ('127.0.0.1', port, handshake))
                self.assertFalse(server.busy)

    async def test_continuous_route_uses_engine_without_a_legacy_relay(self):
        self.route('codex', engine_id='seng_amp')
        writer = Writer()
        writer.get_extra_info = lambda name: ('127.0.0.1', 1234)
        reader = asyncio.StreamReader()
        handshake = (1, uuid.UUID('00000000-0000-0000-0000-000000000001').bytes)
        reader.feed_data(packet(*handshake))
        server = AudioSocketServer(self.engine, '127.0.0.1', 9096, ['127.0.0.1'])
        with patch('phone_platform.speech_engine_media.EngineCall.run', new_callable=AsyncMock) as cloud, \
                patch('phone_platform.speech_engine_media.relay', new_callable=AsyncMock) as relayed:
            await server.accept(reader, writer)
        cloud.assert_awaited_once_with(handshake)
        relayed.assert_not_awaited()

    async def test_slack_call_handoff_without_redial(self):
        self.route('slack-operator', engine_id='seng_slack', greeting='Hi, Slack here!', personality='Playful.')
        self.engine.transport = httpx.MockTransport(lambda r: httpx.Response(200, json={'signed_url':'wss://api.elevenlabs.io/conversation'}))
        client = type('Huddle', (), {'command':AsyncMock(return_value={'phase':'awaiting-handset','call_id':str(uuid.uuid4())})})()
        self.engine.huddle_factory = lambda: client
        self.engine.huddle_audio_port = 9094
        cloud = CloudSocket()
        reader, writer = asyncio.StreamReader(), Writer()
        call_uuid = uuid.UUID('f1000000-0000-0000-0000-000000000001')
        reader.feed_data(packet(1, call_uuid.bytes))
        call = EngineCall(self.engine, reader, writer, connect_audio=lambda *a, **kw: cloud)
        with patch('phone_platform.speech_engine_media.relay', new_callable=AsyncMock) as relay:
            task = asyncio.create_task(call.run())
            await asyncio.wait_for(cloud.sent.get(), 2)
            await cloud.incoming.put({'type':'conversation_initiation_metadata','conversation_initiation_metadata_event':{
                'conversation_id':'conv_slack','user_input_audio_format':'pcm_16000','agent_output_audio_format':'pcm_16000'}})
            await asyncio.wait_for(cloud.sent.get(), 2)
            bound = self.engine.bindings['conv_slack']
            self.assertEqual(bound.greeting, 'Hi, Slack here!')
            self.assertIn('Playful.', bound.instructions)
            self.assertIn('--operator-call-id ' + str(call_uuid), bound.instructions)
            self.store.put('operator-handoffs', str(call_uuid), {'request_id':'request1'})
            await asyncio.wait_for(task, 3)
            relay.assert_awaited_once()
        self.assertEqual([c.args[0] for c in client.command.call_args_list], ['status','cancel'])
        self.assertEqual(self.store.get('operator-calls', str(call_uuid))['state'], 'closed')
        self.assertEqual(self.connector.cancellations, [42])
        self.assertEqual(self.engine.bindings, {})

    async def test_duplicate_call_does_not_cancel_original(self):
        self.route('slack-operator', engine_id='seng_slack')
        call_id = str(uuid.UUID('f1000000-0000-0000-0000-000000000001'))
        self.store.put('operator-calls', call_id, {'state':'active','session_id':'codex:42'})
        reader = asyncio.StreamReader()
        reader.feed_data(packet(1, uuid.UUID(call_id).bytes))
        with self.assertRaises(SpeechError):
            await EngineCall(self.engine, reader, Writer()).run()
        self.assertEqual(self.store.get('operator-calls', call_id)['state'], 'active')
        self.assertEqual(self.connector.cancellations, [])

    async def test_slack_callback_keeps_voice_session_and_pending_question(self):
        self.route('slack-operator', engine_id='seng_slack', greeting='Slack again.')
        self.store.put('session-meta', 'codex:42', {'integration':'slack-huddles'})
        self.connector.state['questions'] = [{'id':'q1','questions':[{'id':'a','question':'Which Alex?'}],'answers':{}}]
        requests = []
        def handle(request):
            requests.append(request)
            return httpx.Response(200, json={'signed_url':'wss://api.elevenlabs.io/conversation'})
        self.engine.transport = httpx.MockTransport(handle)
        cloud = CloudSocket()
        reader = asyncio.StreamReader()
        reader.feed_data(packet(1, uuid.UUID('04200000-0000-0000-0000-000000000001').bytes))
        call = EngineCall(self.engine, reader, Writer(), connect_audio=lambda *a, **kw: cloud)
        task = asyncio.create_task(call.run())
        await asyncio.wait_for(cloud.sent.get(), 2)
        await cloud.incoming.put({'type':'conversation_initiation_metadata','conversation_initiation_metadata_event':{
            'conversation_id':'conv_callback','user_input_audio_format':'pcm_16000','agent_output_audio_format':'pcm_16000'}})
        await asyncio.wait_for(cloud.sent.get(), 2)
        self.assertIn('Which Alex?', self.engine.bindings['conv_callback'].greeting)
        self.assertEqual(requests[0].url.params['agent_id'], 'seng_slack')
        reader.feed_data(packet(0))
        await asyncio.wait_for(task, 2)
        self.connector.request.assert_not_called()
        self.assertEqual(self.connector.cancellations, [42])


class ProfileEndpointTests(unittest.TestCase):
    def test_voice_edit_does_not_reload_pbx(self):
        with tempfile.TemporaryDirectory() as directory:
            app = create_app(Config(state_dir=Path(directory), route_reload=True), connector=Connector())
            store = app.state.store
            route = store.get('routes', 'codex')
            route['speech_engine'] = {'personality':'Matter of fact.'}
            with patch('asyncio.create_subprocess_exec', new_callable=AsyncMock) as execute:
                response = TestClient(app).put('/api/v1/routes/codex', json=route,
                    headers={'Authorization':'Bearer ' + store.admin_token})
                self.assertEqual(response.status_code, 200, response.text)
                execute.assert_not_called()
            store.close()

    def test_preview_uses_saved_operator_voice_and_outputs_wav(self):
        with tempfile.TemporaryDirectory() as directory:
            app = create_app(Config(state_dir=Path(directory)), connector=Connector())
            store = app.state.store
            record = store.get('integrations', PROVIDER)
            record['enabled'] = True
            store.put('integrations', PROVIDER, record)
            store.set_credential(PROVIDER, KEY)
            route = store.get('routes', 'slack-operator')
            route['speech_engine'] = OperatorProfile(voice_id='slackvoice', speed=1.1).model_dump()
            store.put('routes', 'slack-operator', route)
            requests = []
            def handle(request):
                requests.append(request)
                return httpx.Response(200, content=bytes(3200), headers={'content-type':'application/octet-stream'})
            app.state.speech_engine.transport = httpx.MockTransport(handle)
            response = TestClient(app).post('/api/v1/speech/engine/preview/slack-operator',
                json={'text':'Hello'}, headers={'Authorization':'Bearer ' + store.admin_token})
            self.assertEqual(response.status_code, 200, response.text[:100])
            self.assertEqual(response.content[:4], b'RIFF')
            self.assertEqual(requests[0].url.path, '/v1/text-to-speech/slackvoice')
            self.assertEqual(json.loads(requests[0].content)['voice_settings']['speed'], 1.1)
            store.close()

    def test_roundtrip_and_invalid_activation(self):
        with tempfile.TemporaryDirectory() as directory:
            app = create_app(Config(state_dir=Path(directory)), connector=Connector())
            client = TestClient(app)
            store = app.state.store
            headers = {'Authorization':'Bearer ' + store.admin_token}
            route = store.get('routes', 'slack-operator')
            route['speech_engine'] = {'voice_id':'voice_slack','personality':'Cheerful.'}
            response = client.put('/api/v1/routes/slack-operator', json=route, headers=headers)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(store.get('routes','slack-operator')['speech_engine']['personality'], 'Cheerful.')
            route['speech_mode'] = 'speech-engine'
            self.assertEqual(client.put('/api/v1/routes/slack-operator', json=route, headers=headers).status_code, 400)
            route['speech_engine']['speed'] = 2
            self.assertEqual(client.put('/api/v1/routes/slack-operator', json=route, headers=headers).status_code, 422)
            self.assertEqual(client.get('/api/v1/speech/engine/voices').status_code, 401)
            self.assertEqual(client.post('/api/v1/speech/engine/provision/slack-operator').status_code, 401)
            store.close()
