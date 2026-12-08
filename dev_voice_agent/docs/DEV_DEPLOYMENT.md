# Isolated Development Deployment Guide

This guide deploys **only** the isolated development service (`dev_voice_agent/`) without touching any existing production applications, PM2 processes, Nginx configs, or production MongoDB.

---

## 1. Prerequisites (Separate Dev Host or Isolated Directory)

- Python **3.12**
- Separate project directory (e.g. `/opt/swargaseema-voice-dev/dev_voice_agent`)
- Separate development port (`8001`; port `8000` is blocked by config validation)
- Separate development MongoDB database (`crm_testing_db` only)
- Separate private S3 IAM credentials scoped strictly to `arn:aws:s3:::swargaseema-call-recording/dev-recordings/*`
- Dedicated HTTPS/WSS domain or tunnel pointing only to port `8001` (e.g., `https://dev-voice.example.com`)

---

## 2. Linux Python 3.12 Setup

```bash
cd /opt/swargaseema-voice-dev/dev_voice_agent
python3.12 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt
cp .env.example .env
```

Edit `.env` with **development-only** values:
- `APP_ENV=development`
- `PORT=8001`
- `PUBLIC_URL=https://your-dev-subdomain.example.com`
- `API_BEARER_TOKEN=<new-random-dev-token>`
- `MONGODB_DATABASE=crm_testing_db` (keep `MONGODB_ENABLED=false` until a dev MongoDB URI is ready)
- `S3_ENABLED=false` and `RECORDING_ENABLED=false` until restricted dev IAM credentials are configured

---

## 3. Verify Before Running

```bash
.venv/bin/python -m pip check
.venv/bin/python -m compileall -q app tests
.venv/bin/python -m pytest tests -v
```

---

## 4. Run Isolated Development Process

### Foreground Uvicorn
```bash
.venv/bin/uvicorn app.main:create_app --factory --host 127.0.0.1 --port 8001
```

### Optional Separate PM2 Process (Never touch existing PM2 apps)
```bash
pm2 start .venv/bin/uvicorn --name swargaseema-voice-dev -- app.main:create_app --factory --host 127.0.0.1 --port 8001
pm2 logs swargaseema-voice-dev
```

Verify health locally:
```bash
curl http://127.0.0.1:8001/health
```
