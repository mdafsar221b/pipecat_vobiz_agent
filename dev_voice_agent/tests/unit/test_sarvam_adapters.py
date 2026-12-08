"""Mocked unit tests for SarvamSTTProvider (saaras:v4) and SarvamTTSProvider (bulbul:v4-flash)."""

from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import AsyncIterator

import httpx
import pytest

from app.config import Settings
from app.providers.sarvam_stt import SarvamSTTProvider
from app.providers.sarvam_tts import SarvamTTSProvider


def _dev_settings(**overrides) -> Settings:
    defaults = {
        "SARVAM_API_KEY": "mock_sarvam_key",
        "SARVAM_STT_MODEL": "saaras:v4",
        "SARVAM_STT_MODE": "codemix",
        "SARVAM_TTS_MODEL": "bulbul:v4-flash",
        "SARVAM_TTS_SPEAKER": "ishita_hi_conversational",
        "SARVAM_TTS_SPEAKER_HI": "ishita_hi_conversational",
        "SARVAM_TTS_SPEAKER_TE": "priya_te_conversational",
    }
    defaults.update(overrides)
    return Settings(_env_file=None, **defaults)


async def test_sarvam_stt_rest_transcribe_languages() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["api-subscription-key"] == "mock_sarvam_key"
        assert request.url.path == "/speech-to-text"
        return httpx.Response(
            200,
            json={"transcript": "Shadnagar mein open plot ka rate kya hai?", "language_code": "hi-IN"},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        stt = SarvamSTTProvider(_dev_settings(), http_client=client)
        pcm_16k = b"\x00\x00" * 16000  # 1 second of PCM16
        res = await stt.transcribe(pcm_16k, sample_rate=16000, language="unknown")
        assert "Shadnagar" in res.text
        assert res.language == "hi-IN"
        assert res.duration_seconds == 1.0


async def test_sarvam_stt_stream_audio_mocked_ws() -> None:
    sent_messages: list[dict] = []

    class FakeSTTWebSocket:
        def __init__(self) -> None:
            self._flushed = asyncio.Event()
            self._responses = [
                json.dumps({"type": "events", "data": {"signal_type": "START_SPEECH"}}),
                json.dumps({"type": "data", "data": {"transcript": "నమస్తే అండి ప్లాట్ వివరాలు చెప్పండి", "language_code": "te-IN"}}),
            ]

        async def __aenter__(self) -> "FakeSTTWebSocket":
            return self

        async def __aexit__(self, *args) -> None:
            return None

        async def send(self, raw: str) -> None:
            parsed = json.loads(raw)
            sent_messages.append(parsed)
            if parsed.get("type") == "flush":
                self._flushed.set()

        def __aiter__(self) -> AsyncIterator[str]:
            async def _gen() -> AsyncIterator[str]:
                await self._flushed.wait()
                for item in self._responses:
                    yield item

            return _gen()

        async def close(self) -> None:
            return None

    stt = SarvamSTTProvider(_dev_settings(), ws_connect=lambda url, **kwargs: FakeSTTWebSocket())

    async def chunks() -> AsyncIterator[bytes]:
        yield b"\x01\x02" * 320

    results = [r async for r in stt.stream_audio(chunks(), sample_rate=16000)]
    assert len(results) == 1
    assert results[0].language == "te-IN"
    assert any("audio" in msg for msg in sent_messages)
    assert any(msg.get("type") == "flush" for msg in sent_messages)


async def test_sarvam_tts_synthesize_and_speaker_selection() -> None:
    captured_payloads: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["api-subscription-key"] == "mock_sarvam_key"
        body = json.loads(request.content.decode())
        captured_payloads.append(body)
        # Verify bulbul:v4-flash excludes temperature and includes pitch/loudness/pace
        assert body["model"] == "bulbul:v4-flash"
        assert "temperature" not in body
        assert "pitch" in body and "loudness" in body and "pace" in body

        wav_header = b"RIFF" + b"\x00" * 4 + b"WAVE" + b"\x00" * 32
        pcm_body = b"\x11\x22" * 120
        return httpx.Response(
            200,
            json={"audios": [base64.b64encode(wav_header + pcm_body).decode()]},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        tts = SarvamTTSProvider(_dev_settings(), http_client=client)
        hi_res = await tts.synthesize("नमस्कार!", language="hi-IN")
        assert hi_res.audio == b"\x11\x22" * 120
        assert hi_res.characters_billed == len("नमस्कार!")
        assert captured_payloads[0]["speaker"] == "ishita_hi_conversational"

        te_res = await tts.synthesize("నమస్తే!", language="te-IN")
        assert te_res.sample_rate == 24000
        assert captured_payloads[1]["speaker"] == "priya_te_conversational"


async def test_sarvam_tts_stream_and_interrupt_mocked_ws() -> None:
    sent_ws: list[dict] = []

    class FakeTTSWebSocket:
        async def __aenter__(self) -> "FakeTTSWebSocket":
            return self

        async def __aexit__(self, *args) -> None:
            return None

        async def send(self, raw: str) -> None:
            sent_ws.append(json.loads(raw))

        def __aiter__(self) -> AsyncIterator[str]:
            async def _gen() -> AsyncIterator[str]:
                yield json.dumps({"type": "audio", "data": {"audio": base64.b64encode(b"PCM1").decode()}})
                yield json.dumps({"type": "audio", "data": {"audio": base64.b64encode(b"PCM2").decode()}})
                yield json.dumps({"type": "event", "data": {"event_type": "final"}})

            return _gen()

        async def close(self) -> None:
            return None

    tts = SarvamTTSProvider(_dev_settings(), ws_connect=lambda url, **kwargs: FakeTTSWebSocket())
    frames = [chunk async for chunk in tts.stream_audio("नमस्कार!", language="hi-IN")]
    assert frames == [b"PCM1", b"PCM2"]
    assert sent_ws[0]["type"] == "config"
    assert sent_ws[0]["data"]["model"] == "bulbul:v4-flash"
    assert sent_ws[1]["type"] == "text"
    assert sent_ws[2]["type"] == "flush"

    await tts.interrupt()


def test_build_pipecat_sarvam_stt_and_tts_services() -> None:
    from pipecat.services.sarvam.stt import SarvamSTTService
    from pipecat.services.sarvam.tts import SarvamTTSService

    settings = _dev_settings()
    stt_service = SarvamSTTProvider(settings).build_pipecat_service()
    tts_service = SarvamTTSProvider(settings).build_pipecat_service(language="te-IN")

    assert isinstance(stt_service, SarvamSTTService)
    assert isinstance(tts_service, SarvamTTSService)
