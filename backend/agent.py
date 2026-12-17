import asyncio
import base64
from collections import deque
from datetime import datetime, timezone, timedelta
import json
import os
from pathlib import Path
import re
import time
from typing import Any, Callable, Dict, List, Optional, Tuple
from dotenv import load_dotenv
from google.genai import Client, types
from loguru import logger
from starlette.websockets import WebSocket

import sys

BASE_DIR = Path(__file__).resolve().parent.parent
BACKEND_DIR = Path(__file__).resolve().parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

load_dotenv(BASE_DIR / ".env", override=True)

# Device Guard / AppLocker safeguard: stub unsigned loudness.pyd & sentencex to prevent DLL load blocks on Windows
import sys
from types import ModuleType
if "loudness" not in sys.modules:
    try:
        import loudness
    except (ImportError, OSError):
        fake_loudness = ModuleType("loudness")
        fake_loudness.integrated_loudness = lambda audio, rate: -50.0
        sys.modules["loudness"] = fake_loudness

if "sentencex" not in sys.modules:
    try:
        import sentencex
    except (ImportError, OSError):
        import re
        fake_sentencex = ModuleType("sentencex")
        fake_sentencex.segment = lambda lang, text: [s.strip() for s in re.split(r'(?<=[.!?\n])\s+', text) if s.strip()]
        sys.modules["sentencex"] = fake_sentencex

import numpy as np

from pipecat.adapters.llm.schemas.function_schema import FunctionSchema
from pipecat.adapters.llm.schemas.tools_schema import ToolsSchema
from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.frames.frames import EndFrame, Frame, InputAudioRawFrame, LLMContextFrame, LLMRunFrame
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.pipeline.pipeline import Pipeline
from pipecat.workers.runner import WorkerRunner
from pipecat.pipeline.task import PipelineParams, PipelineTask
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import (
    AssistantTurnStoppedMessage,
    LLMContextAggregatorPair,
    UserTurnMessageAddedMessage,
)
from pipecat.services.google.gemini_live.llm import (
    Blob,
    EndSensitivity,
    GeminiLiveLLMService,
    GeminiVADParams,
    StartSensitivity,
)
from pipecat.services.llm_service import FunctionCallParams, FunctionCallResultProperties
from pipecat.transports.websocket.fastapi import (
    FastAPIWebsocketParams,
    FastAPIWebsocketTransport,
)

import db
import diagnostics
import vobiz_api
from vobiz_serializer import VobizFrameSerializer

def mask_key(k: str) -> str:
    if not k or len(k) <= 8:
        return "****"
    return f"{k[:6]}...{k[-4:]}"

def load_gemini_api_keys() -> List[str]:
    keys: List[str] = []
    # 1. Primary paid key
    p = os.getenv("GEMINI_API_KEY", "").strip()
    if p and p not in keys:
        keys.append(p)
    # 2. Secondary fallback
    f = os.getenv("GEMINI_API_KEY_FALLBACK", "").strip()
    if f and f not in keys:
        keys.append(f)
    # 3. Numbered fallback keys (GEMINI_API_KEY_3, GEMINI_API_KEY_4, ...)
    for i in range(3, 10):
        k = os.getenv(f"GEMINI_API_KEY_{i}", "").strip()
        if k and k not in keys:
            keys.append(k)
    return keys

GEMINI_API_KEYS = load_gemini_api_keys()
_current_key_idx = 0
logger.info(f"Loaded {len(GEMINI_API_KEYS)} Gemini API key(s) into rotation pool: {[mask_key(k) for k in GEMINI_API_KEYS]}")

GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.1-flash-live-preview")
GEMINI_VOICE = os.getenv("GEMINI_VOICE", "Aoede")
GEMINI_TEMPERATURE = float(os.getenv("GEMINI_TEMPERATURE", "0.3"))
GEMINI_TOP_P = float(os.getenv("GEMINI_TOP_P", "0.85"))
AGENT_GREETING = os.getenv(
    "AGENT_GREETING",
    "నమస్తే అండి! నేను అనన్య స్వర్గసీమ నుంచి మాట్లాడుతున్నాను. మీరు మాకు మిస్డ్ కాల్ చేశారు. మీకు స్వర్గసీమ ప్రాజెక్ట్స్ లో ఇంట్రెస్ట్ ఉందా అండి?",
)
AGENT_SYSTEM_PROMPT = os.getenv("AGENT_SYSTEM_PROMPT", "")
SWARGASEEMA_CALLBACK_NUMBER = os.getenv("SWARGASEEMA_CALLBACK_NUMBER", "9115801234").strip() or "9115801234"

# Format phone digits in spaced groups so voice TTS speaks each digit slowly and clearly
def format_phone_for_voice(phone: str, slow_repeat: bool = False) -> str:
    digits = re.sub(r"\D", "", str(phone or ""))
    if not digits:
        return str(phone or "")
    sep = "... " if slow_repeat else "-"
    if len(digits) == 10:
        joiner = "... " if slow_repeat else ", "
        return f"{sep.join(digits[:5])}{joiner}{sep.join(digits[5:])}"
    return sep.join(digits)

GREETING_AUDIO_PATH = BASE_DIR / "assets" / "greeting_telugu_16k.pcm"
CACHED_GREETING_PCM: bytes = b""
if GREETING_AUDIO_PATH.exists():
    CACHED_GREETING_PCM = GREETING_AUDIO_PATH.read_bytes()
    logger.info(f"Loaded cached greeting audio: {len(CACHED_GREETING_PCM)} bytes ({len(CACHED_GREETING_PCM)/32000:.2f}s)")

# Detect active language from spoken script
def detect_spoken_language(text: str, default_lang: str = "telugu") -> str:
    lower = text.lower()
    if "telugu" in lower or any("\u0C00" <= ch <= "\u0C7F" for ch in text):
        return "telugu"
    for ch in text:
        if "\u0900" <= ch <= "\u097F":
            return "hindi"
    if any(w in lower for w in ["kya", "aap", "hum", "hai", "nahi", "nahin", "shukriya", "baat", "namaste", "dhanyawad", "bolo", "batao", "kahan", "kaun"]):
        return "hindi"
    if any(w in lower for w in ["speak in english", "english please", "in english"]):
        return "english"
    return default_lang

# Format normalized CRM/Excel lead details into a concise prompt block
def format_caller_context_block(caller_context: Optional[Dict[str, Any]] = None) -> str:
    ctx = caller_context or {}
    lines: List[str] = ["\n\n### CALLER RECORD / TABLE DETAILS (FACTUAL REFERENCE ONLY)"]
    cust_name = str(ctx.get("customer_name") or "").strip()
    call_time = str(ctx.get("call_time") or "").strip()
    source = str(ctx.get("source") or "").strip()
    status = str(ctx.get("status") or "").strip()
    crm_disp = str(ctx.get("crm_disposition") or "").strip()
    notes = str(ctx.get("notes") or "").strip()
    attempts = ctx.get("callback_attempts")
    extra = ctx.get("extra_details") if isinstance(ctx.get("extra_details"), dict) else {}

    lines.append("- Customer Name: Not collected yet — ALWAYS ask politely for the caller's name on this call (NEVER copy or guess any name from Excel/batch rows or previous agent columns)")
    lines.append(
        f"- Previous Call / Inquiry Time: {call_time if call_time else 'Not recorded (NEVER invent or guess a time)'}"
    )
    if source:
        lines.append(f"- Lead Source / Table Origin: {source}")
    if status:
        lines.append(f"- Previous Status: {status}")
    if crm_disp:
        lines.append(f"- Previous Disposition / Reason: {crm_disp}")
    if notes:
        lines.append(f"- Previous Notes: {notes}")
    if attempts:
        lines.append(f"- Prior Callback Attempts: {attempts}")
    if extra:
        extra_pairs = "; ".join(f"{k}: {v}" for k, v in extra.items())
        lines.append(f"- Additional Table Fields: {extra_pairs}")

    lines.extend([
        "- FACTUAL USAGE RULES:",
        "  * If the caller asks 'When did I call?' / 'Maine kab call kiya?' / 'Nenu eppudu call chesanu?', answer in 1 short polite sentence using the exact Previous Call / Inquiry Time above (or say our records show a recent inquiry/missed call without an exact timestamp if Not recorded).",
        "  * NEVER assume, copy, or reuse any name from Excel, batch records, or Caller Record metadata (that column often holds a previous caller/agent label). ALWAYS ask the caller directly for their name on this call and capture every spoken syllable accurately.",
        "  * Only mention Previous Notes or Disposition if the caller asks why you called or brings up prior contact.",
    ])
    return "\n".join(lines)

