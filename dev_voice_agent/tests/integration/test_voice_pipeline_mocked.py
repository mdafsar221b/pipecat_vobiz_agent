"""End-to-end mocked WebSocket integration tests for VoicePipelineRunner."""

from __future__ import annotations

import asyncio
import base64
import json
from typing import Any

from starlette.websockets import WebSocketState

from app.compat import ensure_pipecat_windows_compat

ensure_pipecat_windows_compat()

from pipecat.frames.frames import (
    Frame,
    InputAudioRawFrame,
    LLMContextFrame,
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
    LLMTextFrame,
    TTSAudioRawFrame,
    TTSSpeakFrame,
    TTSStartedFrame,
    TTSStoppedFrame,
    TranscriptionFrame,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor

from app.config import Settings
from app.pipeline.voice_pipeline import PipelineSessionConfig, VoicePipelineRunner


class FakeFastAPIWebSocket:
    """In-memory mock matching Starlette/FastAPI WebSocket contract used by Pipecat."""

    def __init__(self, inbound_texts: list[str]) -> None:
        self.headers: dict[str, str] = {}
        self.client_state = WebSocketState.CONNECTED
        self.application_state = WebSocketState.CONNECTED
        self._in_queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        for text in inbound_texts:
            self._in_queue.put_nowait({"type": "websocket.receive", "text": text})
        self.sent_texts: list[str] = []
        self.sent_bytes: list[bytes] = []
        self.closed = False

    async def push_disconnect(self) -> None:
        self.client_state = WebSocketState.DISCONNECTED
        await self._in_queue.put({"type": "websocket.disconnect", "code": 1000})

    async def receive(self) -> dict[str, Any]:
        return await self._in_queue.get()

    async def send_text(self, data: str) -> None:
        self.sent_texts.append(data)

    async def send_bytes(self, data: bytes) -> None:
        self.sent_bytes.append(data)

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.closed = True
        self.client_state = WebSocketState.DISCONNECTED


class MockSTTProcessor(FrameProcessor):
    """Emits a TranscriptionFrame once enough inbound audio arrives."""

    def __init__(self) -> None:
        super().__init__()
        self._emitted = False

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if isinstance(frame, InputAudioRawFrame):
            if not self._emitted and frame.audio:
                self._emitted = True
                await self.push_frame(
                    TranscriptionFrame(
                        text="Shadnagar mein plot rate kya hai?",
                        user_id="caller",
                        timestamp="2026-12-03T10:00:00Z",
                    ),
                    direction,
                )
            return
        await self.push_frame(frame, direction)


class MockLLMProcessor(FrameProcessor):
    """Responds to LLMContextFrame with a single Hindi real-estate reply."""

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if isinstance(frame, LLMContextFrame):
            await self.push_frame(LLMFullResponseStartFrame())
            await self.push_frame(LLMTextFrame(text="जी बिल्कुल, मैं अभी चेक करके बताती हूँ।"))
            await self.push_frame(LLMFullResponseEndFrame())
            return
        await self.push_frame(frame, direction)


class MockTTSProcessor(FrameProcessor):
    """Converts LLMTextFrame / TTSSpeakFrame into 24kHz TTSAudioRawFrame chunks."""

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if isinstance(frame, (LLMTextFrame, TTSSpeakFrame)):
            text = frame.text
            if text:
                await self.push_frame(TTSStartedFrame())
                await self.push_frame(
                    TTSAudioRawFrame(audio=b"\x01\x02" * 480, sample_rate=24000, num_channels=1)
                )
                await self.push_frame(TTSStoppedFrame())
            return
        await self.push_frame(frame, direction)


def _dev_settings() -> Settings:
    return Settings(
        _env_file=None,
        VOBIZ_AUTH_ID="MA_TEST",
        VOBIZ_AUTH_TOKEN="mock_token",
        SARVAM_API_KEY="mock_sarvam",
    )


async def test_voice_pipeline_mocked_vobiz_websocket_end_to_end() -> None:
    inbound_audio_bytes = b"\x05\x00" * 320  # 20ms @ 16kHz
    start_msg = json.dumps(
        {
            "event": "start",
            "start": {
                "streamId": "mock-stream-1",
                "callId": "call-mock-1",
                "mediaFormat": {"encoding": "audio/x-l16", "sampleRate": 16000},
            },
        }
    )
    media_msg = json.dumps(
        {
            "event": "media",
            "media": {"payload": base64.b64encode(inbound_audio_bytes).decode()},
        }
    )
    ws = FakeFastAPIWebSocket([start_msg, media_msg])

    inbound_tapped: list[bytes] = []
    outbound_tapped: list[bytes] = []
    turns_observed: list[tuple[str, str]] = []

    runner = VoicePipelineRunner(
        _dev_settings(),
        stt_service=MockSTTProcessor(),
        llm_service=MockLLMProcessor(),
        tts_service=MockTTSProcessor(),
        on_inbound_audio=lambda data, sr: inbound_tapped.append(data),
        on_outbound_audio=lambda data, sr: outbound_tapped.append(data),
        on_turn=lambda role, text: turns_observed.append((role, text)),
    )

    cfg = PipelineSessionConfig(
        call_id="call-mock-1",
        greeting_text="नमस्कार! स्वर्गसीमा प्रॉपर्टीज़ में आपका स्वागत है।",
        system_instruction="You are Ananya.",
        use_vad=False,
        inactivity_timeout_seconds=10.0,
    )

    async def _disconnect_after_playback() -> None:
        # Wait until outbound playAudio frames have been emitted
        for _ in range(60):
            play_count = sum(1 for t in ws.sent_texts if json.loads(t).get("event") == "playAudio")
            if play_count >= 2:
                break
            await asyncio.sleep(0.05)
        await ws.push_disconnect()

    disc_task = asyncio.create_task(_disconnect_after_playback())
    session_result = await runner.run(ws, cfg)
    await disc_task

    assert session_result.call_id == "call-mock-1"
    assert session_result.stream_id == "mock-stream-1"
    assert session_result.inbound_audio_bytes == len(inbound_audio_bytes)
    assert session_result.outbound_audio_bytes > 0
    assert len(inbound_tapped) == 1
    assert len(outbound_tapped) >= 1
    assert session_result.errors == []

    # Verify Vobiz playAudio (and any clearAudio barge-in) frames sent back on WebSocket
    events = [json.loads(t) for t in ws.sent_texts]
    play_events = [ev for ev in events if ev["event"] == "playAudio"]
    assert len(play_events) >= 1
    assert all(ev["event"] in ("playAudio", "clearAudio") for ev in events)
    assert all(ev["streamId"] == "mock-stream-1" for ev in events)

    # Verify caller turn was captured through the pipeline
    assert any(role == "caller" and "Shadnagar" in txt for role, txt in turns_observed)


async def test_voice_pipeline_max_duration_shutdown() -> None:
    start_msg = json.dumps(
        {
            "event": "start",
            "start": {
                "streamId": "mock-stream-timeout",
                "callId": "call-mock-timeout",
                "mediaFormat": {"encoding": "audio/x-l16", "sampleRate": 16000},
            },
        }
    )
    ws = FakeFastAPIWebSocket([start_msg])
    runner = VoicePipelineRunner(
        _dev_settings(),
        stt_service=MockSTTProcessor(),
        llm_service=MockLLMProcessor(),
        tts_service=MockTTSProcessor(),
    )
    cfg = PipelineSessionConfig(
        call_id="call-mock-timeout",
        use_vad=False,
        max_duration_seconds=1,
        inactivity_timeout_seconds=10.0,
    )
    session_result = await runner.run(ws, cfg)
    assert session_result.ended_reason == "max_duration_reached"
    assert session_result.errors == []
