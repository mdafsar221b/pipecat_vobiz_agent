# Isolated Development API Documentation

All development call, transcript, recording, status, and outbound endpoints require `Authorization: Bearer <API_BEARER_TOKEN>`.

---

## 1. Health & Voice Status

### `GET /health`
- **Auth**: None (non-sensitive status only; exposes zero credentials or secrets).
- **Response (`200 OK`)**:
```json
{
  "status": "healthy",
  "environment": "development",
  "database": "crm_testing_db",
  "mongodb_enabled": false,
  "s3_enabled": false,
  "active_calls_count": 0
}
```

### `GET /api/voice/status`
- **Auth**: Bearer token required.
- **Response**: Safe active call count, active call IDs, provider names, feature flags, and `CallEventManager` queue counters (no tokens or phone numbers).

---

## 2. Vobiz Telephony Webhooks & WebSocket

### `GET | POST /api/voice/inbound`
- **Auth**: Vobiz HMAC signature (`X-Vobiz-Signature-V3`, `X-Vobiz-Signature-V2`, or `X-Vobiz-Signature`) when `VOBIZ_WEBHOOK_VALIDATE_SIGNATURE=true`.
- **Payload**: Form-urlencoded or JSON containing `CallUUID`, `Direction` (`inbound`/`outbound`), `From`, `To`, `CallStatus`.
- **Response (`200 OK`, `application/xml`)**:
```xml
<?xml version="1.0" encoding="UTF-8"?>
<Response>
    <Stream bidirectional="true" audioTrack="inbound" keepCallAlive="true" contentType="audio/x-l16;rate=16000" statusCallbackUrl="https://dev-voice.example.com/api/voice/callback" statusCallbackMethod="POST">
        wss://dev-voice.example.com/api/voice/stream/{call_id}
    </Stream>
    <Hangup/>
</Response>
```
- **Errors**: `400` invalid/missing `CallUUID` or non-HTTPS `PUBLIC_URL`; `401` invalid signature; `503` missing `VOBIZ_AUTH_TOKEN`.

### `WS /api/voice/stream/{call_id}`
- **Protocol**: Vobiz bidirectional media WebSocket (`start`, `media`, `dtmf`, `stop` inbound; `playAudio`, `clearAudio` outbound).
- **Isolation**: Each `call_id` runs its own `CallSessionContext`, `CallState`, `ConversationManager`, and `CRMToolkit`.

### `GET | POST /api/voice/callback`
- Receives Vobiz stream status callbacks (`CallUUID`, `CallStatus`/`Status`). Signature-verified when enabled.

### `POST /api/voice/hangup`
- Terminates the active `CallSessionContext` for `CallUUID` and emits an idempotent `call_end` event.

### `POST /api/voice/outbound`
- **Auth**: Bearer token required.
- **Body**: `{"to_number": "+910000000000", "from_number": null}`.

### `POST /api/voice/transfer`
- **Auth**: Bearer token required.
- **Body**: `{"call_id": "...", "target_number": "+910000000001"}`.
- **Current Status**: Returns `501 Not Implemented` (`{"ok": false, "status": "not_implemented"}`) until Vobiz's exact Transfer Call REST request body schema is verified.

---

## 3. Calls, Transcripts, Recordings & Usage

### `GET /api/calls/{call_id}`
- **Auth**: Bearer token + optional `X-Operator` call ownership check.
- **Response**: Call record, usage/cost breakdown (if available), and tool audit events.

### `GET /api/calls/{call_id}/transcript`
- **Auth**: Bearer token + call ownership check.
- **Response**: Chronological `turns` list (`role`, `text`, `language`, `timestamp`).

### `GET /api/calls/{call_id}/recording`
- **Auth**: Bearer token + call ownership check.
- **Query**: `include_presigned_url=false` (default).
- **Behavior**: Returns private `RecordingMetadata` (`bucket`, `object_key`, `sse_algorithm`, `retention_days`, `upload_status`). Never returns public URLs; short-lived presigned URLs are returned only when `include_presigned_url=true` and `upload_status == "uploaded"`.

### `GET /api/usage/summary`
- **Auth**: Bearer token required.
- **Response**: Aggregate `UsageSummaryReport` (calls, leads, minutes, characters, tokens, `total_estimated_cost`, `average_cost_per_minute`, `cost_per_successful_lead`).

---

## Unresolved External Contracts

1. **Vobiz `transfer_call` REST body fields**: Exact POST body keys (`aleg_url`, `legs`, etc.) for `POST /Account/{auth_id}/Call/{call_uuid}/` are unverified and disabled (`501`).
2. **Production/Staging CRM REST contract**: Endpoint paths (`/properties/search`, `/leads`, `/callbacks`, `/site-visits`), auth header convention, and camelCase vs. snake_case field mappings must be confirmed against your CRM backend before live CRM integration.
3. **Sarvam `bulbul:v4-flash` speaker IDs**: Exact Hindi (`SARVAM_TTS_SPEAKER_HI`) and Telugu (`SARVAM_TTS_SPEAKER_TE`) persona IDs must be confirmed in your Sarvam account.
