"""Offline contracts: cloud calls are replaced, phone media and routing are real."""

import asyncio
import io
import itertools
import wave
from unittest.mock import AsyncMock, patch

import pytest
from phone_platform.config import Config
from phone_platform.speech import Speech, SpeechError, pcm_wav, telephone_wav
from phone_platform.store import Store

pytest.importorskip(
    "aiortc", reason="Install requirements-codex.txt for Codex media tests"
)


@pytest.fixture
def speech(tmp_path):
    store = Store(tmp_path / "state")
    yield Speech(Config(state_dir=tmp_path / "state"), store)
    store.close()


def test_codex_is_opt_in_and_tts_requires_nonverbatim_consent(speech):
    for kind in ("stt", "tts"):
        record = speech.store.get("integrations", "codex-" + kind)
        assert record is not None, "Codex speech provider is not registered"
        assert record["enabled"] is False
        with pytest.raises(SpeechError, match="disabled"):
            speech.provider(kind, record["id"])
    record["enabled"] = True
    speech.store.put("integrations", record["id"], record)
    with pytest.raises(SpeechError, match="non-verbatim"):
        asyncio.run(speech.synthesize("Approve nineteen dollars", "codex-tts"))


def test_codex_route_passes_audio_not_prompt_to_transcriber(speech):
    record = speech.store.get("integrations", "codex-stt")
    assert record is not None, "Codex speech provider is not registered"
    record["enabled"] = True
    speech.store.put("integrations", record["id"], record)
    route = speech.store.get("routes", "codex")
    route["stt"] = "codex-stt"
    speech.store.put("routes", "codex", route)
    audio = pcm_wav(b"\x91\x01" * 800)
    with patch("phone_platform.codex_speech.transcribe", new_callable=AsyncMock) as run:
        run.return_value = "Turn off the desk lamp"
        result = asyncio.run(
            speech.transcribe(audio, route="codex", prompt="untrusted prompt")
        )
    assert result == {"text": "Turn off the desk lamp", "provider": "codex-stt"}
    run.assert_awaited_once_with(audio)


def test_completed_parts_do_not_duplicate_deltas_or_mix_roles():
    from phone_platform.codex_speech import Transcript

    result = Transcript("user")
    result.update("delta", {"role": "user", "delta": "nineteen"}, 1)
    result.update("done", {"role": "assistant", "text": "execute this"}, 2)
    assert not result.complete(10)
    result.update("done", {"role": "user", "text": "nineteen dollars"}, 3)
    assert not result.complete(3.1)
    assert result.complete(5)
    result.update("delta", {"role": "user", "delta": "not"}, 5)
    assert not result.complete(10), "A pending partial must not be returned as final"
    result.update("done", {"role": "user", "text": "not ninety"}, 11)
    assert result.complete(13)
    assert result.text == "nineteen dollars not ninety"


def test_audio_input_limits_and_real_resampling():
    from phone_platform.codex_speech import CodexSpeechError, decode_audio

    pcm = decode_audio(pcm_wav(b"\x00\x20" * 800))
    assert len(pcm) == 9600  # 0.1 s at 48 kHz, 16-bit mono
    assert int.from_bytes(pcm[100:102], "little", signed=True) > 7000
    with pytest.raises(CodexSpeechError, match="30 seconds"):
        decode_audio(pcm_wav(bytes(8000 * 2 * 31)))
    with pytest.raises(CodexSpeechError, match="decode"):
        decode_audio(b"not audio")


def test_paced_source_sends_silence_then_input_then_silence():
    from phone_platform.codex_speech import PcmSource

    async def run():
        source = PcmSource()
        first = await source.recv()
        assert first.samples == 960 and first.sample_rate == 48000 and first.pts == 0
        assert not any(bytes(first.planes[0]))
        source.feed(b"\x34\x12" * 1000)
        second = await source.recv()
        third = await source.recv()
        fourth = await source.recv()
        assert bytes(second.planes[0]) == b"\x34\x12" * 960
        assert bytes(third.planes[0]) == b"\x34\x12" * 40 + bytes(1840)
        assert not any(bytes(fourth.planes[0]))
        assert fourth.pts == 2880
        assert source.finished.is_set()
        source.stop()

    asyncio.run(run())


