import asyncio
import io
import sys
from types import SimpleNamespace
from unittest.mock import patch
import wave

import pytest

from phone_platform.config import Config
from phone_platform.speech import Speech, SpeechError, pcm_wav
from phone_platform.store import Store


@pytest.fixture
def speech(tmp_path):
    store = Store(tmp_path / "private")
    result = Speech(Config(state_dir=tmp_path / "private", models_dir=tmp_path / "models"),store)
    yield result
    store.close()


def test_route_and_defaults(speech):
    assert speech.provider("stt",route="codex")["id"] == "whisper"
    route = speech.store.get("routes","codex")
    route["enabled"] = False
    speech.store.put("routes","codex",route)
    with pytest.raises(SpeechError,match="disabled"):
        speech.provider("stt",route="codex")
    assert speech.provider("stt","whisper")["id"] == "whisper"


def test_disabled_cloud_provider_never_receives_audio(speech):
    with pytest.raises(SpeechError,match="disabled"):
        asyncio.run(speech.transcribe(b"private audio",provider="elevenlabs-stt"))


def test_enabled_cloud_provider_requires_key(speech):
    provider = speech.store.get("integrations","elevenlabs-stt")
    provider["enabled"] = True
    speech.store.put("integrations",provider["id"],provider)
    with pytest.raises(SpeechError,match="API key"):
        asyncio.run(speech.transcribe(b"audio",provider=provider["id"]))


def test_piper_multiple_chunks_produce_valid_wav(speech):
    chunks = [SimpleNamespace(audio_int16_bytes=b"\1\0"*100,sample_rate=22050) for _ in range(3)]
    speech.piper = SimpleNamespace(synthesize=lambda *args,**kwargs:iter(chunks))
    fake = SimpleNamespace(PiperVoice=object,SynthesisConfig=lambda **kwargs:kwargs)
    with patch.dict(sys.modules,{"piper":fake}):
        data = speech._piper("Speak multiple chunks")
    with wave.open(io.BytesIO(data)) as wav:
        assert wav.getnframes() == 300
        assert wav.getframerate() == 22050
        assert wav.getnchannels() == 1


def test_phone_pcm_wav_has_correct_format():
    with wave.open(io.BytesIO(pcm_wav(bytes(16000)))) as wav:
        assert (wav.getnframes(),wav.getframerate(),wav.getnchannels(),wav.getsampwidth()) == (8000,8000,1,2)


def test_elevenlabs_multipart_contract_and_safe_errors(speech):
    import httpx
    provider = speech.store.get("integrations","elevenlabs-stt")
    provider["enabled"] = True
    speech.store.put("integrations",provider["id"],provider)
    speech.store.set_credential(provider["id"],"private-test-key")
    seen = []
    def handler(request):
        seen.append(request)
        assert request.url == "https://api.elevenlabs.io/v1/speech-to-text"
        assert request.headers["xi-api-key"] == "private-test-key"
        assert b'name="model_id"' in request.content and b'scribe_v2' in request.content
        assert b'name="file"' in request.content
        return httpx.Response(200,json={"text":"Turn on the lamp"})
    original = httpx.AsyncClient
    def factory(**kwargs):
        return original(transport=httpx.MockTransport(handler),**kwargs)
    with patch("phone_platform.speech.httpx.AsyncClient",factory):
        result = asyncio.run(speech.transcribe(b"audio",provider=provider["id"]))
    assert result == {"text":"Turn on the lamp","provider":"elevenlabs-stt"}
    assert len(seen) == 1


@pytest.mark.parametrize("kind", ["stt", "tts"])
def test_elevenlabs_quota_errors_are_clear_and_sanitized(speech, kind):
    import httpx
    provider = speech.store.get("integrations", "elevenlabs-" + kind)
    provider["enabled"] = True
    provider["config"]["voice_id"] = "test-voice"
    speech.store.put("integrations", provider["id"], provider)
    speech.store.set_credential(provider["id"], "private-test-key")
    original = httpx.AsyncClient
    def factory(**kwargs):
        return original(transport=httpx.MockTransport(lambda request: httpx.Response(401,
            json={"detail": {"status": "quota_exceeded", "message": "private-test-key"}})), **kwargs)
    with patch("phone_platform.speech.httpx.AsyncClient", factory), pytest.raises(SpeechError, match="credits are exhausted") as caught:
        if kind == "stt":
            asyncio.run(speech.transcribe(b"audio", provider=provider["id"]))
        else:
            asyncio.run(speech.synthesize("Hello", provider=provider["id"]))
    assert "private-test-key" not in str(caught.value)
