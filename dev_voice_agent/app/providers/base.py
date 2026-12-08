"""Abstract provider interfaces for modular STT, TTS, LLM, Telephony, and CRM adapters."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any, Literal

from pydantic import BaseModel, Field

from app.providers.crm_contracts import (
    CallbackScheduleRequest,
    CallbackScheduleResponse,
    LeadCreateRequest,
    LeadLookupResponse,
    LeadResponse,
    LeadUpdateRequest,
    PlotDetailsResponse,
    PlotSearchQuery,
    PlotSearchResponse,
    PropertyDetailsResponse,
    PropertySearchQuery,
    PropertySearchResponse,
    SalesEscalationRequest,
    SalesEscalationResponse,
    SiteVisitAvailabilityRequest,
    SiteVisitAvailabilityResponse,
    SiteVisitScheduleRequest,
    SiteVisitScheduleResponse,
)


class TranscriptResult(BaseModel):
    """Normalized transcription output returned by an STTProvider."""

    text: str = ""
    language: str | None = None
    is_final: bool = True
    confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    duration_seconds: float = Field(default=0.0, ge=0.0)


class SynthesisResult(BaseModel):
    """Normalized audio output returned by a TTSProvider."""

    audio: bytes
    sample_rate: int = 24000
    encoding: str = "linear16"
    characters_billed: int = Field(default=0, ge=0)


class ToolCallRequest(BaseModel):
    """Tool invocation emitted by an LLMProvider."""

    id: str
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)


class ToolCallResult(BaseModel):
    """Structured tool execution output returned back to the LLMProvider."""

    tool_call_id: str
    name: str
    ok: bool = True
    result: dict[str, Any] = Field(default_factory=dict)
    error: str | None = None


class TokenUsage(BaseModel):
    """LLM token consumption counters for cost tracking."""

    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    total_tokens: int = Field(default=0, ge=0)


class LLMResponse(BaseModel):
    """Normalized response returned by an LLMProvider."""

    content: str = ""
    tool_calls: list[ToolCallRequest] = Field(default_factory=list)
    finish_reason: str = "stop"
    usage: TokenUsage = Field(default_factory=TokenUsage)
    model: str = ""


class LLMStreamChunk(BaseModel):
    """Incremental chunk emitted by ``LLMProvider.generate_stream``."""

    delta_text: str = ""
    tool_calls: list[ToolCallRequest] = Field(default_factory=list)
    is_final: bool = False
    usage: TokenUsage | None = None


class CallActionResult(BaseModel):
    """Normalized result for TelephonyProvider control operations."""

    ok: bool = True
    call_id: str = ""
    status: str = ""
    raw: dict[str, Any] = Field(default_factory=dict)
    error: str | None = None


class CallStatusResult(BaseModel):
    """Normalized live call status from TelephonyProvider."""

    call_id: str
    status: str
    direction: Literal["inbound", "outbound", "unknown"] = "unknown"
    from_number: str = ""
    to_number: str = ""
    raw: dict[str, Any] = Field(default_factory=dict)


class STTProvider(ABC):
    """Speech-to-text provider interface."""

    @abstractmethod
    async def transcribe(
        self,
        audio_bytes: bytes,
        *,
        sample_rate: int = 16000,
        language: str = "unknown",
    ) -> TranscriptResult:
        """Transcribe a complete audio buffer."""

    @abstractmethod
    def stream_audio(
        self,
        audio_chunks: AsyncIterator[bytes],
        *,
        sample_rate: int = 16000,
        language: str = "unknown",
    ) -> AsyncIterator[TranscriptResult]:
        """Stream audio chunks and yield partial/final transcription results."""

    @abstractmethod
    async def close(self) -> None:
        """Release underlying connections and resources."""


class TTSProvider(ABC):
    """Text-to-speech provider interface."""

    @abstractmethod
    async def synthesize(
        self,
        text: str,
        *,
        language: str = "hi-IN",
        speaker: str | None = None,
        sample_rate: int = 24000,
    ) -> SynthesisResult:
        """Synthesize a text utterance into audio bytes."""

    @abstractmethod
    def stream_audio(
        self,
        text: str,
        *,
        language: str = "hi-IN",
        speaker: str | None = None,
        sample_rate: int = 24000,
    ) -> AsyncIterator[bytes]:
        """Stream synthesized audio frames for low-latency playback."""

    @abstractmethod
    async def interrupt(self) -> None:
        """Abort active synthesis/playback when caller barges in."""

    @abstractmethod
    async def close(self) -> None:
        """Release underlying connections and resources."""


ToolHandler = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]


class LLMProvider(ABC):
    """Text LLM provider interface supporting tool calling and streaming."""

    @abstractmethod
    async def generate_response(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        temperature: float = 0.3,
        max_tokens: int = 256,
    ) -> LLMResponse:
        """Generate a complete text/tool response."""

    @abstractmethod
    def generate_stream(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        temperature: float = 0.3,
        max_tokens: int = 256,
    ) -> AsyncIterator[LLMStreamChunk]:
        """Stream text tokens and tool call deltas."""

    @abstractmethod
    async def execute_tool_calls(
        self,
        tool_calls: list[ToolCallRequest],
        handlers: dict[str, ToolHandler],
    ) -> list[ToolCallResult]:
        """Validate and execute model-requested backend tool calls."""


class TelephonyProvider(ABC):
    """Telephony provider interface for call control and media streaming."""

    @abstractmethod
    async def answer_call(
        self,
        call_id: str,
        stream_url: str,
        *,
        content_type: str = "audio/x-l16;rate=16000",
        status_callback_url: str = "",
        record_session: bool = False,
        recording_callback_url: str = "",
        max_duration_seconds: int = 900,
    ) -> str:
        """Generate carrier answer response (e.g. VobizXML) for an inbound/outbound call."""

    @abstractmethod
    async def connect_audio_stream(
        self,
        call_id: str,
        websocket: Any,
    ) -> dict[str, Any]:
        """Accept and initialize the bidirectional WebSocket audio stream."""

    @abstractmethod
    async def hangup_call(self, call_id: str) -> CallActionResult:
        """Terminate an active call via carrier REST API."""

    @abstractmethod
    async def transfer_call(
        self,
        call_id: str,
        target_number: str,
        *,
        transfer_xml_url: str = "",
    ) -> CallActionResult:
        """Transfer an active call to a human agent number."""

    @abstractmethod
    async def get_call_status(self, call_id: str) -> CallStatusResult:
        """Fetch live status of an active call."""


class CRMProvider(ABC):
    """CRM integration interface for property search, leads, callbacks, and visits."""

    @abstractmethod
    async def search_properties(self, query: PropertySearchQuery) -> PropertySearchResponse:
        """Search verified properties matching customer criteria."""

    @abstractmethod
    async def get_property_details(self, property_id: str) -> PropertyDetailsResponse:
        """Retrieve detailed information for a specific property."""

    @abstractmethod
    async def create_lead(
        self,
        lead: LeadCreateRequest,
        *,
        idempotency_key: str | None = None,
    ) -> LeadResponse:
        """Create a new lead record idempotently."""

    @abstractmethod
    async def update_lead(
        self,
        lead_id: str,
        updates: LeadUpdateRequest,
    ) -> LeadResponse:
        """Update an existing lead record."""

    @abstractmethod
    async def schedule_callback(
        self,
        request: CallbackScheduleRequest,
        *,
        idempotency_key: str | None = None,
    ) -> CallbackScheduleResponse:
        """Schedule a sales executive callback."""

    @abstractmethod
    async def schedule_site_visit(
        self,
        request: SiteVisitScheduleRequest,
        *,
        idempotency_key: str | None = None,
    ) -> SiteVisitScheduleResponse:
        """Schedule a customer property site visit."""

    async def search_projects(self, query: PropertySearchQuery) -> PropertySearchResponse:
        """Alias delegating project search to ``search_properties``."""
        return await self.search_properties(query)

    async def get_project_details(self, project_id_or_name: str) -> PropertyDetailsResponse:
        """Alias delegating project detail lookup to ``get_property_details``."""
        return await self.get_property_details(project_id_or_name)

    async def search_available_plots(self, query: PlotSearchQuery) -> PlotSearchResponse:
        """Look up live plot-level availability (default reports unavailable unless overridden)."""
        return PlotSearchResponse(
            ok=False,
            live_inventory_verified=False,
            status="unavailable",
            plots=[],
            message="Live plot-level inventory endpoint is not implemented on this CRM provider.",
        )

    async def get_plot_details(self, plot_id: str) -> PlotDetailsResponse:
        """Fetch live details for an individual plot unit."""
        return PlotDetailsResponse(
            ok=False,
            live_inventory_verified=False,
            status="unavailable",
            plot=None,
            message="Live plot details endpoint is not implemented on this CRM provider.",
        )

    async def find_existing_lead(self, phone: str) -> LeadLookupResponse:
        """Look up an existing customer/lead record by phone number."""
        return LeadLookupResponse(ok=True, found=False, message="Lead lookup unavailable on this CRM provider.")

    async def get_lead_history(self, lead_id: str) -> LeadLookupResponse:
        """Fetch prior notes and interaction history for an existing lead."""
        return LeadLookupResponse(ok=True, found=False, lead_id=lead_id, history=[])

    async def check_site_visit_availability(
        self, request: SiteVisitAvailabilityRequest
    ) -> SiteVisitAvailabilityResponse:
        """Check whether requested site visit date/time slot can be confirmed live."""
        return SiteVisitAvailabilityResponse(
            ok=True,
            available=False,
            status="pending_confirmation",
            slots=[],
            message="Live calendar confirmation unavailable; requests will be submitted as pending coordinator confirmation.",
        )

    async def confirm_site_visit(
        self, site_visit_id: str, *, notes: str | None = None
    ) -> SiteVisitScheduleResponse:
        """Confirm an existing site visit booking via backend workflow."""
        return SiteVisitScheduleResponse(
            ok=False,
            site_visit_id=site_visit_id,
            scheduled_date="",
            status="pending_confirmation",
        )

    async def update_site_visit_request(
        self, site_visit_id: str, updates: dict[str, Any]
    ) -> SiteVisitScheduleResponse:
        """Modify an existing site visit request."""
        return SiteVisitScheduleResponse(
            ok=False,
            site_visit_id=site_visit_id,
            scheduled_date=str(updates.get("preferred_date") or ""),
            status="pending_confirmation",
        )

    async def create_sales_escalation(
        self,
        request: SalesEscalationRequest,
        *,
        idempotency_key: str | None = None,
    ) -> SalesEscalationResponse:
        """Log a sales escalation or complaint ticket."""
        return SalesEscalationResponse(
            ok=False,
            escalation_id="",
            status="unavailable",
            message="Escalation endpoint unavailable on this CRM provider.",
        )