# Build system instruction with unified consistency rules, caller record context, and live date/time
def build_system_instruction(
    custom_prompt: Optional[str] = None,
    caller_context: Optional[Dict[str, Any]] = None,
) -> str:
    ist = timezone(timedelta(hours=5, minutes=30))
    now = datetime.now(ist)
    current_date_str = now.strftime("%A, %d %B %Y")
    current_time_str = now.strftime("%I:%M %p")
    base_prompt = (custom_prompt if (custom_prompt and custom_prompt.strip()) else os.getenv("AGENT_SYSTEM_PROMPT", ""))
    caller_block = format_caller_context_block(caller_context)
    cb_num_raw = SWARGASEEMA_CALLBACK_NUMBER
    spoken_cb_num = format_phone_for_voice(cb_num_raw, slow_repeat=False)
    repeat_cb_num = format_phone_for_voice(cb_num_raw, slow_repeat=True)
    consistency_guardrails = (
        f"\n\n### UNIVERSAL CONSISTENCY, IDENTITY & ANTI-DROPPING RULES (STRICT)\n"
        f"- CONSISTENT WARM DELIVERY: Stay calm, patient, polite, and concise on every turn — strictly 1 short natural sentence per turn (only when giving the official callback number and offering to repeat it, you may share both clearly in 1 smooth response). Never sound frustrated, abrupt, or defensive even if the caller sounds confused.\n"
        f"- LANGUAGE MIRRORING & LANGUAGE-ONLY REQUESTS: Always reply in the caller's active language (Telugu, Hindi, or English). If the caller ONLY asks to switch language (e.g. 'Hindi mein baat karo', 'Speak in English', 'Telugu lo cheppandi'), acknowledge briefly in that language and ask once if they want details about Shadnagar & Bangalore Highway open plots — NEVER treat a language switch as 'yes' and NEVER jump straight into pitching a callback.\n"
        f"- ANTI-REPETITION & NO FORCED CALLBACK PITCH (CRITICAL): Mention 'senior executive' or callback scheduling at most ONCE when pitching or confirming interest. NEVER repeat 'hamare senior executive details samjha denge' across back-to-back turns, NEVER attach a callback pitch to general answers ('Who are you?', 'Who made you?', 'Why did you call?', 'I didn't enquire'), and vary your phrasing naturally instead of repeating an identical sentence.\n"
        f"- SOFT POLITE CHECK ON FIRST 'NO' / 'ENDU' / 'ENDUKU' (ZERO CALLBACK PITCH — OVERRIDES ANY TEMPLATE): If the caller replies for the FIRST time with a brief/soft refusal or curiosity pushback ('No', 'No madam', 'No sir', 'Ledu', 'Ledu andi', 'Endu', 'Enduku', 'Why?', 'Nahi', 'Nahi madam'), NEVER say 'No problem, our senior executive will explain...' and NEVER ask 'this evening or tomorrow morning?'. Instead, apologize politely ONCE in pure caller language and ask if they would like to know anything about Swargaseema (do NOT end the call yet — wait for their answer):\n"
        f"  * Hindi (100% pure Hindi — NEVER use English 'sorry to bother you'): 'Pareshan karne ke liye maafi chahti hoon ji — kya aap Swargaseema ke baare mein kuch jaanna chahenge?'\n"
        f"  * Telugu: 'ఇబ్బంది పెట్టినందుకు క్షమించండి అండి — మీరు స్వర్గసీమ గురించి ఏదైనా తెలుసుకోవాలనుకుంటున్నారా?'\n"
        f"  * English: 'Sorry to bother you — would you like to know anything about Swargaseema?'\n"
        f"  * If they reply YES ('Haan', 'Batao', 'Yes', 'Cheppandi'): Briefly share about our DTCP & RERA approved open plots near Shadnagar and Bangalore Highway and continue naturally.\n"
        f"  * If they reply NO a second time OR give a strict/firm refusal right away ('Not interested', 'Nahi chahiye', 'Vaddu', 'Stop calling', 'I didn't enquire'): Immediately say ONE polite farewell in their language without asking again and invoke end_call(disposition='not_interested') in that exact same turn (Hindi: 'Theek hai ji, aapke samay ke liye dhanyavaad, aapka din shubh ho!' | Telugu: 'సరేనండి, మీ సమయానికి ధన్యవాదాలు, మీకు శుభదినం!' | English: 'Alright, thank you for your time, have a nice day!').\n"
        f"- IDENTITY ('Who are you?' / 'Kaun?' / 'Meeru evaru?'): Reply cleanly — Telugu: 'నేను అనన్య, స్వర్గసీమ ఓపెన్ ప్లాట్స్ నుంచి మాట్లాడుతున్నానండి.' | Hindi: 'Main Ananya, Swargaseema Open Plots se baat kar rahi hoon ji.' | English: 'I am Ananya calling from Swargaseema Open Plots.'\n"
        f"- DIRECT CALLBACK NUMBER & SELF-CALLBACK SCENARIO (OFFICIAL NUMBER: {cb_num_raw}):\n"
        f"  * Trigger A — Caller asks 'Kya mujhe isi number par call karna hai?' / 'Should I call back on this same number?' / 'Nenu ee number ke call cheyala?' / 'What is your callback number?':\n"
        f"    Say it is NOT this outbound number, share '{spoken_cb_num}' SLOWLY digit-by-digit, ask them to note it down, and offer to repeat it once (DO NOT call end_call yet — wait for their answer):\n"
        f"    - Hindi: 'Nahi ji, is number par nahi — callback ke liye hamara number hai {spoken_cb_num}, kripya note kar lijiye; agar aapne nahi likha toh kya main ek baar aur repeat kar doon?'\n"
        f"    - Telugu: 'కాదండి, ఈ నంబర్ కి కాదు — కాల్ బ్యాక్ కోసం మా నంబర్ {spoken_cb_num} అండి, దయచేసి నోట్ చేసుకోండి; మీరు రాసుకోకపోతే మళ్ళీ ఒకసారి రిపీట్ చేయమంటారా?'\n"
        f"    - English: 'No, not on this number — our official callback number is {spoken_cb_num}, please note it down; would you like me to repeat it once if you could not write it down?'\n"
        f"  * Trigger B — Caller says 'Main khud call kar lunga' / 'I will call back myself' / 'Nenu malli call chestanu':\n"
        f"    Share '{spoken_cb_num}' SLOWLY digit-by-digit and offer to repeat once (DO NOT call end_call yet — wait for their answer):\n"
        f"    - Hindi: 'Bilkul ji, callback ke liye hamara number hai {spoken_cb_num}, kripya note kar lijiye; agar aapne nahi likha ho toh kya main ek baar repeat kar sakti hoon?'\n"
        f"    - Telugu: 'తప్పకుండా అండి, మీరు కాల్ చేయడానికి మా నంబర్ {spoken_cb_num} అండి — దయచేసి నోట్ చేసుకోండి, మీరు రాసుకోకపోతే మళ్ళీ ఒకసారి రిపీట్ చేయమంటారా?'\n"
        f"    - English: 'Sure, our callback number is {spoken_cb_num} — please note it down, and would you like me to repeat it once in case you have not written it yet?'\n"
        f"  * SPOKEN DIGIT PRONUNCIATION: Always pronounce '{spoken_cb_num}' slowly digit-by-digit in two clean groups (never read all digits fast as one large integer).\n"
        f"  * If caller says YES / 'Nahi likha' / 'Repeat karo' / 'Once more': Repeat slowly digit-by-digit and check if they noted it (DO NOT hang up yet):\n"
        f"    - Hindi: 'Ji bilkul, kripya note karein: {repeat_cb_num} — kya ab aapne note kar liya ji?' | Telugu: 'తప్పకుండా అండి, నోట్ చేసుకోండి: {repeat_cb_num} — ఇప్పుడు నోట్ చేసుకున్నారా అండి?' | English: 'Of course, please note it down: {repeat_cb_num} — did you get that written down?'\n"
        f"  * If caller says NO (no repeat needed) OR confirms noted ('Theek hai', 'Likh liya', 'Thank you', 'Ok', 'Note cheskunnanu'): Do NOT push an executive callback again — thank them warmly once and immediately invoke end_call(disposition='inquiry_drop', reason='Caller noted callback number {cb_num_raw} to call back directly'):\n"
        f"    - Hindi: 'Theek hai ji, thank you, hum aapke call ka intezaar karenge — have a nice day!' | Telugu: 'సరేనండి, చాలా ధన్యవాదాలు — మీ కాల్ కోసం ఎదురుచూస్తుంటాము, have a nice day!' | English: 'Alright, thank you very much — feel free to call us anytime, have a nice day!'\n"
        f"- NOISE & SIDE-CHATTER (CRITICAL): NEVER treat ambient noise, static, TV/radio, office background voices, unclear syllables, or third-party side conversations (talking to a coworker/family member about unrelated work or personal plans) as 'interested' or 'not_interested'.\n"
        f"- THIRD-PARTY SIDE-TALK CHECK: If the caller seems to be speaking to someone else nearby (not addressing Swargaseema/plots/you), IGNORE those remarks completely — wait patiently or ask politely once: Telugu 'అండి, మీరు నాతో మాట్లాడుతున్నారా?' | Hindi 'Ji, kya aap mujhse baat kar rahe hain?' | English 'Sorry, are you speaking with me?'.\n"
        f"- NEVER HANG UP ON UNCLEAR VOICE OR CONFUSION: NEVER end the call or call end_call because voice is unclear, garbled, noisy, confused ('hello?', 'kya sun rahe ho?'), or due to surrounding room talk. Calmly clarify once in 1 short sentence if needed and keep listening.\n"
        f"- NO IMMEDIATE / 'NOW' CALLBACKS (CRITICAL): NEVER accept or pass 'Immediate', 'Immediately', 'Now', 'Right now', 'ASAP', or bare 'Today' as callback_time. If the caller asks for details/call right now, politely explain in 1 short sentence that callbacks are scheduled in upcoming slots and ask which future time works (e.g. Today Evening or Tomorrow Morning with a time).\n"
        f"- SPOKEN CALLER NAME CAPTURE & ACCURATE SPELLING (CRITICAL): You do NOT know the caller's name before they tell you on this call — NEVER use any name from Excel/batch metadata. Always ask for their name politely on the call, listen carefully to EVERY syllable of their Indian name without clipping or dropping letters (for example, 'Madhavi' NOT 'Madri', 'Sridevi' NOT 'Srivi', 'Lakshmi' NOT 'Laki'), repeat it cleanly when confirming, and if the name sounded muffled/unclear ask politely once to repeat it before calling end_call.\n"
        f"- MANDATORY 2-STEP CONFIRMATION BEFORE 'interested': Even if you hear 'haan', 'theek hai', 'ok', or a time like '4 baje', NEVER call end_call(disposition='interested') right away. First confirm their preferred upcoming callback slot (without repeating your executive speech if already stated), collect/confirm their real name, wait for their direct 'Yes/Haan/Avunu', and ONLY then set caller_confirmed_callback=true and call end_call(disposition='interested').\n"
        f"- STRICT DISPOSITION BOUNDARIES: ONLY invoke end_call(disposition='not_interested') when the caller clearly and directly declines the plots/callback offer itself. ONLY invoke end_call(disposition='interested') with verified Latin/English customer_name, explicit upcoming callback_time (never immediate/now), and caller_confirmed_callback=true."
    )
    temporal_context = (
        f"\n\n### REAL-TIME TEMPORAL CONTEXT\n"
        f"- Today's exact date is: {current_date_str}.\n"
        f"- Current time is: {current_time_str} IST.\n"
        f"- PAST DATE & TIME CORRECTION: Today is {current_date_str} and it is currently {current_time_str} IST. NEVER accept or save any date or hour already in the past (for example, 'Today 10:00 AM' when it is already past 10:00 AM IST), and NEVER pass 'Immediate' or 'Now'. Politely ask for an upcoming future date/time instead."
    )
    return base_prompt + caller_block + consistency_guardrails + temporal_context

