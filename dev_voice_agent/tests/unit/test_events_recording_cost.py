"""Mocked unit tests for CallEventManager, S3RecordingWorker, and CostTracker."""

from __future__ import annotations

from typing import Any

import pytest

from app.config import PricingConfig, Settings
from app.db.repository import InMemoryCallRepository
from app.services.cost_tracker import CostTracker
from app.services.events import CallEvent, CallEventManager, wire_repository_handlers
from app.services.recording import S3RecordingWorker


def _settings(**overrides) -> Settings:
    defaults = {
        "S3_ENABLED": False,
        "S3_BUCKET": "swargaseema-call-recording",
        "AWS_REGION": "ap-south-1",
        "S3_SSE_ALGORITHM": "AES256",
        "S3_RETENTION_DAYS": 30,
        "S3_MAX_RETRIES": 2,
    }
    defaults.update(overrides)
    return Settings(_env_file=None, **defaults)


async def test_event_manager_success_dedup_overload_and_handler_failure() -> None:
    repo = InMemoryCallRepository()
    mgr = CallEventManager(maxsize=2)
    wire_repository_handlers(mgr, repo)

    async def _failing_handler(ev: CallEvent) -> None:
        raise RuntimeError("Simulated handler crash")

    mgr.register_handler("call_start", _failing_handler)

    # Overload / backpressure check before starting worker
    assert mgr.enqueue(CallEvent(event_id="ev-1", event_type="call_start", call_id="c-ev", payload={"caller_phone": "+919876543210"})) == "queued"
    assert mgr.enqueue(CallEvent(event_id="ev-1", event_type="call_start", call_id="c-ev")) == "duplicate"
    assert mgr.enqueue(CallEvent(event_id="ev-2", event_type="transcript", call_id="c-ev", payload={"role": "caller", "text": "Hi"})) == "queued"
    assert mgr.enqueue(CallEvent(event_id="ev-3", event_type="call_end", call_id="c-ev")) == "dropped_backpressure"
    assert mgr.duplicate_count == 1
    assert mgr.dropped_count == 1

    await mgr.start()
    await mgr.drain()
    # Enqueue call_end now that space cleared
    assert mgr.enqueue(CallEvent(event_id="ev-4", event_type="call_end", call_id="c-ev", payload={"status": "completed", "duration_seconds": 42.5})) == "queued"
    await mgr.stop()

    assert mgr.handler_error_count == 1  # Handler failure logged, worker survived
    call = await repo.get_call("c-ev")
    assert call is not None and call.status == "completed"
    tr = await repo.get_transcript("c-ev")
    assert tr is not None and len(tr.turns) == 1


