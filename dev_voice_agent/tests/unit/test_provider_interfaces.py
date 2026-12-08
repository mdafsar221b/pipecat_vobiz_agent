"""Unit tests for modular provider interfaces, Vobiz protocol models, and CRM contracts."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from collections.abc import AsyncIterator
from typing import Any

import pytest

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
from app.providers.crm_contracts import (
    CallbackScheduleRequest,
    CallbackScheduleResponse,
    LeadCreateRequest,
    LeadResponse,
    LeadUpdateRequest,
    PropertyDetailsResponse,
    PropertySearchQuery,
    PropertySearchResponse,
    SAMPLE_CRM_CONTRACT_EXAMPLES,
    SiteVisitScheduleRequest,
    SiteVisitScheduleResponse,
)
from app.providers.vobiz_contracts import (
    VobizAnswerWebhookPayload,
    VobizClearAudioCommand,
    VobizMediaEvent,
    VobizPlayAudioCommand,
    VobizStartEvent,
    build_vobiz_stream_xml,
    build_vobiz_transfer_xml,
)


@pytest.mark.parametrize(
    "abstract_cls",
    [STTProvider, TTSProvider, LLMProvider, TelephonyProvider, CRMProvider],
)
def test_provider_interfaces_cannot_be_instantiated_directly(abstract_cls: type) -> None:
    with pytest.raises(TypeError):
        abstract_cls()  # type: ignore[abstract]


class MockSTT(STTProvider):
    async def transcribe(self, audio_bytes: bytes, *, sample_rate: int = 16000, language: str = "unknown") -> TranscriptResult:
        return TranscriptResult(text="नमस्ते प्लॉट की कीमत क्या है", language="hi-IN", duration_seconds=1.2)

    async def stream_audio(self, audio_chunks: AsyncIterator[bytes], *, sample_rate: int = 16000, language: str = "unknown") -> AsyncIterator[TranscriptResult]:
        async for chunk in audio_chunks:
            if chunk:
                yield TranscriptResult(text="hello", language="en-IN", is_final=True)

    async def close(self) -> None:
        return None


class MockTTS(TTSProvider):
    def __init__(self) -> None:
        self.interrupted = False

    async def synthesize(self, text: str, *, language: str = "hi-IN", speaker: str | None = None, sample_rate: int = 24000) -> SynthesisResult:
        return SynthesisResult(audio=b"\x00\x01" * 100, sample_rate=sample_rate, characters_billed=len(text))

    async def stream_audio(self, text: str, *, language: str = "hi-IN", speaker: str | None = None, sample_rate: int = 24000) -> AsyncIterator[bytes]:
        yield b"\x00\x01" * 50

    async def interrupt(self) -> None:
        self.interrupted = True

    async def close(self) -> None:
        return None


class MockLLM(LLMProvider):
    async def generate_response(self, messages: list[dict[str, Any]], *, tools: list[dict[str, Any]] | None = None, temperature: float = 0.3, max_tokens: int = 256) -> LLMResponse:
        return LLMResponse(
            content="",
            tool_calls=[ToolCallRequest(id="tc_1", name="search_properties", arguments={"location": "Shadnagar"})],
            usage=TokenUsage(input_tokens=50, output_tokens=20, total_tokens=70),
            model="mock-llm",
        )

    async def generate_stream(self, messages: list[dict[str, Any]], *, tools: list[dict[str, Any]] | None = None, temperature: float = 0.3, max_tokens: int = 256) -> AsyncIterator[LLMStreamChunk]:
        yield LLMStreamChunk(delta_text="नमस्कार!", is_final=True, usage=TokenUsage(input_tokens=10, output_tokens=5, total_tokens=15))

    async def execute_tool_calls(self, tool_calls: list[ToolCallRequest], handlers: dict[str, Any]) -> list[ToolCallResult]:
        results: list[ToolCallResult] = []
        for tc in tool_calls:
            handler = handlers.get(tc.name)
            if handler is None:
                results.append(ToolCallResult(tool_call_id=tc.id, name=tc.name, ok=False, error="Unknown tool"))
            else:
                out = await handler(tc.arguments)
                results.append(ToolCallResult(tool_call_id=tc.id, name=tc.name, ok=True, result=out))
        return results


class MockTelephony(TelephonyProvider):
    async def answer_call(self, call_id: str, stream_url: str, **kwargs: Any) -> str:
        return build_vobiz_stream_xml(ws_url=stream_url, **kwargs)

    async def connect_audio_stream(self, call_id: str, websocket: Any) -> dict[str, Any]:
        return {"call_id": call_id, "stream_id": "stream-123"}

    async def hangup_call(self, call_id: str) -> CallActionResult:
        return CallActionResult(ok=True, call_id=call_id, status="terminated")

    async def transfer_call(self, call_id: str, target_number: str, *, transfer_xml_url: str = "") -> CallActionResult:
        return CallActionResult(ok=True, call_id=call_id, status="transferred")

    async def get_call_status(self, call_id: str) -> CallStatusResult:
        return CallStatusResult(call_id=call_id, status="in-progress", direction="inbound")


class MockCRM(CRMProvider):
    async def search_properties(self, query: PropertySearchQuery) -> PropertySearchResponse:
        return PropertySearchResponse.model_validate(SAMPLE_CRM_CONTRACT_EXAMPLES["search_properties"]["response"])

    async def get_property_details(self, property_id: str) -> PropertyDetailsResponse:
        return PropertyDetailsResponse(ok=True, property=None, amenities=["24x7 Security"])

    async def create_lead(self, lead: LeadCreateRequest, *, idempotency_key: str | None = None) -> LeadResponse:
        return LeadResponse.model_validate(SAMPLE_CRM_CONTRACT_EXAMPLES["create_lead"]["response"])

    async def update_lead(self, lead_id: str, updates: LeadUpdateRequest) -> LeadResponse:
        return LeadResponse(ok=True, lead_id=lead_id, deduplicated=False)

    async def schedule_callback(self, request: CallbackScheduleRequest, *, idempotency_key: str | None = None) -> CallbackScheduleResponse:
        return CallbackScheduleResponse.model_validate(SAMPLE_CRM_CONTRACT_EXAMPLES["schedule_callback"]["response"])

    async def schedule_site_visit(self, request: SiteVisitScheduleRequest, *, idempotency_key: str | None = None) -> SiteVisitScheduleResponse:
        return SiteVisitScheduleResponse.model_validate(SAMPLE_CRM_CONTRACT_EXAMPLES["schedule_site_visit"]["response"])


async def test_mock_providers_fulfill_interfaces() -> None:
    stt = MockSTT()
    tr = await stt.transcribe(b"\x00\x00")
    assert "प्लॉट" in tr.text

    async def audio_gen() -> AsyncIterator[bytes]:
        yield b"abc"

    streamed = [item.text async for item in stt.stream_audio(audio_gen())]
    assert streamed == ["hello"]
    await stt.close()

    tts = MockTTS()
    syn = await tts.synthesize("नमस्कार")
    assert syn.characters_billed == len("नमस्कार")
    chunks = [c async for c in tts.stream_audio("नमस्कार")]
    assert len(chunks) == 1
    await tts.interrupt()
    assert tts.interrupted is True
    await tts.close()

    llm = MockLLM()
    resp = await llm.generate_response([{"role": "user", "content": "plots in shadnagar"}])
    tool_results = await llm.execute_tool_calls(
        resp.tool_calls,
        {"search_properties": lambda args: _async_return({"count": 1, "location": args["location"]})},
    )
    assert tool_results[0].ok is True
    assert tool_results[0].result["location"] == "Shadnagar"

    tel = MockTelephony()
    xml = await tel.answer_call("call-1", "wss://dev.example.com/api/voice/stream/call-1?token=abc&dir=in")
    root = ET.fromstring(xml)
    assert root.tag == "Response"
    stream_el = root.find("Stream")
    assert stream_el is not None
    assert stream_el.attrib["bidirectional"] == "true"
    assert stream_el.attrib["keepCallAlive"] == "true"

    crm = MockCRM()
    search_res = await crm.search_properties(PropertySearchQuery(location="Shadnagar"))
    assert search_res.properties[0].property_id == "PROP-SHAD-001"
    lead_res = await crm.create_lead(LeadCreateRequest(phone="+919876543210", call_id="call-1"))
    assert lead_res.lead_id == "LEAD-001"
    cb_res = await crm.schedule_callback(CallbackScheduleRequest(call_id="call-1", phone="+919876543210", preferred_time="Tomorrow 11:00 AM"))
    assert cb_res.status == "scheduled"
    sv_res = await crm.schedule_site_visit(SiteVisitScheduleRequest(call_id="call-1", phone="+919876543210", customer_name="Ravi", preferred_date="Sunday 10:30 AM"))
    assert sv_res.status == "requested"


async def _async_return(value: dict[str, Any]) -> dict[str, Any]:
    return value


def test_vobiz_contracts_parsing_and_xml_generation() -> None:
    inbound = VobizAnswerWebhookPayload.from_vobiz_params(
        {
            "CallUUID": "uuid-abc-123",
            "Direction": "inbound",
            "CallStatus": "ringing",
            "From": "+919876543210",
            "To": "+918071583794",
        }
    )
    assert inbound.call_uuid == "uuid-abc-123"
    assert inbound.direction == "inbound"
    assert inbound.from_number == "+919876543210"

    start_ev = VobizStartEvent.model_validate(
        {
            "event": "start",
            "start": {
                "streamId": "stream-99",
                "callId": "uuid-abc-123",
                "mediaFormat": {"encoding": "audio/x-l16", "sampleRate": 16000},
            },
        }
    )
    assert start_ev.resolved_stream_id() == "stream-99"
    assert start_ev.start.media_format.sample_rate == 16000

    media_ev = VobizMediaEvent.model_validate({"event": "media", "media": {"payload": "AAAA"}})
    assert media_ev.media.payload == "AAAA"

    play_cmd = VobizPlayAudioCommand(
        streamId="stream-99",
        media={"contentType": "audio/x-l16", "sampleRate": 16000, "payload": "AAAA"},
    )
    assert play_cmd.model_dump(by_alias=True)["event"] == "playAudio"

    clear_cmd = VobizClearAudioCommand(streamId="stream-99")
    assert clear_cmd.model_dump(by_alias=True) == {"event": "clearAudio", "streamId": "stream-99"}

    transfer_xml = build_vobiz_transfer_xml("+919999999999", announcement="Connecting to sales executive.")
    t_root = ET.fromstring(transfer_xml)
    assert t_root.findtext("Dial/Number") == "+919999999999"