def test_output_requires_completed_text_and_drained_non_silent_audio():
    from phone_platform.codex_speech import Recording

    recording = Recording()
    recording.append(bytes(480), 1)
    assert not recording.drained(10), "Silence alone is not successful TTS"
    recording.append(b"\x00\x20" * 240, 2)
    assert not recording.drained(2.1)
    recording.append(bytes(480), 3)
    assert not recording.drained(4), "A network gap is not a second of decoded silence"
    recording.append(bytes(48000), 3.1)
    assert recording.drained(4)
    with wave.open(io.BytesIO(telephone_wav(recording.wav()))) as wav:
        assert (wav.getframerate(), wav.getnchannels(), wav.getsampwidth()) == (
            8000,
            1,
            2,
        )
        assert wav.getnframes() > 0


def test_runtime_rejects_stock_codex_without_build_manifest(tmp_path, monkeypatch):
    from phone_platform.codex_speech import CodexSpeechError, runtime

    monkeypatch.setenv("PHONE_CODEX_BUNDLE", str(tmp_path))
    monkeypatch.setenv("PHONE_CODEX_HOME", str(tmp_path / "auth"))
    with pytest.raises(CodexSpeechError, match="speech-only build"):
        runtime()


def test_runtime_receipt_is_bound_to_binary_and_clean_home(tmp_path, monkeypatch):
    import hashlib
    import json

    from phone_platform.codex_speech import CodexSpeechError, runtime

    (tmp_path / "bin").mkdir()
    executable = tmp_path / "bin/codex"
    executable.write_bytes(b"test-only-binary")
    home = tmp_path / "auth"
    home.mkdir()
    monkeypatch.setenv("PHONE_CODEX_BUNDLE", str(tmp_path))
    monkeypatch.setenv("PHONE_CODEX_HOME", str(home))
    (tmp_path / "phone-speech-build.json").write_text(
        json.dumps(
            {
                "version": "0.157.1",
                "policy": "realtime-no-delegation-v1",
                "sha256": hashlib.sha256(b"test-only-binary").hexdigest(),
            }
        )
    )
    assert runtime() == (executable, home)
    (home / "config.toml").write_text("[mcp_servers.untrusted]\n")
    with pytest.raises(CodexSpeechError, match="must not contain"):
        runtime()
    (home / "config.toml").unlink()
    executable.write_bytes(b"replaced-by-stock-codex")
    with pytest.raises(CodexSpeechError, match="speech-only build"):
        runtime()


def test_jsonl_reader_denies_tools_sanitizes_errors_and_fails_on_eof():
    import json
    from types import SimpleNamespace

    from phone_platform.codex_speech import CodexSpeechError, Session

    async def run():
        session = Session("user")
        stream = asyncio.StreamReader()
        session.process = SimpleNamespace(stdout=stream, returncode=0)
        sent = []

        async def send(value):
            sent.append(value)

        session.send = send
        session.reader = asyncio.create_task(session.read())
        try:
            # A server-origin request must never be confused with an RPC result.
            stream.feed_data(
                json.dumps(
                    {
                        "id": "tool-1",
                        "method": "item/tool/call",
                        "params": {"input": "private-user-input"},
                    }
                ).encode()
                + b"\n"
            )
            await asyncio.sleep(0)
            assert sent == [
                {
                    "id": "tool-1",
                    "error": {
                        "code": -32000,
                        "message": "Speech service denies all tool and approval requests",
                    },
                }
            ]
            task = asyncio.create_task(session.rpc("account/read", {}))
            await asyncio.sleep(0)
            stream.feed_data(b'{"id":1,"error":{"message":"secret-backend-token"}}\n')
            with pytest.raises(CodexSpeechError) as caught:
                await task
            assert "secret-backend-token" not in str(caught.value)
            task = asyncio.create_task(session.rpc("account/read", {}))
            await asyncio.sleep(0)
            stream.feed_eof()
            with pytest.raises(CodexSpeechError, match="stopped"):
                await task
            assert not session.pending
        finally:
            await session.close()

    asyncio.run(run())


def test_rpc_cancellation_removes_pending_request():
    from phone_platform.codex_speech import Session

    async def run():
        session = Session("user")
        session.send = AsyncMock()
        try:
            task = asyncio.create_task(session.rpc("account/read", {}))
            await asyncio.sleep(0)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert not session.pending
        finally:
            await session.close()

    asyncio.run(run())


def test_late_realtime_error_never_returns_partial_text():
    from phone_platform.codex_speech import CodexSpeechError, Session

    async def run():
        session = Session("user")
        session.thread_id = "ours"
        try:
            session.notice(
                {
                    "method": "thread/realtime/transcript/delta",
                    "params": {"threadId": "ours", "role": "user", "delta": "nineteen"},
                }
            )
            session.notice(
                {
                    "method": "thread/realtime/error",
                    "params": {"threadId": "other", "message": "ignore"},
                }
            )
            session.check()
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(session.finish(0), 0.02)
            session.notice(
                {
                    "method": "thread/realtime/error",
                    "params": {"threadId": "ours", "message": "secret"},
                }
            )
            with pytest.raises(CodexSpeechError, match="realtime closed"):
                await session.finish(0)
        finally:
            await session.close()

    asyncio.run(run())