async def test_s3_recording_worker_disabled_by_default_and_mocked_uploads() -> None:
    repo = InMemoryCallRepository()

    # Disabled by default — no AWS creds needed
    disabled_worker = S3RecordingWorker(_settings(), repository=repo)
    assert disabled_worker.is_enabled() is False
    assert disabled_worker.enqueue_upload("c-dis", b"RIFF") is False
    meta_disabled = await disabled_worker.upload_recording(call_id="c-dis", audio_bytes=b"1234")
    assert meta_disabled.upload_status == "disabled"

    # Mocked S3 client with transient failure -> retry -> success
    class MockS3Client:
        def __init__(self, fail_times: int = 0) -> None:
            self.fail_times = fail_times
            self.attempts = 0
            self.put_calls: list[dict[str, Any]] = []

        def put_object(self, **kwargs: Any) -> dict[str, Any]:
            self.attempts += 1
            self.put_calls.append(kwargs)
            if self.attempts <= self.fail_times:
                raise TimeoutError("Transient S3 timeout")
            return {"ETag": '"etag-123"'}

        def generate_presigned_url(self, operation: str, *, Params: dict[str, str], ExpiresIn: int) -> str:
            return f"https://s3.ap-south-1.amazonaws.com/{Params['Bucket']}/{Params['Key']}?X-Amz-Expires={ExpiresIn}"

    mock_s3 = MockS3Client(fail_times=1)
    ev_mgr = CallEventManager()
    worker = S3RecordingWorker(
        _settings(S3_ENABLED=True),
        repository=repo,
        event_manager=ev_mgr,
        s3_client=mock_s3,
    )
    meta = await worker.upload_recording(call_id="c-ok", audio_bytes=b"WAVEDATA", duration_seconds=12.0)
    assert meta.upload_status == "uploaded"
    assert meta.etag == '"etag-123"'
    assert mock_s3.attempts == 2
    put_kwargs = mock_s3.put_calls[-1]
    assert put_kwargs["Bucket"] == "swargaseema-call-recording"
    assert put_kwargs["ServerSideEncryption"] == "AES256"
    assert "ACL" not in put_kwargs  # Never public ACL
    assert put_kwargs["Metadata"]["retention-days"] == "30"

    # Presigned URL requires explicit authorization & respects short-lived TTL cap
    with pytest.raises(PermissionError):
        await worker.generate_presigned_url(meta.object_key, authorized=False)
    url = await worker.generate_presigned_url(meta.object_key, ttl_seconds=9999, authorized=True)
    assert "X-Amz-Expires=300" in url  # Clamped to S3_PRESIGNED_URL_TTL_SEC

    # Exhausted retries -> failed status
    always_fail_s3 = MockS3Client(fail_times=99)
    fail_worker = S3RecordingWorker(_settings(S3_ENABLED=True, S3_MAX_RETRIES=1), repository=repo, s3_client=always_fail_s3)
    meta_fail = await fail_worker.upload_recording(call_id="c-fail", audio_bytes=b"DATA")
    assert meta_fail.upload_status == "failed"
    assert always_fail_s3.attempts == 2


async def test_cost_tracker_calculations_zero_usage_and_configurable_pricing() -> None:
    repo = InMemoryCallRepository()
    pricing = PricingConfig(
        currency="INR",
        telephony_per_min=0.60,
        stt_per_min=0.40,
        tts_per_10k_chars=10.00,
        sarvam_llm_input_per_1m_tokens=20.00,
        sarvam_llm_output_per_1m_tokens=60.00,
        gemini_llm_input_per_1m_tokens=10.00,
        gemini_llm_output_per_1m_tokens=40.00,
        recording_per_gb_month=2.00,
    )
    tracker = CostTracker(_settings(), pricing=pricing, repository=repo)

    # Zero / missing usage does not raise division-by-zero
    zero_rec = await tracker.record_call_usage("c-zero")
    assert zero_rec.estimated.total_estimated_cost == 0.0
    assert zero_rec.estimated.cost_per_minute == 0.0
    assert zero_rec.confirmed_billing.reconciled is False

    # Call 1 (Sarvam LLM, 2 mins, 500 TTS chars, lead captured)
    r1 = await tracker.record_call_usage(
        "c-1",
        llm_provider="sarvam",
        telephony_duration_seconds=120.0,
        stt_audio_duration_seconds=90.0,
        tts_characters=500,
        llm_input_tokens=1000,
        llm_output_tokens=250,
        lead_successful=True,
    )
    # Expected: tel=1.20, stt=0.60, tts=0.50, in=0.02, out=0.015 => 2.335
    assert r1.estimated.telephony_cost == pytest.approx(1.2, abs=1e-6)
    assert r1.estimated.stt_cost == pytest.approx(0.6, abs=1e-6)
    assert r1.estimated.tts_cost == pytest.approx(0.5, abs=1e-6)
    assert r1.estimated.total_estimated_cost == pytest.approx(2.335, abs=1e-6)
    assert r1.confirmed_billing.llm_confirmed is None

    # Call 2 (Gemini LLM)
    r2 = await tracker.record_call_usage(
        "c-2",
        llm_provider="gemini",
        telephony_duration_seconds=60.0,
        stt_audio_duration_seconds=60.0,
        tts_characters=1000,
        llm_input_tokens=2000,
        llm_output_tokens=500,
        lead_successful=False,
    )
    assert r2.estimated.llm_output_cost == pytest.approx(0.02, abs=1e-6)

    summary = await tracker.get_usage_summary()
    assert summary.total_calls == 3
    assert summary.successful_leads == 1
    assert summary.cost_per_successful_lead == summary.total_estimated_cost
