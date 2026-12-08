"""Unit tests for VobizAudioSerializer frame conversion, taps, and barge-in."""

from __future__ import annotations

import base64
import json
from types import SimpleNamespace

from pipecat.frames.frames import AudioRawFrame, InputAudioRawFrame, InterruptionFrame
from pipecat.processors.frame_processor import FrameProcessorSetup
from pipecat_vobiz import VobizFrameSerializer

from app.audio.converter import pcm16_to_ulaw
from app.audio.serializer import VobizAudioSerializer


async def test_vobiz_serializer_l16_roundtrip_and_taps() -> None:
    inbound_taps: list[tuple[bytes, int]] = []
    outbound_taps: list[tuple[bytes, int]] = []
    started_events: list[dict] = []
    stopped_events: list[dict] = []

    serializer = VobizAudioSerializer(
        stream_id="",
        call_id="call-1",
        params=VobizFrameSerializer.InputParams(
            encoding="audio/x-l16",
            vobiz_sample_rate=16000,
            output_encoding="audio/x-l16",
            output_sample_rate=16000,
            auto_hang_up=False,
        ),
        on_inbound_audio=lambda data, sr: inbound_taps.append((data, sr)),
        on_outbound_audio=lambda data, sr: outbound_taps.append((data, sr)),
        on_stream_started=lambda msg: started_events.append(msg),
        on_stream_stopped=lambda msg: stopped_events.append(msg),
    )
    await serializer.setup(SimpleNamespace(audio_in_sample_rate=16000, audio_out_sample_rate=16000))

    assert not serializer.stream_ready_event.is_set()
    await serializer.deserialize(
        json.dumps(
            {
                "event": "start",
                "start": {
                    "streamId": "stream-abc",
                    "callId": "call-1",
                    "mediaFormat": {"encoding": "audio/x-l16", "sampleRate": 16000},
                },
            }
        )
    )
    assert serializer.stream_ready_event.is_set()
    assert len(started_events) == 1

    pcm_in = b"\x10\x00" * 320
    frame = await serializer.deserialize(
        json.dumps({"event": "media", "media": {"payload": base64.b64encode(pcm_in).decode()}})
    )
    assert isinstance(frame, InputAudioRawFrame)
    assert frame.audio == pcm_in
    assert serializer.inbound_bytes == len(pcm_in)
    assert len(inbound_taps) == 1

    # Outgoing 24kHz TTS audio -> 16kHz Vobiz playAudio
    tts_24k = b"\x20\x00" * 480
    out_raw = await serializer.serialize(AudioRawFrame(audio=tts_24k, sample_rate=24000, num_channels=1))
    assert isinstance(out_raw, str)
    out_msg = json.loads(out_raw)
    assert out_msg["event"] == "playAudio"
    assert out_msg["streamId"] == "stream-abc"
    assert out_msg["media"]["sampleRate"] == 16000
    assert len(base64.b64decode(out_msg["media"]["payload"])) == 640  # 480 * (16/24) * 2 bytes
    assert len(outbound_taps) == 1

    # Interruption suppression vs active clearAudio
    serializer.suppress_interruption = True
    assert await serializer.serialize(InterruptionFrame()) is None
    serializer.suppress_interruption = False
    clr_raw = await serializer.serialize(InterruptionFrame())
    assert json.loads(clr_raw) == {"event": "clearAudio", "streamId": "stream-abc"}

    # Malformed frame resilience
    assert await serializer.deserialize("{bad-json") is None
    assert serializer.invalid_frames == 1

    await serializer.deserialize(json.dumps({"event": "stop"}))
    assert len(stopped_events) == 1


async def test_vobiz_serializer_mulaw_8k_roundtrip() -> None:
    serializer = VobizAudioSerializer(
        stream_id="stream-mulaw",
        call_id="call-2",
        params=VobizFrameSerializer.InputParams(
            encoding="audio/x-mulaw",
            vobiz_sample_rate=8000,
            output_encoding="audio/x-mulaw",
            output_sample_rate=8000,
            auto_hang_up=False,
        ),
    )
    await serializer.setup(SimpleNamespace(audio_in_sample_rate=16000, audio_out_sample_rate=16000))

    ulaw_in = pcm16_to_ulaw(b"\x00\x00" * 160)
    frame = await serializer.deserialize(
        json.dumps({"event": "media", "media": {"payload": base64.b64encode(ulaw_in).decode()}})
    )
    assert isinstance(frame, InputAudioRawFrame)
    assert frame.sample_rate == 16000
    assert len(frame.audio) == 640  # 160 samples @ 8k -> 320 samples @ 16k -> 640 bytes
