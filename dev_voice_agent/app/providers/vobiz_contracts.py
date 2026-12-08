"""Vobiz telephony webhook, XML, and bidirectional WebSocket protocol contracts.

Verified against installed ``pipecat-vobiz==0.1.1`` and Vobiz documentation.
"""

from __future__ import annotations

from html import escape
from typing import Any, Literal

from pydantic import BaseModel, Field


class VobizAnswerWebhookPayload(BaseModel):
    """Normalized parameters sent by Vobiz to the answer/hangup/stream webhooks."""

    call_uuid: str = Field(description="Unique Vobiz call identifier (CallUUID).")
    direction: Literal["inbound", "outbound"] = Field(default="inbound")
    call_status: str = Field(default="in-progress")
    from_number: str = Field(default="", description="Caller phone number (From).")
    to_number: str = Field(default="", description="Dialed phone number / DID (To).")
    hangup_cause: str | None = Field(default=None)
    hangup_source: str | None = Field(default=None)
    duration: int | None = Field(default=None, ge=0)
    recording_url: str | None = Field(default=None)
    raw: dict[str, Any] = Field(default_factory=dict)

    @classmethod
    def from_vobiz_params(cls, params: dict[str, Any]) -> "VobizAnswerWebhookPayload":
        """Parse case-insensitive Vobiz form/query parameters without inventing fields."""
        call_uuid = str(
            params.get("CallUUID")
            or params.get("call_uuid")
            or params.get("callUUID")
            or params.get("CallId")
            or params.get("callId")
            or ""
        ).strip()
        raw_dir = str(params.get("Direction") or params.get("direction") or "inbound").strip().lower()
        direction: Literal["inbound", "outbound"] = "outbound" if raw_dir == "outbound" else "inbound"
        raw_dur = params.get("Duration") or params.get("duration")
        duration = int(raw_dur) if raw_dur is not None and str(raw_dur).isdigit() else None
        return cls(
            call_uuid=call_uuid,
            direction=direction,
            call_status=str(params.get("CallStatus") or params.get("Status") or "in-progress").strip(),
            from_number=str(params.get("From") or params.get("from") or "").strip(),
            to_number=str(params.get("To") or params.get("to") or "").strip(),
            hangup_cause=params.get("HangupCause") or params.get("hangup_cause"),
            hangup_source=params.get("HangupSource") or params.get("hangup_source"),
            duration=duration,
            recording_url=params.get("RecordUrl") or params.get("RecordingUrl") or params.get("recording_url"),
            raw=dict(params),
        )


class VobizMediaFormat(BaseModel):
    """Media format nested inside Vobiz WebSocket ``start`` event."""

    encoding: Literal["audio/x-mulaw", "audio/x-l16"] = "audio/x-l16"
    sample_rate: int = Field(default=16000, alias="sampleRate")

    model_config = {"populate_by_name": True}


class VobizStartDetail(BaseModel):
    """``start`` payload object inside Vobiz WebSocket ``start`` event."""

    stream_id: str = Field(alias="streamId")
    call_id: str | None = Field(default=None, alias="callId")
    media_format: VobizMediaFormat = Field(default_factory=VobizMediaFormat, alias="mediaFormat")

    model_config = {"populate_by_name": True}


class VobizStartEvent(BaseModel):
    """Initial WebSocket event sent by Vobiz when bidirectional stream opens."""

    event: Literal["start"] = "start"
    stream_id: str | None = Field(default=None, alias="streamId")
    start: VobizStartDetail

    model_config = {"populate_by_name": True}

    def resolved_stream_id(self) -> str:
        return self.start.stream_id or self.stream_id or ""


class VobizMediaPayload(BaseModel):
    """Audio chunk payload inside Vobiz ``media`` and ``playAudio`` messages."""

    content_type: str | None = Field(default=None, alias="contentType")
    sample_rate: int | None = Field(default=None, alias="sampleRate")
    payload: str

    model_config = {"populate_by_name": True}


class VobizMediaEvent(BaseModel):
    """Inbound WebSocket ``media`` frame from Vobiz containing base64-encoded audio."""

    event: Literal["media"] = "media"
    stream_id: str | None = Field(default=None, alias="streamId")
    media: VobizMediaPayload

    model_config = {"populate_by_name": True}


class VobizPlayAudioCommand(BaseModel):
    """Outbound WebSocket ``playAudio`` command sent to Vobiz."""

    event: Literal["playAudio"] = "playAudio"
    stream_id: str = Field(alias="streamId")
    media: VobizMediaPayload

    model_config = {"populate_by_name": True}


class VobizClearAudioCommand(BaseModel):
    """Outbound WebSocket ``clearAudio`` command used to stop playback on interruption."""

    event: Literal["clearAudio"] = "clearAudio"
    stream_id: str = Field(alias="streamId")

    model_config = {"populate_by_name": True}


def build_vobiz_stream_xml(
    *,
    ws_url: str,
    content_type: str = "audio/x-l16;rate=16000",
    status_callback_url: str = "",
    record_session: bool = False,
    recording_callback_url: str = "",
    max_duration_seconds: int = 900,
) -> str:
    """Build valid VobizXML ``<Response>`` for bidirectional WebSocket streaming."""
    lines = ['<?xml version="1.0" encoding="UTF-8"?>', "<Response>"]
    if record_session and recording_callback_url:
        lines.append(
            f'    <Record recordSession="true" playBeep="false" '
            f'maxLength="{int(max_duration_seconds)}" redirect="false" '
            f'callbackUrl="{escape(recording_callback_url, quote=True)}" callbackMethod="POST"/>'
        )
    status_attrs = ""
    if status_callback_url:
        status_attrs = (
            f' statusCallbackUrl="{escape(status_callback_url, quote=True)}" '
            f'statusCallbackMethod="POST"'
        )
    lines.extend(
        [
            f'    <Stream bidirectional="true" audioTrack="inbound" keepCallAlive="true" '
            f'contentType="{escape(content_type, quote=True)}"{status_attrs}>',
            f"        {escape(ws_url, quote=True)}",
            "    </Stream>",
            "    <Hangup/>",
            "</Response>",
        ]
    )
    return "\n".join(lines)


def build_vobiz_transfer_xml(target_number: str, announcement: str = "") -> str:
    """Build valid VobizXML ``<Response>`` for transferring an active call to a human agent."""
    lines = ['<?xml version="1.0" encoding="UTF-8"?>', "<Response>"]
    if announcement.strip():
        lines.append(f"    <Speak>{escape(announcement.strip())}</Speak>")
    lines.extend(
        [
            "    <Dial>",
            f"        <Number>{escape(target_number.strip())}</Number>",
            "    </Dial>",
            "</Response>",
        ]
    )
    return "\n".join(lines)