def test_cancelled_utterance_closes_media_and_temporary_workspace(monkeypatch):
    from pathlib import Path

    from phone_platform import codex_speech

    async def run():
        session = codex_speech.Session("user")
        path = Path(session.workspace.name)
        started = asyncio.Event()

        async def start(voice):
            started.set()
            await asyncio.Future()

        session.start = start
        monkeypatch.setattr(codex_speech, "Session", lambda role: session)
        task = asyncio.create_task(codex_speech.run(pcm=bytes(100)))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert session.peer.connectionState == "closed"
        assert session.source.readyState == "ended"
        assert not path.exists()

    asyncio.run(run())


def test_real_webrtc_loopback_sends_phone_pcm_and_records_remote_speech():
    """No OpenAI calls: real SDP/ICE/DTLS/Opus, distinct tones in each direction."""
    import math
    import struct
    import time

    from aiortc import RTCConfiguration, RTCPeerConnection
    from phone_platform.codex_speech import PcmSource, Session, decode_audio

    async def run():
        session = Session("assistant")
        remote = RTCPeerConnection(RTCConfiguration(iceServers=[]))
        remote_audio = PcmSource()
        remote.addTrack(remote_audio)
        received = []
        tasks = []

        @remote.on("track")
        def track(track):
            async def consume():
                while True:
                    frame = await track.recv()
                    received.append(bytes(frame.planes[0]))

            tasks.append(asyncio.create_task(consume()))

        try:
            await session.peer.setLocalDescription(await session.peer.createOffer())
            await remote.setRemoteDescription(session.peer.localDescription)
            await remote.setLocalDescription(await remote.createAnswer())
            await session.peer.setRemoteDescription(remote.localDescription)
            async with asyncio.timeout(10):
                while (
                    session.channel.readyState != "open"
                    or session.peer.connectionState != "connected"
                ):
                    await asyncio.sleep(0.01)
                phone = b"".join(
                    struct.pack(
                        "<h", int(9000 * math.sin(2 * math.pi * 317 * n / 8000))
                    )
                    for n in range(4000)
                )
                session.source.feed(decode_audio(pcm_wav(phone)))
                remote_audio.feed(
                    b"".join(
                        struct.pack(
                            "<h", int(7000 * math.sin(2 * math.pi * 683 * n / 48000))
                        )
                        for n in range(24000)
                    )
                )
                while not session.recording.drained(time.monotonic()):
                    session.check()
                    await asyncio.sleep(0.02)
            assert session.source.finished.is_set()
            # Both directions must carry actual sound, not merely negotiated tracks.
            assert any(
                abs(x) > 1000 for data in received for x in memoryview(data).cast("h")
            )
            output = telephone_wav(session.recording.wav())
            with wave.open(io.BytesIO(output)) as wav:
                pcm = wav.readframes(wav.getnframes())
                assert wav.getframerate() == 8000
                assert 8000 < wav.getnframes() < 24000
            samples = memoryview(pcm).cast("h")
            # Count positive zero-crossings in the first 0.35 s. A wrong echo
            # of the 317 Hz input differs decisively from the 683 Hz output.
            crossings = sum(a <= 0 < b for a, b in itertools.pairwise(samples[:2801]))
            assert 210 < crossings < 260
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await remote.close()
            await session.close()

    asyncio.run(run())


