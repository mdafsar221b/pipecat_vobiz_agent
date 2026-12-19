import asyncio
import json
import time
from typing import Callable, Optional
from loguru import logger
import sys
from pathlib import Path
BACKEND_DIR = Path(__file__).resolve().parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))
import diagnostics

from pipecat.frames.frames import AudioRawFrame, Frame, InputAudioRawFrame, InterruptionFrame
from pipecat.serializers.vobiz import (
    VobizFrameSerializer as BaseVobizFrameSerializer,
    parse_vobiz_start,
)

# Serializer extending official pipecat-vobiz with diagnostic milestone tracing
class VobizFrameSerializer(BaseVobizFrameSerializer):
    def __init__(
        self,
        stream_id: str = "",
        call_id: Optional[str] = None,
        auth_id: Optional[str] = None,
        auth_token: Optional[str] = None,
        params: Optional[BaseVobizFrameSerializer.InputParams] = None,
    ):
        super().__init__(
            stream_id=stream_id,
            call_id=call_id,
            auth_id=auth_id,
            auth_token=auth_token,
            params=params,
        )
        self.stream_ready_event = asyncio.Event()
        self.is_greeting_playing = False
        self.greeting_inbound_buffer = bytearray()
        self.on_inbound_audio: Optional[Callable[[bytes], None]] = None
        self.agent_speaking_started_at: float = 0.0
        self.bargein_confirmed: bool = False

    # Set call identifiers dynamically
    def set_call_identifiers(self, call_uuid: str, stream_id: Optional[str] = None) -> None:
        self._call_id = call_uuid
        if stream_id:
            self._stream_id = stream_id

    # Serialize frames to Vobiz JSON with echo suppression and audio tracking
    async def serialize(self, frame: Frame) -> str | bytes | None:
        if isinstance(frame, InterruptionFrame):
            if self.is_greeting_playing:
                return None
            if (
                not self.bargein_confirmed
                and self.agent_speaking_started_at > 0
                and (time.time() - self.agent_speaking_started_at < 1.5)
            ):
                return None
            self.agent_speaking_started_at = 0.0
            self.bargein_confirmed = False
            return await super().serialize(frame)
        if isinstance(frame, AudioRawFrame):
            if self.agent_speaking_started_at == 0.0:
                self.agent_speaking_started_at = time.time()
            data = frame.audio
            if data and self._call_id:
                diagnostics.get_tracer(self._call_id).record_audio_out(
                    len(data), sample_rate=self._vobiz_sample_rate
                )
        return await super().serialize(frame)

    # Deserialize Vobiz JSON into Pipecat frames with inbound audio diagnostic tracking
    async def deserialize(self, data: str | bytes) -> Frame | None:
        if isinstance(data, str) and ("start" in data):
            try:
                msg = json.loads(data)
                if msg.get("event") == "start":
                    start_data = msg.get("start") or {}
                    st_id = msg.get("streamId") or start_data.get("streamId")
                    if st_id:
                        self._stream_id = st_id
                    self.stream_ready_event.set()
                    if self._call_id:
                        diagnostics.get_tracer(self._call_id).record_event(
                            "vobiz_stream_connected",
                            {
                                "stream_id": self._stream_id,
                                "encoding": self._encoding,
                                "sample_rate": self._vobiz_sample_rate,
                            },
                        )
            except Exception:
                pass

        frame = await super().deserialize(data)
        if isinstance(frame, InputAudioRawFrame):
            if frame.audio and self._call_id:
                diagnostics.get_tracer(self._call_id).record_audio_in(len(frame.audio))
            if self.is_greeting_playing and frame.audio:
                self.greeting_inbound_buffer.extend(frame.audio)
                max_bytes = 16000 * 2 * 2
                if len(self.greeting_inbound_buffer) > max_bytes:
                    self.greeting_inbound_buffer = self.greeting_inbound_buffer[-max_bytes:]
            elif self.on_inbound_audio and frame.audio:
                self.on_inbound_audio(frame.audio)
        return frame
