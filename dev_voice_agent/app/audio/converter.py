"""Audio format, μ-law/PCM16, sample-rate conversion, and silence detection helpers.

Implemented using NumPy + pure Python G.711 μ-law math so it runs identically on
Python 3.12 and Python 3.13+ (where stdlib ``audioop`` was removed).
"""

from __future__ import annotations

import io
import time
import wave

import numpy as np

_MULAW_BIAS = 0x84
_MULAW_CLIP = 32635

# Precompute G.711 μ-law -> int16 lookup table (256 entries)
def _build_ulaw_decode_table() -> np.ndarray:
    table = np.zeros(256, dtype=np.int16)
    for i in range(256):
        val = ~i & 0xFF
        sign = val & 0x80
        exponent = (val >> 4) & 0x07
        mantissa = val & 0x0F
        sample = ((mantissa << 3) + _MULAW_BIAS) << exponent
        sample -= _MULAW_BIAS
        table[i] = -sample if sign else sample
    return table


_ULAW_DECODE_TABLE = _build_ulaw_decode_table()


def validate_pcm16_bytes(data: bytes) -> bytes:
    """Validate 16-bit signed mono PCM bytes, trimming a trailing odd byte if needed."""
    if not data:
        return b""
    if len(data) % 2 != 0:
        return data[:-1]
    return data


def ulaw_to_pcm16(ulaw_bytes: bytes) -> bytes:
    """Decode 8-bit G.711 μ-law bytes into 16-bit signed little-endian PCM."""
    if not ulaw_bytes:
        return b""
    indices = np.frombuffer(ulaw_bytes, dtype=np.uint8)
    pcm = _ULAW_DECODE_TABLE[indices]
    return pcm.astype("<i2", copy=False).tobytes()


def pcm16_to_ulaw(pcm_bytes: bytes) -> bytes:
    """Encode 16-bit signed little-endian PCM bytes into 8-bit G.711 μ-law."""
    pcm_bytes = validate_pcm16_bytes(pcm_bytes)
    if not pcm_bytes:
        return b""

    samples = np.frombuffer(pcm_bytes, dtype="<i2").astype(np.int32)
    sign = np.where(samples < 0, 0x80, 0x00)
    abs_samples = np.abs(samples)
    abs_samples = np.minimum(abs_samples, _MULAW_CLIP) + _MULAW_BIAS

    # Find highest bit position in [7..14] corresponding to exponent [0..7]
    exponents = np.zeros_like(abs_samples)
    for exp in range(7, -1, -1):
        mask = (abs_samples >= (1 << (exp + 7))) & (exponents == 0)
        exponents = np.where(mask, exp, exponents)

    mantissa = (abs_samples >> (exponents + 3)) & 0x0F
    ulaw = ~(sign | (exponents << 4) | mantissa) & 0xFF
    return ulaw.astype(np.uint8).tobytes()


def resample_pcm16(pcm_bytes: bytes, src_rate: int, dst_rate: int) -> bytes:
    """Resample 16-bit signed mono PCM between sample rates (e.g. 8k, 16k, 24k)."""
    pcm_bytes = validate_pcm16_bytes(pcm_bytes)
    if not pcm_bytes or src_rate == dst_rate:
        return pcm_bytes
    if src_rate <= 0 or dst_rate <= 0:
        raise ValueError(f"Sample rates must be positive, got {src_rate} -> {dst_rate}")

    src = np.frombuffer(pcm_bytes, dtype="<i2").astype(np.float32)
    src_len = len(src)
    if src_len == 0:
        return b""

    dst_len = max(1, int(round(src_len * (dst_rate / float(src_rate)))))
    if dst_len == src_len:
        return pcm_bytes

    src_x = np.linspace(0.0, 1.0, num=src_len, endpoint=False)
    dst_x = np.linspace(0.0, 1.0, num=dst_len, endpoint=False)
    resampled = np.interp(dst_x, src_x, src)
    clipped = np.clip(np.rint(resampled), -32768, 32767).astype("<i2")
    return clipped.tobytes()


def convert_audio_format(
    data: bytes,
    *,
    src_encoding: str,
    src_rate: int,
    dst_encoding: str,
    dst_rate: int,
) -> bytes:
    """Convert audio bytes between (encoding, sample_rate) pairs without large buffers."""
    if not data:
        return b""
    src_enc = src_encoding.strip().lower()
    dst_enc = dst_encoding.strip().lower()

    if src_enc == dst_enc and src_rate == dst_rate:
        return data

    # Step 1: Decode source to PCM16
    if src_enc in ("audio/x-mulaw", "mulaw", "ulaw"):
        pcm = ulaw_to_pcm16(data)
    elif src_enc in ("audio/x-l16", "linear16", "pcm", "l16"):
        pcm = validate_pcm16_bytes(data)
    else:
        raise ValueError(f"Unsupported source encoding: {src_encoding}")

    # Step 2: Resample PCM16 if rates differ
    if src_rate != dst_rate:
        pcm = resample_pcm16(pcm, src_rate, dst_rate)

    # Step 3: Encode to destination format
    if dst_enc in ("audio/x-mulaw", "mulaw", "ulaw"):
        return pcm16_to_ulaw(pcm)
    if dst_enc in ("audio/x-l16", "linear16", "pcm", "l16"):
        return pcm
    raise ValueError(f"Unsupported destination encoding: {dst_encoding}")


