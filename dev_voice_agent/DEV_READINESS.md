# Swargaseema Voice Agent — Development Readiness & Python 3.12 / Linux Audit

> **Audit Scope & Isolation Notice**
> - Audited strictly inside `dev_voice_agent/`.
> - **Platform tested so far**: Windows (`win32`) with Python `3.13.14` in `dev_voice_agent/.venv` (using mocked HTTP, fake WebSockets, fake S3, and `InMemoryCallRepository`).
> - **Linux / Python 3.12 runtime validation**: **PENDING** (not yet executed on a target Linux Python 3.12 host).
> - Zero live API calls, zero real phone calls, zero MongoDB connections, and zero S3 uploads have been performed.

---

## 1. Python & Dependency Compatibility Audit

- **Target Python constraint**: `pyproject.toml` sets `requires-python = ">=3.12,<3.14"`. Both Python 3.12 (target Linux deployment) and Python 3.13 (local Windows test environment) satisfy this constraint.
- **No `audioop` dependency**: `app/audio/converter.py` implements G.711 $\mu$-law encoding/decoding and PCM16 resampling using NumPy + lookup tables, avoiding Python's removed `audioop` stdlib module (deprecated in 3.12, removed in 3.13).
- **Upstream packages installed in local Windows `.venv`**:
  - `pipecat-ai==1.17.0`
  - `pipecat-vobiz==0.1.1`
  - `fastapi==0.165.0`, `starlette==1.10.0`
  - `pydantic==2.14.4`, `pydantic-settings==2.16.3`
  - `httpx==0.29.0`, `pymongo==4.20.2`, `boto3==1.44.18`
  - `sarvamai==0.1.28`, `google-genai==3.7.0`, `onnxruntime==1.32.0`, `numpy==2.5.5`, `soundfile==0.13.1`, `PyYAML==6.0.4`, `loguru==0.7.3`
  - `pytest==8.4.2`, `pytest-asyncio==0.26.0`
- **Important differences between Windows `.venv` and Linux Python 3.12**:
  1. **`uvicorn[standard]` missing in Windows `.venv`**: `requirements.txt` specifies `uvicorn[standard]>=0.30.0,<1.0.0`, which was not installed in the offline/mocked Windows `.venv` (FastAPI `TestClient` did not require it). Running the HTTP/WebSocket server on Linux requires installing `uvicorn[standard]` (which also pulls Linux-only `uvloop` and `httptools`).
  2. **Platform-specific packages**: Windows `pip freeze` contains `win32_setctime==1.2.1` (Windows-only dependency of `loguru`). Therefore, **a Windows `pip freeze` cannot be reused directly as a Linux lockfile**. Instead, generate a pinned lockfile on the target Linux Python 3.12 environment (`pip freeze > requirements.lock.txt` or `uv pip compile pyproject.toml -o requirements.lock.txt`) before staging or test-number calls.
  3. **Native C/Rust extensions**: On Windows, AppLocker/Device Guard blocked unsigned `.pyd` extensions (`loudness`, `sentencex`, `pipecat_resampler`). `app/compat.py` (`ensure_pipecat_windows_compat`) is now scoped strictly to `sys.platform == "win32"` so Linux deployments fail fast if native extensions fail to load rather than silently running pure-Python fallbacks.
  4. **Two upstream deprecation warnings (do NOT upgrade `pipecat-ai` to 2.x yet)**:
     - `pipecat_vobiz==0.1.1` (`serializer.py:169`) calls `create_stream_resampler(clear_after_secs=...)`, triggering `SincStreamAudioResampler(clear_after_secs=...) is deprecated since 1.16.0 and will be removed in 2.0.0`.
     - `pipecat_vobiz==0.1.1` (`serializer.py:307`) calls `pipecat.audio.utils.ulaw_to_pcm`, triggering `pipecat.audio.utils.ulaw_to_pcm is deprecated since 1.16.0 and will be removed in 2.0.0` (moved to `pipecat.audio.g711`).
     - Keep `pipecat-ai>=1.17.0,<2.0.0` and `pipecat-vobiz>=0.1.1,<0.2.0` pinned until `pipecat-vobiz` releases an update compatible with `pipecat-ai 2.0.0`.

---

## 2. Linux Runtime Readiness Audit

