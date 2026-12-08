"""Mocked unit tests for development-only call & usage API endpoints and auth."""

from __future__ import annotations

import httpx

from app.api.dev_routes import create_dev_app
from app.config import Settings
from app.db.models import CallRecord, RecordingMetadata, TranscriptTurnRecord
from app.db.repository import InMemoryCallRepository
from app.services.cost_tracker import CostTracker
from app.services.recording import S3RecordingWorker


def _dev_settings(**overrides) -> Settings:
    defaults = {
        "APP_ENV": "development",
        "API_BEARER_TOKEN": "dev_secret_token_for_tests",
        "MONGODB_ENABLED": False,
        "MONGODB_DATABASE": "crm_testing_db",
        "S3_ENABLED": False,
    }
    defaults.update(overrides)
    return Settings(_env_file=None, **defaults)


async def test_dev_api_auth_and_endpoints_mocked() -> None:
    repo = InMemoryCallRepository()
    cfg = _dev_settings(S3_ENABLED=True)
    tracker = CostTracker(cfg, repository=repo)

    class MockS3:
        def put_object(self, **kwargs):
            return {"ETag": '"etag-api"'}

        def generate_presigned_url(self, op, *, Params, ExpiresIn):
            return f"https://s3.ap-south-1.amazonaws.com/{Params['Bucket']}/{Params['Key']}?Expires={ExpiresIn}"

    worker = S3RecordingWorker(cfg, repository=repo, s3_client=MockS3())
    await repo.upsert_call(
        CallRecord(
            call_id="call-api-1",
            caller_phone="+919876543210",
            status="completed",
            lead_id="LEAD-1",
            lead_successful=True,
            duration_seconds=60.0,
            metadata={"owner": "operator_a"},
        )
    )
    await repo.append_transcript_turn(
        "call-api-1",
        TranscriptTurnRecord(turn_id="t1", role="caller", text="नमस्ते प्लॉट की जानकारी चाहिए"),
    )
    await worker.upload_recording(call_id="call-api-1", audio_bytes=b"AUDIO", duration_seconds=60.0)
    await tracker.record_call_usage(
        "call-api-1",
        telephony_duration_seconds=60.0,
        tts_characters=200,
        lead_successful=True,
    )

    app = create_dev_app(
        settings=cfg,
        repository=repo,
        cost_tracker=tracker,
        recording_worker=worker,
    )

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        # Health endpoint
        h = await client.get("/health")
        assert h.status_code == 200
        assert h.json()["database"] == "crm_testing_db"

        # Unauthenticated rejected
        unauth = await client.get("/api/usage/summary")
        assert unauth.status_code == 401

        bad_auth = await client.get("/api/usage/summary", headers={"Authorization": "Bearer wrong"})
        assert bad_auth.status_code == 401

        auth_headers = {"Authorization": "Bearer dev_secret_token_for_tests"}

        # Call ownership mismatch rejected
        wrong_owner = await client.get(
            "/api/calls/call-api-1",
            headers={**auth_headers, "X-Operator": "operator_b"},
        )
        assert wrong_owner.status_code == 403

        # Authorized call list & detail
        calls_list = await client.get("/api/calls?limit=10", headers=auth_headers)
        assert calls_list.status_code == 200
        assert calls_list.json()["total"] == 1
        assert calls_list.json()["calls"][0]["call_id"] == "call-api-1"

        detail = await client.get(
            "/api/calls/call-api-1",
            headers={**auth_headers, "X-Operator": "operator_a"},
        )
        assert detail.status_code == 200
        assert detail.json()["call"]["lead_id"] == "LEAD-1"

        # Transcript
        tr = await client.get("/api/calls/call-api-1/transcript", headers=auth_headers)
        assert tr.status_code == 200
        assert len(tr.json()["turns"]) == 1

        # Recording metadata without presigned URL by default
        rec = await client.get("/api/calls/call-api-1/recording", headers=auth_headers)
        assert rec.status_code == 200
        assert rec.json()["presigned_url"] is None
        assert rec.json()["recording"]["sse_algorithm"] == "AES256"

        # Recording with short-lived presigned URL
        rec_url = await client.get(
            "/api/calls/call-api-1/recording?include_presigned_url=true",
            headers=auth_headers,
        )
        assert rec_url.status_code == 200
        assert "Expires=300" in rec_url.json()["presigned_url"]

        # Usage summary
        summary = await client.get("/api/usage/summary", headers=auth_headers)
        assert summary.status_code == 200
        assert summary.json()["summary"]["total_calls"] == 1
        assert summary.json()["summary"]["successful_leads"] == 1


async def test_dev_api_rejects_placeholder_token() -> None:
    cfg = _dev_settings(API_BEARER_TOKEN="replace_with_dev_api_bearer_token")
    app = create_dev_app(settings=cfg)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/usage/summary", headers={"Authorization": "Bearer replace_with_dev_api_bearer_token"})
        assert resp.status_code == 503


async def test_local_recording_audio_endpoint_auth_and_serving(tmp_path) -> None:
    repo = InMemoryCallRepository()
    rec_dir = tmp_path / "recordings"
    rec_dir.mkdir(parents=True, exist_ok=True)
    wav_bytes = b"RIFF\x24\x00\x00\x00WAVEfmt \x10\x00\x00\x00\x01\x00\x01\x00\x80>\x00\x00\x00}\x00\x00\x02\x00\x10\x00data\x00\x00\x00\x00"
    (rec_dir / "call-local-1.wav").write_bytes(wav_bytes)

    cfg = _dev_settings(LOCAL_RECORDING_ENABLED=True, LOCAL_RECORDINGS_DIR=str(rec_dir))
    await repo.upsert_call(CallRecord(call_id="call-local-1", status="completed"))
    await repo.save_recording_metadata(
        RecordingMetadata(
            call_id="call-local-1",
            bucket="local-dev",
            object_key="call-local-1.wav",
            upload_status="local_saved",
            size_bytes=len(wav_bytes),
        )
    )
    app = create_dev_app(settings=cfg, repository=repo)
    auth = {"Authorization": "Bearer dev_secret_token_for_tests"}

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get("/api/calls/call-local-1/recording/audio")).status_code == 401
        meta_resp = await client.get("/api/calls/call-local-1/recording", headers=auth)
        assert meta_resp.status_code == 200
        assert meta_resp.json()["local_audio_available"] is True

        audio_resp = await client.get("/api/calls/call-local-1/recording/audio", headers=auth)
        assert audio_resp.status_code == 200
        assert audio_resp.headers["content-type"].startswith("audio/wav")
        assert audio_resp.content == wav_bytes

        bad_resp = await client.get("/api/calls/..%2Fsecret/recording/audio", headers=auth)
        assert bad_resp.status_code == 404