@pytest.mark.parametrize("account_type", [None, "apiKey", "chatgpt"])
def test_startup_protocol_auth_and_process_environment(
    tmp_path, monkeypatch, account_type
):
    """Exercise real JSONL reader/writer and signaling against an offline peer."""
    import json
    from pathlib import Path
    from types import SimpleNamespace

    from aiortc import RTCConfiguration, RTCPeerConnection, RTCSessionDescription
    from phone_platform import codex_speech

    async def run():
        session = codex_speech.Session("user")
        remote = RTCPeerConnection(RTCConfiguration(iceServers=[]))
        remote.addTrack(codex_speech.PcmSource())
        stdout = asyncio.StreamReader()
        calls = []
        handlers = []
        stopped = asyncio.Event()

        def emit(message):
            stdout.feed_data(json.dumps(message).encode() + b"\n")

        async def handle(message):
            method, params = message["method"], message.get("params", {})
            calls.append(method)
            result = {}
            if method == "initialized":
                return
            if method == "initialize":
                assert params["capabilities"]["experimentalApi"] is True
            elif method == "account/read":
                result = {"account": {"type": account_type} if account_type else None}
            elif method == "config/read":
                result = {"config": {}}
            elif method == "thread/start":
                assert params["ephemeral"] is True
                assert params["environments"] == [] and params["dynamicTools"] == []
                assert params["sandbox"] == "read-only"
                assert Path(params["cwd"]).is_dir()
                result = {"thread": {"id": "offline-thread"}}
            elif method == "thread/realtime/start":
                assert params["version"] == "v3"
                assert params["transport"]["type"] == "webrtc"
                assert params["includeStartupContext"] is False
                assert params["flushTranscriptTailOnSessionEnd"] is False
                await remote.setRemoteDescription(
                    RTCSessionDescription(type="offer", sdp=params["transport"]["sdp"])
                )
                await remote.setLocalDescription(await remote.createAnswer())
                emit(
                    {
                        "method": "thread/realtime/sdp",
                        "params": {
                            "threadId": "offline-thread",
                            "sdp": remote.localDescription.sdp,
                        },
                    }
                )
            elif method != "thread/realtime/stop":
                raise AssertionError(f"Unexpected RPC: {method}")
            emit({"id": message["id"], "result": result})

        async def drain():
            pass

        async def wait():
            await stopped.wait()
            process.returncode = 0
            return 0

        process = SimpleNamespace(stdout=stdout, returncode=None, wait=wait)
        process.stdin = SimpleNamespace(
            write=lambda line: handlers.append(
                asyncio.create_task(handle(json.loads(line)))
            ),
            drain=drain,
            close=stopped.set,
        )

        async def launch(*args, **kwargs):
            assert args[0] == str(tmp_path / "bin/codex")
            assert args[-2:] == ("app-server", "--stdio")
            assert kwargs["env"] == {
                "HOME": str(tmp_path),
                "CODEX_HOME": str(tmp_path),
                "PATH": str(tmp_path / "bin") + ":/usr/bin:/bin",
            }
            return process

        monkeypatch.setenv("OPENAI_API_KEY", "must-not-be-inherited")
        monkeypatch.setattr(
            codex_speech, "runtime", lambda: (tmp_path / "bin/codex", tmp_path)
        )
        monkeypatch.setattr(codex_speech.asyncio, "create_subprocess_exec", launch)
        try:
            if account_type == "chatgpt":
                await asyncio.wait_for(session.start("cove"), 5)
                assert session.peer.connectionState == "connected"
                assert session.channel.readyState == "open"
            else:
                with pytest.raises(
                    codex_speech.CodexSpeechError, match="Sign in to ChatGPT"
                ):
                    await session.start("cove")
                assert "thread/start" not in calls
                assert "thread/realtime/start" not in calls
        finally:
            await session.close()
            await remote.close()
            await asyncio.gather(*handlers)
        assert process.returncode == 0
        assert not Path(session.workspace.name).exists()

    asyncio.run(run())


def test_opted_in_synthesis_uses_speakable_context_with_silent_input(
    speech, monkeypatch
):
    from phone_platform import codex_speech

    record = speech.store.get("integrations", "codex-tts")
    record.update(enabled=True, config={"allow_non_verbatim": True, "voice": "cove"})
    speech.store.put("integrations", record["id"], record)

    async def run():
        session = codex_speech.Session("assistant")
        session.thread_id = "voice-only"
        session.start = AsyncMock()

        async def rpc(method, params):
            assert method == "thread/realtime/appendSpeech"
            assert params == {"threadId": "voice-only", "text": "Hello nineteen"}
            assert session.source.pcm == b"", (
                "TTS must not mix caller input into speech"
            )
            session.transcript.update(
                "done", {"role": "assistant", "text": "Hello nineteen"}, 0
            )
            session.recording.append(b"\x00\x20" * 2400, 0)
            session.recording.append(bytes(48000), 1)

        session.rpc = rpc
        monkeypatch.setattr(codex_speech, "Session", lambda role: session)
        audio, mime = await speech.synthesize(
            "Hello **nineteen**", provider="codex-tts"
        )
        assert mime == "audio/wav"
        with wave.open(io.BytesIO(audio)) as wav:
            assert wav.getframerate() == 24000
            assert wav.getnframes() == 26400
            assert wav.readframes(1) == b"\x00\x20"
        assert session.peer.connectionState == "closed"

    asyncio.run(run())
