"""Unit tests for μ-law/PCM16 conversion, resampling, WAV wrapping, and silence detection."""

from __future__ import annotations

import math
import struct

import pytest

from app.audio.converter import (
    DualTrackCallRecorder,
    compute_pcm16_rms,
    convert_audio_format,
    is_silence,
    pcm16_to_ulaw,
    resample_pcm16,
    strip_wav_header,
    ulaw_to_pcm16,
    validate_pcm16_bytes,
    wrap_wav,
)


def _sine_pcm16(freq_hz: float = 440.0, sample_rate: int = 16000, duration_s: float = 0.1, amp: int = 12000) -> bytes:
    n = int(sample_rate * duration_s)
    samples = [int(amp * math.sin(2.0 * math.pi * freq_hz * i / sample_rate)) for i in range(n)]
    return struct.pack(f"<{n}h", *samples)


def test_ulaw_pcm16_round_trip_preserves_signal() -> None:
    pcm = _sine_pcm16(sample_rate=8000, duration_s=0.05)
    ulaw = pcm16_to_ulaw(pcm)
    assert len(ulaw) == len(pcm) // 2

    decoded = ulaw_to_pcm16(ulaw)
    assert len(decoded) == len(pcm)
    orig_rms = compute_pcm16_rms(pcm)
    dec_rms = compute_pcm16_rms(decoded)
    assert abs(orig_rms - dec_rms) / orig_rms < 0.05


def test_resample_pcm16_rates() -> None:
    pcm_8k = _sine_pcm16(sample_rate=8000, duration_s=0.1)
    pcm_16k = resample_pcm16(pcm_8k, 8000, 16000)
    assert len(pcm_16k) == len(pcm_8k) * 2

    pcm_24k = resample_pcm16(pcm_16k, 16000, 24000)
    assert len(pcm_24k) == int(len(pcm_16k) * 1.5)

    back_to_8k = resample_pcm16(pcm_24k, 24000, 8000)
    assert len(back_to_8k) == len(pcm_8k)


def test_convert_audio_format_mulaw_l16_and_rates() -> None:
    pcm_16k = _sine_pcm16(sample_rate=16000, duration_s=0.04)
    ulaw_8k = convert_audio_format(
        pcm_16k,
        src_encoding="audio/x-l16",
        src_rate=16000,
        dst_encoding="audio/x-mulaw",
        dst_rate=8000,
    )
    assert len(ulaw_8k) == 320  # 0.04s * 8000 samples * 1 byte

    back_l16_16k = convert_audio_format(
        ulaw_8k,
        src_encoding="audio/x-mulaw",
        src_rate=8000,
        dst_encoding="audio/x-l16",
        dst_rate=16000,
    )
    assert len(back_l16_16k) == len(pcm_16k)

    with pytest.raises(ValueError):
        convert_audio_format(
            pcm_16k,
            src_encoding="audio/flac",
            src_rate=16000,
            dst_encoding="audio/x-l16",
            dst_rate=16000,
        )


def test_silence_detection_and_wav_helpers() -> None:
    silent = b"\x00\x00" * 320
    loud = _sine_pcm16(sample_rate=16000, duration_s=0.02, amp=8000)
    assert is_silence(silent) is True
    assert is_silence(loud) is False

    assert validate_pcm16_bytes(b"\x01\x02\x03") == b"\x01\x02"
    wav = wrap_wav(loud, sample_rate=16000)
    assert wav[:4] == b"RIFF"
    assert strip_wav_header(wav) == loud


def test_dual_track_call_recorder_mixes_inbound_and_outbound_wav() -> None:
    rec = DualTrackCallRecorder(sample_rate=16000)
    assert rec.has_audio is False
    rec.append_inbound(_sine_pcm16(sample_rate=16000, duration_s=0.05, amp=5000), 16000)
    rec.append_outbound(_sine_pcm16(sample_rate=24000, duration_s=0.05, amp=5000), 24000)
    assert rec.has_audio is True
    wav = rec.to_wav_bytes()
    assert wav[:4] == b"RIFF"
    assert len(strip_wav_header(wav)) >= 1600
    rec.clear()
    assert rec.has_audio is False
