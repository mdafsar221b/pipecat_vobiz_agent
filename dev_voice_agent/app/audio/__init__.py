"""Audio conversion and Vobiz WebSocket frame serialization utilities."""

from app.audio.converter import (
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
from app.audio.serializer import VobizAudioSerializer

__all__ = [
    "VobizAudioSerializer",
    "compute_pcm16_rms",
    "convert_audio_format",
    "is_silence",
    "pcm16_to_ulaw",
    "resample_pcm16",
    "strip_wav_header",
    "ulaw_to_pcm16",
    "validate_pcm16_bytes",
    "wrap_wav",
]
