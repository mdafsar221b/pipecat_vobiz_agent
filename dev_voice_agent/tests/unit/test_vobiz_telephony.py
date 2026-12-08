"""Mocked unit tests for VobizTelephonyProvider and webhook signature verification."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import xml.etree.ElementTree as ET

import httpx
import pytest

from app.config import Settings
from app.providers.vobiz_telephony import VobizTelephonyProvider, verify_vobiz_signature


def _dev_settings(**overrides) -> Settings:
    return Settings(
        _env_file=None,
        VOBIZ_AUTH_ID="MA_TEST_ID",
        VOBIZ_AUTH_TOKEN="test_vobiz_secret_token",
        VOBIZ_PHONE_NUMBER="+918071583794",
        **overrides,
    )


def test_verify_vobiz_signature_v3_v2_v1() -> None:
    token = "test_vobiz_secret_token"
    url = "https://dev.example.com/api/voice/inbound?foo=bar"
    clean = "https://dev.example.com/api/voice/inbound"

    nonce_v3 = "nonce-123"
    sig_v3 = base64.b64encode(
        hmac.new(token.encode(), f"{clean}.{nonce_v3}".encode(), hashlib.sha256).digest()
    ).decode()
    assert verify_vobiz_signature(
        auth_token=token,
        base_url=url,
        headers={"X-Vobiz-Signature-V3": sig_v3, "X-Vobiz-Signature-V3-Nonce": nonce_v3},
    )
    assert not verify_vobiz_signature(
        auth_token=token,
        base_url=url,
        headers={"X-Vobiz-Signature-V3": "tampered", "X-Vobiz-Signature-V3-Nonce": nonce_v3},
    )

    nonce_v2 = "nonce-456"
    sig_v2 = base64.b64encode(
        hmac.new(token.encode(), f"{clean}{nonce_v2}".encode(), hashlib.sha256).digest()
    ).decode()
    assert verify_vobiz_signature(
        auth_token=token,
        base_url=url,
        headers={"X-Vobiz-Signature-V2": sig_v2, "X-Vobiz-Signature-V2-Nonce": nonce_v2},
    )

    sig_v1 = base64.b64encode(hmac.new(token.encode(), clean.encode(), hashlib.sha1).digest()).decode()
    assert verify_vobiz_signature(
        auth_token=token,
        base_url=url,
        headers={"X-Vobiz-Signature": sig_v1},
    )
    assert not verify_vobiz_signature(auth_token=token, base_url=url, headers={})


async def test_answer_call_returns_valid_vobiz_xml() -> None:
    provider_no_rec = VobizTelephonyProvider(_dev_settings(RECORDING_ENABLED=False))
    xml_no_rec = await provider_no_rec.answer_call(
        "call-100",
        "wss://dev.example.com/api/voice/stream/call-100",
    )
    assert ET.fromstring(xml_no_rec).find("Record") is None

    provider = VobizTelephonyProvider(_dev_settings(RECORDING_ENABLED=True))
    xml_str = await provider.answer_call(
        "call-101",
        "wss://dev.example.com/api/voice/stream/call-101?dir=inbound&token=abc",
        status_callback_url="https://dev.example.com/api/voice/callback",
        recording_callback_url="https://dev.example.com/api/voice/recording-callback",
    )
    root = ET.fromstring(xml_str)
    assert root.tag == "Response"
    assert root.find("Record") is not None
    stream = root.find("Stream")
    assert stream is not None
    assert stream.attrib["bidirectional"] == "true"
    assert stream.attrib["keepCallAlive"] == "true"
    assert stream.attrib["contentType"] == "audio/x-l16;rate=16000"
    assert "dir=inbound&token=abc" in (stream.text or "")


async def test_connect_audio_stream_handles_start_event_variants() -> None:
    provider = VobizTelephonyProvider(_dev_settings())

    class FakeWS:
        def __init__(self, msg: dict) -> None:
            self._msg = json.dumps(msg)

        async def receive_text(self) -> str:
            return self._msg

    standard = await provider.connect_audio_stream(
        "call-1",
        FakeWS(
            {
                "event": "start",
                "start": {
                    "streamId": "str-1",
                    "callId": "call-1",
                    "mediaFormat": {"encoding": "audio/x-l16", "sampleRate": 16000},
                },
            }
        ),
    )
    assert standard == {
        "call_id": "call-1",
        "stream_id": "str-1",
        "encoding": "audio/x-l16",
        "sample_rate": 16000,
    }

    top_level_sid = await provider.connect_audio_stream(
        "call-2",
        FakeWS(
            {
                "event": "start",
                "streamId": "str-top",
                "start": {"callId": "call-2", "mediaFormat": {"encoding": "audio/x-mulaw", "sampleRate": 8000}},
            }
        ),
    )
    assert top_level_sid["stream_id"] == "str-top"
    assert top_level_sid["encoding"] == "audio/x-mulaw"


async def test_vobiz_rest_calls_and_disabled_transfer() -> None:
    seen_requests: list[tuple[str, str, dict | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode()) if request.content else None
        seen_requests.append((request.method, str(request.url), body))
        assert request.headers["X-Auth-ID"] == "MA_TEST_ID"
        assert request.headers["X-Auth-Token"] == "test_vobiz_secret_token"

        if request.method == "POST" and request.url.path.endswith("/Call/"):
            return httpx.Response(201, json={"request_uuid": "req-uuid-999", "message": "call fired"})
        if request.method == "GET" and "status=live" in str(request.url):
            return httpx.Response(
                200,
                json={
                    "call_uuid": "req-uuid-999",
                    "call_status": "in-progress",
                    "direction": "inbound",
                    "from": "+919876543210",
                    "to": "+918071583794",
                },
            )
        if request.method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = VobizTelephonyProvider(_dev_settings(), http_client=client)

        placed = await provider.place_outbound_call(
            to_number="+919876543210",
            answer_url="https://dev.example.com/api/voice/outbound",
            hangup_url="https://dev.example.com/api/voice/hangup",
        )
        assert placed.ok is True
        assert placed.call_id == "req-uuid-999"

        status = await provider.get_call_status("req-uuid-999")
        assert status.status == "in-progress"
        assert status.direction == "inbound"

        hung = await provider.hangup_call("req-uuid-999")
        assert hung.ok is True
        assert hung.status == "terminated"

        with pytest.raises(NotImplementedError):
            await provider.transfer_call("req-uuid-999", "+919999999999")

    assert any("status=live" in url for _, url, _ in seen_requests)


def test_build_pipecat_vobiz_serializer() -> None:
    from pipecat_vobiz import VobizFrameSerializer

    provider = VobizTelephonyProvider(_dev_settings())
    serializer = provider.build_pipecat_serializer(
        stream_id="stream-1",
        call_id="call-1",
        encoding="audio/x-l16",
        sample_rate=16000,
    )
    assert isinstance(serializer, VobizFrameSerializer)
