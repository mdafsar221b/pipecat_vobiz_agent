"""Sarvam Saaras v4 Speech-to-Text adapter implementing STTProvider."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import time
import wave
from collections.abc import AsyncIterator, Callable
from typing import Any

import httpx
import websockets
from loguru import logger

from app.compat import ensure_pipecat_windows_compat
from app.config import Settings
from app.providers.base import STTProvider, TranscriptResult


DEFAULT_REAL_ESTATE_KEYTERMS: tuple[str, ...] = (
    "Swargaseema",
    "Vibhava",
    "Ameya",
    "Thota Bangla",
    "Shadnagar",
    "Selayerlu",
    "Mission Bhagiradha",
    "Srivibha",
    "MUDA",
    "RERA",
    "ICICI",
    "RRR",
    "NH-44",
    "Pankullu",
    "square yards",
)


def _ensure_wav_bytes(audio_bytes: bytes, sample_rate: int = 16000) -> bytes:
    """Wrap raw 16-bit mono PCM bytes in a WAV container if not already WAV."""
    if len(audio_bytes) >= 12 and audio_bytes[:4] == b"RIFF" and audio_bytes[8:12] == b"WAVE":
        return audio_bytes
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(audio_bytes)
    return buf.getvalue()


def _estimate_pcm_duration_sec(audio_bytes: bytes, sample_rate: int) -> float:
    if not audio_bytes or sample_rate <= 0:
        return 0.0
    payload_len = len(audio_bytes) - 44 if audio_bytes[:4] == b"RIFF" and len(audio_bytes) > 44 else len(audio_bytes)
    return round(max(0.0, payload_len) / float(sample_rate * 2), 3)


def _to_pipecat_language(language_code: str | None) -> Any:
    """Map Sarvam language string to ``pipecat.transcriptions.language.Language`` or None."""
    if not language_code or language_code.strip().lower() in ("", "unknown", "auto"):
        return None
    from pipecat.transcriptions.language import Language

    mapping = {
        "hi": Language.HI_IN,
        "hi-in": Language.HI_IN,
        "te": Language.TE_IN,
        "te-in": Language.TE_IN,
        "en": Language.EN_IN,
        "en-in": Language.EN_IN,
    }
    return mapping.get(language_code.strip().lower())


class SarvamSTTProvider(STTProvider):
    """Sarvam Saaras v4 STT adapter supporting REST, WebSocket streaming, and Pipecat service creation."""

    REST_URL = "https://api.sarvam.ai/speech-to-text"
    WS_URL = "wss://api.sarvam.ai/speech-to-text/ws"

    def __init__(
        self,
        settings: Settings,
        *,
        http_client: httpx.AsyncClient | None = None,
        ws_connect: Callable[..., Any] | None = None,
    ) -> None:
        self._settings = settings
        self._api_key = settings.SARVAM_API_KEY.get_secret_value()
        self._model = settings.SARVAM_STT_MODEL
        self._mode = settings.SARVAM_STT_MODE
        self._default_language = settings.SARVAM_STT_LANGUAGE
        self._external_client = http_client
        self._ws_connect = ws_connect or websockets.connect
        self._active_ws: Any = None

    def _get_client(self) -> tuple[httpx.AsyncClient, bool]:
        if self._external_client is not None:
            return self._external_client, False
        return httpx.AsyncClient(timeout=20.0), True

    async def transcribe(
        self,
        audio_bytes: bytes,
        *,
        sample_rate: int = 16000,
        language: str = "unknown",
    ) -> TranscriptResult:
        """Transcribe an audio buffer using Sarvam's REST ``/speech-to-text`` endpoint."""
        if not audio_bytes:
            return TranscriptResult(text="", language=None, is_final=True, duration_seconds=0.0)

        wav_bytes = _ensure_wav_bytes(audio_bytes, sample_rate=sample_rate)
        lang_code = language or self._default_language or "unknown"
        form_data: dict[str, str] = {
            "model": self._model,
            "mode": self._mode,
            "language_code": lang_code,
        }
        headers = {"api-subscription-key": self._api_key}
        files = {"file": ("audio.wav", wav_bytes, "audio/wav")}

        client, owns_client = self._get_client()
        try:
            resp = await client.post(self.REST_URL, data=form_data, files=files, headers=headers)
            resp.raise_for_status()
            payload = resp.json()
            return TranscriptResult(
                text=str(payload.get("transcript") or "").strip(),
                language=payload.get("language_code") or (None if lang_code == "unknown" else lang_code),
                is_final=True,
                duration_seconds=_estimate_pcm_duration_sec(audio_bytes, sample_rate),
            )
        finally:
            if owns_client:
                await client.aclose()

    async def stream_audio(
        self,
        audio_chunks: AsyncIterator[bytes],
        *,
        sample_rate: int = 16000,
        language: str = "unknown",
    ) -> AsyncIterator[TranscriptResult]:
        """Stream audio chunks over Sarvam STT WebSocket and yield transcription results."""
        lang_code = language or self._default_language or "unknown"
        query = f"model={self._model}&mode={self._mode}&language-code={lang_code}&sample_rate={sample_rate}"
        ws_url = f"{self.WS_URL}?{query}"
        headers = {"api-subscription-key": self._api_key}

        async with self._ws_connect(ws_url, additional_headers=headers) as ws:
            self._active_ws = ws

            async def _sender() -> None:
                async for chunk in audio_chunks:
                    if not chunk:
                        continue
                    msg = {
                        "audio": {
                            "data": base64.b64encode(chunk).decode("utf-8"),
                            "sample_rate": str(sample_rate),
                            "encoding": "audio/wav",
                        }
                    }
                    await ws.send(json.dumps(msg))
                await ws.send(json.dumps({"type": "flush"}))

            sender_task = asyncio.create_task(_sender())
            try:
                async for raw_msg in ws:
                    if not isinstance(raw_msg, str):
                        continue
                    data = json.loads(raw_msg)
                    msg_type = data.get("type")
                    inner = data.get("data") or {}
                    if msg_type == "data":
                        text = str(inner.get("transcript") or "").strip()
                        if text:
                            yield TranscriptResult(
                                text=text,
                                language=inner.get("language_code"),
                                is_final=True,
                            )
                    elif msg_type == "error":
                        logger.error(f"Sarvam STT stream error: {inner}")
                        break
            finally:
                if not sender_task.done():
                    sender_task.cancel()
                await asyncio.gather(sender_task, return_exceptions=True)
                self._active_ws = None

    def build_pipecat_service(
        self,
        *,
        sample_rate: int | None = None,
        vad_signals: bool | None = None,
        keyterms: list[str] | None = None,
        on_vad_speech_end: Callable[[float], None] | None = None,
        on_partial_transcript: Callable[[str], None] | None = None,
        on_final_transcript: Callable[[str, float], None] | None = None,
        on_stt_metrics: Callable[[float, float | None], None] | None = None,
    ) -> Any:
        """Build Pipecat 1.17.0 ``SarvamSTTService`` with tuned VAD, keyterms, and latency taps."""
        ensure_pipecat_windows_compat()
        from pipecat.frames.frames import InterimTranscriptionFrame
        from pipecat.services.sarvam.stt import SarvamSTTService
        from pipecat.utils.time import time_now_iso8601

        use_sarvam_vad = (
            vad_signals
            if vad_signals is not None
            else (self._settings.SARVAM_STT_ENDPOINTING in ("vad", "hybrid"))
        )
        pipecat_lang = _to_pipecat_language(self._default_language)
        settings_kwargs: dict[str, Any] = {
            "model": self._model,
            "language": pipecat_lang,
            "vad_signals": use_sarvam_vad,
        }
        if use_sarvam_vad:
            # Avoid overriding server negative_frames_count without negative_frames_window,
            # which can stall Sarvam END_SPEECH detection on real audio; high_vad_sensitivity
            # cuts vad-to-transcript latency cleanly without hanging END_SPEECH.
            settings_kwargs["high_vad_sensitivity"] = True

        settings_obj = SarvamSTTService.Settings(**settings_kwargs)
        resolved_keyterms = keyterms if keyterms is not None else list(DEFAULT_REAL_ESTATE_KEYTERMS)

        class _RealtimeSarvamSTTService(SarvamSTTService):
            async def _handle_message(self, message: Any) -> None:
                msg_type = getattr(message, "type", None)
                data = getattr(message, "data", None)

                if msg_type == "events" and data is not None:
                    if getattr(data, "signal_type", None) == "END_SPEECH" and on_vad_speech_end is not None:
                        try:
                            on_vad_speech_end(time.perf_counter())
                        except Exception:
                            pass

                if msg_type in ("partial", "interim") and data is not None:
                    partial_txt = str(getattr(data, "transcript", "") or "").strip()
                    if partial_txt:
                        if on_partial_transcript is not None:
                            try:
                                on_partial_transcript(partial_txt)
                            except Exception:
                                pass
                        await self.push_frame(
                            InterimTranscriptionFrame(
                                partial_txt,
                                self._user_id,
                                time_now_iso8601(),
                                pipecat_lang,
                            )
                        )
                    return

                if msg_type == "data" and data is not None:
                    txt = str(getattr(data, "transcript", "") or "").strip()
                    is_final = bool(getattr(data, "is_final", True))
                    if txt and not is_final:
                        if on_partial_transcript is not None:
                            try:
                                on_partial_transcript(txt)
                            except Exception:
                                pass
                        await self.push_frame(
                            InterimTranscriptionFrame(
                                txt,
                                self._user_id,
                                time_now_iso8601(),
                                pipecat_lang,
                            )
                        )
                        return
                    if txt:
                        now_ts = time.perf_counter()
                        if on_stt_metrics is not None:
                            try:
                                metrics_obj = getattr(data, "metrics", None)
                                proc_raw = getattr(metrics_obj, "processing_latency", None)
                                if proc_raw is None and isinstance(metrics_obj, dict):
                                    proc_raw = metrics_obj.get("processing_latency")
                                proc_ms = round(float(proc_raw) * 1000.0, 2) if proc_raw else None
                                on_stt_metrics(now_ts, proc_ms)
                            except Exception:
                                pass
                        if on_final_transcript is not None:
                            try:
                                on_final_transcript(txt, now_ts)
                            except Exception:
                                pass

                await super()._handle_message(message)

        return _RealtimeSarvamSTTService(
            api_key=self._api_key,
            mode=self._mode,
            sample_rate=sample_rate or self._settings.VOBIZ_STREAM_SAMPLE_RATE,
            keyterms=resolved_keyterms,
            settings=settings_obj,
        )

    async def close(self) -> None:
        if self._active_ws is not None:
            try:
                await self._active_ws.close()
            except Exception:
                pass
            self._active_ws = None
