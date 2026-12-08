"""Sarvam Bulbul v4 Flash Text-to-Speech adapter implementing TTSProvider."""

from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import AsyncIterator, Callable
from typing import Any

import httpx
import websockets
from loguru import logger

from app.compat import ensure_pipecat_windows_compat
from app.config import Settings
from app.providers.base import SynthesisResult, TTSProvider


def _strip_wav_header(audio_bytes: bytes) -> bytes:
    """Strip 44-byte RIFF/WAVE header if Sarvam returns WAV-wrapped PCM."""
    if len(audio_bytes) > 44 and audio_bytes[:4] == b"RIFF" and audio_bytes[8:12] == b"WAVE":
        return audio_bytes[44:]
    return audio_bytes


def _to_pipecat_tts_language(language_code: str) -> Any:
    from pipecat.transcriptions.language import Language

    mapping = {
        "hi": Language.HI_IN,
        "hi-in": Language.HI_IN,
        "te": Language.TE_IN,
        "te-in": Language.TE_IN,
        "en": Language.EN_IN,
        "en-in": Language.EN_IN,
    }
    return mapping.get((language_code or "").strip().lower(), Language.HI_IN)


class SarvamTTSProvider(TTSProvider):
    """Sarvam Bulbul v4 Flash TTS adapter supporting REST, WebSocket streaming, and Pipecat."""

    REST_URL = "https://api.sarvam.ai/text-to-speech"
    WS_URL = "wss://api.sarvam.ai/text-to-speech/ws"

    def __init__(
        self,
        settings: Settings,
        *,
        http_client: httpx.AsyncClient | None = None,
        ws_connect: Callable[..., Any] | None = None,
        pace: float = 1.0,
        pitch: float = 0.0,
        loudness: float = 1.0,
    ) -> None:
        self._settings = settings
        self._api_key = settings.SARVAM_API_KEY.get_secret_value()
        self._model = settings.SARVAM_TTS_MODEL
        self._default_language = settings.SARVAM_TTS_LANGUAGE
        self._default_sample_rate = settings.SARVAM_TTS_SAMPLE_RATE
        self._pace = max(0.5, min(2.0, pace))
        self._pitch = pitch
        self._loudness = loudness
        self._external_client = http_client
        self._ws_connect = ws_connect or websockets.connect
        self._active_ws: Any = None
        self._interrupted = asyncio.Event()

    def _get_client(self) -> tuple[httpx.AsyncClient, bool]:
        if self._external_client is not None:
            return self._external_client, False
        return httpx.AsyncClient(timeout=20.0), True

    def resolve_speaker(self, language: str, speaker_override: str | None = None) -> str:
        """Resolve configured speaker ID for Hindi, Telugu, or English."""
        if speaker_override:
            return speaker_override.strip().lower()
        configured = self._settings.get_tts_speaker(language)
        if configured:
            return configured.strip().lower()
        return "shubh_enhi_ads"

    async def synthesize(
        self,
        text: str,
        *,
        language: str = "hi-IN",
        speaker: str | None = None,
        sample_rate: int = 24000,
    ) -> SynthesisResult:
        """Synthesize text using Sarvam REST ``/text-to-speech`` for ``bulbul:v4-flash``."""
        clean_text = (text or "").strip()
        if not clean_text:
            return SynthesisResult(audio=b"", sample_rate=sample_rate, characters_billed=0)

        target_lang = language or self._default_language
        resolved_speaker = self.resolve_speaker(target_lang, speaker)
        rate = sample_rate or self._default_sample_rate

        # bulbul:v4-flash supports pitch, loudness, pace; temperature is NOT supported
        payload = {
            "text": clean_text,
            "target_language_code": target_lang,
            "speaker": resolved_speaker,
            "speech_sample_rate": rate,
            "enable_preprocessing": True,
            "model": self._model,
            "pace": self._pace,
            "pitch": self._pitch,
            "loudness": self._loudness,
        }
        headers = {
            "api-subscription-key": self._api_key,
            "Content-Type": "application/json",
        }

        client, owns_client = self._get_client()
        try:
            resp = await client.post(self.REST_URL, json=payload, headers=headers)
            resp.raise_for_status()
            data = resp.json()
            audios = data.get("audios") or []
            if not audios:
                raise RuntimeError("Sarvam TTS response contained no audio payload.")
            raw_audio = base64.b64decode(audios[0])
            pcm = _strip_wav_header(raw_audio)
            return SynthesisResult(
                audio=pcm,
                sample_rate=rate,
                encoding="linear16",
                characters_billed=len(clean_text),
            )
        finally:
            if owns_client:
                await client.aclose()

    async def stream_audio(
        self,
        text: str,
        *,
        language: str = "hi-IN",
        speaker: str | None = None,
        sample_rate: int = 24000,
    ) -> AsyncIterator[bytes]:
        """Stream audio chunks from Sarvam TTS WebSocket using ``bulbul:v4-flash`` protocol."""
        clean_text = (text or "").strip()
        if not clean_text:
            return

        self._interrupted.clear()
        target_lang = language or self._default_language
        resolved_speaker = self.resolve_speaker(target_lang, speaker)
        rate = sample_rate or self._default_sample_rate

        ws_url = f"{self.WS_URL}?model={self._model}&send_completion_event=true"
        headers = {"api-subscription-key": self._api_key}

        async with self._ws_connect(ws_url, additional_headers=headers) as ws:
            self._active_ws = ws
            try:
                config_msg = {
                    "type": "config",
                    "data": {
                        "target_language_code": target_lang,
                        "speaker": resolved_speaker,
                        "speech_sample_rate": str(rate),
                        "enable_preprocessing": True,
                        "output_audio_codec": "linear16",
                        "pace": self._pace,
                        "pitch": self._pitch,
                        "loudness": self._loudness,
                        "model": self._model,
                    },
                }
                await ws.send(json.dumps(config_msg))
                await ws.send(json.dumps({"type": "text", "data": {"text": clean_text}}))
                await ws.send(json.dumps({"type": "flush"}))

                async for raw_msg in ws:
                    if self._interrupted.is_set():
                        break
                    if not isinstance(raw_msg, str):
                        continue
                    msg = json.loads(raw_msg)
                    msg_type = msg.get("type")
                    if msg_type == "audio":
                        b64_audio = (msg.get("data") or {}).get("audio")
                        if b64_audio:
                            yield _strip_wav_header(base64.b64decode(b64_audio))
                    elif msg_type == "event" and (msg.get("data") or {}).get("event_type") == "final":
                        break
                    elif msg_type == "error":
                        err = (msg.get("data") or {}).get("message", "Unknown Sarvam TTS WS error")
                        logger.error(f"Sarvam TTS WS error: {err}")
                        raise RuntimeError(err)
            finally:
                self._active_ws = None

    async def interrupt(self) -> None:
        """Interrupt active TTS streaming playback."""
        self._interrupted.set()
        if self._active_ws is not None:
            try:
                await self._active_ws.close()
            except Exception:
                pass
            self._active_ws = None

    def build_pipecat_service(
        self,
        *,
        language: str | None = None,
        speaker: str | None = None,
        sample_rate: int | None = None,
    ) -> Any:
        """Build Pipecat 1.17.0 ``SarvamTTSService`` configured for ``bulbul:v4-flash``."""
        ensure_pipecat_windows_compat()
        from pipecat.services.sarvam.tts import SarvamTTSService
        from pipecat.services.tts_service import TextAggregationMode

        target_lang = language or self._default_language
        resolved_speaker = self.resolve_speaker(target_lang, speaker)
        settings_obj = SarvamTTSService.Settings(
            model=self._model,
            voice=resolved_speaker,
            language=_to_pipecat_tts_language(target_lang),
            pace=self._pace,
            pitch=self._pitch,
            loudness=self._loudness,
            enable_preprocessing=True,
            min_buffer_size=self._settings.SARVAM_TTS_MIN_BUFFER_SIZE,
            max_chunk_length=self._settings.SARVAM_TTS_MAX_CHUNK_LENGTH,
        )
        tts_kwargs: dict[str, Any] = {
            "api_key": self._api_key,
            "sample_rate": sample_rate or self._default_sample_rate,
            "settings": settings_obj,
        }
        if self._settings.VOICE_STREAMING_ENABLED:
            # _TTSTextSanitizerAndLanguageRouter already buffers into clean clause/sentence
            # segments; TOKEN mode avoids Pipecat's duplicate SENTENCE aggregator (~200-300ms).
            tts_kwargs["text_aggregation_mode"] = TextAggregationMode.TOKEN
        return SarvamTTSService(**tts_kwargs)

    async def close(self) -> None:
        await self.interrupt()
