"""Edge-case & error-recovery unit tests for VobizAudioSerializer and CallSessionManager."""

from __future__ import annotations

import base64
import json

from pipecat.frames.frames import AudioRawFrame
from pipecat_vobiz import VobizFrameSerializer

from app.audio.serializer import VobizAudioSerializer
from app.config import Settings
from app.session_manager import CallSessionManager


def _settings() -> Settings:
    return Settings(_env_file=None)


async def test_serializer_duplicate_start_stop_missing_stream_id_and_bad_base64() -> None:
    starts: list[dict] = []
    stops: list[dict] = []
    serializer = VobizAudioSerializer(
        stream_id="",
        call_id="call-edge-1",
        params=VobizFrameSerializer.InputParams(
            encoding="audio/x-l16",
            vobiz_sample_rate=16000,
            output_encoding="audio/x-l16",
            output_sample_rate=16000,
            auto_hang_up=False,
        ),
        on_stream_started=lambda m: starts.append(m),
        on_stream_stopped=lambda m: stops.append(m),
    )

    # Audio frame before streamId is set -> suppressed safely (None)
    assert await serializer.serialize(AudioRawFrame(audio=b"\x01\x02" * 10, sample_rate=16000, num_channels=1)) is None

    # Start event missing streamId -> ignored safely and counted
    assert await serializer.deserialize(json.dumps({"event": "start", "start": {}})) is None
    assert not serializer.stream_ready_event.is_set()
    assert serializer.invalid_frames == 1

    # Valid start + duplicate start -> on_stream_started fires once
    valid_start = json.dumps(
        {
            "event": "start",
            "start": {"streamId": "sid-1", "callId": "call-edge-1", "mediaFormat": {"encoding": "audio/x-l16", "sampleRate": 16000}},
        }
    )
    await serializer.deserialize(valid_start)
    await serializer.deserialize(valid_start)
    assert len(starts) == 1

    # Invalid base64 & empty payload in media -> counted as invalid, never crashes
    assert await serializer.deserialize(json.dumps({"event": "media", "media": {"payload": "!!!bad_base64!!!"}})) is None
    assert await serializer.deserialize(json.dumps({"event": "media", "media": {"payload": ""}})) is None
    assert await serializer.deserialize(b"\xff\xfe\xfd") is None
    assert serializer.invalid_frames >= 3

    # Duplicate stop -> on_stream_stopped fires once
    await serializer.deserialize(json.dumps({"event": "stop"}))
    await serializer.deserialize(json.dumps({"event": "stop"}))
    assert len(stops) == 1


async def test_session_manager_isolation_and_shutdown() -> None:
    mgr = CallSessionManager(_settings())
    s1 = mgr.create_session("call-a", caller_phone="+919876543210")
    s2 = mgr.create_session("call-b", caller_phone="+919876543211")

    s1.conversation_manager.ingest_caller_utterance("Shadnagar mein plot chahiye")
    s2.conversation_manager.ingest_caller_utterance("Please speak in English, Maheshwaram villa")

    assert s1.state.location == "Shadnagar"
    assert s2.state.location == "Maheshwaram"
    assert s1.state.preferred_language == "hi"
    assert s2.state.preferred_language == "en"
    assert mgr.active_count() == 2

    await mgr.shutdown_all()
    assert mgr.active_count() == 0
    assert s1.stop_event.is_set()
    assert s2.stop_event.is_set()


def test_windows_jiter_fallback_from_json_and_partial_mode() -> None:
    from app.compat import build_jiter_fallback_module

    jiter_mod = build_jiter_fallback_module()
    assert jiter_mod.from_json(b'{"location": "Shadnagar", "budget": 2500000}') == {
        "location": "Shadnagar",
        "budget": 2500000,
    }
    assert jiter_mod.from_json(b'{"location": "Shadn', partial_mode=True) == {"location": "Shadn"}
    lf = jiter_mod.LosslessFloat(b"12.34")
    assert float(lf) == 12.34
    assert jiter_mod.cache_usage() == 0
    jiter_mod.cache_clear()
