# Swargaseema Low-Cost Real Estate AI Voice Agent (Isolated Development Module)

> **Isolation & Safety Notice**
> - This module lives strictly inside `dev_voice_agent/` and does **not** configure or connect to production MongoDB, production CRM, or live Vobiz routing.
> - MongoDB, S3 recording uploads, and real external API integrations are **disabled by default**.
> - Real provider credentials (`SARVAM_API_KEY`, `GEMINI_API_KEY`, `VOBIZ_*`, `CRM_API_TOKEN`, AWS IAM keys) and live Vobiz test-number validation are still required before any real phone call testing.

---

## Architecture & Provider Flow

```text
Vobiz Test Phone Number
        │
        ▼  POST /api/voice/inbound (Vobiz signature verified)
FastAPI Answer Endpoint ──► VobizXML (<Stream bidirectional="true">)
        │
        ▼  WS /api/voice/stream/{call_id} (wss:// outside local test mode)
VobizAudioSerializer + Audio Converter (μ-law / L16, 8k / 16k / 24k)
        │
        ▼
Pipecat VoicePipelineRunner (isolated per call_id)
  ├─► Silero VAD (speech / silence / barge-in clearAudio)
  ├─► STTProvider: SarvamSTTProvider (saaras:v4, codemix)
  ├─► ConversationManager + CallState (Hindi / Telugu / English / code-mix)
  ├─► LLMProvider: SarvamLLMProvider (sarvam-105b) or GeminiLLMProvider (text-only)
  ├─► CRMToolkit (validated REST tools via CRMAPIProvider; no direct DB access)
  └─► TTSProvider: SarvamTTSProvider (bulbul:v4-flash)
        │
        ▼
CallEventManager (non-blocking bounded async queue)
  ├─► Dev Repository (InMemoryCallRepository or crm_testing_db DevMongoRepository)
  ├─► S3RecordingWorker (private swargaseema-call-recording, ap-south-1, SSE AES256)
  └─► CostTracker (configurable estimated rates; separated from confirmed billing)
```

---

## Module Structure

```text
dev_voice_agent/
├─ app/
│  ├─ main.py                 # Explicit create_app() factory & Vobiz/WS endpoints
│  ├─ config.py               # Pydantic settings, DB/port isolation & pricing config
│  ├─ security.py             # Bearer token & call ownership guards
│  ├─ session_manager.py      # Isolated per-call CallSessionContext lifecycle
│  ├─ compat.py               # Conditional Windows AppLocker extension fallbacks
│  ├─ api/dev_routes.py       # /health, /api/calls/*, /api/usage/summary
│  ├─ audio/
│  │  ├─ converter.py         # μ-law/PCM16, resampling, WAV, silence detection
│  │  └─ serializer.py        # VobizAudioSerializer extending pipecat-vobiz
│  ├─ conversation/
│  │  ├─ state.py             # CallState, slot statuses, phone/budget/date validators
│  │  └─ manager.py           # Language detection, bounded history, anti-repetition
│  ├─ db/
│  │  ├─ models.py            # Call, transcript, tool event, recording, cost models
│  │  └─ repository.py        # InMemoryCallRepository & crm_testing_db DevMongoRepository
│  ├─ pipeline/voice_pipeline.py # Pipecat PipelineWorker & WorkerRunner orchestration
│  ├─ prompts/
│  │  ├─ ananya_system.yaml   # Configurable Ananya prompt & greetings ("नमस्ते")
│  │  └─ ananya_prompt.py     # YAML loader & IST temporal renderer
│  ├─ providers/              # Modular interfaces + Sarvam, Gemini, Vobiz, CRM adapters
│  ├─ services/               # CallEventManager, S3RecordingWorker, CostTracker
│  └─ tools/crm_tools.py      # 8 validated CRM & call-control tools
├─ docs/                      # API docs, dev deployment guide & migration checklist
├─ tests/                     # Unit & mocked integration tests
├─ .env.example               # Placeholder-only environment template
├─ pyproject.toml
└─ requirements.txt
```

---

## Setup Commands

### Linux / macOS (Target Python 3.12)
```bash
cd dev_voice_agent
python3.12 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt
cp .env.example .env
```

### Windows (PowerShell)
```powershell
cd dev_voice_agent
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt
Copy-Item .env.example .env
```
> Note: On Windows systems with AppLocker/Device Guard blocking unsigned `.pyd` extensions (`loudness`, `sentencex`, `pipecat_resampler`), `app/compat.py` installs pure-Python fallbacks automatically. Run full native checks on Linux Python 3.12 before staging.