| Area | Audit Finding | Linux Action Needed |
| :--- | :--- | :--- |
| **File paths & separators** | Cross-platform `pathlib.Path` used in `app/config.py` and `app/prompts/ananya_prompt.py` with UTF-8 file reads. | Ready; verify case-sensitive filenames (`ananya_system.yaml`). |
| **Environment variables** | Loaded via `pydantic-settings` from `dev_voice_agent/.env`; isolated checks available via `python -m app.config_check`. | Create `.env` from `.env.example` with `chmod 600 .env`. |
| **System / native libraries** | `soundfile` requires `libsndfile1`; `onnxruntime` (Silero VAD) & native wheels require standard `libstdc++6` / glibc >= 2.28; HTTPS calls require `ca-certificates`. | Install `python3.12 python3.12-venv libsndfile1 ca-certificates` on Linux host. |
| **Uvicorn worker model** | `CallSessionManager`, `CallEventManager`, `InMemoryCallRepository`, and `S3RecordingWorker` hold **in-process state**. | Must run with **`--workers 1`** (`uvicorn app.main:create_app --factory --workers 1`). Multi-worker breaks WS/hangup routing. |
| **WebSocket & cancellation** | `VoicePipelineRunner` uses `WorkerRunner(handle_sigint=False)` so `uvicorn` handles `SIGINT`/`SIGTERM`, driving FastAPI `lifespan` cleanup (`session_mgr.shutdown_all()` -> `ev_mgr.stop()` -> `rec_worker.stop()`). | Validate `SIGQUIT`/`SIGTERM` drain with active mocked WS on Linux Python 3.12. |
| **Logging & privacy** | Phone numbers masked (`mask_phone`); credentials masked in `app.config_check`; `loguru` writes to stderr/stdout cleanly. | Ensure reverse proxy/systemd/PM2 log files restrict permissions (`0640`). |
| **Linux runtime test status** | No Linux container or non-production Linux host tested in this session. | **PENDING — must run `pip check`, `compileall`, `pytest`, and `python -m app.config_check` on Python 3.12 Linux.** |

---

## 3. Safe Configuration Validation Command

Run inside `dev_voice_agent/` (zero network calls, zero secret output):

```bash
python -m app.config_check
# Validate a specific env file:
python -m app.config_check --env-file .env.example
# Fail unless ready for real dev/test-number calls (HTTPS/WSS, signature auth, non-placeholder creds):
python -m app.config_check --strict
```

---

## 4. Development Readiness Checklist

| Item | Status | Notes / Evidence |
| :--- | :--- | :--- |
| **Unit and integration tests** | **PASS (Mocked Only, Windows Python 3.13.14)** | All unit & mocked integration tests pass locally; zero real network/DB/S3 calls made. |
| **Python 3.12 / Linux validation** | **PENDING** | Verified code compatibility (`pyproject.toml`, `converter.py`, `compat.py`), but not yet executed on Linux Python 3.12. |
| **Vobiz webhook contract** | **PARTIAL / PENDING LIVE** | Answer XML, start/media/stop WS format, and HMAC v1/v2/v3 verification implemented against `pipecat-vobiz` & docs; `transfer_call()` body unverified (`501`); real webhook headers not yet captured from live Vobiz. |
| **Vobiz test-number readiness** | **PENDING** | Placeholder credentials (`VOBIZ_AUTH_ID`, `VOBIZ_AUTH_TOKEN`, `VOBIZ_PHONE_NUMBER`); no dedicated test DID connected yet. |
| **Sarvam STT API credentials** | **PENDING** | Adapter built for `saaras:v4` (`codemix`), mocked tests only; real `SARVAM_API_KEY` & real Hindi/Telugu/code-mix latency/accuracy untested. |
| **Sarvam TTS speaker IDs** | **PENDING** | Adapters built for `bulbul:v4-flash`, mocked tests only; real persona IDs (`SARVAM_TTS_SPEAKER_HI`, `_TE`, `_EN`) unverified against Sarvam API. |
| **LLM provider credentials** | **PENDING** | `SarvamLLMProvider` (`sarvam-105b`) and `GeminiLLMProvider` (text-only) built & mocked; real API keys & live tool-calling behavior untested. |
| **CRM API contract** | **PENDING** | Configurable `CRMAPIProvider` + `CRMToolkit` implemented against documented REST schema and mocks; exact staging/prod CRM endpoint paths, auth header, and field casing not yet confirmed. |
| **Dev MongoDB configuration** | **PENDING (Disabled by Default)** | `MONGODB_ENABLED=false`; `DevMongoRepository` strictly enforces `crm_testing_db` only; no live dev MongoDB server connected yet. |
| **S3 recording configuration** | **PENDING (Disabled by Default)** | `S3_ENABLED=false`, `RECORDING_ENABLED=false`; private `swargaseema-call-recording` (`ap-south-1`, `AES256`) tested with fake S3 client only; restricted dev IAM keys not provisioned yet. |
| **Call recording consent & retention** | **PENDING** | 30-day default tag/retention metadata implemented; opening prompt disclosure & S3 bucket lifecycle policy require legal/infra verification before enabling `RECORDING_ENABLED=true`. |
| **API authentication** | **IMPLEMENTED (Pending Real Token)** | `verify_dev_bearer_token` & `verify_call_ownership` reject missing/placeholder tokens cleanly; real random `API_BEARER_TOKEN` must be generated for dev server. |
| **Webhook signature validation** | **IMPLEMENTED (Pending Live Check)** | `VOBIZ_WEBHOOK_VALIDATE_SIGNATURE=true` by default; `config_check` blocks `false` in `APP_ENV=development`; live Vobiz signature validation on test DID pending. |
| **Cost limits & monitoring** | **IMPLEMENTED (Estimated Rates Pending Audit)** | `CALL_MAX_DURATION=900`, `CALL_INACTIVITY_TIMEOUT_SEC=15.0`, `CostTracker`, and `GET /api/usage/summary` implemented; pricing rates must be reconciled against actual invoices after test calls. |
