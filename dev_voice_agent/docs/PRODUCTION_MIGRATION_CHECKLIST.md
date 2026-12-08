# Production Migration Checklist (Gated — Requires Explicit Authorization)

> **STOP — DO NOT EXECUTE PRODUCTION CHANGES AUTOMATICALLY**
> Every section below requires independent review and explicit written approval before modifying any live service, database, or phone number.

---

## 1. Environment & Infrastructure Isolation
- [ ] Confirm a separate staging/dev host or isolated directory is running Python 3.12 (`pip check` and `pytest tests -v` pass with zero Windows fallbacks).
- [ ] Verify separate development/staging environment variables exist and no production secrets were reused.
- [ ] Verify development tests used only `crm_testing_db` and never connected to production MongoDB.
- [ ] Verify a separate Vobiz **test number** is provisioned for pre-production validation before touching any live DID.

## 2. Provider & CRM Contract Readiness
- [ ] Provision dedicated provider credentials (`SARVAM_API_KEY`, `GEMINI_API_KEY`, `VOBIZ_*`) with billing alerts and spend caps configured.
- [ ] Verify Sarvam `saaras:v4` (`codemix`) accuracy on Hindi, Telugu, English, and mixed-language test calls.
- [ ] Verify Sarvam `bulbul:v4-flash` persona IDs (`SARVAM_TTS_SPEAKER_HI`, `_TE`, `_EN`) on natural phone audio.
- [ ] Confirm the exact production/staging CRM REST API contract (routes, auth header, camelCase/snake_case lead schema, `Idempotency-Key` behavior).
- [ ] Verify Vobiz `transfer_call()` REST API request body schema if live agent transfer is required (currently disabled with `501 not_implemented`).

## 3. Security, Transport & Privacy Review
- [ ] Confirm `PUBLIC_URL` uses `https://` (`wss://` for WebSockets) with valid TLS certificates.
- [ ] Confirm `VOBIZ_WEBHOOK_VALIDATE_SIGNATURE=true` and verify `X-Vobiz-Signature-V3` passes on real Vobiz test-number webhooks.
- [ ] Confirm firewall rules expose only required HTTPS/WSS ports and do not expose MongoDB or internal ports publicly.
- [ ] Confirm `API_BEARER_TOKEN` is unique, rotated, and required on all `/api/calls/*`, `/api/usage/*`, and `/api/voice/status` endpoints.
- [ ] Audit application logs to confirm zero API keys, auth headers, OTPs, or unmasked full phone numbers are logged.

## 4. Call Recording, Consent & Retention Review
- [ ] Confirm legal/compliance recording disclosure in the opening greeting if `RECORDING_ENABLED=true`.
- [ ] Confirm S3 bucket `swargaseema-call-recording` (`ap-south-1`) has Block Public Access enabled, `AES256`/`aws:kms` encryption enforced, and lifecycle retention rules matching `S3_RETENTION_DAYS`.
- [ ] Confirm IAM policy grants minimum `s3:PutObject` / `s3:GetObject` on the prefix only (no `s3:DeleteBucket`, no public ACLs).
- [ ] Confirm presigned URLs are short-lived and issued only to authorized requests.

## 5. Performance, Cost & Rollback Readiness
- [ ] Measure end-to-end turn latency, interruption (`clearAudio`) responsiveness, and silence handling on authorized Vobiz test-number calls.
- [ ] Compare `CostTracker` estimates against actual vendor invoices (Sarvam, Gemini, Vobiz, AWS S3) and update `PRICE_*` rates.
- [ ] Document and rehearse the exact rollback procedure: repointing the Vobiz inbound DID webhook back to the previous verified handler without touching production databases.

## 6. Final Production Approval Gate
- [ ] Staging test-number checklist signed off.
- [ ] Rollback owner and monitoring dashboard confirmed.
- [ ] Explicit written authorization received from the system owner before switching any live Vobiz inbound routing.