---

## Running Tests (Mocked Only)

```bash
cd dev_voice_agent
.venv/bin/python -m pip check
.venv/bin/python -m compileall -q app tests
.venv/bin/python -m pytest tests -v
```
All automated tests use mocked HTTP transports, fake WebSockets, fake S3 clients, and `InMemoryCallRepository`. Zero live calls, CRM writes, AWS uploads, or MongoDB connections occur.

---

## Starting the Isolated Development Server

```bash
cd dev_voice_agent
# Ensure .env uses PORT=8001 (port 8000 is blocked to protect the existing app)
uvicorn app.main:create_app --factory --host 127.0.0.1 --port 8001
```

---

## Key Environment Variables & Safe Defaults

| Variable | Default | Notes |
| :--- | :--- | :--- |
| `APP_ENV` | `development` | `development` or `testing` only |
| `PORT` | `8001` | Port `8000` is rejected by validation |
| `PUBLIC_URL` | `https://dev-voice.example.com` | Must be `https://` (`wss://`) outside local test mode |
| `API_BEARER_TOKEN` | placeholder | Required for `/api/calls/*`, `/api/usage/summary`, `/api/voice/status` |
| `VOBIZ_WEBHOOK_VALIDATE_SIGNATURE` | `true` | Only set `false` for local mocked testing |
| `MONGODB_ENABLED` | `false` | Disabled by default; `DevMongoRepository` allows `crm_testing_db` only |
| `S3_ENABLED` / `RECORDING_ENABLED` | `false` / `false` | Private `swargaseema-call-recording` (`ap-south-1`, `AES256`) |
| `STT_PROVIDER` / `SARVAM_STT_MODEL` | `sarvam` / `saaras:v4` | Supports `codemix`, Hindi, Telugu, English |
| `TTS_PROVIDER` / `SARVAM_TTS_MODEL` | `sarvam` / `bulbul:v4-flash` | Configure `SARVAM_TTS_SPEAKER_HI` / `_TE` / `_EN` |
| `LLM_PROVIDER` | `sarvam` | `sarvam` (`sarvam-105b`) or `gemini` (text-only, e.g. `gemini-2.5-flash`) |

---

## Using a Dedicated Vobiz Test Number Later

1. Assign a **separate test DID** (never your live production number) to your HTTPS dev tunnel/domain (`https://<dev-host>/api/voice/inbound`).
2. Set real dev/test values in `dev_voice_agent/.env` (`VOBIZ_AUTH_ID`, `VOBIZ_AUTH_TOKEN`, `VOBIZ_PHONE_NUMBER`, `SARVAM_API_KEY`, `API_BEARER_TOKEN`, and `PUBLIC_URL`).
3. Keep `VOBIZ_WEBHOOK_VALIDATE_SIGNATURE=true` and `https://` (`wss://`) enabled.
4. Inspect calls via authenticated requests:
   - `GET /api/voice/status`
   - `GET /api/calls/{call_id}`
   - `GET /api/calls/{call_id}/transcript`
   - `GET /api/calls/{call_id}/recording` (metadata only; add `?include_presigned_url=true` when authorized)
   - `GET /api/usage/summary`

---

## Troubleshooting

- **Silent calls**: Verify `PUBLIC_URL` resolves externally via HTTPS/WSS, `start.streamId` is parsed, and `VOBIZ_STREAM_ENCODING` matches the Vobiz `<Stream contentType="...">`.
- **Audio format mismatch**: `pipecat-vobiz` supports `audio/x-mulaw` @ `8000` Hz and `audio/x-l16` @ `8000`/`16000` Hz inbound (`24000` Hz outbound). Check `VOBIZ_STREAM_ENCODING` and `VOBIZ_STREAM_SAMPLE_RATE`.
- **STT/TTS failures**: Confirm `SARVAM_API_KEY` is valid and `SARVAM_TTS_SPEAKER_*` uses valid lowercase `bulbul:v4-flash` `<name>_<lang>_<style>` persona IDs.
- **WebSocket disconnects**: Check reverse-proxy WebSocket upgrade headers (`Upgrade`, `Connection`), TLS certificate validity, and `CALL_INACTIVITY_TIMEOUT_SEC`.