def compute_pcm16_rms(pcm_bytes: bytes) -> float:
    """Compute RMS energy of 16-bit signed mono PCM audio."""
    pcm_bytes = validate_pcm16_bytes(pcm_bytes)
    if not pcm_bytes:
        return 0.0
    samples = np.frombuffer(pcm_bytes, dtype="<i2").astype(np.float64)
    if samples.size == 0:
        return 0.0
    return float(np.sqrt(np.mean(samples * samples)))


def is_silence(pcm_bytes: bytes, threshold: float = 200.0) -> bool:
    """Return True if PCM16 frame energy is below the silence threshold."""
    return compute_pcm16_rms(pcm_bytes) < threshold


def wrap_wav(pcm_bytes: bytes, sample_rate: int = 16000) -> bytes:
    """Wrap raw 16-bit mono PCM bytes with a WAV header."""
    pcm_bytes = validate_pcm16_bytes(pcm_bytes)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_bytes)
    return buf.getvalue()


def strip_wav_header(data: bytes) -> bytes:
    """Strip 44-byte RIFF/WAVE header if present."""
    if len(data) > 44 and data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        return data[44:]
    return data


class DualTrackCallRecorder:
    """Thread-safe mono call recorder mixing caller (inbound) + AI agent (outbound) audio."""

    def __init__(self, sample_rate: int = 16000, *, max_minutes: int = 30) -> None:
        self.sample_rate = sample_rate
        self._max_samples = max(sample_rate, int(max_minutes * 60 * sample_rate))
        self._started_at = time.monotonic()
        self._in_cursor = 0
        self._out_cursor = 0
        self._inbound_segments: list[tuple[int, np.ndarray]] = []
        self._outbound_segments: list[tuple[int, np.ndarray]] = []
        self._total_samples = 0

    def _wall_samples(self) -> int:
        elapsed = max(0.0, time.monotonic() - self._started_at)
        return min(self._max_samples, int(elapsed * self.sample_rate))

    def _append_segment(self, pcm_bytes: bytes, src_rate: int, is_inbound: bool) -> None:
        pcm = validate_pcm16_bytes(pcm_bytes)
        if not pcm:
            return
        if src_rate > 0 and src_rate != self.sample_rate:
            pcm = resample_pcm16(pcm, src_rate, self.sample_rate)
            pcm = validate_pcm16_bytes(pcm)
        if not pcm:
            return
        arr = np.frombuffer(pcm, dtype="<i2").copy()
        if arr.size == 0:
            return

        wall_pos = self._wall_samples()
        if is_inbound:
            pos = max(self._in_cursor, wall_pos)
            if pos >= self._max_samples:
                return
            arr = arr[: self._max_samples - pos]
            self._inbound_segments.append((pos, arr))
            self._in_cursor = pos + arr.size
            self._total_samples = max(self._total_samples, self._in_cursor)
        else:
            pos = max(self._out_cursor, wall_pos)
            if pos >= self._max_samples:
                return
            arr = arr[: self._max_samples - pos]
            self._outbound_segments.append((pos, arr))
            self._out_cursor = pos + arr.size
            self._total_samples = max(self._total_samples, self._out_cursor)

    def append_inbound(self, pcm_bytes: bytes, src_rate: int = 16000) -> None:
        self._append_segment(pcm_bytes, src_rate, is_inbound=True)

    def append_outbound(self, pcm_bytes: bytes, src_rate: int = 24000) -> None:
        self._append_segment(pcm_bytes, src_rate, is_inbound=False)

    @property
    def has_audio(self) -> bool:
        return self._total_samples > 0

    def to_wav_bytes(self) -> bytes:
        if self._total_samples <= 0:
            return b""
        mix = np.zeros(self._total_samples, dtype=np.int32)
        for pos, seg in self._inbound_segments:
            end = min(self._total_samples, pos + seg.size)
            mix[pos:end] += seg[: end - pos].astype(np.int32)
        for pos, seg in self._outbound_segments:
            end = min(self._total_samples, pos + seg.size)
            mix[pos:end] += seg[: end - pos].astype(np.int32)
        clipped = np.clip(mix, -32768, 32767).astype("<i2")
        return wrap_wav(clipped.tobytes(), sample_rate=self.sample_rate)

    def clear(self) -> None:
        self._inbound_segments.clear()
        self._outbound_segments.clear()
        self._total_samples = 0
        self._in_cursor = 0
        self._out_cursor = 0