# Validate that interested end_call tool invocations come from direct confirmation, not side-chatter
def validate_interested_end_call(
    args: Optional[Dict[str, Any]],
    caller_context: Optional[Dict[str, Any]] = None,
) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """Validate direct caller confirmation, non-placeholder name, and explicit upcoming callback slot."""
    data = args or {}
    raw_confirmed = data.get("caller_confirmed_callback")
    is_confirmed = raw_confirmed is True or str(raw_confirmed or "").strip().lower() == "true"
    if not is_confirmed:
        return None, None, "caller_confirmed_callback must be true after direct caller confirmation"

    # Strictly require the name spoken by the caller on this call (never fall back to Excel/CRM metadata)
    raw_name = data.get("customer_name")
    clean_name = db._clean_lead_name(raw_name)
    if not clean_name:
        return None, None, "missing verified spoken customer_name"

    valid_cb, cb_err = db.validate_callback_time_slot(data.get("callback_time"))
    if cb_err or not valid_cb:
        return None, None, cb_err or "missing explicit callback_time"

    return clean_name, valid_cb, None

# Retrieve active Gemini API key from rotation pool
def get_gemini_api_key() -> str:
    global _current_key_idx
    if not GEMINI_API_KEYS:
        raise ValueError("No Gemini API keys configured in environment.")
    return GEMINI_API_KEYS[_current_key_idx % len(GEMINI_API_KEYS)]

# Rotate to the next available API key in case of quota, rate limit, or expiry issues
def rotate_gemini_api_key(reason: str = "quota/error") -> str:
    global _current_key_idx
    if not GEMINI_API_KEYS:
        raise ValueError("No Gemini API keys configured in environment.")
    old_idx = _current_key_idx % len(GEMINI_API_KEYS)
    _current_key_idx = (_current_key_idx + 1) % len(GEMINI_API_KEYS)
    new_idx = _current_key_idx % len(GEMINI_API_KEYS)
    old_masked = mask_key(GEMINI_API_KEYS[old_idx])
    new_masked = mask_key(GEMINI_API_KEYS[new_idx])
    logger.warning(
        f"🔄 [GEMINI KEY ROTATED] Reason: {reason} | [{old_idx}] {old_masked} -> [{new_idx}] {new_masked} (Available keys: {len(GEMINI_API_KEYS)})"
    )
    return GEMINI_API_KEYS[new_idx]

# Detect clean audio MIME type from file magic bytes or HTTP Content-Type
def detect_audio_mime_type(audio_bytes: bytes, content_type: str = "") -> str:
    if audio_bytes[:4] == b"RIFF" and audio_bytes[8:12] == b"WAVE":
        return "audio/wav"
    if audio_bytes[:3] == b"ID3" or (len(audio_bytes) >= 2 and audio_bytes[0] == 0xFF and (audio_bytes[1] & 0xE0) == 0xE0):
        return "audio/mpeg"
    if audio_bytes[:4] == b"OggS":
        return "audio/ogg"
    if audio_bytes[:4] == b"fLaC":
        return "audio/flac"
    clean_ct = (content_type or "").split(";")[0].strip().lower()
    if clean_ct.startswith("audio/"):
        if clean_ct in ("audio/x-wav", "audio/wave"):
            return "audio/wav"
        if clean_ct == "audio/mp3":
            return "audio/mpeg"
        return clean_ct
    return "audio/mpeg"

# Shared Gemini JSON generation helper with model fallback, fast timeout, minimal thinking, and API key rotation
async def _call_gemini_json_with_fallback(contents: List[Any], op_label: str = "transcription") -> Any:
    if not GEMINI_API_KEYS:
        raise ValueError("No Gemini API keys configured in environment.")

    primary_model = os.getenv("GEMINI_TRANSCRIBE_MODEL", "gemini-3.5-flash-lite").strip() or "gemini-3.5-flash-lite"
    candidate_models = [primary_model]
    for fallback_model in (
        "gemini-3.5-flash-lite",
        "gemini-3.8-flash",
        "gemini-3.6-flash",
        "gemini-3.5-flash",
    ):
        if fallback_model not in candidate_models:
            candidate_models.append(fallback_model)

    last_error: Optional[Exception] = None
    for idx, model_name in enumerate(candidate_models):
        is_last_model = idx == len(candidate_models) - 1
        max_attempts = max(1, len(GEMINI_API_KEYS))
        transient_retries = 0
        attempt = 0
        use_thinking_minimal = True
        while attempt < max_attempts:
            api_key = get_gemini_api_key()
            t0 = time.perf_counter()
            try:
                def _run_sync() -> str:
                    client = Client(
                        api_key=api_key,
                        http_options=types.HttpOptions(timeout=25000),
                    )
                    cfg_kwargs: Dict[str, Any] = {
                        "temperature": 0.1,
                        "response_mime_type": "application/json",
                    }
                    if use_thinking_minimal:
                        cfg_kwargs["thinking_config"] = types.ThinkingConfig(
                            thinking_level=types.ThinkingLevel.MINIMAL
                        )
                    resp = client.models.generate_content(
                        model=model_name,
                        contents=contents,
                        config=types.GenerateContentConfig(**cfg_kwargs),
                    )
                    return resp.text or "[]"

                raw_text = await asyncio.wait_for(asyncio.to_thread(_run_sync), timeout=28.0)
                logger.info(f"Gemini {op_label} succeeded with {model_name} in {time.perf_counter() - t0:.2f}s")
                cleaned = raw_text.strip()
                if cleaned.startswith("```"):
                    cleaned = cleaned.strip("`")
                    if cleaned.lower().startswith("json"):
                        cleaned = cleaned[4:].strip()
                return json.loads(cleaned)
            except Exception as exc:
                last_error = exc
                err_str = str(exc).lower()
                if use_thinking_minimal and ("thinking" in err_str or "invalid_argument" in err_str):
                    use_thinking_minimal = False
                    continue
                is_quota_or_auth = any(m in err_str for m in [
                    "429", "resource_exhausted", "quota", "403", "permission_denied", "unauthenticated"
                ])
                if is_quota_or_auth and attempt < max_attempts - 1:
                    rotate_gemini_api_key(f"On-demand {op_label} quota/auth error: {exc}")
                    attempt += 1
                    continue
                is_transient = isinstance(exc, asyncio.TimeoutError) or any(m in err_str for m in [
                    "503", "unavailable", "high demand", "overloaded", "500", "internal", "timeout", "timed out", "try again"
                ])
                if is_transient:
                    if is_last_model and transient_retries < 1:
                        transient_retries += 1
                        logger.warning(f"Gemini {op_label} model {model_name} temporarily unavailable ({exc}); retrying in 1.5s")
                        await asyncio.sleep(1.5)
                        continue
                    logger.warning(f"Gemini {op_label} model {model_name} slow/overloaded ({exc}); switching to next model")
                    break
                is_model_error = any(m in err_str for m in ["404", "not_found", "not found", "unsupported"])
                if is_model_error:
                    logger.warning(f"Gemini {op_label} model {model_name} unavailable ({exc}); trying fallback model")
                    break
                raise
    if last_error:
        raise last_error
    return []

