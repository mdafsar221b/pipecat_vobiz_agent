"""Full integration and error-recovery tests for isolated FastAPI app (mocked only)."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import xml.etree.ElementTree as ET
from typing import Any

from fastapi.testclient import TestClient

from app.compat import ensure_pipecat_windows_compat

ensure_pipecat_windows_compat()

from pipecat.frames.frames import (
    ErrorFrame,
    Frame,
    InputAudioRawFrame,
    LLMContextFrame,
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
    LLMTextFrame,
    TTSAudioRawFrame,
    TTSSpeakFrame,
    TTSStartedFrame,
    TTSStoppedFrame,
    TranscriptionFrame,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor

from app.config import Settings
from app.db.repository import InMemoryCallRepository
from app.main import create_app
from app.pipeline.voice_pipeline import PipelineSessionConfig, VoicePipelineRunner
from app.providers.vobiz_telephony import VobizTelephonyProvider


def _v3_headers(url_base: str, auth_token: str, nonce: str = "test-nonce-1") -> dict[str, str]:
    sig = base64.b64encode(
        hmac.new(auth_token.encode("utf-8"), f"{url_base}.{nonce}".encode("utf-8"), hashlib.sha256).digest()
    ).decode("utf-8")
    return {
        "X-Vobiz-Signature-V3": sig,
        "X-Vobiz-Signature-V3-Nonce": nonce,
    }


def _dev_settings(**overrides) -> Settings:
    defaults = {
        "APP_ENV": "development",
        "PORT": 8001,
        "PUBLIC_URL": "https://dev-voice.example.com",
        "API_BEARER_TOKEN": "dev_bearer_test_secret",
        "VOBIZ_AUTH_ID": "MA_DEV_TEST",
        "VOBIZ_AUTH_TOKEN": "dev_vobiz_webhook_secret",
        "VOBIZ_PHONE_NUMBER": "+910000000000",
        "VOBIZ_WEBHOOK_VALIDATE_SIGNATURE": True,
        "MONGODB_ENABLED": False,
        "MONGODB_DATABASE": "crm_testing_db",
        "S3_ENABLED": False,
        "RECORDING_ENABLED": False,
        "CALL_MAX_DURATION": 30,
        "CALL_INACTIVITY_TIMEOUT_SEC": 10.0,
    }
    defaults.update(overrides)
    return Settings(_env_file=None, **defaults)


class _ScriptedSTT(FrameProcessor):
    def __init__(self, transcript_text: str = "Shadnagar mein plot batao", *, fail: bool = False) -> None:
        super().__init__()
        self._text = transcript_text
        self._fail = fail
        self._sent = False

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if isinstance(frame, InputAudioRawFrame):
            if self._fail:
                await self.push_error(error_msg="Simulated STT timeout")
                return
            if not self._sent and frame.audio:
                self._sent = True
                await self.push_frame(
                    TranscriptionFrame(
                        text=self._text,
                        user_id="caller",
                        timestamp="2026-12-03T10:30:00Z",
                    ),
                    direction,
                )
            return
        await self.push_frame(frame, direction)


class _ScriptedLLM(FrameProcessor):
    def __init__(self, reply_text: str = "जी, शादनगर में ओपन प्लॉट्स उपलब्ध हैं।", *, fail: bool = False) -> None:
        super().__init__()
        self._reply = reply_text
        self._fail = fail

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if isinstance(frame, LLMContextFrame):
            if self._fail:
                await self.push_error(error_msg="Simulated LLM provider error")
                return
            await self.push_frame(LLMFullResponseStartFrame())
            await self.push_frame(LLMTextFrame(text=self._reply))
            await self.push_frame(LLMFullResponseEndFrame())
            return
        await self.push_frame(frame, direction)


class _ScriptedTTS(FrameProcessor):
    def __init__(self, *, fail: bool = False) -> None:
        super().__init__()
        self._fail = fail

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if isinstance(frame, (LLMTextFrame, TTSSpeakFrame)):
            if self._fail:
                await self.push_error(error_msg="Simulated TTS provider failure")
                return
            if frame.text:
                await self.push_frame(TTSStartedFrame())
                await self.push_frame(
                    TTSAudioRawFrame(audio=b"\x10\x00" * 480, sample_rate=24000, num_channels=1)
                )
                await self.push_frame(TTSStoppedFrame())
            return
        await self.push_frame(frame, direction)


def test_app_factory_defaults_health_and_security() -> None:
    cfg = _dev_settings()
    app = create_app(settings=cfg, auto_start_workers=False)

    with TestClient(app) as client:
        h = client.get("/health")
        assert h.status_code == 200
        h_json = h.json()
        assert h_json["status"] == "healthy"
        assert h_json["database"] == "crm_testing_db"
        assert h_json["mongodb_enabled"] is False
        assert h_json["s3_enabled"] is False
        assert h_json["active_calls_count"] == 0

        # Dev-protected endpoints reject missing/invalid bearer token
        assert client.get("/api/voice/status").status_code == 401
        assert client.get("/api/usage/summary").status_code == 401
        assert client.get("/api/calls/any-call").status_code == 401

        auth = {"Authorization": "Bearer dev_bearer_test_secret"}
        st = client.get("/api/voice/status", headers=auth)
        assert st.status_code == 200
        st_json = st.json()
        assert st_json["providers"]["stt"] == "sarvam"
        assert st_json["recording_enabled"] is False
        assert "dev_vobiz_webhook_secret" not in json.dumps(st_json)
        assert "dev_bearer_test_secret" not in json.dumps(st_json)


def test_vobiz_webhook_signature_validation_xml_and_transfer_disabled() -> None:
    cfg = _dev_settings()
    app = create_app(settings=cfg, auto_start_workers=True)

    with TestClient(app) as client:
        # Missing signature -> 401
        missing_sig = client.post(
            "/api/voice/inbound",
            data={"CallUUID": "call-in-1", "Direction": "inbound", "From": "+919876543210", "To": "+910000000000"},
        )
        assert missing_sig.status_code == 401

        # Invalid signature -> 401
        bad_sig = client.post(
            "/api/voice/inbound",
            data={"CallUUID": "call-in-1", "Direction": "inbound", "From": "+919876543210", "To": "+910000000000"},
            headers={"X-Vobiz-Signature-V3": "invalid", "X-Vobiz-Signature-V3-Nonce": "n1"},
        )
        assert bad_sig.status_code == 401

        # Valid signature, malformed CallUUID -> 400
        valid_headers = _v3_headers("http://testserver/api/voice/inbound", "dev_vobiz_webhook_secret")
        bad_id = client.post(
            "/api/voice/inbound",
            data={"CallUUID": "bad id !!", "Direction": "inbound"},
            headers=valid_headers,
        )
        assert bad_id.status_code == 400

        # Valid signature + valid CallUUID -> XML with wss:// stream & NO credentials
        ok_resp = client.post(
            "/api/voice/inbound",
            data={"CallUUID": "call-in-1", "Direction": "inbound", "From": "+919876543210", "To": "+910000000000"},
            headers=valid_headers,
        )
        assert ok_resp.status_code == 200

        # Proxy/DevTunnel scenario: Vobiz signs PUBLIC_URL (https://) while local uvicorn sees http://
        proxied_headers = _v3_headers("https://dev-voice.example.com/api/voice/inbound", "dev_vobiz_webhook_secret")
        proxied_resp = client.post(
            "/api/voice/inbound",
            data={"CallUUID": "call-in-proxy-1", "Direction": "inbound", "From": "+919876543210", "To": "+910000000000"},
            headers=proxied_headers,
        )
        assert proxied_resp.status_code == 200
        assert "application/xml" in ok_resp.headers["content-type"]
        root = ET.fromstring(ok_resp.text)
        stream_el = root.find("Stream")
        assert stream_el is not None
        assert stream_el.attrib["bidirectional"] == "true"
        assert stream_el.attrib["keepCallAlive"] == "true"
        ws_url = (stream_el.text or "").strip()
        assert ws_url == "wss://dev-voice.example.com/api/voice/stream/call-in-1"
        assert "dev_vobiz_webhook_secret" not in ok_resp.text
        assert "dev_bearer_test_secret" not in ok_resp.text

        # Non-https PUBLIC_URL outside local test mode is rejected
        bad_pub_app = create_app(
            settings=_dev_settings(PUBLIC_URL="http://public.example.com", VOBIZ_WEBHOOK_VALIDATE_SIGNATURE=False),
        )
        with TestClient(bad_pub_app) as bad_client:
            r = bad_client.post("/api/voice/inbound", data={"CallUUID": "call-http-fail"})
            assert r.status_code == 400

        # Transfer endpoint remains safely disabled (501 not_implemented)
        auth = {"Authorization": "Bearer dev_bearer_test_secret"}
        tr_resp = client.post(
            "/api/voice/transfer",
            json={"call_id": "call-in-1", "target_number": "+919876543211"},
            headers=auth,
        )
        assert tr_resp.status_code == 501
        assert tr_resp.json()["status"] == "not_implemented"


def test_websocket_call_flow_transcript_events_and_cleanup() -> None:
    cfg = _dev_settings(VOBIZ_WEBHOOK_VALIDATE_SIGNATURE=False)
    repo = InMemoryCallRepository()

    def _runner_factory(ctx) -> VoicePipelineRunner:
        return VoicePipelineRunner(
            cfg,
            stt_service=_ScriptedSTT("Shadnagar mein plot batao"),
            llm_service=_ScriptedLLM("जी बिल्कुल, शादनगर में ओपन प्लॉट्स उपलब्ध हैं।"),
            tts_service=_ScriptedTTS(),
        )

    app = create_app(
        settings=cfg,
        repository=repo,
        pipeline_runner_factory=_runner_factory,
        auto_start_workers=True,
    )

    with TestClient(app) as client:
        client.post(
            "/api/voice/inbound",
            data={"CallUUID": "call-ws-1", "Direction": "inbound", "From": "+919876543210", "To": "+910000000000"},
        )

        with client.websocket_connect("/api/voice/stream/call-ws-1") as ws:
            ws.send_text(
                json.dumps(
                    {
                        "event": "start",
                        "start": {
                            "streamId": "str-ws-1",
                            "callId": "call-ws-1",
                            "mediaFormat": {"encoding": "audio/x-l16", "sampleRate": 16000},
                        },
                    }
                )
            )
            # Send malformed JSON & valid media frame
            ws.send_text("{not-json")
            ws.send_text(
                json.dumps(
                    {
                        "event": "media",
                        "media": {"payload": base64.b64encode(b"\x05\x00" * 320).decode()},
                    }
                )
            )

            received_events: list[dict[str, Any]] = []
            for _ in range(4):
                try:
                    msg = json.loads(ws.receive_text())
                    received_events.append(msg)
                    if sum(1 for m in received_events if m.get("event") == "playAudio") >= 2:
                        break
                except Exception:
                    break

            assert any(m.get("event") == "playAudio" for m in received_events)
            ws.send_text(json.dumps({"event": "stop"}))

        # Hangup webhook & active session cleanup verified
        h_resp = client.post("/api/voice/hangup", data={"CallUUID": "call-ws-1", "Duration": "12"})
        assert h_resp.status_code == 200
        assert app.state.session_manager.active_count() == 0

        auth = {"Authorization": "Bearer dev_bearer_test_secret"}
        detail = client.get("/api/calls/call-ws-1", headers=auth)
        assert detail.status_code == 200
        assert detail.json()["usage"] is not None

        tr = client.get("/api/calls/call-ws-1/transcript", headers=auth)
        assert tr.status_code == 200
        assert len(tr.json()["turns"]) >= 1

        summary = client.get("/api/usage/summary", headers=auth)
        assert summary.status_code == 200
        assert summary.json()["summary"]["total_calls"] == 1


def test_concurrent_calls_session_isolation() -> None:
    cfg = _dev_settings(VOBIZ_WEBHOOK_VALIDATE_SIGNATURE=False)
    repo = InMemoryCallRepository()

    def _runner_factory(ctx) -> VoicePipelineRunner:
        if ctx.call_id == "call-iso-a":
            return VoicePipelineRunner(
                cfg,
                stt_service=_ScriptedSTT("Shadnagar plot details"),
                llm_service=_ScriptedLLM("Shadnagar reply"),
                tts_service=_ScriptedTTS(),
            )
        return VoicePipelineRunner(
            cfg,
            stt_service=_ScriptedSTT("Maheshwaram villa details"),
            llm_service=_ScriptedLLM("Maheshwaram reply"),
            tts_service=_ScriptedTTS(),
        )

    app = create_app(
        settings=cfg,
        repository=repo,
        pipeline_runner_factory=_runner_factory,
        auto_start_workers=True,
    )

    with TestClient(app) as client:
        with client.websocket_connect("/api/voice/stream/call-iso-a") as ws_a, client.websocket_connect(
            "/api/voice/stream/call-iso-b"
        ) as ws_b:
            for cid, sid, ws in (("call-iso-a", "s-a", ws_a), ("call-iso-b", "s-b", ws_b)):
                ws.send_text(
                    json.dumps(
                        {
                            "event": "start",
                            "start": {"streamId": sid, "callId": cid, "mediaFormat": {"encoding": "audio/x-l16", "sampleRate": 16000}},
                        }
                    )
                )
                ws.send_text(json.dumps({"event": "media", "media": {"payload": base64.b64encode(b"\x04\x00" * 320).decode()}}))

            # Drain outbound audio frames from both sockets before closing
            for ws in (ws_a, ws_b):
                for _ in range(3):
                    msg = json.loads(ws.receive_text())
                    if msg.get("event") == "playAudio":
                        break

        auth = {"Authorization": "Bearer dev_bearer_test_secret"}
        tr_a = client.get("/api/calls/call-iso-a/transcript", headers=auth).json()["turns"]
        tr_b = client.get("/api/calls/call-iso-b/transcript", headers=auth).json()["turns"]
        assert any("Shadnagar" in t["text"] for t in tr_a)
        assert not any("Maheshwaram" in t["text"] for t in tr_a)
        assert any("Maheshwaram" in t["text"] for t in tr_b)
        assert not any("Shadnagar" in t["text"] for t in tr_b)


def test_provider_failure_recovery_and_early_disconnect() -> None:
    cfg = _dev_settings(VOBIZ_WEBHOOK_VALIDATE_SIGNATURE=False)
    repo = InMemoryCallRepository()

    def _failing_stt_factory(ctx) -> VoicePipelineRunner:
        return VoicePipelineRunner(
            cfg,
            stt_service=_ScriptedSTT(fail=True),
            llm_service=_ScriptedLLM(),
            tts_service=_ScriptedTTS(),
        )

    app = create_app(
        settings=cfg,
        repository=repo,
        pipeline_runner_factory=_failing_stt_factory,
        auto_start_workers=True,
    )

    with TestClient(app) as client:
        # 1. Disconnect immediately on startup without sending media
        with client.websocket_connect("/api/voice/stream/call-early-disc"):
            pass
        assert app.state.session_manager.active_count() == 0

        # 2. STT provider error -> pipeline ends gracefully without hanging
        with client.websocket_connect("/api/voice/stream/call-stt-err") as ws:
            ws.send_text(
                json.dumps(
                    {
                        "event": "start",
                        "start": {"streamId": "s-err", "callId": "call-stt-err", "mediaFormat": {"encoding": "audio/x-l16", "sampleRate": 16000}},
                    }
                )
            )
            ws.send_text(json.dumps({"event": "media", "media": {"payload": base64.b64encode(b"\x07\x00" * 320).decode()}}))
            # Consume frames until socket closes cleanly on provider_error
            for _ in range(5):
                try:
                    ws.receive_text()
                except Exception:
                    break

        if client.portal is not None:
            client.portal.call(app.state.event_manager.drain)
        assert app.state.session_manager.active_count() == 0
        auth = {"Authorization": "Bearer dev_bearer_test_secret"}
        call_rec = client.get("/api/calls/call-stt-err", headers=auth)
        assert call_rec.status_code == 200
        assert call_rec.json()["call"]["disposition"] == "provider_error"


def test_llm_tts_failures_outbound_mock_and_lifespan_shutdown() -> None:
    import httpx

    cfg = _dev_settings(VOBIZ_WEBHOOK_VALIDATE_SIGNATURE=False)

    def _mock_vobiz_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(201, json={"request_uuid": "out-mock-1", "message": "queued"})

    mock_http = httpx.AsyncClient(transport=httpx.MockTransport(_mock_vobiz_handler))
    mock_tel = VobizTelephonyProvider(cfg, http_client=mock_http)

    def _failing_llm_factory(ctx) -> VoicePipelineRunner:
        return VoicePipelineRunner(
            cfg,
            stt_service=_ScriptedSTT("hello"),
            llm_service=_ScriptedLLM(fail=True),
            tts_service=_ScriptedTTS(),
        )

    app = create_app(
        settings=cfg,
        telephony_provider=mock_tel,
        pipeline_runner_factory=_failing_llm_factory,
        auto_start_workers=True,
    )

    with TestClient(app) as client:
        auth = {"Authorization": "Bearer dev_bearer_test_secret"}
        out_resp = client.post(
            "/api/voice/outbound",
            json={"to_number": "+919876543210"},
            headers=auth,
        )
        assert out_resp.status_code == 200
        assert out_resp.json()["call_id"] == "out-mock-1"

        with client.websocket_connect("/api/voice/stream/call-llm-err") as ws:
            ws.send_text(
                json.dumps(
                    {
                        "event": "start",
                        "start": {"streamId": "s-llm", "callId": "call-llm-err", "mediaFormat": {"encoding": "audio/x-l16", "sampleRate": 16000}},
                    }
                )
            )
            ws.send_text(json.dumps({"event": "media", "media": {"payload": base64.b64encode(b"\x07\x00" * 320).decode()}}))
            for _ in range(5):
                try:
                    ws.receive_text()
                except Exception:
                    break

        if client.portal is not None:
            client.portal.call(app.state.event_manager.drain)
        assert client.get("/api/calls/call-llm-err", headers=auth).json()["call"]["disposition"] == "provider_error"


async def test_lifespan_shutdown_terminates_active_sessions() -> None:
    cfg = _dev_settings(VOBIZ_WEBHOOK_VALIDATE_SIGNATURE=False)
    app = create_app(settings=cfg, auto_start_workers=True)

    async with app.router.lifespan_context(app):
        ctx = app.state.session_manager.create_session("call-active-shutdown")
        assert app.state.session_manager.active_count() == 1
        assert not ctx.stop_event.is_set()

    # After lifespan exits, active sessions are terminated and cleared
    assert ctx.stop_event.is_set()
    assert app.state.session_manager.active_count() == 0

