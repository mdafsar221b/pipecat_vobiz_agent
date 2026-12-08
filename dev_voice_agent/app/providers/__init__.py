"""Modular provider interfaces and protocol contracts."""

from app.providers.base import (
    CRMProvider,
    CallActionResult,
    CallStatusResult,
    LLMProvider,
    LLMResponse,
    LLMStreamChunk,
    STTProvider,
    SynthesisResult,
    TTSProvider,
    TelephonyProvider,
    TokenUsage,
    ToolCallRequest,
    ToolCallResult,
    TranscriptResult,
)

__all__ = [
    "CRMProvider",
    "CallActionResult",
    "CallStatusResult",
    "LLMProvider",
    "LLMResponse",
    "LLMStreamChunk",
    "STTProvider",
    "SynthesisResult",
    "TTSProvider",
    "TelephonyProvider",
    "TokenUsage",
    "ToolCallRequest",
    "ToolCallResult",
    "TranscriptResult",
]