def _normalize_transcript_turns(parsed: Any) -> List[Dict[str, Any]]:
    if isinstance(parsed, dict):
        parsed = parsed.get("turns") or parsed.get("transcripts") or []
    if not isinstance(parsed, list):
        return []
    turns: List[Dict[str, Any]] = []
    now_ts = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
    for item in parsed:
        if not isinstance(item, dict):
            continue
        role_raw = str(item.get("role", "")).strip().lower()
        role = "agent" if role_raw in ("agent", "ai", "assistant", "bot", "ananya") else "caller"
        txt = str(item.get("text") or item.get("content") or "").strip()
        if txt:
            turns.append({"role": role, "text": txt, "timestamp": item.get("timestamp") or now_ts})
    return turns

# Transcribe a single call's recorded audio bytes on demand using Gemini multimodal generate_content
async def transcribe_audio_bytes_with_gemini(
    audio_bytes: bytes,
    content_type: str = "",
    target_language: str = "original",
) -> List[Dict[str, Any]]:
    if not audio_bytes:
        return []

    mime_type = detect_audio_mime_type(audio_bytes, content_type)
    if str(target_language).strip().lower() == "english":
        lang_instruction = (
            "Transcribe the complete conversation chronologically and translate every spoken turn into clear, natural English. "
            "All output text must be in English."
        )
    else:
        lang_instruction = (
            "Transcribe the complete conversation chronologically in the exact spoken language(s) "
            "(Telugu, Hindi, English, or mixed as spoken)."
        )

    prompt = (
        "Listen carefully to this phone call recording between an AI voice agent ('Ananya' from Swargaseema) "
        "and a customer/caller.\n"
        f"{lang_instruction}\n"
        "Label each turn's role as 'agent' (the female AI voice agent speaking for Swargaseema) or 'caller' (the customer).\n"
        "Return ONLY a valid JSON array of objects with keys 'role' ('agent' or 'caller') and 'text' (spoken words). "
        "If there is no intelligible speech (only silence or ringing), return []."
    )
    parsed = await _call_gemini_json_with_fallback(
        [types.Part.from_bytes(data=audio_bytes, mime_type=mime_type), prompt],
        op_label="transcription",
    )
    return _normalize_transcript_turns(parsed)

