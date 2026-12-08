"""Vobiz telephony provider adapter implementing TelephonyProvider."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from typing import Any

import httpx
from loguru import logger

from app.compat import ensure_pipecat_windows_compat
from app.config import Settings
from app.providers.base import CallActionResult, CallStatusResult, TelephonyProvider
from app.providers.vobiz_contracts import (
    VobizStartEvent,
    build_vobiz_stream_xml,
)


def verify_vobiz_signature(
    *,
    auth_token: str,
    base_url: str,
    headers: dict[str, str],
) -> bool:
    """Verify Vobiz webhook HMAC signature (V3, V2, or legacy V1).

    Vobiz signs the base callback URL (without query parameters):
    - V3: ``HMAC-SHA256(auth_token, f"{base_url}.{nonce}")`` against ``X-Vobiz-Signature-V3``
    - V2: ``HMAC-SHA256(auth_token, f"{base_url}{nonce}")`` against ``X-Vobiz-Signature-V2``
    - V1: ``HMAC-SHA1(auth_token, base_url)`` against ``X-Vobiz-Signature``
    """
    if not auth_token or not base_url:
        return False

    lowered = {k.lower(): v for k, v in headers.items()}
    clean_url = base_url.split("?", 1)[0]
    key_bytes = auth_token.encode("utf-8")

    # V3 (or sub-account MA-V3)
    sig_v3 = lowered.get("x-vobiz-signature-v3") or lowered.get("x-vobiz-signature-ma-v3")
    nonce_v3 = lowered.get("x-vobiz-signature-v3-nonce") or lowered.get("x-vobiz-signature-ma-v3-nonce")
    if sig_v3 and nonce_v3:
        msg = f"{clean_url}.{nonce_v3}".encode("utf-8")
        expected = base64.b64encode(hmac.new(key_bytes, msg, hashlib.sha256).digest()).decode("utf-8")
        return hmac.compare_digest(expected, sig_v3.strip())

    # V2 (or sub-account MA-V2)
    sig_v2 = lowered.get("x-vobiz-signature-v2") or lowered.get("x-vobiz-signature-ma-v2")
    nonce_v2 = lowered.get("x-vobiz-signature-v2-nonce") or lowered.get("x-vobiz-signature-ma-v2-nonce")
    if sig_v2 and nonce_v2:
        msg = f"{clean_url}{nonce_v2}".encode("utf-8")
        expected = base64.b64encode(hmac.new(key_bytes, msg, hashlib.sha256).digest()).decode("utf-8")
        return hmac.compare_digest(expected, sig_v2.strip())

    # Legacy V1
    sig_v1 = lowered.get("x-vobiz-signature")
    if sig_v1:
        msg = clean_url.encode("utf-8")
        expected = base64.b64encode(hmac.new(key_bytes, msg, hashlib.sha1).digest()).decode("utf-8")
        return hmac.compare_digest(expected, sig_v1.strip())

    return False


class VobizTelephonyProvider(TelephonyProvider):
    """Vobiz REST + WebSocket telephony adapter compatible with pipecat-vobiz 0.1.1."""

    def __init__(
        self,
        settings: Settings,
        *,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._settings = settings
        self._auth_id = settings.VOBIZ_AUTH_ID
        self._auth_token = settings.VOBIZ_AUTH_TOKEN.get_secret_value()
        self._from_number = settings.VOBIZ_PHONE_NUMBER
        self._api_base = settings.VOBIZ_API_BASE_URL.rstrip("/")
        self._external_client = http_client

    def _headers(self) -> dict[str, str]:
        return {
            "Content-Type": "application/json",
            "X-Auth-ID": self._auth_id,
            "X-Auth-Token": self._auth_token,
        }

    def _get_client(self) -> tuple[httpx.AsyncClient, bool]:
        if self._external_client is not None:
            return self._external_client, False
        return httpx.AsyncClient(timeout=15.0), True

    async def answer_call(
        self,
        call_id: str,
        stream_url: str,
        *,
        content_type: str | None = None,
        status_callback_url: str = "",
        record_session: bool | None = None,
        recording_callback_url: str = "",
        max_duration_seconds: int | None = None,
    ) -> str:
        """Return VobizXML connecting the call to a bidirectional WebSocket stream."""
        resolved_ct = content_type or (
            f"{self._settings.VOBIZ_STREAM_ENCODING};rate={self._settings.VOBIZ_STREAM_SAMPLE_RATE}"
        )
        resolved_rec = self._settings.RECORDING_ENABLED if record_session is None else record_session
        resolved_max = max_duration_seconds or self._settings.CALL_MAX_DURATION
        return build_vobiz_stream_xml(
            ws_url=stream_url,
            content_type=resolved_ct,
            status_callback_url=status_callback_url,
            record_session=resolved_rec,
            recording_callback_url=recording_callback_url,
            max_duration_seconds=resolved_max,
        )

    async def connect_audio_stream(
        self,
        call_id: str,
        websocket: Any,
    ) -> dict[str, Any]:
        """Read and validate the initial Vobiz WebSocket ``start`` event.

        Handles both standard ``start.streamId`` (expected by ``pipecat_vobiz.parse_vobiz_start``)
        and top-level ``streamId`` fallback observed in existing Vobiz sessions.
        """
        raw = await websocket.receive_text()
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid JSON in Vobiz start frame: {exc}") from exc

        if not isinstance(payload, dict) or payload.get("event") != "start":
            raise ValueError(f"Expected Vobiz 'start' event, got: {payload!r}")

        start_obj = payload.get("start")
        if not isinstance(start_obj, dict):
            raise ValueError("Missing 'start' object in Vobiz start event.")

        # Normalize top-level streamId into start.streamId if needed
        if not start_obj.get("streamId") and payload.get("streamId"):
            start_obj = {**start_obj, "streamId": payload["streamId"]}
            payload = {**payload, "start": start_obj}

        parsed = VobizStartEvent.model_validate(payload)
        return {
            "call_id": parsed.start.call_id or call_id,
            "stream_id": parsed.resolved_stream_id(),
            "encoding": parsed.start.media_format.encoding,
            "sample_rate": parsed.start.media_format.sample_rate,
        }

    def build_pipecat_serializer(
        self,
        *,
        stream_id: str,
        call_id: str,
        encoding: str | None = None,
        sample_rate: int | None = None,
        output_sample_rate: int | None = None,
        auto_hang_up: bool = True,
    ) -> Any:
        """Construct an official ``pipecat_vobiz.VobizFrameSerializer`` instance."""
        ensure_pipecat_windows_compat()
        from pipecat_vobiz import VobizFrameSerializer

        in_enc = encoding or self._settings.VOBIZ_STREAM_ENCODING
        in_rate = sample_rate or self._settings.VOBIZ_STREAM_SAMPLE_RATE
        out_rate = output_sample_rate or self._settings.VOBIZ_OUTPUT_SAMPLE_RATE

        params = VobizFrameSerializer.InputParams(
            encoding=in_enc,
            vobiz_sample_rate=in_rate,
            output_encoding=in_enc,
            output_sample_rate=out_rate,
            auto_hang_up=auto_hang_up,
        )
        return VobizFrameSerializer(
            stream_id=stream_id,
            call_id=call_id,
            auth_id=self._auth_id if auto_hang_up else None,
            auth_token=self._auth_token if auto_hang_up else None,
            params=params,
        )

    async def place_outbound_call(
        self,
        *,
        to_number: str,
        answer_url: str,
        hangup_url: str,
        from_number: str | None = None,
    ) -> CallActionResult:
        """Initiate an outbound call via Vobiz REST API ``POST /Account/{auth_id}/Call/``."""
        caller = (from_number or self._from_number).strip()
        if not caller or not to_number.strip():
            return CallActionResult(ok=False, status="validation_error", error="Missing caller or destination number")

        url = f"{self._api_base}/Account/{self._auth_id}/Call/"
        body = {
            "from": caller,
            "to": to_number.strip(),
            "answer_url": answer_url,
            "answer_method": "POST",
            "hangup_url": hangup_url,
            "hangup_method": "POST",
        }
        client, owns_client = self._get_client()
        try:
            resp = await client.post(url, json=body, headers=self._headers())
            resp.raise_for_status()
            data = resp.json()
            call_id = str(data.get("request_uuid") or data.get("call_uuid") or "")
            return CallActionResult(ok=True, call_id=call_id, status="initiated", raw=data)
        except httpx.HTTPError as exc:
            logger.error(f"Vobiz place_outbound_call failed: {exc}")
            return CallActionResult(ok=False, status="error", error=str(exc))
        finally:
            if owns_client:
                await client.aclose()

    async def hangup_call(self, call_id: str) -> CallActionResult:
        """Terminate an active call via ``DELETE /Account/{auth_id}/Call/{call_uuid}/``."""
        if not call_id:
            return CallActionResult(ok=False, status="invalid_call_id", error="call_id is required")

        url = f"{self._api_base}/Account/{self._auth_id}/Call/{call_id}/"
        client, owns_client = self._get_client()
        try:
            resp = await client.delete(url, headers=self._headers())
            if resp.status_code in (200, 204):
                return CallActionResult(ok=True, call_id=call_id, status="terminated")
            if resp.status_code == 404:
                return CallActionResult(ok=True, call_id=call_id, status="already_terminated")
            return CallActionResult(
                ok=False,
                call_id=call_id,
                status="error",
                error=f"HTTP {resp.status_code}: {resp.text[:200]}",
            )
        except httpx.HTTPError as exc:
            logger.warning(f"Vobiz hangup_call failed for {call_id}: {exc}")
            return CallActionResult(ok=False, call_id=call_id, status="error", error=str(exc))
        finally:
            if owns_client:
                await client.aclose()

    async def transfer_call(
        self,
        call_id: str,
        target_number: str,
        *,
        transfer_xml_url: str = "",
    ) -> CallActionResult:
        """Disabled until the exact Vobiz Transfer Call REST request body schema is verified."""
        raise NotImplementedError(
            "VobizTelephonyProvider.transfer_call() is intentionally disabled until the exact "
            "Vobiz Transfer Call REST API request body fields (e.g. aleg_url/legs) are verified "
            "against official Vobiz account API documentation."
        )

    async def get_call_status(self, call_id: str) -> CallStatusResult:
        """Retrieve live call details via ``GET /Account/{auth_id}/Call/{call_uuid}/?status=live``."""
        if not call_id:
            raise ValueError("call_id is required")

        url = f"{self._api_base}/Account/{self._auth_id}/Call/{call_id}/?status=live"
        client, owns_client = self._get_client()
        try:
            resp = await client.get(url, headers=self._headers())
            resp.raise_for_status()
            data = resp.json()
            raw_dir = str(data.get("direction") or "").lower()
            direction = raw_dir if raw_dir in ("inbound", "outbound") else "unknown"
            return CallStatusResult(
                call_id=str(data.get("call_uuid") or call_id),
                status=str(data.get("call_status") or "unknown"),
                direction=direction,  # type: ignore[arg-type]
                from_number=str(data.get("from") or ""),
                to_number=str(data.get("to") or ""),
                raw=data,
            )
        finally:
            if owns_client:
                await client.aclose()
