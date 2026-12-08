"""Development-only Pydantic models for calls, transcripts, tool events, recordings, and costs."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Literal

from pydantic import BaseModel, Field


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class CallRecord(BaseModel):
    """Development call lifecycle record stored in crm_testing_db."""

    call_id: str
    direction: Literal["inbound", "outbound"] = "inbound"
    caller_phone: str = ""
    callee_phone: str = ""
    status: Literal["initiated", "in_progress", "completed", "failed", "hung_up"] = "initiated"
    preferred_language: str = "hi"
    disposition: str | None = None
    lead_id: str | None = None
    lead_successful: bool = False
    duration_seconds: float = Field(default=0.0, ge=0.0)
    started_at: datetime = Field(default_factory=utc_now)
    ended_at: datetime | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class TranscriptTurnRecord(BaseModel):
    """Single spoken turn inside a call transcript."""

    turn_id: str = ""
    role: Literal["caller", "agent"]
    text: str
    language: str = "hi"
    timestamp: datetime = Field(default_factory=utc_now)


class CallTranscriptDocument(BaseModel):
    """Full transcript document for a development call."""

    call_id: str
    turns: list[TranscriptTurnRecord] = Field(default_factory=list)
    updated_at: datetime = Field(default_factory=utc_now)


class LeadToolEventRecord(BaseModel):
    """Audit record for CRM/lead/call-control tool executions during a call."""

    event_id: str
    call_id: str
    event_type: str = "tool_result"
    tool_name: str
    ok: bool = True
    payload: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=utc_now)


class RecordingMetadata(BaseModel):
    """Private S3 recording metadata (never stores public URLs)."""

    call_id: str
    bucket: str = "swargaseema-call-recording"
    object_key: str
    region: str = "ap-south-1"
    sse_algorithm: Literal["AES256", "aws:kms"] = "AES256"
    retention_days: int = Field(default=30, ge=1)
    upload_status: Literal["disabled", "pending", "uploaded", "local_saved", "failed"] = "disabled"
    size_bytes: int = Field(default=0, ge=0)
    duration_seconds: float = Field(default=0.0, ge=0.0)
    content_type: str = "audio/wav"
    etag: str | None = None
    error: str | None = None
    created_at: datetime = Field(default_factory=utc_now)
    uploaded_at: datetime | None = None


class EstimatedCostBreakdown(BaseModel):
    """Configurable estimated cost breakdown (distinct from confirmed vendor billing)."""

    currency: str = "INR"
    telephony_cost: float = Field(default=0.0, ge=0.0)
    stt_cost: float = Field(default=0.0, ge=0.0)
    tts_cost: float = Field(default=0.0, ge=0.0)
    llm_input_cost: float = Field(default=0.0, ge=0.0)
    llm_output_cost: float = Field(default=0.0, ge=0.0)
    recording_storage_cost: float = Field(default=0.0, ge=0.0)
    total_estimated_cost: float = Field(default=0.0, ge=0.0)
    cost_per_minute: float = Field(default=0.0, ge=0.0)
    pricing_note: str = "Estimated from configurable dev rates; not confirmed vendor invoice billing."


class ConfirmedBillingRecord(BaseModel):
    """Confirmed provider invoice/billing figures (None until reconciled)."""

    currency: str = "INR"
    telephony_confirmed: float | None = None
    stt_confirmed: float | None = None
    tts_confirmed: float | None = None
    llm_confirmed: float | None = None
    s3_confirmed: float | None = None
    reconciled: bool = False


class CallUsageAndCostRecord(BaseModel):
    """Per-call provider usage counters paired with estimated and confirmed costs."""

    call_id: str
    llm_provider: str = "sarvam"
    telephony_duration_seconds: float = Field(default=0.0, ge=0.0)
    stt_audio_duration_seconds: float = Field(default=0.0, ge=0.0)
    tts_characters: int = Field(default=0, ge=0)
    llm_input_tokens: int = Field(default=0, ge=0)
    llm_output_tokens: int = Field(default=0, ge=0)
    recording_bytes: int = Field(default=0, ge=0)
    lead_successful: bool = False
    estimated: EstimatedCostBreakdown = Field(default_factory=EstimatedCostBreakdown)
    confirmed_billing: ConfirmedBillingRecord = Field(default_factory=ConfirmedBillingRecord)
    updated_at: datetime = Field(default_factory=utc_now)