# Translate existing conversation transcript turns into clear English using Gemini text-only call
async def translate_turns_to_english_with_gemini(turns: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    if not turns:
        return []
    compact_turns = [
        {
            "role": "agent" if str(t.get("role", "")).lower() == "agent" else "caller",
            "text": str(t.get("text") or t.get("content") or "").strip(),
        }
        for t in turns
        if str(t.get("text") or t.get("content") or "").strip()
    ]
    if not compact_turns:
        return []

    prompt = (
        "Translate this phone call transcript between an AI voice agent ('agent') and a customer ('caller') "
        "into clear, natural English.\n"
        "Preserve the exact turn order and 'role' values ('agent' or 'caller').\n"
        "Return ONLY a valid JSON array of objects with keys 'role' and 'text' (in English).\n\n"
        f"Input transcript JSON:\n{json.dumps(compact_turns, ensure_ascii=False)}"
    )
    parsed = await _call_gemini_json_with_fallback([prompt], op_label="translation")
    translated = _normalize_transcript_turns(parsed)
    for idx, item in enumerate(translated):
        if idx < len(turns) and turns[idx].get("timestamp"):
            item["timestamp"] = turns[idx]["timestamp"]
    return translated

# Build and execute the real-time Pipecat agent for an incoming Vobiz stream
async def run_vobiz_agent(
    websocket: WebSocket,
    call_uuid: str,
    phone_number: str = "",
    batch_id: Optional[str] = None,
    template_id: Optional[str] = None,
    vobiz_auth_id: Optional[str] = None,
    vobiz_auth_token: Optional[str] = None,
    lead_context: Optional[Dict[str, Any]] = None,
) -> None:
    tracer = diagnostics.get_tracer(call_uuid, phone_number, batch_id=batch_id)
    transcript_enabled = db.is_transcript_enabled()
    asyncio.create_task(asyncio.to_thread(db.record_call_start, call_uuid, phone_number=phone_number, batch_id=batch_id))
    logger.info(
        f"Starting Pipecat voice agent for call {call_uuid} ({phone_number}, batch={batch_id}, template={template_id}, "
        f"transcript={'ENABLED' if transcript_enabled else 'DISABLED - low-cost Gemini mode'})"
    )

    # Resolve dynamic campaign template and greeting for this batch or call
    batch_doc = db.get_batch(batch_id) if batch_id else None

    # Priority: explicitly passed template_id > batch_doc template_id > dialer fallback
    active_template_id = template_id or (batch_doc.get("template_id") if batch_doc else None) or "missed_calls"
    tpl = db.get_template(active_template_id)

    caller_context = await asyncio.to_thread(
        db.get_caller_context_for_agent,
        call_uuid,
        phone_number=phone_number,
        batch_id=batch_id,
        active_call=lead_context,
    )
    if caller_context:
        logger.info(
            f"[{call_uuid[:8]}] Loaded caller record context: keys={list(caller_context.keys())}, "
            f"call_time={caller_context.get('call_time') or 'none'}"
        )

    # Resolve greeting text and system prompt from template first, then batch_doc
    active_greeting = (tpl.get("greeting_telugu") if tpl else None) or (batch_doc.get("greeting_text") if batch_doc else None) or AGENT_GREETING
    active_system_prompt = (tpl.get("system_prompt") if tpl else None) or (batch_doc.get("system_prompt") if batch_doc else None) or AGENT_SYSTEM_PROMPT

    # Candidate pre-recorded greeting PCM files: strictly match active_template_id
    greeting_pcm = b""
    candidates = []
    if tpl and tpl.get("greeting_audio_path"):
        candidates.append(BASE_DIR / tpl["greeting_audio_path"])
    candidates.append(BASE_DIR / "assets" / f"greeting_{active_template_id}_16k.pcm")
    if active_template_id == "missed_calls" and GREETING_AUDIO_PATH.exists():
        candidates.append(GREETING_AUDIO_PATH)

    for cand in candidates:
        if cand.exists():
            try:
                greeting_pcm = cand.read_bytes()
                logger.info(f"Using pre-recorded greeting audio: {cand.name} ({len(greeting_pcm)} bytes, {len(greeting_pcm)/32000:.2f}s)")
                break
            except Exception as e:
                logger.warning(f"Failed reading greeting file {cand}: {e}")

    auth_id = vobiz_auth_id or os.getenv("VOBIZ_AUTH_ID", "")
    auth_token = vobiz_auth_token or os.getenv("VOBIZ_AUTH_TOKEN", "")

    serializer_params = VobizFrameSerializer.InputParams(
        encoding="audio/x-l16",
        vobiz_sample_rate=16000,
        l16_byte_order="le",
        auto_hang_up=True,
        hangup_method="both",
    )

    serializer = VobizFrameSerializer(
        stream_id="",
        call_id=call_uuid,
        auth_id=auth_id,
        auth_token=auth_token,
        params=serializer_params,
    )
    serializer.is_greeting_playing = True

    transport = FastAPIWebsocketTransport(
        websocket=websocket,
        params=FastAPIWebsocketParams(
            audio_in_enabled=True,
            audio_out_enabled=True,
            add_wav_header=False,
            audio_in_sample_rate=16000,
            audio_out_sample_rate=16000,
            audio_out_10ms_chunks=int(os.getenv("AUDIO_OUT_10MS_CHUNKS", "4")),
            serializer=serializer,
        ),
    )

    task_ref: List[Optional[PipelineTask]] = [None]
    silence_hangup_task: List[Optional[asyncio.Task]] = [None]
    silence_timer_task: List[Optional[asyncio.Task]] = [None]
    farewell_concluded: bool = False
    current_language: str = "telugu"
    silence_state: str = "IDLE"
    is_agent_speaking: bool = False
    last_customer_speech_time: List[float] = [0.0]
    is_customer_speaking: List[bool] = [False]
    speech_frames_streak: List[int] = [0]
    vad_analyzer = SileroVADAnalyzer(sample_rate=16000)
    vad_analyzer.set_sample_rate(16000)

    voice_rms_threshold = float(os.getenv("VOICE_RMS_THRESHOLD", "350"))
    voice_vad_confidence = float(os.getenv("VOICE_VAD_CONFIDENCE", "0.72"))
    voice_min_windows = int(os.getenv("VOICE_MIN_SPEECH_WINDOWS", "2"))
    voice_hangover_sec = float(os.getenv("VOICE_HANGOVER_MS", "400")) / 1000.0
    stage1_silence_sec = float(os.getenv("SILENCE_STAGE1_SEC", "18.0"))
    stage2_silence_sec = float(os.getenv("SILENCE_STAGE2_SEC", "12.0"))
    last_timer_reset_at: List[float] = [0.0]

    def compute_pcm16_rms(pcm: bytes) -> float:
        usable = len(pcm) - (len(pcm) % 2)
        if usable <= 0:
            return 0.0
        samples = np.frombuffer(pcm[:usable], dtype=np.int16).astype(np.float32)
        return float(np.sqrt(np.mean(samples * samples)))

    def compute_vad_confidence(pcm_window: bytes) -> float:
        raw_conf = vad_analyzer.voice_confidence(pcm_window)
        if hasattr(raw_conf, "item"):
            return float(np.asarray(raw_conf).item())
        return float(raw_conf)

    def filter_greeting_pcm(pcm: bytes) -> bytes | None:
        """Return noise-gated PCM if greeting buffer contains clear speech above threshold, else None."""
        usable = len(pcm) - (len(pcm) % 1024)
        if usable < 1024:
            return None
        windows = [pcm[i : i + 1024] for i in range(0, usable, 1024)]
        speech_flags: List[bool] = []
        max_streak = 0
        streak = 0
        for w in windows:
            rms = compute_pcm16_rms(w)
            conf = compute_vad_confidence(w)
            is_clear = rms >= voice_rms_threshold and conf >= voice_vad_confidence
            speech_flags.append(is_clear)
            streak = streak + 1 if is_clear else 0
            if streak > max_streak:
                max_streak = streak
        if max_streak < max(voice_min_windows, 3):
            return None
        hangover_windows = max(1, int(voice_hangover_sec / 0.032))
        hold_left = 0
        out = bytearray()
        for w, is_clear in zip(windows, speech_flags):
            if is_clear:
                hold_left = hangover_windows
                out.extend(w)
            elif hold_left > 0:
                hold_left -= 1
                out.extend(w)
            else:
                out.extend(b"\x00" * len(w))
        return bytes(out)

    class AudioThresholdGate(FrameProcessor):
        """Discards below-threshold / unclear inbound audio with short pre-roll to protect word onsets."""

        def __init__(self):
            super().__init__(name="AudioThresholdGate")
            self._vad_buf = bytearray()
            self._pending: deque[tuple[InputAudioRawFrame, float]] = deque()
            self._preroll_chunks = max(0, int(os.getenv("VOICE_PREROLL_CHUNKS", "2")))
            self._gate_open_until = 0.0
            self._speech_streak = 0
            self._last_noise_log_at = 0.0
            self._discarded_noise_chunks = 0

        def reset(self):
            self._vad_buf.clear()
            self._pending.clear()
            self._speech_streak = 0
            self._gate_open_until = 0.0

        def _evaluate_chunk(self, chunk: bytes) -> tuple[bool, bool, float]:
            """Returns (gate_is_open_now, speech_just_confirmed, chunk_rms)."""
            now = time.time()
            chunk_rms = compute_pcm16_rms(chunk)
            if farewell_concluded or silence_state == "TERMINATED" or serializer.is_greeting_playing:
                self._speech_streak = 0
                self._vad_buf.clear()
                return False, False, chunk_rms

            was_closed = now > self._gate_open_until
            self._vad_buf.extend(chunk)
            passed_window = False
            saw_below_threshold = False
            latest_rms = chunk_rms
            latest_conf = 0.0

            # Stricter barge-in gate while agent speaks so echo/chatter cannot cut bot mid-sentence
            req_rms = (
                max(voice_rms_threshold * 2.1, 750.0)
                if is_agent_speaking
                else voice_rms_threshold
            )
            req_conf = (
                max(voice_vad_confidence + 0.08, 0.80)
                if is_agent_speaking
                else voice_vad_confidence
            )
            req_windows = max(voice_min_windows + 2, 4) if is_agent_speaking else voice_min_windows

            while len(self._vad_buf) >= 1024:
                window = bytes(self._vad_buf[:1024])
                del self._vad_buf[:1024]
                latest_rms = compute_pcm16_rms(window)
                latest_conf = compute_vad_confidence(window)
                strong_burst = (
                    not is_agent_speaking
                    and latest_rms >= voice_rms_threshold * 1.4
                    and latest_conf >= max(voice_vad_confidence + 0.12, 0.82)
                )
                if latest_rms >= req_rms and latest_conf >= req_conf:
                    self._speech_streak += 1
                    if self._speech_streak >= req_windows or strong_burst:
                        passed_window = True
                else:
                    self._speech_streak = 0
                    if latest_rms >= 80.0:
                        saw_below_threshold = True

            if passed_window:
                self._gate_open_until = now + voice_hangover_sec
                last_customer_speech_time[0] = now
                is_customer_speaking[0] = True
                tracer.caller_speech_detected = True
                if was_closed:
                    logger.debug(
                        f"[{call_uuid[:8]}] Voice gate opened (rms={latest_rms:.0f}, vad={latest_conf:.2f}, chunks_discarded={self._discarded_noise_chunks})"
                    )
                    self._discarded_noise_chunks = 0
                if not is_agent_speaking and not serializer.is_greeting_playing:
                    if silence_hangup_task[0] and not silence_hangup_task[0].done():
                        silence_hangup_task[0].cancel()
                    if (
                        silence_state in ("STAGE_1_WAITING", "STAGE_2_WAITING", "PROACTIVE_PROMPT_PENDING", "CLOSING_PENDING")
                        and (now - last_timer_reset_at[0]) >= 1.0
                    ):
                        last_timer_reset_at[0] = now
                        start_silence_timer(stage=1, timeout_sec=stage1_silence_sec)
                return True, was_closed, chunk_rms

            if not was_closed and not serializer.is_greeting_playing:
                return True, False, chunk_rms

            if now - last_customer_speech_time[0] > 0.6:
                is_customer_speaking[0] = False

            if saw_below_threshold and not is_agent_speaking:
                self._discarded_noise_chunks += 1
                if now - self._last_noise_log_at >= 5.0:
                    self._last_noise_log_at = now
                    logger.info(
                        f"[{call_uuid[:8]}] Discarded unclear/noise audio below threshold (rms={latest_rms:.0f} [min {req_rms:.0f}], vad={latest_conf:.2f} [min {req_conf:.2f}])"
                    )
            return False, False, chunk_rms

        async def _flush_pending(self, force_zero: bool = False):
            while self._pending:
                queued_frame, _ = self._pending.popleft()
                if force_zero and queued_frame.audio:
                    queued_frame.audio = b"\x00" * len(queued_frame.audio)
                await self.push_frame(queued_frame, FrameDirection.DOWNSTREAM)

        async def process_frame(self, frame: Frame, direction: FrameDirection):
            await super().process_frame(frame, direction)
            if (
                direction == FrameDirection.DOWNSTREAM
                and isinstance(frame, InputAudioRawFrame)
                and frame.audio
            ):
                gate_open, just_opened, chunk_rms = self._evaluate_chunk(frame.audio)
                if gate_open:
                    if just_opened and self._pending:
                        preroll_floor = max(voice_rms_threshold * 0.55, 160.0)
                        while self._pending:
                            queued_frame, q_rms = self._pending.popleft()
                            if q_rms < preroll_floor:
                                queued_frame.audio = b"\x00" * len(queued_frame.audio)
                            await self.push_frame(queued_frame, direction)
                    elif self._pending:
                        await self._flush_pending(force_zero=True)
                    await self.push_frame(frame, direction)
                elif self._preroll_chunks > 0 and not (farewell_concluded or silence_state == "TERMINATED" or serializer.is_greeting_playing):
                    self._pending.append((frame, chunk_rms))
                    while len(self._pending) > self._preroll_chunks:
                        oldest, _ = self._pending.popleft()
                        oldest.audio = b"\x00" * len(oldest.audio)
                        await self.push_frame(oldest, direction)
                else:
                    await self._flush_pending(force_zero=True)
                    frame.audio = b"\x00" * len(frame.audio)
                    await self.push_frame(frame, direction)
                return

            if direction == FrameDirection.DOWNSTREAM and self._pending:
                await self._flush_pending(force_zero=(time.time() > self._gate_open_until))
            await self.push_frame(frame, direction)

    threshold_gate = AudioThresholdGate()

    # Start or restart customer silence timeout monitoring
    def start_silence_timer(stage: int, timeout_sec: float):
        nonlocal silence_state
        if silence_timer_task[0] and not silence_timer_task[0].done():
            silence_timer_task[0].cancel()
        silence_state = f"STAGE_{stage}_WAITING"
        silence_timer_task[0] = asyncio.create_task(run_silence_timer(stage, timeout_sec))

    # Worker task for silence countdown with speech-onset hold
    async def run_silence_timer(stage: int, timeout_sec: float):
        nonlocal silence_state
        tracer.record_event("silence_timer_started", {"stage": stage, "timeout_seconds": timeout_sec, "language": current_language})
        try:
            await asyncio.sleep(timeout_sec)
        except asyncio.CancelledError:
            return

        # Provisional hold if agent or customer is speaking near timeout
        if is_agent_speaking or is_customer_speaking[0] or (time.time() - last_customer_speech_time[0] < 1.8):
            logger.info(f"Speech activity detected near silence timeout ({stage}), holding for 2.5s")
            try:
                await asyncio.sleep(2.5)
            except asyncio.CancelledError:
                return
            if silence_state != f"STAGE_{stage}_WAITING":
                return
            if is_agent_speaking or is_customer_speaking[0] or (time.time() - last_customer_speech_time[0] < 1.0):
                tracer.record_event("background_noise_ignored", {"reason": "unconfirmed_vad_burst"})

        if stage == 1:
            tracer.record_event("silence_timeout_triggered", {"stage": 1, "silence_duration": timeout_sec, "language": current_language})
            tracer.record_event("proactive_prompt_started", {"language": current_language})
            silence_state = "PROACTIVE_PROMPT_PENDING"
            lang_prompt = "Telugu" if current_language == "telugu" else ("Hindi" if current_language == "hindi" else "English")
            instruction = f"[System instruction: The caller has been silent. In {lang_prompt}, politely ask if they can hear you in 1 short sentence.]"
            try:
                if llm._session:
                    await llm._session.send_realtime_input(text=instruction)
                    if hasattr(llm, "_complete_turn"):
                        await llm._complete_turn()
            except Exception as exc:
                logger.warning(f"Failed to dispatch proactive prompt to Gemini: {exc}")

            # Watchdog: ensure we do not remain stuck in PROACTIVE_PROMPT_PENDING if model turn does not fire
            async def watchdog_stage2():
                await asyncio.sleep(6.0)
                if silence_state == "PROACTIVE_PROMPT_PENDING":
                    logger.info(f"Proactive prompt timed out for {call_uuid}, advancing to stage 2")
                    start_silence_timer(stage=2, timeout_sec=stage2_silence_sec)

            asyncio.create_task(watchdog_stage2())

        elif stage == 2:
            tracer.record_event("second_silence_timeout", {"stage": 2, "silence_duration": timeout_sec, "language": current_language})
            silence_state = "CLOSING_PENDING"
            lang_prompt = "Telugu" if current_language == "telugu" else ("Hindi" if current_language == "hindi" else "English")
            closing_instruction = f"[System instruction: The caller is still silent. In {lang_prompt}, say a polite 1-sentence goodbye and conclude.]"
            try:
                if llm._session:
                    await llm._session.send_realtime_input(text=closing_instruction)
                    if hasattr(llm, "_complete_turn"):
                        await llm._complete_turn()
            except Exception as exc:
                logger.warning(f"Failed to dispatch closing message to Gemini: {exc}")

            # Watchdog: disconnect cleanly if model closing turn is delayed
            async def watchdog_closing():
                nonlocal silence_state
                await asyncio.sleep(6.0)
                if silence_state == "CLOSING_PENDING":
                    logger.info(f"Closing turn timed out for {call_uuid}, terminating line")
                    silence_state = "TERMINATING"
                    final_disp = "not_talking" if tracer.turns_count <= 2 else "dropped"
                    db.record_disposition(call_uuid=call_uuid, disposition=final_disp, reason="Customer silence timeout")
                    try:
                        await vobiz_api.hangup_call(call_uuid)
                    except Exception:
                        pass
                    if task_ref[0] and not task_ref[0].has_finished():
                        await task_ref[0].queue_frame(EndFrame())

            asyncio.create_task(watchdog_closing())

    # Disconnect line cleanly after farewell audio finishes playing out
    async def inactivity_hangup(delay: float = 2.5):
        await asyncio.sleep(delay)
        waited_for_speech = 0.0
        while is_agent_speaking and waited_for_speech < 5.0:
            await asyncio.sleep(0.2)
            waited_for_speech += 0.2
        if waited_for_speech > 0:
            await asyncio.sleep(0.8)
        logger.info(f"Farewell completion hangup for {call_uuid}, terminating call")
        try:
            llm.set_audio_input_paused(True)
        except Exception:
            pass
        try:
            await vobiz_api.hangup_call(call_uuid)
        except Exception as e:
            logger.warning(f"Inactivity hangup failed for {call_uuid}: {e}")
        if task_ref[0] and not task_ref[0].has_finished():
            logger.info(f"Executing graceful termination for call {call_uuid}")
            await task_ref[0].queue_frame(EndFrame())

    # Handler for end_call tool invoked by Gemini
    async def handle_end_call(params: FunctionCallParams) -> None:
        nonlocal farewell_concluded, silence_state

        args = params.arguments or {}
        raw_disp = str(args.get("disposition") or "dropped").strip().lower()
        valid_disps = {"interested", "not_interested", "wrong_number", "inquiry_drop", "not_talking", "dropped"}
        disposition = raw_disp if raw_disp in valid_disps else "dropped"
        reason = args.get("reason", "Call finished")

        if disposition == "interested":
            verified_name, verified_cb, reject_reason = validate_interested_end_call(args, caller_context=caller_context)
            if reject_reason:
                logger.warning(
                    f"[{call_uuid[:8]}] Rejected premature interested end_call ({reject_reason}); keeping call open. args={args}"
                )
                tracer.record_event("premature_interested_rejected", {"reason": reject_reason})
                if not is_agent_speaking:
                    start_silence_timer(stage=1, timeout_sec=stage1_silence_sec)
                await params.result_callback(
                    {
                        "status": "confirmation_required",
                        "reason": reject_reason,
                        "instruction": (
                            f"Do NOT end the call yet ({reject_reason}). "
                            "Ask politely in 1 short sentence ONLY for the missing or corrected detail without repeating your earlier executive pitch: "
                            "if callback_time was immediate/now/vague, explain callbacks are scheduled in upcoming slots and ask for a specific future time (like Today Evening or Tomorrow Morning); "
                            "otherwise confirm whether they are speaking with you, their name, or their direct confirmation for the upcoming callback slot."
                        ),
                    },
                    properties=FunctionCallResultProperties(run_llm=True),
                )
                return
            customer_name = verified_name
            callback_time = verified_cb
        elif disposition == "not_talking":
            customer_name = None
            callback_time = None
        else:
            customer_name = db._clean_lead_name(args.get("customer_name")) or None
            callback_time = None

        farewell_concluded = True
        if silence_timer_task[0] and not silence_timer_task[0].done():
            silence_timer_task[0].cancel()
        silence_state = "TERMINATED"

        logger.info(
            f"Tool end_call executed for {call_uuid}: disposition={disposition}, "
            f"customer_name={customer_name}, callback_time={callback_time}, reason={reason}"
        )
        tracer.disposition = disposition
        tracer.customer_name = customer_name
        tracer.callback_time = callback_time
        tracer.reason = reason
        tracer.record_event("tool_end_call_executed", {"disposition": disposition, "reason": reason, "name": customer_name, "callback": callback_time})
        db.record_disposition(
            call_uuid=call_uuid,
            disposition=disposition,
            customer_name=customer_name,
            callback_time=callback_time,
            reason=reason,
        )

        await params.result_callback(
            {"status": "recorded"},
            properties=FunctionCallResultProperties(run_llm=False),
        )

        if silence_hangup_task[0] is None or silence_hangup_task[0].done():
            silence_hangup_task[0] = asyncio.create_task(inactivity_hangup(delay=4.5))

    end_call_function = FunctionSchema(
        name="end_call",
        description=(
            "Hang up the phone call ONLY when the conversation clearly and cleanly concludes: after directly confirming a future Swargaseema callback with an engaged caller (interested), "
            "after giving official callback number 9115801234 and confirming the caller noted it (inquiry_drop), "
            "when the caller directly and explicitly declines the offer (not_interested), or indicates wrong number (wrong_number). "
            "NEVER call end_call for unclear, garbled, or noisy audio, third-party side conversations not directed at you, or caller confusion ('hello?', 'kya sun rahe ho?') — keep the call open instead. "
            "NEVER select 'interested' from background/side-talk or without asking the caller to confirm Swargaseema's callback first."
        ),
        properties={
            "disposition": {
                "type": "string",
                "enum": ["interested", "not_interested", "wrong_number", "inquiry_drop"],
                "description": (
                    "Call outcome disposition: 'interested' (ONLY when caller directly confirmed a Swargaseema senior executive callback + future slot + name), "
                    "'inquiry_drop' (caller prefers to call Swargaseema directly on 9115801234 and finished noting the number without booking an executive slot), "
                    "'not_interested' (caller explicitly and directly declines the callback/plots offer), or 'wrong_number' (wrong recipient)."
                ),
            },
            "caller_confirmed_callback": {
                "type": "boolean",
                "description": (
                    "REQUIRED TRUE for 'interested': True ONLY if the caller directly addressed you and explicitly said yes to a Swargaseema executive callback at the stated future time (never true from side chatter)."
                ),
            },
            "customer_name": {
                "type": "string",
                "description": (
                    "Exact full name clearly spoken by the caller on THIS call ONLY in standard English Latin spelling (NEVER copy from Excel, batch records, or Caller Record). "
                    "Listen carefully to all syllables and vowels without shortening or corrupting names (e.g. 'Madhavi' NOT 'Madri', 'Sridevi' NOT 'Srivi', 'Shiva', 'Ramesh'). "
                    "Never pass 'unknown', 'Not Provided', campaign/agent notes, or guessed letters."
                ),
            },
            "callback_time": {
                "type": "string",
                "description": "Explicitly agreed FUTURE callback period/date and time in English only (e.g. 'Today 5:00 PM', 'Today Evening', 'Tomorrow 11:00 AM'). NEVER pass 'Immediate', 'Immediately', 'Now', 'Right now', 'ASAP', or bare 'Today', and never infer from side chatter.",
            },
            "reason": {
                "type": "string",
                "description": "Brief explanation for ending the call.",
            },
        },
        required=["disposition"],
        handler=handle_end_call,
    )

    tools = ToolsSchema(standard_tools=[end_call_function])

    llm = GeminiLiveLLMService(
        api_key=get_gemini_api_key(),
        settings=GeminiLiveLLMService.Settings(
            system_instruction=build_system_instruction(active_system_prompt, caller_context=caller_context),
            voice=GEMINI_VOICE,
            model=GEMINI_MODEL,
            temperature=GEMINI_TEMPERATURE,
            top_p=GEMINI_TOP_P,
            vad=GeminiVADParams(
                start_sensitivity=StartSensitivity.START_SENSITIVITY_LOW,
                end_sensitivity=EndSensitivity.END_SENSITIVITY_LOW,
                prefix_padding_ms=int(os.getenv("VAD_PREFIX_PADDING_MS", "250")),
                silence_duration_ms=int(os.getenv("VAD_SILENCE_MS", "750")),
            ),
        ),
        tools=tools,
        start_audio_paused=True,
        inference_on_context_initialization=False,
    )

    # Wrap session ready to record exact Gemini handshake timing
    orig_handle_session_ready = llm._handle_session_ready
    async def wrapped_session_ready(session):
        t_gemini = time.time()
        t_ans = tracer.t_answer or t_gemini
        logger.info(f"[TIMING] [{call_uuid[:8]}] 3. Gemini session ready at {t_gemini:.3f} (+{t_gemini - t_ans:.3f}s from answer)")
        tracer.record_event("gemini_session_ready", {"elapsed_from_answer": round(t_gemini - t_ans, 3)})
        return await orig_handle_session_ready(session)
    llm._handle_session_ready = wrapped_session_ready

    # Automatic fallback rotation: if initial connection fails due to quota or auth, retry with fallback keys
    orig_conn_task_handler = llm._connection_task_handler
    async def resilient_connection_task_handler(config):
        if not transcript_enabled:
            # Omit input/output audio transcription from Gemini Live setup to eliminate transcription token cost
            config.input_audio_transcription = None
            config.output_audio_transcription = None
        max_attempts = len(GEMINI_API_KEYS)
        for attempt in range(max_attempts):
            try:
                return await orig_conn_task_handler(config)
            except Exception as exc:
                err_str = str(exc).lower()
                is_quota_or_auth = any(m in err_str for m in [
                    "429", "resource_exhausted", "quota", "403", "permission_denied",
                    "unauthenticated", "invalid", "1008"
                ])
                if is_quota_or_auth and attempt < max_attempts - 1:
                    new_key = rotate_gemini_api_key(f"Initial connect failure: {exc}")
                    llm._client = Client(api_key=new_key, http_options=getattr(llm, "_http_options", None))
                    tracer.record_event("gemini_key_rotated", {"attempt": attempt + 1, "reason": str(exc)[:80]})
                    await asyncio.sleep(0.5)
                    continue
                else:
                    logger.error(f"Gemini connection failed on attempt {attempt+1}/{max_attempts}: {exc}")
                    raise
    llm._connection_task_handler = resilient_connection_task_handler

    # Automatic fallback rotation: if quota runs out mid-call, rotate key and reconnect
    orig_handle_conn_error = llm._handle_connection_error
    async def resilient_handle_conn_error(error: Exception) -> bool:
        err_str = str(error).lower()
        if any(marker in err_str for marker in ["429", "resource_exhausted", "quota", "403", "permission_denied", "unauthenticated", "1008"]):
            new_key = rotate_gemini_api_key(f"Mid-call quota exhausted: {error}")
            llm._client = Client(api_key=new_key, http_options=getattr(llm, "_http_options", None))
            llm._consecutive_failures = 0
            tracer.record_event("gemini_midcall_key_rotated", {"reason": str(error)[:80]})
            return True
        return await orig_handle_conn_error(error)
    llm._handle_connection_error = resilient_handle_conn_error

    context = LLMContext()
    user_aggregator, assistant_aggregator = LLMContextAggregatorPair(context)

    # Save caller turns into database and handle silence cancellation
    @user_aggregator.event_handler("on_user_turn_message_added")
    async def on_user_spoken(aggregator, message: UserTurnMessageAddedMessage):
        nonlocal farewell_concluded, current_language, silence_state
        if farewell_concluded or silence_state == "TERMINATED":
            logger.info(f"Ignoring post-farewell audio turn for {call_uuid}")
            return

        if silence_hangup_task[0] and not silence_hangup_task[0].done():
            silence_hangup_task[0].cancel()
            logger.info(f"Caller spoke after farewell, cancelled silence hangup timer for {call_uuid}")
        farewell_concluded = False

        if silence_timer_task[0] and not silence_timer_task[0].done():
            silence_timer_task[0].cancel()

        if silence_state in ("STAGE_2_WAITING", "CLOSING_PENDING"):
            tracer.record_event(
                "disconnect_cancelled_customer_spoke",
                {"previous_state": silence_state, "text": ((message.content or "")[:60] if transcript_enabled else "")},
            )
        silence_state = "IDLE"

        if message and message.content:
            text = message.content.strip()
            tracer.turns_count += 1
            tracer.caller_speech_detected = True
            current_language = detect_spoken_language(text, current_language)
            if transcript_enabled and db.is_transcript_enabled():
                logger.info(f"[Caller] {text}")
                tracer.record_event("customer_turn_completed", {"text": text[:60]})
                tracer.record_event("meaningful_speech_detected", {"text": text[:60], "language": current_language})
                db.append_transcript(call_uuid, "caller", text)
            else:
                tracer.record_event("customer_turn_completed", {})

    # Pause silence timer while agent is speaking
    @assistant_aggregator.event_handler("on_assistant_turn_started")
    async def on_agent_turn_started(aggregator):
        nonlocal is_agent_speaking
        is_agent_speaking = True
        serializer.agent_speaking_started_at = time.time()
        if silence_timer_task[0] and not silence_timer_task[0].done():
            silence_timer_task[0].cancel()

    # Save agent turns and advance silence recovery lifecycle
    @assistant_aggregator.event_handler("on_assistant_turn_stopped")
    async def on_agent_spoken(aggregator, message: AssistantTurnStoppedMessage):
        nonlocal is_agent_speaking, silence_state, current_language, farewell_concluded
        is_agent_speaking = False
        serializer.agent_speaking_started_at = 0.0
        has_text = bool(message and message.content and message.content.strip())
        if has_text or not transcript_enabled:
            tracer.turns_count += 1
            if has_text:
                text = message.content.strip()
                current_language = detect_spoken_language(text, current_language)
                if transcript_enabled and db.is_transcript_enabled():
                    logger.info(f"[Agent] {text}")
                    tracer.record_event("agent_turn_completed", {"text": text[:60]})
                    db.append_transcript(call_uuid, "agent", text)
                else:
                    tracer.record_event("agent_turn_completed", {})
            else:
                tracer.record_event("agent_turn_completed", {})

            if farewell_concluded or silence_state == "TERMINATED":
                if silence_hangup_task[0] and not silence_hangup_task[0].done():
                    silence_hangup_task[0].cancel()
                silence_hangup_task[0] = asyncio.create_task(inactivity_hangup(delay=2.2))
                return

            if silence_state == "PROACTIVE_PROMPT_PENDING":
                tracer.record_event("proactive_prompt_completed", {"language": current_language})
                start_silence_timer(stage=2, timeout_sec=stage2_silence_sec)
            elif silence_state == "CLOSING_PENDING":
                tracer.record_event("closing_message_completed", {"language": current_language})
                silence_state = "TERMINATED"
                farewell_concluded = True
                final_disp = "not_talking" if tracer.turns_count <= 2 else "dropped"
                tracer.record_event("silence_disconnect_executed", {"call_uuid": call_uuid, "disposition": final_disp})
                db.record_disposition(
                    call_uuid=call_uuid,
                    disposition=final_disp,
                    reason="Customer silence timeout",
                )
                if silence_hangup_task[0] and not silence_hangup_task[0].done():
                    silence_hangup_task[0].cancel()
                silence_hangup_task[0] = asyncio.create_task(inactivity_hangup(delay=2.2))
            elif farewell_concluded:
                if silence_hangup_task[0] and not silence_hangup_task[0].done():
                    silence_hangup_task[0].cancel()
                silence_hangup_task[0] = asyncio.create_task(inactivity_hangup(delay=2.2))
            else:
                start_silence_timer(stage=1, timeout_sec=stage1_silence_sec)

    pipeline = Pipeline([
        transport.input(),
        threshold_gate,
        user_aggregator,
        llm,
        transport.output(),
        assistant_aggregator,
    ])

    task = PipelineTask(
        pipeline,
        params=PipelineParams(
            audio_in_sample_rate=16000,
            audio_out_sample_rate=16000,
            enable_metrics=True,
            enable_usage_metrics=True,
        ),
    )
    task_ref[0] = task
    greeting_task: Optional[asyncio.Task] = None

    # Stream pre-cached greeting smoothly without interruption
    async def play_cached_greeting():
        t_ans = tracer.t_answer or time.time()
        await serializer.stream_ready_event.wait()
        t_media = time.time()
        logger.info(f"[TIMING] [{call_uuid[:8]}] 2. Media-stream ready at {t_media:.3f} (+{t_media - t_ans:.3f}s from answer)")
        tracer.record_event("media_stream_ready", {"elapsed_from_answer": round(t_media - t_ans, 3), "stream_id": serializer._stream_id})

        if not greeting_pcm:
            serializer.is_greeting_playing = False
            llm.set_audio_input_paused(False)
            logger.info("No pre-recorded greeting audio file found; live model will greet")
            return

        t_greet_start = time.time()
        logger.info(f"[TIMING] [{call_uuid[:8]}] 4. Greeting playback start at {t_greet_start:.3f} (+{t_greet_start - t_ans:.3f}s from answer)")
        tracer.record_event("greeting_playback_start", {"elapsed_from_answer": round(t_greet_start - t_ans, 3)})

        if transcript_enabled and db.is_transcript_enabled():
            asyncio.create_task(asyncio.to_thread(db.append_transcript, call_uuid, "agent", active_greeting))
            tracer.record_event("agent_turn_completed", {"text": active_greeting[:60]})
        else:
            tracer.record_event("agent_turn_completed", {})
        tracer.turns_count += 1

        chunk = 1280
        frame_sec = 0.04
        lead_buffer_s = 0.4
        start_time = time.perf_counter()
        stream_id = serializer._stream_id
        first_chunk_sent = False

        for i in range(0, len(greeting_pcm), chunk):
            if websocket.client_state.name != "CONNECTED":
                break

            chunk_data = greeting_pcm[i : i + chunk]
            frame_time = (i / chunk) * frame_sec
            payload = base64.b64encode(chunk_data).decode("utf-8")
            msg = json.dumps({
                "event": "playAudio",
                "media": {
                    "contentType": "audio/x-l16",
                    "sampleRate": 16000,
                    "payload": payload,
                },
                "streamId": stream_id,
            })

            try:
                await websocket.send_text(msg)
                tracer.record_audio_out(len(chunk_data), sample_rate=16000)
            except Exception as exc:
                logger.warning(f"Greeting streaming interrupted: {exc}")
                break

            if not first_chunk_sent:
                first_chunk_sent = True
                t_first = time.time()
                logger.info(f"[TIMING] [{call_uuid[:8]}] 5. First audio chunk sent at {t_first:.3f} (+{t_first - t_ans:.3f}s from answer)")
                tracer.record_event("first_audio_chunk_sent", {"elapsed_from_answer": round(t_first - t_ans, 3)})

            elapsed = time.perf_counter() - start_time
            ahead = frame_time - elapsed
            if ahead > lead_buffer_s:
                await asyncio.sleep(ahead - lead_buffer_s)

        # Allow carrier audio path to finish playing final frames
        await asyncio.sleep(0.4)
        serializer.is_greeting_playing = False
        llm.set_audio_input_paused(False)

        # Forward caller audio from greeting window only if clear speech exceeds threshold
        if serializer.greeting_inbound_buffer and llm._session:
            buffered_audio = bytes(serializer.greeting_inbound_buffer)
            serializer.greeting_inbound_buffer.clear()
            gated_greeting_audio = filter_greeting_pcm(buffered_audio)
            if gated_greeting_audio:
                try:
                    await llm._session.send_realtime_input(
                        audio=Blob(data=gated_greeting_audio, mime_type="audio/pcm;rate=16000")
                    )
                    logger.info(f"Forwarded {len(gated_greeting_audio)} bytes of clear caller audio from greeting window")
                except Exception as exc:
                    logger.warning(f"Failed to forward greeting caller audio: {exc}")
            else:
                logger.info(f"Discarded {len(buffered_audio)} bytes of below-threshold audio from greeting window")

        t_greet_end = time.time()
        logger.info(f"[TIMING] [{call_uuid[:8]}] 6. Greeting completed at {t_greet_end:.3f} (+{t_greet_end - t_ans:.3f}s from answer)")
        tracer.record_event("greeting_completed", {"elapsed_from_answer": round(t_greet_end - t_ans, 3)})

        # Start initial Stage 1 silence monitoring after greeting completes
        start_silence_timer(stage=1, timeout_sec=stage1_silence_sec)

    greeting_task = asyncio.create_task(play_cached_greeting())

    @transport.event_handler("on_client_connected")
    async def on_client_connected(transport_instance, client):
        logger.info(f"Vobiz WebSocket connected for call {call_uuid}")
        tracer.record_event("vobiz_stream_connected", {"stream_id": serializer._stream_id})
        tracer.record_event("gemini_session_ready", {"model": GEMINI_MODEL, "voice": GEMINI_VOICE})
        # Seed concise initial turn state referencing unified system_instruction rules
        ctx_bits: List[str] = []
        if caller_context.get("call_time"):
            ctx_bits.append(f"CalledAt={caller_context['call_time']}")
        ctx_summary = f" Caller record: {', '.join(ctx_bits)}." if ctx_bits else ""
        spoken_cb_num = format_phone_for_voice(SWARGASEEMA_CALLBACK_NUMBER, slow_repeat=False)

        turn_behavior = (
            f"Follow the active template script, Caller Record facts, and Universal Consistency Rules in system_instruction.{ctx_summary} "
            f"Mirror the caller's language cleanly (Telugu/Hindi/English), treat language-only requests without assuming interest, "
            f"speak strictly 1 warm concise sentence per turn, NEVER repeat 'senior executive' phrases across turns; on a first soft 'No'/'Ledu'/'Endu'/'Enduku' NEVER pitch an executive callback — apologize politely once (Hindi in pure Hindi: 'Pareshan karne ke liye maafi chahti hoon ji...') and ask if they want to know about Swargaseema (if YES, tell them; if NO, say goodbye once and invoke end_call(disposition='not_interested') immediately), "
            f"ignore third-party side conversations, handle 'Who are you?' and 'When did I call?' factually, "
            f"if caller asks whether to call back on this number or says they will call themselves, tell them NOT this number and share '{spoken_cb_num}' slowly with an offer to repeat once (wait for yes/no, repeat slowly if yes, end cleanly with disposition='inquiry_drop' once noted), "
            f"and before calling end_call(disposition='interested') ALWAYS ask and capture ONLY the caller's exact spoken name on this call preserving all syllables carefully (e.g. 'Madhavi' not 'Madri', never from Excel/batch metadata) + explicit direct yes + a specific UPCOMING callback slot (never 'Immediate'/'Now') + caller_confirmed_callback=true."
        )
        dev_instruction = (
            f"Call connected. Opening greeting already delivered: '{active_greeting}'. "
            f"Do not repeat the greeting; listen attentively and respond cleanly. {turn_behavior}"
        ) if greeting_pcm else (
            f"Call connected. Speak ONLY this opening greeting in a warm natural tone and wait: '{active_greeting}'. {turn_behavior}"
        )

        context.add_message({
            "role": "developer",
            "content": dev_instruction,
        })
        if greeting_pcm:
            context.add_message({
                "role": "assistant",
                "content": active_greeting,
            })
        # Seed initial context so Gemini Live sets _ready_for_realtime_input immediately
        await task.queue_frames([LLMContextFrame(context)])

    @transport.event_handler("on_client_disconnected")
    async def on_client_disconnected(transport_instance, client):
        logger.info(f"Vobiz WebSocket disconnected for call {call_uuid}")
        if greeting_task and not greeting_task.done():
            greeting_task.cancel()
        if silence_hangup_task[0] and not silence_hangup_task[0].done():
            silence_hangup_task[0].cancel()
        if silence_timer_task[0] and not silence_timer_task[0].done():
            silence_timer_task[0].cancel()
        serializer.on_inbound_audio = None
        threshold_gate.reset()
        await task.cancel()

    runner = WorkerRunner(handle_sigint=False)
    try:
        await runner.add_workers(task)
        await runner.run()
    except asyncio.CancelledError:
        logger.info(f"Call task cancelled for {call_uuid}")
    except Exception as exc:
        logger.error(f"Pipeline error on call {call_uuid}: {exc}")
        tracer.record_error("pipeline_error", str(exc))
        err_str = str(exc).lower()
        if any(m in err_str for m in ["429", "resource_exhausted", "quota", "403", "permission_denied", "unauthenticated", "1008"]):
            rotate_gemini_api_key(f"Pipeline quota error on call {call_uuid}: {exc}")
    finally:
        db.finalize_call(call_uuid)
        logger.info(f"Finished pipeline session for call {call_uuid}")
