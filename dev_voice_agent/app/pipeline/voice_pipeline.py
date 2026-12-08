"""Isolated Pipecat real-time voice pipeline for Vobiz bidirectional audio streaming."""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from loguru import logger
from pydantic import BaseModel, Field

from app.compat import ensure_pipecat_windows_compat

ensure_pipecat_windows_compat()

from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.audio.vad.vad_analyzer import VADParams
from pipecat.frames.frames import (
    CancelFrame,
    EndFrame,
    ErrorFrame,
    Frame,
    InterruptionFrame,
    LLMFullResponseEndFrame,
    LLMTextFrame,
    TTSSpeakFrame,
    TTSStartedFrame,
    TTSStoppedFrame,
    TTSUpdateSettingsFrame,
    TextFrame,
)
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineParams, PipelineWorker
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import (
    AssistantTurnStoppedMessage,
    LLMContextAggregatorPair,
    UserTurnMessageAddedMessage,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.transports.websocket.fastapi import (
    FastAPIWebsocketParams,
    FastAPIWebsocketTransport,
)
from pipecat.workers.runner import WorkerRunner
from pipecat_vobiz import VobizFrameSerializer as BaseVobizFrameSerializer

from app.audio.serializer import VobizAudioSerializer
from app.config import Settings
from app.providers.factory import build_provider_registry


class PipelineSessionConfig(BaseModel):
    """Per-call configuration passed to ``VoicePipelineRunner``."""

    call_id: str
    stream_id: str = ""
    encoding: str = "audio/x-l16"
    in_sample_rate: int = 16000
    out_sample_rate: int = 16000
    tts_sample_rate: int = 24000
    initial_tts_language: str = "te-IN"
    greeting_text: str = ""
    system_instruction: str = ""
    max_duration_seconds: int = Field(default=900, ge=1, le=3600)
    inactivity_timeout_seconds: float = Field(default=15.0, ge=0.5, le=300.0)
    use_vad: bool = True
    auto_hang_up: bool = False
    end_on_error: bool = True
    fallback_error_text: str = ""


@dataclass
class PipelineSessionResult:
    """Structured telemetry summary emitted when a voice pipeline session ends."""

    call_id: str
    stream_id: str = ""
    inbound_audio_bytes: int = 0
    outbound_audio_bytes: int = 0
    invalid_frames: int = 0
    turns: list[dict[str, str]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    ended_reason: str = "completed"
    duration_seconds: float = 0.0


class _TTSTextSanitizerAndLanguageRouter(FrameProcessor):
    """Sanitizes LLM text chunks, buffers sentence/clause phrases, and routes TTS voice per script."""

    _SPOKEN_CHAR_RE = re.compile(r"[A-Za-z0-9\u0900-\u097F\u0C00-\u0C7F]")
    _TELUGU_RE = re.compile(r"[\u0C00-\u0C7F]")
    _DEVANAGARI_RE = re.compile(r"[\u0900-\u097F]")
    _LATIN_RE = re.compile(r"[A-Za-z]")
    _SENTENCE_BREAK_RE = re.compile(r"([.?!।\n]+)")
    _CLAUSE_BREAK_RE = re.compile(r"([,;:])")

    def __init__(
        self,
        settings: Settings,
        *,
        initial_language: str = "te-IN",
        tts_language_provider: Callable[[], str] | None = None,
        enable_sentence_buffer: bool = False,
        latency_tracker: Any | None = None,
    ) -> None:
        super().__init__()
        self._settings = settings
        self._active_tts_lang = initial_language
        self._tts_language_provider = tts_language_provider
        self._enable_sentence_buffer = enable_sentence_buffer
        self._latency_tracker = latency_tracker
        self._buf: str = ""

    def _resolve_chunk_language(self, text: str) -> str:
        if self._TELUGU_RE.search(text):
            return "te-IN"
        if self._DEVANAGARI_RE.search(text):
            return "hi-IN"
        if self._LATIN_RE.search(text):
            return "en-IN"
        if self._tts_language_provider is not None:
            return self._tts_language_provider() or self._active_tts_lang
        return self._active_tts_lang

    async def _emit_phrase(self, text: str, frame_cls: type, direction: FrameDirection) -> None:
        cleaned = re.sub(r"[*_`#]+", "", text or "").strip()
        if not cleaned or not self._SPOKEN_CHAR_RE.search(cleaned):
            return

        if self._latency_tracker is not None:
            try:
                self._latency_tracker.mark_first_sentence_ready()
            except Exception:
                pass

        desired_lang = self._resolve_chunk_language(cleaned)
        if desired_lang and desired_lang != self._active_tts_lang:
            from app.providers.sarvam_tts import _to_pipecat_tts_language

            self._active_tts_lang = desired_lang
            voice = self._settings.get_tts_speaker(desired_lang)
            cfg_update: dict[str, Any] = {"language": _to_pipecat_tts_language(desired_lang)}
            if voice:
                cfg_update["voice"] = voice
            await self.push_frame(TTSUpdateSettingsFrame(settings=cfg_update), direction)
            logger.info(f"Switched live TTS language to {desired_lang} (voice={voice})")

        await self.push_frame(frame_cls(cleaned), direction)

    def _pop_ready_phrases(self) -> list[str]:
        ready: list[str] = []
        while self._buf:
            m_sent = self._SENTENCE_BREAK_RE.search(self._buf)
            if m_sent:
                end_idx = m_sent.end()
                chunk = self._buf[:end_idx].strip()
                self._buf = self._buf[end_idx:].lstrip()
                if chunk:
                    ready.append(chunk)
                continue

            # Clause flush once we have at least ~14 chars so first phrase reaches TTS immediately
            flushed_clause = False
            for m_clause in self._CLAUSE_BREAK_RE.finditer(self._buf):
                if m_clause.end() >= 14:
                    end_idx = m_clause.end()
                    chunk = self._buf[:end_idx].strip()
                    self._buf = self._buf[end_idx:].lstrip()
                    if chunk:
                        ready.append(chunk)
                    flushed_clause = True
                    break
            if flushed_clause:
                continue
            break
        return ready

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)

        if isinstance(frame, (CancelFrame, InterruptionFrame)):
            self._buf = ""
            if self._latency_tracker is not None:
                try:
                    self._latency_tracker.mark_interrupted()
                except Exception:
                    pass
            await self.push_frame(frame, direction)
            return

        if direction == FrameDirection.DOWNSTREAM and isinstance(frame, (TextFrame, LLMTextFrame, TTSSpeakFrame)):
            if self._latency_tracker is not None and not isinstance(frame, TTSSpeakFrame) and (frame.text or "").strip():
                try:
                    self._latency_tracker.mark_llm_first_token()
                except Exception:
                    pass

            if not self._enable_sentence_buffer or isinstance(frame, TTSSpeakFrame):
                if self._buf:
                    leftover = self._buf
                    self._buf = ""
                    await self._emit_phrase(leftover, LLMTextFrame, direction)
                await self._emit_phrase(frame.text or "", type(frame), direction)
                return

            self._buf += frame.text or ""
            for phrase in self._pop_ready_phrases():
                await self._emit_phrase(phrase, LLMTextFrame, direction)
            return

        if direction == FrameDirection.DOWNSTREAM and isinstance(frame, (LLMFullResponseEndFrame, EndFrame)):
            if self._buf:
                leftover = self._buf
                self._buf = ""
                await self._emit_phrase(leftover, LLMTextFrame, direction)

        await self.push_frame(frame, direction)


class _TTSMetricsTap(FrameProcessor):
    """Records exact TTS first-audio and turn-completion timestamps."""

    def __init__(self, latency_tracker: Any | None = None) -> None:
        super().__init__()
        self._latency_tracker = latency_tracker

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if self._latency_tracker is not None:
            if isinstance(frame, TTSStartedFrame):
                try:
                    self._latency_tracker.mark_tts_first_audio()
                except Exception:
                    pass
            elif isinstance(frame, TTSStoppedFrame):
                try:
                    self._latency_tracker.mark_turn_complete()
                except Exception:
                    pass
        await self.push_frame(frame, direction)


class VoicePipelineRunner:
    """Builds and runs an isolated Pipecat pipeline over Vobiz WebSocket transport."""

    def __init__(
        self,
        settings: Settings,
        *,
        stt_service: FrameProcessor | None = None,
        llm_service: FrameProcessor | None = None,
        tts_service: FrameProcessor | None = None,
        vad_analyzer: Any | None = None,
        on_inbound_audio: Callable[[bytes, int], None] | None = None,
        on_outbound_audio: Callable[[bytes, int], None] | None = None,
        on_turn: Callable[[str, str], None] | None = None,
        on_error: Callable[[str], None] | None = None,
        state_guidance_provider: Callable[[], str] | None = None,
        tts_language_provider: Callable[[], str] | None = None,
        on_user_turn_async: Callable[[str], Awaitable[str | None]] | None = None,
        on_vad_speech_end: Callable[[float], None] | None = None,
        on_partial_transcript: Callable[[str], None] | None = None,
        on_final_transcript: Callable[[str, float], None] | None = None,
        on_stt_metrics: Callable[[float, float | None], None] | None = None,
        latency_tracker: Any | None = None,
        on_worker_ready: Callable[[Callable[[str], Awaitable[None]]], None] | None = None,
    ) -> None:
        self._settings = settings
        self._stt_service = stt_service
        self._llm_service = llm_service
        self._tts_service = tts_service
        self._vad_analyzer = vad_analyzer
        self._on_inbound_audio = on_inbound_audio
        self._on_outbound_audio = on_outbound_audio
        self._on_turn = on_turn
        self._on_error = on_error
        self._state_guidance_provider = state_guidance_provider
        self._tts_language_provider = tts_language_provider
        self._on_user_turn_async = on_user_turn_async
        self._on_vad_speech_end = on_vad_speech_end
        self._on_partial_transcript = on_partial_transcript
        self._on_final_transcript = on_final_transcript
        self._on_stt_metrics = on_stt_metrics
        self._latency_tracker = latency_tracker
        self._on_worker_ready = on_worker_ready

    def _resolve_processors(
        self,
        session_cfg: PipelineSessionConfig,
    ) -> tuple[FrameProcessor, FrameProcessor, FrameProcessor]:
        if self._stt_service and self._llm_service and self._tts_service:
            return self._stt_service, self._llm_service, self._tts_service

        registry = build_provider_registry(self._settings)
        stt = self._stt_service or registry.stt.build_pipecat_service(  # type: ignore[attr-defined]
            sample_rate=session_cfg.in_sample_rate,
            on_vad_speech_end=self._on_vad_speech_end,
            on_partial_transcript=self._on_partial_transcript,
            on_final_transcript=self._on_final_transcript,
            on_stt_metrics=self._on_stt_metrics,
        )
        llm = self._llm_service or registry.llm.build_pipecat_service(  # type: ignore[attr-defined]
            system_instruction=session_cfg.system_instruction or None,
        )
        tts = self._tts_service or registry.tts.build_pipecat_service(  # type: ignore[attr-defined]
            language=session_cfg.initial_tts_language,
            sample_rate=session_cfg.tts_sample_rate,
        )
        return stt, llm, tts

    def _build_vad(self, session_cfg: PipelineSessionConfig) -> Any | None:
        if not session_cfg.use_vad:
            return None
        if self._vad_analyzer is not None:
            return self._vad_analyzer
        # Use single authoritative turn strategy: skip Silero when Sarvam server VAD is active
        if self._settings.SARVAM_STT_ENDPOINTING == "vad":
            return None
        vad = SileroVADAnalyzer(
            sample_rate=session_cfg.in_sample_rate,
            params=VADParams(stop_secs=max(0.2, self._settings.SARVAM_STT_SILENCE_DURATION_MS / 1000.0)),
        )
        return vad

    async def run(
        self,
        websocket: Any,
        session_cfg: PipelineSessionConfig,
        *,
        stop_event: asyncio.Event | None = None,
        tools_schema: Any | None = None,
    ) -> PipelineSessionResult:
        """Execute the real-time Pipecat voice pipeline for a single call WebSocket."""
        started_at = time.monotonic()
        result = PipelineSessionResult(
            call_id=session_cfg.call_id,
            stream_id=session_cfg.stream_id,
        )

        auth_id = self._settings.VOBIZ_AUTH_ID if session_cfg.auto_hang_up else None
        auth_token = (
            self._settings.VOBIZ_AUTH_TOKEN.get_secret_value()
            if session_cfg.auto_hang_up
            else None
        )

        serializer_params = BaseVobizFrameSerializer.InputParams(
            encoding=session_cfg.encoding,  # type: ignore[arg-type]
            vobiz_sample_rate=session_cfg.in_sample_rate,
            output_encoding=session_cfg.encoding,
            output_sample_rate=session_cfg.out_sample_rate,
            auto_hang_up=session_cfg.auto_hang_up,
        )

        def _on_stream_started(msg: dict[str, Any]) -> None:
            sid = (msg.get("start") or {}).get("streamId") or msg.get("streamId")
            if sid:
                result.stream_id = str(sid)

        def _wrapped_outbound(pcm: bytes, sr: int) -> None:
            if self._latency_tracker is not None:
                try:
                    self._latency_tracker.mark_first_audio_delivered()
                except Exception:
                    pass
            if self._on_outbound_audio is not None:
                self._on_outbound_audio(pcm, sr)

        serializer = VobizAudioSerializer(
            stream_id=session_cfg.stream_id,
            call_id=session_cfg.call_id,
            auth_id=auth_id,
            auth_token=auth_token,
            params=serializer_params,
            on_inbound_audio=self._on_inbound_audio,
            on_outbound_audio=_wrapped_outbound,
            on_stream_started=_on_stream_started,
        )

        vad = self._build_vad(session_cfg)
        transport = FastAPIWebsocketTransport(
            websocket=websocket,
            params=FastAPIWebsocketParams(
                audio_in_enabled=True,
                audio_out_enabled=True,
                add_wav_header=False,
                audio_in_sample_rate=session_cfg.in_sample_rate,
                audio_out_sample_rate=session_cfg.out_sample_rate,
                vad_analyzer=vad,
                serializer=serializer,
                allowed_origins=[],
            ),
        )

        stt_proc, llm_proc, tts_proc = self._resolve_processors(session_cfg)

        initial_messages: list[dict[str, Any]] = []
        if self._llm_service is not None and session_cfg.system_instruction:
            initial_messages.append({"role": "system", "content": session_cfg.system_instruction})
        if tools_schema is not None:
            context = LLMContext(messages=initial_messages, tools=tools_schema)
        else:
            context = LLMContext(messages=initial_messages)
        user_aggregator, assistant_aggregator = LLMContextAggregatorPair(context)

        tts_router = (
            _TTSTextSanitizerAndLanguageRouter(
                self._settings,
                initial_language=session_cfg.initial_tts_language,
                tts_language_provider=self._tts_language_provider,
                enable_sentence_buffer=self._settings.VOICE_STREAMING_ENABLED,
                latency_tracker=self._latency_tracker,
            )
            if self._tts_service is None
            else None
        )
        tts_tap = _TTSMetricsTap(self._latency_tracker) if self._latency_tracker is not None else None

        pipeline_processors: list[FrameProcessor] = [
            transport.input(),
            stt_proc,
            user_aggregator,
            llm_proc,
        ]
        if tts_router is not None:
            pipeline_processors.append(tts_router)
        pipeline_processors.append(tts_proc)
        if tts_tap is not None:
            pipeline_processors.append(tts_tap)
        pipeline_processors.extend(
            [
                transport.output(),
                assistant_aggregator,
            ]
        )
        pipeline = Pipeline(pipeline_processors)

        worker = PipelineWorker(
            pipeline,
            params=PipelineParams(
                audio_in_sample_rate=session_cfg.in_sample_rate,
                audio_out_sample_rate=session_cfg.out_sample_rate,
                enable_metrics=True,
                enable_usage_metrics=True,
            ),
            idle_timeout_secs=session_cfg.inactivity_timeout_seconds,
            cancel_on_idle_timeout=True,
        )

        if self._on_worker_ready is not None:
            async def _send_ack_phrase(phrase: str) -> None:
                if phrase.strip():
                    await worker.queue_frame(TTSSpeakFrame(text=phrase.strip()))

            self._on_worker_ready(_send_ack_phrase)

        max_duration_task: asyncio.Task[None] | None = None
        stop_watch_task: asyncio.Task[None] | None = None

        async def _enforce_max_duration() -> None:
            try:
                await asyncio.sleep(session_cfg.max_duration_seconds)
                result.ended_reason = "max_duration_reached"
                logger.info(f"Call {session_cfg.call_id} reached max duration ({session_cfg.max_duration_seconds}s)")
                await worker.queue_frame(EndFrame())
            except asyncio.CancelledError:
                return

        async def _watch_external_stop() -> None:
            if stop_event is None:
                return
            try:
                await stop_event.wait()
                if result.ended_reason == "completed":
                    result.ended_reason = "terminated"
                await worker.queue_frame(EndFrame())
            except asyncio.CancelledError:
                return

        @user_aggregator.event_handler("on_user_turn_message_added")
        async def _on_user_turn(aggregator: Any, message: UserTurnMessageAddedMessage) -> None:
            text = (message.content or "").strip() if isinstance(message.content, str) else ""
            if text:
                if self._latency_tracker is not None:
                    try:
                        self._latency_tracker.begin_turn()
                    except Exception:
                        pass
                result.turns.append({"role": "caller", "text": text})
                if self._on_turn is not None:
                    self._on_turn("caller", text)

                guidance_block: str | None = None
                if self._on_user_turn_async is not None:
                    try:
                        guidance_block = await self._on_user_turn_async(text)
                    except Exception as exc:
                        logger.debug(f"Async turn hook skipped: {exc}")
                elif self._state_guidance_provider is not None:
                    try:
                        guidance_block = self._state_guidance_provider()
                    except Exception as exc:
                        logger.debug(f"Live state guidance injection skipped: {exc}")

                if guidance_block:
                    if self._llm_service is None:
                        # Keep static system_instruction untouched so Gemini prefix cache hits every turn
                        if context.messages and isinstance(context.messages[-1], dict):
                            context.messages[-1]["content"] = f"{text}\n\n{guidance_block}"
                    elif context.messages and isinstance(context.messages[0], dict) and context.messages[0].get("role") == "system":
                        context.messages[0]["content"] = f"{session_cfg.system_instruction}{guidance_block}"

                if self._latency_tracker is not None:
                    try:
                        self._latency_tracker.mark_llm_start()
                    except Exception:
                        pass

        @assistant_aggregator.event_handler("on_assistant_turn_stopped")
        async def _on_assistant_turn(aggregator: Any, message: AssistantTurnStoppedMessage) -> None:
            text = (message.content or "").strip() if isinstance(message.content, str) else ""
            if text:
                result.turns.append({"role": "agent", "text": text})
                if self._on_turn is not None:
                    self._on_turn("agent", text)

        @transport.event_handler("on_client_connected")
        async def _on_client_connected(transport_inst: Any, client: Any) -> None:
            nonlocal max_duration_task, stop_watch_task
            if max_duration_task is None:
                max_duration_task = asyncio.create_task(_enforce_max_duration())
            if stop_event is not None and stop_watch_task is None:
                stop_watch_task = asyncio.create_task(_watch_external_stop())
            if session_cfg.greeting_text.strip():
                greet = session_cfg.greeting_text.strip()
                try:
                    await asyncio.wait_for(serializer.stream_ready_event.wait(), timeout=2.0)
                except asyncio.TimeoutError:
                    pass
                # Record the opening Telugu greeting in context & transcript before speaking
                context.messages.append({"role": "assistant", "content": greet})
                result.turns.append({"role": "agent", "text": greet})
                if self._on_turn is not None:
                    self._on_turn("agent", greet)
                await worker.queue_frame(TTSSpeakFrame(text=greet))

        @transport.event_handler("on_client_disconnected")
        async def _on_client_disconnected(transport_inst: Any, client: Any) -> None:
            if result.ended_reason == "completed":
                result.ended_reason = "client_disconnected"
            await worker.queue_frame(EndFrame())

        @worker.event_handler("on_idle_timeout")
        async def _on_idle_timeout(w: Any) -> None:
            result.ended_reason = "inactivity_timeout"

        @worker.event_handler("on_pipeline_error")
        async def _on_pipeline_error(w: Any, frame: ErrorFrame) -> None:
            err_text = str(getattr(frame, "error", frame))
            is_fatal = bool(getattr(frame, "fatal", True))
            result.errors.append(err_text)
            if self._on_error is not None:
                self._on_error(err_text)
            if session_cfg.end_on_error and is_fatal:
                result.ended_reason = "provider_error"
                if session_cfg.fallback_error_text.strip() and "tts" not in err_text.lower():
                    try:
                        await worker.queue_frame(TTSSpeakFrame(text=session_cfg.fallback_error_text.strip()))
                    except Exception:
                        pass
                await worker.queue_frame(EndFrame())

        runner = WorkerRunner(handle_sigint=False)
        try:
            await runner.add_workers(worker)
            await runner.run()
        except asyncio.CancelledError:
            if result.ended_reason == "completed":
                result.ended_reason = "cancelled"
        except Exception as exc:
            result.ended_reason = "error"
            result.errors.append(str(exc))
            logger.error(f"Pipeline execution error for call {session_cfg.call_id}: {exc}")
        finally:
            if max_duration_task is not None and not max_duration_task.done():
                max_duration_task.cancel()
                await asyncio.gather(max_duration_task, return_exceptions=True)
            if stop_watch_task is not None and not stop_watch_task.done():
                stop_watch_task.cancel()
                await asyncio.gather(stop_watch_task, return_exceptions=True)
            result.inbound_audio_bytes = serializer.inbound_bytes
            result.outbound_audio_bytes = serializer.outbound_bytes
            result.invalid_frames = serializer.invalid_frames
            result.duration_seconds = round(time.monotonic() - started_at, 3)

        return result
