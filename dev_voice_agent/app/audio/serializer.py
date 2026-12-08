"""Vobiz WebSocket frame serializer extending pipecat-vobiz with lifecycle & audio taps."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Callable
from typing import Any

from loguru import logger

from app.compat import ensure_pipecat_windows_compat

ensure_pipecat_windows_compat()

from pipecat.frames.frames import AudioRawFrame, Frame, InputAudioRawFrame, InterruptionFrame
from pipecat_vobiz import VobizFrameSerializer as BaseVobizFrameSerializer


class VobizAudioSerializer(BaseVobizFrameSerializer):
    """Extends ``pipecat_vobiz.VobizFrameSerializer`` with stream readiness,
    inbound/outbound audio taps, malformed-frame resilience, and barge-in tracking.
    """

    def __init__(
        self,
        stream_id: str = "",
        call_id: str | None = None,
        auth_id: str | None = None,
        auth_token: str | None = None,
        params: BaseVobizFrameSerializer.InputParams | None = None,
        *,
        on_inbound_audio: Callable[[bytes, int], None] | None = None,
        on_outbound_audio: Callable[[bytes, int], None] | None = None,
        on_stream_started: Callable[[dict[str, Any]], None] | None = None,
        on_stream_stopped: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        super().__init__(
            stream_id=stream_id,
            call_id=call_id,
            auth_id=auth_id,
            auth_token=auth_token,
            params=params,
        )
        self.stream_ready_event = asyncio.Event()
        if stream_id:
            self.stream_ready_event.set()
        self.suppress_interruption = False
        self.agent_speaking_started_at: float = 0.0
        self.inbound_bytes = 0
        self.outbound_bytes = 0
        self.invalid_frames = 0
        self._started_received = False
        self._stopped_received = False
        self._on_inbound_audio = on_inbound_audio
        self._on_outbound_audio = on_outbound_audio
        self._on_stream_started = on_stream_started
        self._on_stream_stopped = on_stream_stopped

    def set_call_identifiers(self, call_id: str, stream_id: str | None = None) -> None:
        self._call_id = call_id
        if stream_id:
            self._stream_id = stream_id
            self.stream_ready_event.set()

    async def serialize(self, frame: Frame) -> str | bytes | None:
        if isinstance(frame, InterruptionFrame):
            if self.suppress_interruption:
                return None
            self.agent_speaking_started_at = 0.0
            return await super().serialize(frame)

        if isinstance(frame, AudioRawFrame):
            if not self._stream_id:
                return None
            if self.agent_speaking_started_at == 0.0:
                self.agent_speaking_started_at = time.monotonic()
            if frame.audio:
                self.outbound_bytes += len(frame.audio)
                if self._on_outbound_audio is not None:
                    self._on_outbound_audio(frame.audio, frame.sample_rate)

        return await super().serialize(frame)

    async def deserialize(self, data: str | bytes) -> Frame | None:
        if isinstance(data, bytes):
            try:
                data = data.decode("utf-8")
            except UnicodeDecodeError:
                self.invalid_frames += 1
                return None

        try:
            msg = json.loads(data)
        except json.JSONDecodeError:
            self.invalid_frames += 1
            logger.warning("Ignoring non-JSON Vobiz WebSocket payload")
            return None

        if not isinstance(msg, dict):
            self.invalid_frames += 1
            return None

        event = msg.get("event")
        if event == "start":
            start_obj = msg.get("start") or {}
            if not isinstance(start_obj, dict):
                self.invalid_frames += 1
                return None
            sid = start_obj.get("streamId") or msg.get("streamId")
            cid = start_obj.get("callId") or msg.get("callId")
            if not sid:
                self.invalid_frames += 1
                logger.warning("Ignoring Vobiz 'start' event missing streamId")
                return None
            if not self._stream_id:
                self._stream_id = str(sid)
            if cid and not self._call_id:
                self._call_id = str(cid)
            self.stream_ready_event.set()
            if not self._started_received:
                self._started_received = True
                if self._on_stream_started is not None:
                    self._on_stream_started(msg)
            return None

        if event == "stop":
            if not self._stopped_received:
                self._stopped_received = True
                if self._on_stream_stopped is not None:
                    self._on_stream_stopped(msg)
            return None

        try:
            frame = await super().deserialize(data)
        except Exception as exc:
            self.invalid_frames += 1
            logger.warning(f"Ignoring malformed Vobiz media/event payload: {exc}")
            return None

        if isinstance(frame, InputAudioRawFrame):
            if not frame.audio:
                self.invalid_frames += 1
                return None
            self.inbound_bytes += len(frame.audio)
            if self._on_inbound_audio is not None:
                self._on_inbound_audio(frame.audio, frame.sample_rate)
        return frame
