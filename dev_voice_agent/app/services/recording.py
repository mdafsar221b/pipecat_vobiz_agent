"""Background private S3 recording worker (disabled by default, private objects only)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any

from loguru import logger

from app.config import Settings, is_placeholder_secret
from app.db.models import RecordingMetadata, utc_now
from app.db.repository import CallRepositoryProtocol
from app.services.events import CallEvent, CallEventManager


class S3RecordingWorker:
    """Uploads development call recordings privately to S3 with SSE and retention metadata.

    - Disabled by default unless ``settings.S3_ENABLED`` is True.
    - Never sets public ACLs and never stores public recording URLs.
    - Never touches or migrates production recordings.
    """

    def __init__(
        self,
        settings: Settings,
        *,
        repository: CallRepositoryProtocol | None = None,
        event_manager: CallEventManager | None = None,
        s3_client: Any | None = None,
    ) -> None:
        self._settings = settings
        self._repository = repository
        self._event_manager = event_manager
        self._injected_s3_client = s3_client
        self._queue: asyncio.Queue[tuple[str, bytes, float, str]] = asyncio.Queue(maxsize=100)
        self._worker_task: asyncio.Task[None] | None = None
        self._running = False

    def is_enabled(self) -> bool:
        if not self._settings.S3_ENABLED:
            return False
        if self._injected_s3_client is not None:
            return True
        ak = self._settings.AWS_ACCESS_KEY_ID.get_secret_value()
        sk = self._settings.AWS_SECRET_ACCESS_KEY.get_secret_value()
        return not (is_placeholder_secret(ak) or is_placeholder_secret(sk))

    def _get_s3_client(self) -> Any:
        if self._injected_s3_client is not None:
            return self._injected_s3_client
        import boto3

        return boto3.client(
            "s3",
            region_name=self._settings.AWS_REGION,
            aws_access_key_id=self._settings.AWS_ACCESS_KEY_ID.get_secret_value(),
            aws_secret_access_key=self._settings.AWS_SECRET_ACCESS_KEY.get_secret_value(),
        )

    @staticmethod
    def build_object_key(call_id: str, *, timestamp: datetime | None = None) -> str:
        ts = timestamp or datetime.now(timezone.utc)
        return f"dev-recordings/{ts.strftime('%Y/%m/%d')}/{call_id}.wav"

    def enqueue_upload(
        self,
        call_id: str,
        audio_bytes: bytes,
        *,
        duration_seconds: float = 0.0,
        content_type: str = "audio/wav",
    ) -> bool:
        """Queue a recording upload asynchronously without blocking audio processing."""
        if not self.is_enabled():
            return False
        try:
            self._queue.put_nowait((call_id, audio_bytes, duration_seconds, content_type))
            return True
        except asyncio.QueueFull:
            logger.warning(f"S3RecordingWorker queue full; skipping upload for {call_id}")
            return False

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._worker_task = asyncio.create_task(self._worker_loop())

    async def stop(self) -> None:
        self._running = False
        if self._worker_task is not None:
            if not self._queue.empty():
                try:
                    await asyncio.wait_for(self._queue.join(), timeout=5.0)
                except asyncio.TimeoutError:
                    pass
            self._worker_task.cancel()
            await asyncio.gather(self._worker_task, return_exceptions=True)
            self._worker_task = None

    async def _worker_loop(self) -> None:
        while self._running or not self._queue.empty():
            try:
                call_id, audio_bytes, duration_sec, content_type = await asyncio.wait_for(
                    self._queue.get(), timeout=0.1
                )
            except asyncio.TimeoutError:
                continue
            except asyncio.CancelledError:
                break
            try:
                await self.upload_recording(
                    call_id=call_id,
                    audio_bytes=audio_bytes,
                    duration_seconds=duration_sec,
                    content_type=content_type,
                )
            finally:
                self._queue.task_done()

    async def upload_recording(
        self,
        *,
        call_id: str,
        audio_bytes: bytes,
        duration_seconds: float = 0.0,
        content_type: str = "audio/wav",
        object_key: str | None = None,
    ) -> RecordingMetadata:
        """Upload recording bytes privately to S3 with SSE, retention tags, and bounded retries."""
        key = object_key or self.build_object_key(call_id)
        meta = RecordingMetadata(
            call_id=call_id,
            bucket=self._settings.S3_BUCKET,
            object_key=key,
            region=self._settings.AWS_REGION,
            sse_algorithm=self._settings.S3_SSE_ALGORITHM,
            retention_days=self._settings.S3_RETENTION_DAYS,
            size_bytes=len(audio_bytes),
            duration_seconds=duration_seconds,
            content_type=content_type,
            upload_status="disabled",
        )

        if not self.is_enabled():
            if self._repository is not None:
                await self._repository.save_recording_metadata(meta)
            return meta

        client = self._get_s3_client()
        meta.upload_status = "pending"
        last_err: str | None = None

        for attempt in range(self._settings.S3_MAX_RETRIES + 1):
            try:
                put_kwargs = {
                    "Bucket": self._settings.S3_BUCKET,
                    "Key": key,
                    "Body": audio_bytes,
                    "ContentType": content_type,
                    "ServerSideEncryption": self._settings.S3_SSE_ALGORITHM,
                    "Metadata": {
                        "call-id": call_id,
                        "retention-days": str(self._settings.S3_RETENTION_DAYS),
                        "environment": self._settings.APP_ENV,
                    },
                    "Tagging": f"env={self._settings.APP_ENV}&retention_days={self._settings.S3_RETENTION_DAYS}",
                }
                # Private objects only: never attach ACL='public-read'
                resp = await asyncio.to_thread(client.put_object, **put_kwargs)
                meta.upload_status = "uploaded"
                meta.etag = str((resp or {}).get("ETag") or "")
                meta.uploaded_at = utc_now()
                meta.error = None
                break
            except Exception as exc:
                last_err = str(exc)
                logger.warning(
                    f"S3 recording upload attempt {attempt + 1} failed for {call_id}: {exc}"
                )
                if attempt < self._settings.S3_MAX_RETRIES:
                    await asyncio.sleep(0.05 * (attempt + 1))
        else:
            meta.upload_status = "failed"
            meta.error = last_err or "Upload failed"

        if self._repository is not None:
            await self._repository.save_recording_metadata(meta)
        if self._event_manager is not None:
            self._event_manager.enqueue(
                CallEvent(
                    event_id=f"rec-{call_id}-{meta.upload_status}",
                    event_type="recording_ready",
                    call_id=call_id,
                    payload=meta.model_dump(mode="python"),
                )
            )
        return meta

    async def generate_presigned_url(
        self,
        object_key: str,
        *,
        ttl_seconds: int | None = None,
        authorized: bool = False,
    ) -> str:
        """Generate a short-lived S3 presigned GET URL only when explicitly authorized."""
        if not authorized:
            raise PermissionError("Explicit authorization is required to generate a recording URL.")
        if not self.is_enabled():
            raise RuntimeError("S3 recording service is disabled or credentials are not configured.")

        max_ttl = self._settings.S3_PRESIGNED_URL_TTL_SEC
        ttl = max(30, min(ttl_seconds or max_ttl, max_ttl))
        client = self._get_s3_client()
        return await asyncio.to_thread(
            client.generate_presigned_url,
            "get_object",
            Params={"Bucket": self._settings.S3_BUCKET, "Key": object_key},
            ExpiresIn=ttl,
        )
