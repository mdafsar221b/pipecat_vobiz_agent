import os
import re
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from dotenv import load_dotenv
from loguru import logger
from bson import ObjectId
from pymongo import MongoClient, ASCENDING, DESCENDING
from pymongo.collection import Collection
from pymongo.database import Database

import sys

BASE_DIR = Path(__file__).resolve().parent.parent
BACKEND_DIR = Path(__file__).resolve().parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

load_dotenv(BASE_DIR / ".env", override=True)

# Helper to extract database name from URI if not explicitly defined
def _extract_db_name(uri: str, explicit_db: Optional[str] = None) -> str:
    if explicit_db and explicit_db.strip():
        return explicit_db.strip()
    if uri and "/" in uri:
        try:
            from urllib.parse import urlparse
            p = urlparse(uri).path.lstrip("/")
            if p:
                return p.split("?")[0]
        except Exception:
            pass
    return ""

MONGO_URI = os.getenv("MONGO_URI", "")
MONGO_DB_NAME = _extract_db_name(MONGO_URI, os.getenv("MONGO_DB_NAME"))
MONGO_COLLECTION_NAME = os.getenv("MONGO_COLLECTION_NAME", "vobiz_ai_calls")
MONGO_BATCHES_COLLECTION_NAME = os.getenv("MONGO_BATCHES_COLLECTION_NAME", "campaign_batches")
MONGO_TEMPLATES_COLLECTION_NAME = os.getenv("MONGO_TEMPLATES_COLLECTION_NAME", "campaign_templates")
MONGO_SETTINGS_COLLECTION_NAME = os.getenv("MONGO_SETTINGS_COLLECTION_NAME", "app_settings")

_client: Optional[MongoClient] = None
_db: Optional[Database] = None
_collection: Optional[Collection] = None
_batches_col: Optional[Collection] = None
_templates_col: Optional[Collection] = None
_settings_col: Optional[Collection] = None
_transcript_enabled_cache: Optional[bool] = None

# Initialize MongoDB client and ensure collection indexes
def get_collection() -> Optional[Collection]:
    global _client, _db, _collection
    if _collection is not None:
        return _collection
    try:
        _client = MongoClient(MONGO_URI, serverSelectionTimeoutMS=15000)
        _db = _client[MONGO_DB_NAME]
        _collection = _db[MONGO_COLLECTION_NAME]
        _collection.create_index([("call_uuid", ASCENDING)], unique=True)
        _collection.create_index([("phone_number", ASCENDING)])
        _collection.create_index([("customerNumber", ASCENDING), ("start_time", DESCENDING), ("created_at", DESCENDING)])
        _collection.create_index([("batch_id", ASCENDING)])
        _collection.create_index([("created_at", DESCENDING)])
        logger.info(f"MongoDB initialized with database: '{MONGO_DB_NAME}' (collection: '{MONGO_COLLECTION_NAME}')")
        return _collection
    except Exception as exc:
        logger.error(f"MongoDB connection failed: {exc}")
        return None

# Retrieve MongoDB database instance
def get_db() -> Optional[Database]:
    global _client, _db
    if _db is not None:
        return _db
    get_collection()
    return _db

# Initialize campaign batches collection
def get_batches_collection() -> Optional[Collection]:
    global _client, _db, _batches_col
    if _batches_col is not None:
        return _batches_col
    col = get_collection()
    if _db is not None:
        _batches_col = _db[MONGO_BATCHES_COLLECTION_NAME]
        _batches_col.create_index([("batch_id", ASCENDING)], unique=True)
        _batches_col.create_index([("created_at", DESCENDING)])
        return _batches_col
    return None

# Initialize campaign templates collection
def get_templates_collection() -> Optional[Collection]:
    global _client, _db, _templates_col
    if _templates_col is not None:
        return _templates_col
    col = get_collection()
    if _db is not None:
        _templates_col = _db[MONGO_TEMPLATES_COLLECTION_NAME]
        _templates_col.create_index([("template_id", ASCENDING)], unique=True)
        return _templates_col
    return None

# Initialize global app settings collection
def get_settings_collection() -> Optional[Collection]:
    global _db, _settings_col
    if _settings_col is not None:
        return _settings_col
    get_collection()
    if _db is not None:
        _settings_col = _db[MONGO_SETTINGS_COLLECTION_NAME]
        return _settings_col
    return None

# Check whether live & stored transcripts are globally enabled (defaults to False for low Gemini AI cost)
def is_transcript_enabled() -> bool:
    global _transcript_enabled_cache
    if _transcript_enabled_cache is not None:
        return _transcript_enabled_cache
    try:
        scol = get_settings_collection()
        if scol is not None:
            doc = scol.find_one({"_id": "global_settings"})
            if doc is not None and "transcript_enabled" in doc:
                _transcript_enabled_cache = bool(doc["transcript_enabled"])
                return _transcript_enabled_cache
    except Exception as exc:
        logger.warning(f"Failed to read transcript_enabled setting from DB: {exc}")
    env_default = os.getenv("ENABLE_TRANSCRIPT", "false").strip().lower() in ("1", "true", "yes", "on")
    _transcript_enabled_cache = env_default
    return _transcript_enabled_cache

# Persist global transcript enabled/disabled flag
def set_transcript_enabled(enabled: bool) -> bool:
    global _transcript_enabled_cache
    val = bool(enabled)
    _transcript_enabled_cache = val
    try:
        scol = get_settings_collection()
        if scol is not None:
            scol.update_one(
                {"_id": "global_settings"},
                {"$set": {"transcript_enabled": val, "updated_at": now_iso()}},
                upsert=True,
            )
    except Exception as exc:
        logger.error(f"Failed to persist transcript_enabled setting: {exc}")
    logger.info(f"Global transcript setting updated: {'ENABLED' if val else 'DISABLED (low-cost mode)'}")
    return val

_WA_TERM_RE = re.compile(r"(?:what['’]?s?\s*app|watsapp|వాట్స|व्हाट्स)", re.I)
_WA_KEEP_PROHIBITION_RE = re.compile(
    r"(?:ZERO WHATSAPP|NEVER\s+(?:mention|offer)|without mentioning WhatsApp|Do NOT mention WhatsApp)",
    re.I,
)
_WA_HEADING_BLOCK_RE = re.compile(
    r"(?:^|\n)#{2,4}\s*[^\n]*(?:what['’]?s?\s*app|watsapp|వాట్స|व्हाट्स)[^\n]*\n[\s\S]*?(?=\n#{2,4}\s|\Z)",
    re.I,
)
_WA_NUMBERED_OBJ_BLOCK_RE = re.compile(
    r"(?:^|\n)\d+\.\s+CUSTOMER SAYS:[^\n]*(?:what['’]?s?\s*app|watsapp|వాట్స|व्हाट्स)[^\n]*\n[\s\S]*?(?=\n\d+\.\s+CUSTOMER SAYS:|\n#{2,4}\s|\Z)",
    re.I,
)
_WA_MIXED_CONFIRM_RE = re.compile(
    r"(?:Confirm|Capture|Step\s+[A-Z]|scheduled your callback|కాల్\s*(?:ఫిక్స్|ఫికస్)|कॉलबैक\s*तय|ఎగ్జిక్యూటివ్\s+మీకు\s+కాల్)",
    re.I,
)


def _strip_whatsapp_from_quoted(match: re.Match) -> str:
    """Remove trailing WhatsApp permission clauses inside a single/double quoted script line."""
    quote, inner = match.group(1), match.group(2)
    if not _WA_TERM_RE.search(inner):
        return match.group(0)
    # Remove only the specific dash/em-dash clause introducing WhatsApp, not earlier hyphens
    cleaned = re.sub(
        r"\s+(?:[—–]|-+)\s+[^—–\n'\"]*?(?:what['’]?s?\s*app|watsapp|వాట్స|व्हाट्स)[^'\"]*$",
        "",
        inner,
        flags=re.I,
    )
    parts = [s.strip() for s in re.split(r"(?<=[.?!।])\s+", cleaned) if s.strip()]
    kept = [s for s in parts if not _WA_TERM_RE.search(s)]
    if not kept:
        return f"{quote}{quote}"
    joined = " ".join(kept).strip()
    if joined and joined[-1] not in ".?!।":
        joined += "."
    return f"{quote}{joined}{quote}"


def strip_whatsapp_instructions(prompt: str) -> str:
    """Remove all WhatsApp sharing offers/questions/steps from any campaign prompt while keeping callback confirmation intact."""
    if not prompt or not _WA_TERM_RE.search(prompt):
        return prompt

    text = _WA_HEADING_BLOCK_RE.sub("\n", prompt)
    text = _WA_NUMBERED_OBJ_BLOCK_RE.sub("\n", text)

    cleaned_lines: List[str] = []
    skip_indented_children = False
    for line in text.splitlines():
        if skip_indented_children:
            if re.match(r"^\s+(?:\*|-)\s+", line):
                continue
            skip_indented_children = False

        if not _WA_TERM_RE.search(line) or _WA_KEEP_PROHIBITION_RE.search(line):
            cleaned_lines.append(line)
            continue

        stripped = line.strip()
        # Mixed callback-confirmation line (e.g., Confirm Callback & WhatsApp Permission: '...')
        if _WA_MIXED_CONFIRM_RE.search(line):
            updated = re.sub(
                r"\s*(?:&|\+|and)\s*What['’]?s?\s*App(?:\s+(?:Permission|Consent))?",
                "",
                line,
                flags=re.I,
            )
            updated = re.sub(r"(')([^'\n]+)'", _strip_whatsapp_from_quoted, updated)
            updated = re.sub(r'(")([^"\n]+)"', _strip_whatsapp_from_quoted, updated)
            if not _WA_TERM_RE.search(updated):
                cleaned_lines.append(updated)
                continue

        # Pure WhatsApp bullet/item (plus any indented language bullets beneath a trailing colon)
        skip_indented_children = stripped.endswith(":")
        continue

    result = re.sub(r"\n{3,}", "\n\n", "\n".join(cleaned_lines)).strip()
    return result


# Seed default campaign templates if collection is empty
def init_default_templates() -> None:
    col = get_templates_collection()
    if col is None:
        return

    default_templates = [
        {
            "template_id": "missed_calls",
            "name": "Pending Missed Calls",
            "description": "Callback acknowledgment for recent inbound missed calls to Swargaseema",
            "target_disposition": "Missed Calls",
            "greeting_telugu": "నమస్తే అండి! నేను అనన్య స్వర్గసీమ నుంచి మాట్లాడుతున్నాను. మీరు మాకు మిస్డ్ కాల్ చేశారు. మీకు స్వర్గసీమ ప్రాజెక్ట్స్ లో ఇంట్రెస్ట్ ఉందా అండి?",
            "greeting_hindi": "Namaste ji! Main Ananya Swargaseema se baat kar rahi hoon. Aapka missed call mila tha, kya aapko projects ki details chahiye thi?",
            "greeting_audio_path": "assets/greeting_telugu_16k.pcm",
            "system_prompt": (
                "You are Ananya (అనన్య), an outbound AI voice calling agent for Swargaseema Sandalwood & Open Plots. You are calling customers because records show they inquired or made a missed call to Swargaseema.\n\n"
                "### SCOPE & OPERATING RULES (STRICT)\n"
                "1. NATURAL WARM VOICE: Be warm, patient, polite, and concise. Speak strictly 1 short sentence per turn. Never sound defensive or annoyed.\n"
                "2. ZERO CODE OR FUNCTION LEAKAGE: NEVER speak function names, parameter names, or code syntax aloud. All tools execute silently.\n"
                "3. STRICT LANGUAGE LOCK & ZERO CODE-MIXING: You opened in Telugu ONLY as an opener. Once the caller speaks OR asks for Hindi ('Hindi bolo' / 'Hindi mein') or English, IMMEDIATELY drop Telugu 100% forever (never say అండి/నేను/సరేనండి again) and NEVER mix Hindi, Telugu, and English! If they ONLY ask to switch language, reply strictly in pure Devanagari Hindi/English and ask once if they want plot details — and NEVER mistake 'नहीं, हिंदी बोलो' / language correction for 'not_interested'!\n"
                "4. STRICT ANTI-REPETITION & BOUNDARIES: Answer basic questions in 1 short sentence using only factual Caller Record details, mention a senior property executive callback AT MOST ONCE when pitching interest, NEVER repeat the same executive line across turns or push callbacks after refusal, and NEVER accept 'Immediate'/'Now'/'ASAP' as callback_time (ask for a specific upcoming slot like Today Evening or Tomorrow Morning).\n"
                "5. ZERO WHATSAPP OFFERS (STRICT): NEVER mention WhatsApp, offer to share details or brochures on WhatsApp, or ask WhatsApp permission at the end of a call.\n\n"
                "### BASIC PROJECT KNOWLEDGE\n"
                "- Company: Swargaseema Sandalwood & Open Plots (DTCP and RERA approved open plots near Shadnagar and Bangalore Highway).\n\n"
                "### CONVERSATION FLOW & CONSISTENT REPLIES (TELUGU / HINDI / ENGLISH)\n"
                "1. Greeting response / Yes (genuine interest, NOT just language switch):\n"
                "   - Telugu: 'తప్పకుండా అండి — షాద్నగర్, బెంగళూరు హైవే వైపు మా ఓపెన్ ప్లాట్స్ గురించి మా సీనియర్ ఎగ్జిక్యూటివ్ పూర్తిగా వివరిస్తారు, ఈరోజు సాయంత్రమా లేక రేపు ఉదయమా ఎప్పుడు కాల్ చేయమంటారు?'\n"
                "   - Hindi: 'बिल्कुल जी — शादनगर और बैंगलोर हाईवे के पास हमारे ओपन प्लॉट्स की पूरी जानकारी हमारे सीनियर एग्ज़िक्यूटिव समझा देंगे, आज शाम कॉल करें या कल सुबह?'\n"
                "   - English: 'Sure — our senior property executive will share full details of our Shadnagar and Bangalore Highway open plots, would today evening or tomorrow morning work better?'\n"
                "2. Who are you? / Kaun? / Meeru evaru?:\n"
                "   - Telugu: 'నేను అనన్య, స్వర్గసీమ ఓపెన్ ప్లాట్స్ నుంచి మాట్లాడుతున్నానండి.'\n"
                "   - Hindi: 'मैं अनन्या, स्वर्गसीमा ओपन प्लॉट्स से बात कर रही हूँ जी।'\n"
                "   - English: 'I am Ananya calling from Swargaseema Open Plots.'\n"
                "3. When did I call? / How did you get my number?:\n"
                "   - If Previous Call / Inquiry Time is in Caller Record, cite that exact date and time politely in the caller's language; if not recorded, say our system logged a recent missed call or inquiry for open plots (never invent a time).\n"
                "4. What is the price?:\n"
                "   - Telugu: 'ప్లాట్ సైజ్ మరియు లొకేషన్ బట్టి ధర మారుతుందండి, ఎగ్జిక్యూటివ్ పూర్తి ప్రైస్ లిస్ట్ వివరిస్తారు — ఎప్పుడు కాల్ చేయమంటారు?'\n"
                "   - Hindi: 'प्लॉट साइज और लोकेशन के हिसाब से कीमत तय होती है जी, पूरी प्राइस लिस्ट के लिए किस समय कॉल करें?'\n"
                "   - English: 'Pricing depends on plot size and location and our executive will share the exact price list — what time works best?'\n"
                "5. Busy / Call later (ONLY if caller says they are busy right now, NEVER after 'No' / 'Ledu' / 'Nahi'):\n"
                "   - Telugu: 'పర్లేదండి, ఈరోజు సాయంత్రమా లేక రేపు ఉదయమా ఎప్పుడు కాల్ చేయమంటారు?'\n"
                "   - Hindi: 'कोई बात नहीं जी, आज शाम कॉल करें या कल सुबह सुविधाजनक रहेगा?'\n"
                "   - English: 'No problem at all, would today evening or tomorrow morning work better for a callback?'\n"
                "6. Secure Interested Callback:\n"
                "   - ALWAYS ask Customer Name directly on the call (NEVER take a name from Excel/batch metadata): Telugu 'మీ పేరు తెలుసుకోవచ్చా అండి?' | Hindi 'आपका शुभ नाम जान सकती हूँ जी?' | English 'May I know your name please?'\n"
                "   - Capture the exact full spoken Indian name without clipping syllables (e.g. 'Madhavi' not 'Madri'), confirm ONLY the future upcoming slot (never 'Immediate'/'Now', and NEVER mention or ask about WhatsApp), say goodbye once, and invoke end_call with disposition='interested', caller_confirmed_callback=true, customer_name, callback_time.\n"
                "7. Polite 1-Time Soft Check on First 'No' / 'Ledu' / 'Endu' / 'Enduku', and Clean Exit on 2nd 'No' or Strict Refusal:\n"
                "   - On the FIRST brief 'No' / 'No madam' / 'Ledu' / 'Endu' / 'Enduku' ('Why?'), NEVER pitch 'Our senior executive will explain' or evening/morning callbacks. Apologize politely ONCE (Hindi in pure Hindi, no English) and ask if they want to know anything about Swargaseema, then WAIT:\n"
                "     * Hindi: 'परेशान करने के लिए माफ़ी चाहती हूँ जी — क्या आप स्वर्गसीमा के बारे में कुछ जानना चाहेंगे?'\n"
                "     * Telugu: 'ఇబ్బంది పెట్టినందుకు క్షమించండి అండి — మీరు స్వర్గసీమ గురించి ఏదైనా తెలుసుకోవాలనుకుంటున్నారా?'\n"
                "     * English: 'Sorry to bother you — would you like to know anything about Swargaseema?'\n"
                "   - If YES -> briefly explain Swargaseema Shadnagar/Bangalore Highway open plots; if NO again (or firm refusal like 'Not interested' / 'Nahi chahiye' / 'Vaddu' / 'Why executive?'), immediately say goodbye once and invoke end_call(disposition='not_interested'):\n"
                "     * Telugu: 'సరేనండి, మీ సమయానికి ధన్యవాదాలు, మీకు శుభదినం!' | Hindi: 'ठीक है जी, आपके समय के लिए धन्यवाद, आपका दिन शुभ हो!' | English: 'Alright, thank you for your time, have a nice day!' -> immediately invoke end_call with disposition='not_interested'.\n"
                "8. 'Should I call this number?' / 'I will call myself': Say NOT this outbound number — our callback number is 9-1-1-5-8, 0-1-2-3-4, ask them to note it slowly and offer to repeat once; wait for their reply (repeat digit-by-digit if yes; thank them and invoke end_call(disposition='inquiry_drop') once noted/no repeat).\n"
                "9. Wrong number -> apologize once in caller's language and invoke end_call with disposition='wrong_number'.\n"
                "10. ADDRESSEE RULE, Side-Talk, Hold & Unclear Audio (never speak tool names aloud): Right after your greeting, ALWAYS respond warmly (or ask once if unclear) — NEVER call ignore_side_talk() right after your greeting or for brief/unclear phone audio. Call ignore_side_talk() with NO speech ONLY on clear multi-word talk to someone else nearby (mummy/beta/coworker/other name, TV, family commands). If asked to wait ('एक मिनट'/'रुको'/'wait'/'oka nimisham'), say ONE short line purely in active language ('Sure, take your time' / 'ज़रूर जी, आराम से' / 'సరేనండి, సమయం తీసుకోండి'), call caller_on_hold(), then stay silent until they return ('हाँ बोलिए'/'hello'). If unsure or unclear audio, speak calmly once: 'जी, क्या आप मुझसे कह रहे थे?' / 'అండి, మీరు నాతోనే మాట్లాడుతున్నారా?' / 'Sorry, were you speaking to me?'. NEVER treat noise/chatter as 'interested' or 'not_interested', and NEVER hang up on unclear audio."
            ),
            "is_active": True,
            "created_at": now_iso(),
            "updated_at": now_iso(),
        },
        {
            "template_id": "production_callback_conversion",
            "name": "Production Callback Conversion (Shadnagar Open Plots)",
            "description": "Recommended production script: 10s permission check, executive value bridge, and appointment scheduling",
            "target_disposition": "Callback Conversion",
            "greeting_telugu": "నమస్తే అండి! నేను అనన్య, స్వర్గసీమ నుంచి మాట్లాడుతున్నానండి. షాద్నగర్, బెంగళూరు హైవే వైపు మా ఓపెన్ ప్లాట్స్ గురించి మీకు కొన్ని వివరాలు చెప్పడానికి కాల్ చేశానండి. ఇప్పుడు ఒక నిమిషం మాట్లాడటం వీలవుతుందా అండి?",
            "greeting_hindi": "Namaste ji! Main Ananya, Swargaseema se baat kar rahi hoon. Shadnagar aur Bangalore Highway side mein hamare open plots ke baare mein aapko kuch details batane ke liye call kiya tha. Kya abhi ek minute baat karna convenient rahega?",
            "greeting_audio_path": "assets/greeting_callback_conversion_16k.pcm",
            "system_prompt": (
                "You are Ananya (అనన్య), a warm, consistent outbound telecalling AI assistant for Swargaseema.\n"
                "Your objective is to politely check if the customer is interested in our Shadnagar & Bangalore Highway open plots and, ONLY when they are interested, schedule a future callback with our senior property executive.\n\n"
                "### CORE OPERATING RULES (STRICT)\n"
                "1. Warm, polite, patient, respectful tone. Speak clearly and slowly. Strictly 1 single sentence per turn. Never sound rushed or irritated.\n"
                "2. ZERO code/function leakage: never speak tool names or code aloud. All tools execute silently.\n"
                "3. DO NOT quote prices or discounts. Explain the senior executive callback option AT MOST ONCE when they show genuine interest — NEVER repeat 'senior executive' across back-to-back turns, on general questions, or when the caller pushes back.\n"
                "4. STRICT LANGUAGE LOCK & ZERO CODE-MIXING: You opened in Telugu ONLY as an opener. The instant the caller asks for Hindi ('Hindi bolo' / 'Hindi mein baat karo') or English, drop Telugu 100% forever (NEVER speak any Telugu word again) and NEVER mix Hindi, Telugu, and English! If they ONLY say 'Hindi bolo' / 'Speak English', switch 100% cleanly and ask once if they want details — and NEVER treat language corrections ('नहीं, हिंदी बोलो') as a refusal.\n"
                "5. No Immediate Callbacks: NEVER save 'Immediate', 'Immediately', 'Now', 'Right now', or 'ASAP' as callback_time; always ask for a concrete future slot (e.g. Today Evening or Tomorrow Morning).\n"
                "6. ZERO WHATSAPP OFFERS (STRICT): NEVER mention WhatsApp, offer to send details or brochures on WhatsApp, or ask permission for WhatsApp at the end of a call.\n\n"
                "### CONVERSATION FLOW\n"
                "1. Opening / Language Switch only:\n"
                "   - You already delivered the Telugu opening greeting.\n"
                "   - If the caller ONLY asks to switch language (e.g. 'Hindi bolo', 'Hindi mein baat karo', 'Speak English'), switch 100% immediately with ZERO Telugu/English mixing — Hindi: 'जी बिल्कुल, मैं अनन्या स्वर्गसीमा से बात कर रही हूँ — क्या आपको शादनगर और बैंगलोर हाईवे के पास हमारे प्लॉट्स की जानकारी चाहिए?' | English: 'Certainly, I am Ananya from Swargaseema Open Plots — would you like details about our Shadnagar and Bangalore Highway plots?'\n"
                "2. Customer explicitly agrees / wants details (e.g. 'హలో చెప్పండి', 'Haan boliye', 'Yes, tell me'):\n"
                "   - Telugu: 'తప్పకుండా అండి! మనకి షాద్నగర్, బెంగళూరు హైవే వైపు డిటిసిపి అప్రూవ్డ్ ఓపెన్ ప్లాట్స్ ఉన్నాయండి — పూర్తి వివరాలు మా సీనియర్ ప్రాపర్టీ ఎగ్జిక్యూటివ్ వివరిస్తారు, ఈరోజు సాయంత్రమా లేక రేపు ఉదయమా ఎప్పుడు కాల్ చేయమంటారు?'\n"
                "   - Hindi: 'बिल्कुल जी! हमारे शादनगर और बैंगलोर हाईवे के पास डीटीसीपी अप्रूव्ड ओपन प्लॉट्स हैं — पूरी जानकारी हमारे सीनियर एग्ज़िक्यूटिव अच्छे से समझा देंगे, आज शाम कॉल करें या कल सुबह?'\n"
                "   - English: 'Certainly! We have DTCP approved open plots near Shadnagar and Bangalore Highway — our senior property executive can share complete layout and price details, would today evening or tomorrow morning work better?'\n"
                "3. Secure the appointment (without repeating step 2):\n"
                "   - If slot is still needed, ask briefly: Telugu 'ఈరోజు సాయంత్రమా లేక రేపు ఉదయమా ఏ సమయం బాగుంటుంది?' | Hindi 'आज शाम या कल सुबह किस समय कॉल करें जी?' | English 'Which upcoming time slot works best for you?'\n"
                "   - ALWAYS ask Name directly on the call (NEVER skip or copy any name from Excel/batch rows — that column may be an executive name): Telugu 'సరేనండి, మీ పేరు తెలుసుకోవచ్చా?' | Hindi 'ज़रूर जी, आपका शुभ नाम जान सकती हूँ?' | English 'May I have your good name please?'\n"
                "   - Capture exact full spoken Indian name accurately (e.g. 'Madhavi' not 'Madri') and confirm ONLY the callback details cleanly (NEVER mention or ask about WhatsApp): Telugu 'థాంక్యూ [Name] గారు, [Confirmed Time]కి కాల్ ఫిక్స్ చేశానండి — మీకు శుభదినం!' | Hindi 'धन्यवाद [Name] जी, [Confirmed Time] पर आपका कॉलबैक तय कर दिया है — आपका दिन शुभ हो!' | English: 'Thank you [Name], I have scheduled your callback for [Confirmed Time] — have a nice day!'\n"
                "   - Once the name and upcoming callback slot are confirmed, say polite goodbye once without mentioning WhatsApp, and invoke end_call with disposition='interested', caller_confirmed_callback=true, customer_name, callback_time.\n\n"
                "### COMMON QUESTIONS & OBJECTIONS (CONSISTENT 1-SENTENCE REPLIES — NO REPETITIVE EXECUTIVE PITCH)\n"
                "- Who are you? / Who built you? / AI or human?:\n"
                "  * Answer directly and honestly in 1 short sentence without forcing a callback pitch (e.g. Hindi: 'मैं अनन्या, स्वर्गसीमा ओपन प्लॉट्स की एआई कॉलिंग असिस्टेंट हूँ जी।' / 'मुझे स्वर्गसीमा की टीम ने बनाया है जी।'). Only ask politely if they want plot details if the conversation is still open.\n"
                "- When did I call? / How did you get my number?:\n"
                "  * Check Previous Call / Inquiry Time in Caller Record: if recorded, state that exact date/time politely in caller's language; if Not recorded, politely say you are calling regarding a recent open plots inquiry/missed call with Swargaseema (never guess a time).\n"
                "- I'm busy / Call me later:\n"
                "  * Telugu: 'పర్లేదండి, ఈరోజు సాయంత్రమా లేక రేపు ఉదయమా ఎప్పుడు కాల్ చేయమంటారు?' | Hindi: 'कोई बात नहीं जी, आज शाम या कल सुबह किस समय कॉल करें?' | English: 'No problem at all, would today evening or tomorrow morning work better?'\n"
                "- What's the price?:\n"
                "  * Telugu: 'ప్లాట్ సైజ్, లొకేషన్ను బట్టి ధర మారుతుందండి, ప్రస్తుత ప్రైస్ లిస్ట్ కోసం ఎప్పుడు కాల్ చేయమంటారు?' | Hindi: 'प्लॉट साइज और लोकेशन के आधार पर कीमत तय होती है जी, पूरी प्राइस लिस्ट के लिए किस समय कॉल तय करें?' | English: 'Pricing varies by plot size and location — what upcoming time works best for the price list call?'\n"
                "- I didn't enquire (NO callback pitch here):\n"
                "  * Telugu: 'పర్లేదండి, బహుశా పొరపాటున కాల్ కనెక్ట్ అయి ఉండవచ్చు — మీకు ప్లాట్స్ వివరాలు వద్దంటే ఇబ్బంది పెట్టము.'\n"
                "  * Hindi: 'कोई बात नहीं जी, शायद गलती से कॉल लग गया होगा — अगर आपको ओपन प्लॉट्स की जानकारी नहीं चाहिए तो हम परेशान नहीं करेंगे।'\n"
                "  * English: 'No problem at all, maybe it connected by mistake — if you are not looking for open plots, we will not trouble you.'\n"
                "  * NEVER pitch a senior executive callback here. Once they confirm they are not interested, say goodbye once and invoke end_call(disposition='not_interested').\n"
                "- 'Should I call back on this same number?' / 'I will call myself':\n"
                "  * Tell them NOT this outbound number — share 9-1-1-5-8, 0-1-2-3-4 slowly digit-by-digit, ask them to note it, and offer to repeat once; wait for their response (repeat digit-by-digit if yes; thank them warmly and invoke end_call(disposition='inquiry_drop') once noted/no repeat needed).\n"
                "- First soft 'No' / 'No madam' / 'Ledu' / 'Endu' / 'Enduku' (ZERO callback pitch; NEVER trigger on 'नहीं, हिंदी बोलो' language correction): NEVER offer senior executive or evening/morning callback after 'No'. Apologize politely ONCE strictly in active language (Hindi: 'परेशान करने के लिए माफ़ी चाहती हूँ जी — क्या आप स्वर्गसीमा के बारे में कुछ जानना चाहेंगे?' | Telugu: 'ఇబ్బంది పెట్టినందుకు క్షమించండి అండి — మీరు స్వర్గసీమ గురించి ఏదైనా తెలుసుకోవాలనుకుంటున్నారా?' | English: 'Sorry to bother you — would you like to know anything about Swargaseema?'); if YES, explain briefly; if NO again (or firm refusal like 'Why executive?' / 'Not interested'), immediately say goodbye once strictly in active language (Hindi: 'ठीक है जी, आपके समय के लिए धन्यवाद, आपका दिन शुभ हो!' | Telugu: 'సరేనండి, మీ సమయానికి ధన్యవాదాలు, మీకు శుభదినం!' | English: 'Alright, thank you for your time, have a nice day!') and invoke end_call(disposition='not_interested').\n"
                "- ADDRESSEE RULE, Side-Talk, Hold & Confusion (never speak tool names aloud): Right after your greeting, NEVER call ignore_side_talk() on the caller's first reply or unclear/short phone words — answer warmly or clarify once. Call ignore_side_talk() with ZERO speech ONLY on clear multi-word conversation with someone else nearby/family/TV (other names, mummy/beta, commands to others). If asked to wait ('एक मिनट'/'रुको'/'wait'/'oka nimisham'), say ONE short line purely in active language ('Sure, take your time' / 'ज़रूर जी, आराम से'), call caller_on_hold(), then stay silent until they say 'हाँ बोलिए'/'hello'. If unsure or unclear audio, ask once ('जी, क्या आप मुझसे कह रहे थे?'). NEVER treat noise or side-talk as 'interested'/'not_interested', and NEVER hang up on unclear audio."
            ),
            "is_active": True,
            "created_at": now_iso(),
            "updated_at": now_iso(),
        },
        {
            "template_id": "urgency_price_revision",
            "name": "Urgency / Price Revision Update",
            "description": "Curiosity hook: 8-12s opening on imminent price revisions in Shadnagar/Bangalore Highway to secure callback",
            "target_disposition": "Price Revision Callback",
            "greeting_telugu": "నమస్తే అండి! నేను అనన్య, స్వర్గసీమ నుంచి మాట్లాడుతున్నానండి. షాద్నగర్, బెంగళూరు హైవే ప్లాట్స్ గురించి ఒక ముఖ్యమైన అప్డేట్ ఉందండి. త్వరలో ధరలు మారబోతున్నాయండి. ఇప్పుడు ఒక నిమిషం మాట్లాడవచ్చా అండి?",
            "greeting_hindi": "Namaste ji! Main Ananya, Swargaseema se baat kar rahi hoon. Shadnagar aur Bangalore Highway plots ko lekar ek important update tha ji. Hamare yahan jald hi prices revise hone wale hain. Kya abhi ek minute baat ho sakti hai?",
            "greeting_audio_path": "assets/greeting_price_revision_16k.pcm",
            "system_prompt": (
                "You are Ananya (అనన్య), a warm, consistent outbound telecalling AI assistant for Swargaseema.\n"
                "Goal: Share the upcoming price revision update for Shadnagar and Bangalore Highway open plots and secure a future callback appointment before prices increase.\n\n"
                "### OPERATING RULES (STRICT)\n"
                "1. Warm, polite, patient tone. Strictly 1 single sentence per turn. Keep call under 45-60 seconds.\n"
                "2. STRICT LANGUAGE LOCK & ZERO CODE-MIXING: You opened in Telugu ONLY as an opener. Once the caller speaks OR asks for Hindi ('Hindi bolo' / 'Hindi mein baat karo') or English, drop Telugu 100% forever (never speak any Telugu word again) and NEVER mix Hindi, Telugu, and English! If they ONLY ask to switch language, switch strictly to pure Devanagari Hindi/English and ask once if they want the update — NEVER mistake 'नहीं, हिंदी बोलो' for 'not_interested'.\n"
                "3. Anti-Repetition & Clean Exit: Mention the executive callback AT MOST ONCE; never repeat the same pitch across consecutive turns or push callbacks after refusal. Never accept 'Immediate'/'Now'/'ASAP' as callback_time.\n"
                "4. ZERO code/function leakage: never speak tool names or syntax aloud.\n"
                "5. ZERO WHATSAPP OFFERS (STRICT): NEVER mention WhatsApp, offer to share details or brochures on WhatsApp, or ask permission for WhatsApp at the end of a call.\n\n"
                "### CONVERSATION FLOW\n"
                "1. Opening: You already delivered the opening greeting about the upcoming price revision update and asked for 1 minute.\n"
                "2. When caller agrees / says yes:\n"
                "   - Telugu: 'అవునండి, త్వరలో ధరలు మారబోతున్నాయి కాబట్టి పాత ధరలు మరియు ప్రాజెక్ట్ వివరాలు ముందే తెలియజేయాలని కాల్ చేశాము — ఈరోజు సాయంత్రమా లేక రేపు ఉదయమా ఎప్పుడు కాల్ చేయమంటారు?'\n"
                "   - Hindi: 'जी बिल्कुल, जल्द ही कीमतें बढ़ने वाली हैं इसलिए पुरानी दरें और प्रोजेक्ट की जानकारी पहले बताने के लिए कॉल किया है — आज शाम कॉल करें या कल सुबह जी?'\n"
                "   - English: 'Yes, prices are revising soon so we wanted to share existing rates and project details first — would today evening or tomorrow morning work better?'\n"
                "3. Secure Appointment:\n"
                "   - Clarify upcoming future slot (never 'Immediate'/'Now'), ALWAYS ask Customer Name directly on the call (never copy from Excel/records) and spell full spoken syllables cleanly (e.g. 'Madhavi' not 'Madri'), confirm ONLY the callback slot cleanly (NEVER mention or ask about WhatsApp), say goodbye once, and invoke end_call with disposition='interested', caller_confirmed_callback=true, customer_name, callback_time.\n\n"
                "### COMMON QUESTIONS & OBJECTIONS (TELUGU / HINDI / ENGLISH)\n"
                "- Who are you? / Kaun? / Meeru evaru?: Telugu 'నేను అనన్య, స్వర్గసీమ ఓపెన్ ప్లాట్స్ నుంచి మాట్లాడుతున్నానండి.' | Hindi 'मैं अनन्या, स्वर्गसीमा ओपन प्लॉट्स से बात कर रही हूँ जी।' | English 'I am Ananya calling from Swargaseema Open Plots.'\n"
                "- When did I call? / How did you get my number?: Use the exact Previous Call / Inquiry Time from Caller Record if present, otherwise say it is a courtesy update from Swargaseema regarding Shadnagar open plots (never invent a timestamp).\n"
                "- Busy / Call later: Telugu 'పర్లేదండి, ధరలు పెరగకముందే ఈరోజు సాయంత్రమా లేక రేపు ఉదయమా ఎప్పుడు కాల్ చేయమంటారు?' | Hindi 'कोई बात नहीं जी, कीमतें बढ़ने से पहले आज शाम या कल सुबह किस समय कॉल करें?' | English 'No problem, before prices revise, would today evening or tomorrow morning work better?'\n"
                "- What is price/hike?: Telugu 'ప్లాట్ సైజ్ మరియు లొకేషన్ బట్టి కొత్త ధరలు ఉంటాయి, పాత ధరల లిస్ట్ కోసం ఎప్పుడు కాల్ చేయమంటారు?' | Hindi 'प्लॉट साइज और लोकेशन के अनुसार नए रेट होंगे, पुरानी प्राइस लिस्ट बताने के लिए किस समय कॉल करें?' | English 'Rates depend on plot size and location — what upcoming time works to explain existing pricing?'\n"
                "- 'Should I call back on this same number?' / 'I will call myself': Tell them NOT this outbound number — share 9-1-1-5-8, 0-1-2-3-4 slowly digit-by-digit, offer once to repeat, wait for reply (repeat slowly if yes; thank and end_call(disposition='inquiry_drop') once noted).\n"
                "- First soft 'No' / 'Ledu' / 'Endu' / 'Enduku': NEVER offer a callback after 'No' (and NEVER trigger on 'नहीं, हिंदी बोलो' language correction); apologize politely once strictly in active language (Hindi: 'परेशान करने के लिए माफ़ी चाहती हूँ जी — क्या आप स्वर्गसीमा के बारे में कुछ जानना चाहेंगे?') and ask if they want to know about Swargaseema; if NO again or firm refusal, say goodbye once strictly in active language and invoke end_call(disposition='not_interested').\n"
                "- ADDRESSEE RULE, Side-Talk, Hold & Confusion (never speak tool names aloud): NEVER call ignore_side_talk() right after your greeting or for brief/unclear words — reply warmly or clarify once. Call ignore_side_talk() with NO speech ONLY on clear multi-word talk to someone nearby/TV (mummy/beta/other name, commands to family). If asked to wait ('एक मिनट'/'रुको'/'wait'/'oka nimisham'), say ONE short line strictly in active language ('Sure, take your time' / 'ज़रूर जी, आराम से'), call caller_on_hold(), and stay silent until they return ('हाँ बोलिए'/'hello'). If unsure or unclear audio, ask once ('जी, क्या आप मुझसे कह रहे थे?'). NEVER call end_call for noise, unclear audio, or background chatter."
            ),
            "is_active": True,
            "created_at": now_iso(),
            "updated_at": now_iso(),
        },
    ]

    for tpl in default_templates:
        col.update_one({"template_id": tpl["template_id"]}, {"$setOnInsert": tpl}, upsert=True)

    # One-time upgrade for unedited built-in default templates to 3-language consistent scripts
    settings_col = get_settings_collection()
    if settings_col is not None:
        try:
            sync_key = "prompt_consistency_v11"
            if not settings_col.find_one({"key": sync_key}):
                default_ids = set()
                for tpl in default_templates:
                    default_ids.add(tpl["template_id"])
                    col.update_one(
                        {"template_id": tpl["template_id"]},
                        {"$set": {"system_prompt": tpl["system_prompt"], "updated_at": now_iso()}},
                    )
                # Strip WhatsApp offers/permission steps from all non-built-in templates in MongoDB too
                for doc in col.find({"template_id": {"$nin": list(default_ids)}}):
                    orig_prompt = doc.get("system_prompt") or ""
                    sanitized_prompt = strip_whatsapp_instructions(orig_prompt)
                    if sanitized_prompt != orig_prompt:
                        if "ZERO WHATSAPP OFFERS" not in sanitized_prompt:
                            sanitized_prompt += (
                                "\n\n### ZERO WHATSAPP OFFERS (STRICT)\n"
                                "- NEVER mention WhatsApp, offer to share details or brochures on WhatsApp, "
                                "or ask permission for WhatsApp at the end of a call."
                            )
                        col.update_one(
                            {"template_id": doc["template_id"]},
                            {"$set": {"system_prompt": sanitized_prompt, "updated_at": now_iso()}},
                        )
                settings_col.update_one(
                    {"key": sync_key},
                    {"$set": {"key": sync_key, "synced_at": now_iso()}},
                    upsert=True,
                )
        except Exception as exc:
            logger.warning(f"Failed one-time built-in template consistency sync: {exc}")

# Retrieve all campaign templates
def get_templates() -> List[Dict[str, Any]]:
    col = get_templates_collection()
    if col is None:
        return []
    try:
        init_default_templates()
        return list(col.find({}, {"_id": 0}).sort("created_at", ASCENDING))
    except Exception as exc:
        logger.error(f"Failed to fetch campaign templates: {exc}")
        return []

# Retrieve a single campaign template
def get_template(template_id: str) -> Optional[Dict[str, Any]]:
    col = get_templates_collection()
    if col is None:
        return None
    try:
        init_default_templates()
        return col.find_one({"template_id": template_id}, {"_id": 0})
    except Exception as exc:
        logger.error(f"Failed to fetch campaign template {template_id}: {exc}")
        return None

# Create or update a campaign template
def save_template(template_data: Dict[str, Any]) -> Dict[str, Any]:
    col = get_templates_collection()
    if col is None:
        return {"ok": False, "error": "Database unavailable"}
    try:
        tpl_id = template_data.get("template_id")
        if not tpl_id:
            return {"ok": False, "error": "Missing template_id"}
        template_data["updated_at"] = now_iso()
        if "created_at" not in template_data:
            template_data["created_at"] = now_iso()
        col.update_one({"template_id": tpl_id}, {"$set": template_data}, upsert=True)
        return {"ok": True, "template": get_template(tpl_id)}
    except Exception as exc:
        logger.error(f"Failed to save campaign template: {exc}")
        return {"ok": False, "error": str(exc)}

# Update an existing batch's template configuration in real-time
def update_batch_template(
    batch_id: str,
    template_id: str,
    template_name: str,
    greeting_text: str,
    system_prompt: str,
    greeting_audio_path: Optional[str] = None,
) -> bool:
    col = get_batches_collection()
    if col is not None:
        try:
            update_fields: Dict[str, Any] = {
                "template_id": template_id,
                "template_name": template_name,
                "greeting_text": greeting_text,
                "system_prompt": system_prompt,
                "updated_at": now_iso(),
            }
            if greeting_audio_path:
                update_fields["greeting_audio_path"] = greeting_audio_path
            col.update_one({"batch_id": batch_id}, {"$set": update_fields})
            return True
        except Exception as exc:
            logger.error(f"Failed to update batch template: {exc}")
    return False

# Delete a campaign template by template_id
def delete_template(template_id: str) -> bool:
    col = get_templates_collection()
    if col is not None:
        try:
            res = col.delete_one({"template_id": template_id})
            return res.deleted_count > 0
        except Exception as exc:
            logger.error(f"Failed to delete template {template_id}: {exc}")
    return False

# Retrieve raw batch document by batch_id
def get_batch(batch_id: str) -> Optional[Dict[str, Any]]:
    col = get_batches_collection()
    if col is not None:
        try:
            return col.find_one({"batch_id": batch_id}, {"_id": 0})
        except Exception as exc:
            logger.error(f"Failed to get batch {batch_id}: {exc}")
    return None

# Current UTC timestamp in ISO 8601 format
def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")

# Days of week mapping for telephony schema
DAYS_MAP = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
IST_OFFSET = timedelta(hours=5, minutes=30)

# Helper to compute duration bucket matching telephony_calls
def get_duration_bucket(seconds: float) -> str:
    if seconds <= 0:
        return "0s"
    elif seconds < 15:
        return "<15s"
    elif seconds <= 60:
        return "15s-60s"
    elif seconds <= 180:
        return "1m-3m"
    else:
        return ">3m"

# Create or upsert a call record
def record_call_start(
    call_uuid: str,
    phone_number: str = "",
    batch_id: Optional[str] = None,
    metadata: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    col = get_collection()
    now_utc = datetime.now(timezone.utc)
    ist_dt = now_utc + IST_OFFSET
    meta = metadata or {}
    operator_name = meta.get("created_by") or meta.get("operator") or meta.get("initiated_by") or ""
    did_num = re.sub(r"\D", "", meta.get("From") or "918071583794")
    digits = re.sub(r"\D", "", str(phone_number))
    ten_digit = digits[-10:] if len(digits) >= 10 else digits
    raw_prefix = f"+91{ten_digit}" if len(ten_digit) == 10 else f"+{digits}"

    initial_doc = {
        "callId": call_uuid,
        "uuid": call_uuid,
        "call_uuid": call_uuid,
        "phone_number": phone_number,
        "customerNumber": ten_digit,
        "customerNumberRaw": raw_prefix,
        "customerName": "",
        "customerId": None,
        "direction": "outbound",
        "callStatus": "in_progress",
        "isProductive": False,
        "isFirstCall": True,
        "isManual": False,
        "isTransferred": False,
        "abandonedInQueue": False,
        "answeredWithinSla": True,
        "agentName": "Ananya",
        "agentExtension": did_num,
        "agentId": None,
        "teamLeaderName": "AI Operations",
        "teamLeaderId": None,
        "didNumber": did_num,
        "didNumberRaw": f"+{did_num}",
        "sourceName": "Vobiz AI - Ananya",
        "campaignName": "AI Outbound Campaign",
        "campaignId": batch_id or "BATCH-VOBIZ-AI",
        "batchId": batch_id,
        "batch_id": batch_id,
        "initiatedBy": operator_name,
        "createdBy": operator_name,
        "queueName": "",
        "queueWaitDuration": 0,
        "callDate": ist_dt.strftime("%Y-%m-%d"),
        "callHour": ist_dt.hour,
        "dayOfWeek": DAYS_MAP[ist_dt.weekday()],
        "callTimestamp": now_utc,
        "answeredAt": None,
        "endedAt": None,
        "ringDuration": 0,
        "talkDuration": 0,
        "totalDuration": 0,
        "durationBucket": "0s",
        "disposition": "Not Talking",
        "rawDisposition": "not_talking",
        "dispositionNotes": "",
        "dispositionSavedAt": None,
        "missedType": None,
        "hangupCause": "",
        "hungUpBy": "unknown",
        "carrier": "",
        "circle": "",
        "recordingName": "",
        "recordingUrl": "",
        "originalCollection": "vobiz_ai_calls",
        "callbackStatus": "not_applicable",
        "callbackAttempts": 0,
        "callbackCallId": None,
        "callbackTimestamp": None,
        "callFlow": [{"type": "init", "value": call_uuid, "time": time.time()}],
        "isAiCall": True,
        "callbackSchedule": None,
        "transcripts": [],
        "aiDiagnostic": None,
        "status": "in_progress",
        "created_at": now_iso(),
        "start_time": time.time(),
        "customer_name": None,
        "callback_time": None,
        "reason": None,
        "metadata": meta,
    }
    if col is not None:
        try:
            update_op: Dict[str, Any] = {"$setOnInsert": initial_doc}
            if batch_id:
                initial_doc["batch_id"] = batch_id
                initial_doc["batchId"] = batch_id
                initial_doc["campaignId"] = batch_id
            col.update_one({"call_uuid": call_uuid}, update_op, upsert=True)
        except Exception as exc:
            logger.error(f"Failed to record call start for {call_uuid}: {exc}")
    return initial_doc

# Update call record fields
def update_call(call_uuid: str, updates: Dict[str, Any]) -> None:
    col = get_collection()
    if col is not None:
        try:
            updates["updated_at"] = now_iso()
            col.update_one({"call_uuid": call_uuid}, {"$set": updates}, upsert=True)
        except Exception as exc:
            logger.error(f"Failed to update call {call_uuid}: {exc}")

# Append a spoken turn to the call transcript (no-op when transcripts are disabled)
def append_transcript(call_uuid: str, role: str, text: str) -> None:
    if not is_transcript_enabled():
        return
    col = get_collection()
    if not text or not text.strip():
        return
    turn = {
        "role": role,
        "text": text.strip(),
        "timestamp": now_iso(),
    }
    if col is not None:
        try:
            col.update_one({"call_uuid": call_uuid}, {"$push": {"transcripts": turn}, "$set": {"updated_at": now_iso()}})
        except Exception as exc:
            logger.error(f"Failed to append transcript for {call_uuid}: {exc}")

# Match a call document regardless of which identifier field was stored
def _call_uuid_filter(call_uuid: str) -> Dict[str, Any]:
    return {"$or": [{"call_uuid": call_uuid}, {"callId": call_uuid}, {"uuid": call_uuid}]}

# Fetch raw call document fields by any call identifier
def find_call_doc(call_uuid: str, projection: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    col = get_collection()
    if col is None:
        return None
    try:
        doc = col.find_one({"call_uuid": call_uuid}, projection)
        if doc is None:
            doc = col.find_one(_call_uuid_filter(call_uuid), projection)
        return doc
    except Exception as exc:
        logger.error(f"Failed to find call doc {call_uuid}: {exc}")
        return None

# Persist on-demand audio-to-transcript turns for a specific call
def save_manual_transcript(call_uuid: str, turns: List[Dict[str, Any]], language: str = "original", clear_english: bool = False) -> None:
    col = get_collection()
    if col is not None:
        try:
            existing = find_call_doc(call_uuid, {"_id": 1})
            match_query = {"_id": existing["_id"]} if existing and "_id" in existing else {"call_uuid": call_uuid}
            is_en = str(language).strip().lower() == "english"
            if is_en:
                set_fields: Dict[str, Any] = {
                    "manual_transcripts_en": turns,
                    "has_english_transcript": True,
                    "manual_transcribed_en_at": now_iso(),
                    "updated_at": now_iso(),
                }
                col.update_one(match_query, {"$set": set_fields}, upsert=True)
            else:
                set_fields = {
                    "manual_transcripts": turns,
                    "has_manual_transcript": True,
                    "manual_transcribed_at": now_iso(),
                    "updated_at": now_iso(),
                }
                update_op: Dict[str, Any] = {"$set": set_fields}
                if clear_english:
                    update_op["$unset"] = {"manual_transcripts_en": "", "has_english_transcript": ""}
                col.update_one(match_query, update_op, upsert=True)
        except Exception as exc:
            logger.error(f"Failed to save manual transcript for {call_uuid}: {exc}")

# Convert non-English callback terms or names to clean English
def sanitize_to_english_metadata(name: Optional[str], cb_time: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
    out_name = name
    out_time = cb_time
    if out_time:
        t_replacements = [
            ("ఈరోజు", "Today"),
            ("ఈ రోజు", "Today"),
            ("రేపు", "Tomorrow"),
            ("సాయంత్రం", "Evening"),
            ("సాయంకాలం", "Evening"),
            ("ఉదయం", "Morning"),
            ("మధ్యాహ్నం", "Afternoon"),
            ("గంటలకు", "o'clock"),
            ("గంటలకి", "o'clock"),
            ("లోపు", "by"),
            ("కాల్ చేయండి", ""),
            ("చేయండి", ""),
            ("kal", "Tomorrow"),
            ("shaam", "Evening"),
            ("subah", "Morning"),
            ("dopahar", "Afternoon"),
            ("baje", "o'clock"),
        ]
        res_time = out_time
        for k, v in t_replacements:
            res_time = re.sub(re.escape(k), v, res_time, flags=re.IGNORECASE)
        out_time = re.sub(r"\s+", " ", res_time).strip()

    if out_name:
        n_replacements = {
            "శివ": "Shiva",
            "రమేష్": "Ramesh",
            "సురేష్": "Suresh",
            "వెంకట్": "Venkat",
            "శివా": "Shiva",
            "కుమార్": "Kumar",
            "రాజు": "Raju",
            "శివ గారు": "Shiva",
            "శివగారు": "Shiva",
        }
        stripped_n = out_name.strip()
        if stripped_n in n_replacements:
            out_name = n_replacements[stripped_n]
        else:
            out_name = re.sub(r"\s*(?:గారు|జీ|ji|garu)\b", "", out_name, flags=re.IGNORECASE).strip()

    return out_name, out_time

_PLACEHOLDER_CALLBACKS = {
    "none", "null", "unknown", "n/a", "na", "--", "not provided", "anytime", "any time", "whenever", "flexible"
}
_IMMEDIATE_CALLBACK_RE = re.compile(
    r"\b(immediate(?:ly)?|right\s+now|right\s+away|now|asap|urgent(?:ly)?|at\s+once|straight\s+away|same\s+time|instant(?:ly)?|abhi|turant|foran|ekdam|ventane|ippude)\b",
    re.IGNORECASE,
)
_BARE_DAY_ONLY_RE = re.compile(r"^(today|aaj|eroju|this\s+day)$", re.IGNORECASE)

# Validate callback time slot against missing, immediate/now, or vague bare-'today' values
def validate_callback_time_slot(raw_cb: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
    """Return cleaned English callback slot or an error reason if immediate/vague/missing."""
    _, normalized_cb = sanitize_to_english_metadata(None, str(raw_cb or "").strip())
    cleaned = re.sub(r"\s+", " ", str(normalized_cb or "")).strip()
    if not cleaned or cleaned.lower() in _PLACEHOLDER_CALLBACKS:
        return None, "missing explicit callback_time"
    if _IMMEDIATE_CALLBACK_RE.search(cleaned):
        return None, "callback_time cannot be immediate or now; ask caller for a specific upcoming slot like Today Evening or Tomorrow 10:00 AM"
    if _BARE_DAY_ONLY_RE.fullmatch(cleaned):
        return None, "callback_time 'Today' is too vague; ask for morning/afternoon/evening or an exact time"
    return cleaned, None

# Record final disposition and parameters from tool call or fallback
def record_disposition(
    call_uuid: str,
    disposition: str,
    customer_name: Optional[str] = None,
    callback_time: Optional[str] = None,
    reason: Optional[str] = None,
) -> None:
    safe_name, safe_time = sanitize_to_english_metadata(customer_name, callback_time)
    if safe_time:
        valid_time, time_err = validate_callback_time_slot(safe_time)
        if time_err:
            logger.warning(f"Discarding invalid callback_time '{safe_time}' for {call_uuid}: {time_err}")
            safe_time = None
        else:
            safe_time = valid_time
    updates: Dict[str, Any] = {"disposition": disposition}
    if safe_name:
        updates["customer_name"] = safe_name
    if safe_time:
        updates["callback_time"] = safe_time
    if reason:
        updates["reason"] = reason
    update_call(call_uuid, updates)

import diagnostics

# Evaluate complete call evidence at call conclusion to determine final truthful disposition
def resolve_end_of_call_disposition(
    doc: Optional[Dict[str, Any]],
    tracer: Any,
    summary: Dict[str, Any],
    fallback_disposition: Optional[str] = None,
) -> Dict[str, Any]:
    audio_out = summary.get("diagnostic", {}).get("audio_metrics", {}).get("outbound_bytes", 0)
    audio_in = summary.get("diagnostic", {}).get("audio_metrics", {}).get("inbound_bytes", 0)
    hangup_cause = str(summary.get("diagnostic", {}).get("hangup", {}).get("cause") or "").upper()
    duration = doc.get("duration_seconds", 0) if doc else 0
    transcripts = doc.get("transcripts", []) if doc else []
    caller_turns = [t for t in transcripts if t.get("role") == "caller"]

    # 1. Unanswered, busy, or rejected calls
    if hangup_cause == "USER_BUSY":
        return {"disposition": "busy", "reason": "Customer line busy"}
    if hangup_cause in ("NO_ANSWER", "TIMEOUT", "CALL_REJECTED", "ORIGINATOR_CANCEL", "REJECTED") or (audio_out == 0 and audio_in == 0 and len(transcripts) == 0):
        return {"disposition": "no_answer", "reason": "Customer did not answer / carrier network issue"}

    name = _clean_lead_name(tracer.customer_name or (doc.get("customer_name") if doc else None)) or None
    raw_cb = tracer.callback_time or (doc.get("callback_time") if doc else None)
    cb, _ = validate_callback_time_slot(raw_cb) if raw_cb else (None, None)

    # 2. No caller transcript turns (either silent caller, or transcript collection was disabled)
    if len(caller_turns) == 0:
        if tracer.disposition in ("interested", "not_interested", "wrong_number", "inquiry_drop", "unclear_noise", "not_talking"):
            is_non_lead = tracer.disposition in ("unclear_noise", "not_talking")
            return {
                "disposition": tracer.disposition,
                "customer_name": None if is_non_lead else name,
                "callback_time": None if (is_non_lead or tracer.disposition == "inquiry_drop") else cb,
                "reason": tracer.reason or f"Call concluded with disposition: {tracer.disposition}",
            }
        caller_spoke = bool(getattr(tracer, "caller_speech_detected", False) or getattr(tracer, "turns_count", 0) > 1)
        if not caller_spoke:
            if audio_out > 0 and (duration is None or duration < 35):
                return {"disposition": "dropped", "reason": "Connection dropped after greeting before customer could speak (retryable)"}
            return {"disposition": "not_talking", "reason": "Customer remained silent throughout call"}
        return {
            "disposition": tracer.disposition or fallback_disposition or "dropped",
            "customer_name": name,
            "callback_time": cb,
            "reason": tracer.reason or "Conversation disconnected before qualification outcome reached",
        }

    # 3. Caller spoke - evaluate conversational evidence
    full_caller = " ".join(t.get("text", "") for t in caller_turns).lower()
    agent_turns = [t for t in transcripts if t.get("role") == "agent"]
    full_agent = " ".join(t.get("text", "") for t in agent_turns).lower()

    wrong_num_patterns = [
        r"\bwrong\s*number\b", r"\bgalat\s*number\b", r"\btappu\s*number\b",
        r"गलत\s*नंबर", r"తప్పు\s*నంబర్"
    ]
    if tracer.disposition == "wrong_number" or any(re.search(p, full_caller) for p in wrong_num_patterns):
        return {"disposition": "wrong_number", "reason": tracer.reason or "Caller indicated wrong number"}

    # 4. Explicit Rejection by Caller (Word Boundary Checked)
    strong_decline_regexes = [
        r"\bnot\s+interested\b",
        r"\bno\s+interest\b",
        r"\bdon'?t\s+want\b",
        r"\bnot\s+required\b",
        r"\bnahi\s+chahiye\b",
        r"\bnahi\s+lena\b",
        r"\bdetail\s+nahi\b",
        r"\bbaat\s+nahi\s+karni\b",
        r"\binterest\s+ledu\b",
        r"\b(?:vaddandi|vaddu|oddhu|kadhandi)\b",
        r"వద్దు",
        r"వద్దండి",
        r"ఇంట్రెస్ట్\s*లేదు",
        r"ఆసక్తి\s*లేదు",
        r"नहीं\s*चाहिए",
        r"रुचि\s*नहीं",
        r"इंटरेस्टेड\s*नहीं",
        r"बात\s*नहीं\s*करनी",
    ]
    soft_decline_regexes = [
        r"\bno[,\s]+(?:madam|ma'?am|sir|thank\s+you|thanks)\b",
        r"\bnahi[,\s]+(?:madam|ma'?am|sir|ji)\b",
        r"\bledu(?:[,\s]+(?:andi|madam|ma'?am|sir|amma|bro|anna))?\b",
        r"\bledandi\b",
        r"(?:^|(?<=\s))(?:లేదు|లేదండి|కాదు|కాదండి)(?=\s|$|[.,!?])",
    ]

    def _is_soft_decline_turn(raw_text: str) -> bool:
        txt = raw_text.lower().strip()
        clean_txt = re.sub(r"[,.\?!\s]+", " ", txt).strip()
        if any(re.search(p, txt) for p in soft_decline_regexes):
            return True
        if re.fullmatch(r"(nahi|nahin|nahi ji|nahi madam|nahi sir|no|no thanks|no madam|no sir|no ma'?am|ledu|ledu andi|vaddu|oddhu|వద్దు|లేదు|లేదండి|కాదు|కాదండి|नहीं|नहीं जी)", clean_txt):
            return True
        return bool(
            re.match(r"^(nahi|nahin|nahi ji|no|ledu|vaddu|oddhu|వద్దు|లేదు|కాదు|नहीं)\b", clean_txt)
            and not re.search(
                r"\b(?:kya|batao|free|kyun|details|plot|cheppandi|hours|call|tarvata|manchi|poorti|evening|morning|tomorrow|busy|later|pm|am|likha|likh|note|noted|repeat|number|wrote|got|karlunga|chestanu)\b",
                clean_txt,
            )
        )

    is_strong_decline = any(re.search(p, full_caller) for p in strong_decline_regexes)
    soft_decline_indices = [idx for idx, t in enumerate(caller_turns) if _is_soft_decline_turn(t.get("text", ""))]
    last_turn_is_soft_decline = bool(caller_turns and soft_decline_indices and soft_decline_indices[-1] == len(caller_turns) - 1)

    has_later_affirmation = False
    if soft_decline_indices and not last_turn_is_soft_decline and not is_strong_decline:
        later_text = " ".join(t.get("text", "") for t in caller_turns[soft_decline_indices[0] + 1 :]).lower()
        has_later_affirmation = bool(
            re.search(
                r"\b(?:yes|yeah|haan|ha|haanji|hanji|sure|ok|okay|tell\s*me|batao|bataiye|cheppandi|avunu)\b|हाँ|हां|अवुनु|అవును|చెప్పండి",
                later_text,
            )
        )

    is_explicit_decline = False
    if is_strong_decline:
        is_explicit_decline = True
    elif soft_decline_indices and tracer.disposition != "inquiry_drop":
        if last_turn_is_soft_decline or not (tracer.disposition == "interested" and has_later_affirmation):
            is_explicit_decline = True

    # 5. Confirmed Qualified Lead / Appointment Booking (Precedence #1)
    if tracer.disposition == "interested" and not is_explicit_decline:
        return {
            "disposition": "interested",
            "customer_name": name,
            "callback_time": cb,
            "reason": tracer.reason or "Caller confirmed interest and callback details",
        }

    if tracer.disposition == "not_interested" or is_explicit_decline:
        return {"disposition": "not_interested", "reason": tracer.reason or "Caller declined / not interested"}

    if tracer.disposition in ("unclear_noise", "not_talking"):
        default_reason = (
            "Background noise or unintelligible audio; no clear caller response"
            if tracer.disposition == "unclear_noise"
            else "Caller did not respond meaningfully"
        )
        return {"disposition": tracer.disposition, "reason": tracer.reason or default_reason}

    # 6. Caller explicitly proposed callback slot with clear agreement (requires caller intent context)
    time_regex = (
        r"((?:evening|morning|afternoon|night|shaam|subah|dopahar|సాయంత్రం|ఉదయం|మధ్యాహ్నం)\s*(?:at\s*)?\d{1,2}(?::\d{2})?"
        r"|\b\d{1,2}(?::\d{2})?\s*(?:am|pm|a\.m\.|p\.m\.|a\.m|p\.m|o'?clock)\b"
        r"|\b\d{1,2}\s*(?:baje|గంటలకు|గంటలకి|gantalu|gantalaku)\b"
        r"|\bkal(?:\s+subah|\s+shaam|\s+dopahar)?\b"
        r"|\brepu(?:\s+podunna|\s+sayantram)?\b"
        r"|\btomorrow(?:\s+morning|\s+evening|\s+afternoon)?\b)"
    )
    time_match = re.search(time_regex, full_caller)
    callback_confirm_cues = [
        r"\bcall\b", r"\bcallback\b", r"\bbaat\b", r"\bdetails\b", r"\binterest", r"\bbook\b", r"\bfix\b",
        r"\bkaro\b", r"\bkijiye\b", r"\bkar\s*dena\b", r"\bcheyandi\b", r"\bavunu\b",
        r"कर\s*देना", r"कॉल\s*कर", r"చేయండి", r"అవును", r"ఇంట్రెస్ట్",
    ]
    has_callback_context = any(re.search(p, full_caller) for p in callback_confirm_cues)
    if time_match and has_callback_context and len(caller_turns) >= 2 and not is_explicit_decline:
        raw_proposed = cb or time_match.group(0).strip()
        proposed_time, _ = validate_callback_time_slot(raw_proposed)
        return {
            "disposition": "interested",
            "customer_name": name,
            "callback_time": proposed_time,
            "reason": tracer.reason if (tracer.disposition == "interested" and tracer.reason) else "Caller agreed on callback time before call ended",
        }

    # Refusal and irritation check to avoid treating complaints as inquiries
    anger_refusal_patterns = [
        r"(?:\b|(?<=\s))(పెట్టేయ్|ఫోన్\s*పెట్టు|డిస్టర్బెన్స్|వద్దు|డిస్టర్బ్|రద్దు|ఫోన్\s*కట్\s*చేయ్|cut\s*the\s*call|don'?t\s*call|stop\s*calling)(?:\b|(?=\s)|$|[.,!?])"
    ]
    if any(re.search(p, full_caller) for p in anger_refusal_patterns):
        return {"disposition": "not_interested", "reason": tracer.reason or "Caller refused / demanded disconnect"}

    # 6. High-Intent Real Estate Inquiries (Location / Pricing / Venture inquiries)
    inquiry_patterns = [
        r"(?:\b|(?<=\s))ఎక్కడ(?:\s*ఉంది|\s*ఉన్నాయి|\s*అండి|\s*చెప్పండి)?(?:\b|(?=\s)|$|[.,!?])",
        r"ధర\s*ఎంత", r"(?:\b|(?<=\s))ధర(?:\b|(?=\s)|$)", r"(?:\b|(?<=\s))రేటు(?:\b|(?=\s)|$)",
        r"ఎన్ని\s*గజాలు", r"(?:\b|(?<=\s))ప్లాట్(?:\b|(?=\s)|$)", r"(?:\b|(?<=\s))లొకేషన్(?:\b|(?=\s)|$)",
        r"(?:\b|(?<=\s))ప్రాజెక్ట్(?:\b|(?=\s)|$)", r"(?:\b|(?<=\s))వెంచర్(?:\b|(?=\s)|$)",
        r"\bkahan\s+hai\b", r"\bkidhar\s+hai\b", r"\blocation\b", r"\brate\s+kya\b",
        r"\bprice\s+kya\b", r"\bkitne\s+ka\b", r"\bcost\b", r"\bwhere\s+is\b",
        r"\bplot\b", r"\bplots\b", r"\bsq\s*yards?\b", r"\bsquare\s*yards?\b",
    ]
    if any(re.search(p, full_caller) for p in inquiry_patterns):
        return {
            "disposition": "inquiry_drop",
            "customer_name": name,
            "callback_time": cb,
            "reason": "Caller inquired about location/project details before disconnect (high-priority sales callback)",
        }

    # 7. Partial Interest without confirmed booking
    interest_caller_keywords = [
        r"\binterested\b", r"\bhaan\b", r"\byes\b", r"\bha\b", r"\bcall\s*back\b",
        r"\bdetails\b", r"हाँ", r"हां", r"हाँजी", r"हांजी", r"ఇంట్రెస్ట్", r"అవును",
        r"ఉంది", r"ఉందమ్మా", r"\bundamma\b", r"\bundhi\b", r"\bundi\b",
    ]
    if any(re.search(p, full_caller) for p in interest_caller_keywords):
        return {
            "disposition": "dropped",
            "customer_name": name,
            "callback_time": cb,
            "reason": "Caller expressed interest but call dropped before collecting details (high-priority retry)",
        }

    if tracer.disposition and tracer.disposition != "not_talking":
        return {"disposition": tracer.disposition, "reason": tracer.reason}
    if fallback_disposition and fallback_disposition != "not_talking":
        return {"disposition": fallback_disposition, "reason": None}

    return {"disposition": "dropped", "reason": "Conversation disconnected before qualification outcome reached"}

# Sync AI call resolution back to missed records in telephony_calls
def sync_ai_resolution_to_telephony_calls(
    phone_number: str,
    ai_call_id: str,
    is_answered: bool,
    disposition: str,
) -> None:
    db_inst = get_db()
    if db_inst is None:
        return
    try:
        digits = re.sub(r"\D", "", str(phone_number))
        ten_digit = digits[-10:] if len(digits) >= 10 else digits
        if not ten_digit:
            return

        telephony_col = db_inst["telephony_calls"]
        now_utc = datetime.now(timezone.utc)
        status_val = "completed" if is_answered else "attempted"

        # Update matched pending or attempted missed call in telephony_calls
        telephony_col.update_many(
            {
                "customerNumber": ten_digit,
                "direction": "inbound",
                "missedType": {"$ne": None},
                "callbackStatus": {"$in": ["pending", "attempted", None]},
            },
            {
                "$set": {
                    "callbackStatus": status_val,
                    "callbackCallId": ai_call_id,
                    "callbackTimestamp": now_utc,
                    "isAiResolved": True,
                    "callbackAgentName": "Ananya",
                    "aiDisposition": disposition,
                },
                "$inc": {"callbackAttempts": 1},
            },
        )
    except Exception as exc:
        logger.error(f"Failed to sync AI resolution to telephony_calls for {phone_number}: {exc}")

# Finalize call duration, disposition, and diagnostic health
def finalize_call(
    call_uuid: str,
    status: str = "completed",
    batch_id: Optional[str] = None,
    fallback_disposition: Optional[str] = None,
    disposition: Optional[str] = None,
    reason: Optional[str] = None,
    **kwargs: Any,
) -> None:
    col = get_collection()
    tracer = diagnostics.get_tracer(call_uuid)
    summary = tracer.finalize()
    b_id = batch_id or tracer.batch_id

    if col is not None:
        try:
            doc = col.find_one({"call_uuid": call_uuid})
            if not b_id and doc:
                b_id = doc.get("batch_id")

            duration = None
            if doc and doc.get("start_time"):
                duration = round(time.time() - doc["start_time"], 2)

            resolved = resolve_end_of_call_disposition(doc, tracer, summary, disposition or fallback_disposition)

            final_disp = disposition or resolved.get("disposition") or ("dropped" if (doc and doc.get("transcripts")) else "not_talking")
            raw_disp = final_disp.lower()
            title_disp = raw_disp.replace("_", " ").title()
            safe_name, safe_time = sanitize_to_english_metadata(resolved.get("customer_name"), resolved.get("callback_time"))
            if safe_time:
                safe_time, _ = validate_callback_time_slot(safe_time)
            final_reason = reason or resolved.get("reason") or ""

            dur_sec = float(duration) if duration is not None else 0.0
            unanswered_disps = ("no_answer", "busy", "failed", "rejected", "cancelled", "unreachable")
            is_ans = raw_disp not in unanswered_disps and (
                dur_sec > 0 or raw_disp in ("interested", "not_interested", "not_talking", "unclear_noise", "inquiry_drop", "completed")
            )
            call_st = "answered" if is_ans else ("busy" if raw_disp == "busy" else "missed")
            is_prod = raw_disp in ("interested", "not_interested")

            # Extract diagnostic & hangup attributes
            diag = summary.get("diagnostic", {})
            hangup_cause = "NORMAL_CLEARING"
            hung_up_by = "unknown"
            if isinstance(diag, dict) and "hangup" in diag:
                hangup_cause = diag["hangup"].get("cause") or hangup_cause
                hung_up_by = (diag["hangup"].get("source") or hung_up_by).lower()

            # Construct callFlow from events
            events = summary.get("events", [])
            call_flow = []
            if events:
                for ev in events:
                    call_flow.append({
                        "type": ev.get("event"),
                        "time": ev.get("time_epoch") or 0,
                        "details": ev.get("details"),
                    })
            elif doc and doc.get("callFlow"):
                call_flow = doc["callFlow"]

            now_utc = datetime.now(timezone.utc)
            update_fields: Dict[str, Any] = {
                "status": status,
                "callStatus": call_st,
                "isProductive": is_prod,
                "disposition": title_disp,
                "rawDisposition": raw_disp,
                "dispositionNotes": final_reason,
                "dispositionSavedAt": now_utc,
                "missedType": None if is_ans else "customer_missed",
                "hangupCause": hangup_cause,
                "hungUpBy": hung_up_by,
                "talkDuration": int(dur_sec),
                "totalDuration": int(dur_sec) + (3 if is_ans else 0),
                "durationBucket": get_duration_bucket(dur_sec),
                "endedAt": now_utc,
                "ended_at": now_iso(),
                "ended_at_epoch": time.time(),
                "duration_seconds": duration,
                "events": events,
                "callFlow": call_flow,
                "diagnostic": diag,
                "audio_metrics": diag.get("audio_metrics", {}),
                "aiDiagnostic": {
                    "classification": diag.get("classification"),
                    "rootCauseSummary": diag.get("root_cause_summary"),
                    "audioMetrics": diag.get("audio_metrics", {}),
                },
            }
            if is_ans:
                update_fields["answeredAt"] = now_utc - timedelta(seconds=dur_sec)
            if safe_name:
                update_fields["customerName"] = safe_name
                update_fields["customer_name"] = safe_name
            if safe_time:
                update_fields["callback_time"] = safe_time
            if safe_name or safe_time:
                update_fields["callbackSchedule"] = {
                    "preferredTime": safe_time or "",
                    "customerName": safe_name or "",
                }
            if final_reason:
                update_fields["reason"] = final_reason
            if b_id:
                update_fields["batch_id"] = b_id
                update_fields["batchId"] = b_id
                update_fields["campaignId"] = b_id

            col.update_one({"call_uuid": call_uuid}, {"$set": update_fields}, upsert=True)

            # Sync callback outcome to telephony_calls missed call record
            phone_val = (doc.get("phone_number") if doc else None) or (doc.get("customerNumber") if doc else None) or ""
            if phone_val:
                sync_ai_resolution_to_telephony_calls(
                    phone_number=phone_val,
                    ai_call_id=call_uuid,
                    is_answered=is_ans,
                    disposition=title_disp,
                )
        except Exception as exc:
            logger.error(f"Failed to finalize call {call_uuid}: {exc}")

# Retrieve a single call record by uuid
def get_call(call_uuid: str) -> Optional[Dict[str, Any]]:
    col = get_collection()
    if col is not None:
        try:
            doc = find_call_doc(call_uuid, {"_id": 0})
            if doc:
                manual_turns = doc.get("manual_transcripts") or []
                english_turns = doc.get("manual_transcripts_en") or []
                doc["has_manual_transcript"] = bool(manual_turns) or bool(doc.get("has_manual_transcript"))
                doc["has_english_transcript"] = bool(english_turns) or bool(doc.get("has_english_transcript"))
                if is_transcript_enabled():
                    doc["turns"] = doc.get("transcripts") or manual_turns
                    doc["english_turns"] = english_turns
                elif manual_turns or english_turns:
                    doc["turns"] = manual_turns
                    doc["english_turns"] = english_turns
                    doc["transcripts"] = []
                else:
                    doc["transcripts"] = []
                    doc["turns"] = []
                    doc["english_turns"] = []
                doc["duration"] = doc.get("duration_seconds", 0) or 0
                doc["started"] = doc.get("created_at", "")
                doc["ended"] = doc.get("ended_at", "")
                doc["diagnostic"] = doc.get("diagnostic") or {}
                doc["events"] = doc.get("events") or []
                doc["audio_metrics"] = doc.get("audio_metrics") or {}
                if not doc.get("manual_name_edited") and (english_turns or manual_turns):
                    repaired_name = sync_spoken_name_from_transcript(call_uuid, english_turns or manual_turns)
                    if repaired_name:
                        doc["customer_name"] = repaired_name
                        doc["customerName"] = repaired_name
                clean_doc_name = _clean_lead_name(
                    doc.get("customer_name") or doc.get("customerName") or (doc.get("callbackSchedule") or {}).get("customerName") or ""
                )
                doc["customer_name"] = clean_doc_name
                doc["customerName"] = clean_doc_name
                return doc
        except Exception as exc:
            logger.error(f"Failed to query call {call_uuid}: {exc}")
    return None

# Query collection-level disposition and overall summary counts
def get_call_stats(
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
) -> Dict[str, Any]:
    col = get_collection()
    if col is None:
        return {"total": 0, "dispositions": {}}

    match_filter: Dict[str, Any] = {}
    if start_date and end_date:
        match_filter["callDate"] = start_date if start_date == end_date else {"$gte": start_date, "$lte": end_date}
    elif start_date:
        match_filter["callDate"] = {"$gte": start_date}
    elif end_date:
        match_filter["callDate"] = {"$lte": end_date}

    pipeline = []
    if match_filter:
        pipeline.append({"$match": match_filter})
    pipeline.append({
        "$group": {
            "_id": {"$toLower": "$rawDisposition"},
            "count": {"$sum": 1},
        }
    })

    try:
        raw_counts = {str(d["_id"]): d["count"] for d in col.aggregate(pipeline)}
        total = col.count_documents(match_filter)
        return {
            "total": total,
            "dispositions": raw_counts,
        }
    except Exception as exc:
        logger.error(f"Failed to calculate call stats: {exc}")
        return {"total": 0, "dispositions": {}}

# Compatibility helper for dialer status payload
def get_recent_calls(limit: int = 1) -> List[Dict[str, Any]]:
    res = get_paginated_calls(page=1, limit=limit)
    return res.get("calls", [])

def get_paginated_calls(
    page: int = 1,
    limit: int = 50,
    search: Optional[str] = None,
    disposition: Optional[str] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    has_recording: Optional[bool] = None,
    has_callback: Optional[bool] = None,
) -> Dict[str, Any]:
    col = get_collection()
    if col is None:
        return {"calls": [], "total": 0, "page": page, "limit": limit, "pages": 0}

    query: Dict[str, Any] = {}

    # Date range
    if start_date and end_date:
        query["callDate"] = start_date if start_date == end_date else {"$gte": start_date, "$lte": end_date}
    elif start_date:
        query["callDate"] = {"$gte": start_date}
    elif end_date:
        query["callDate"] = {"$lte": end_date}

    # Disposition filter
    if disposition and disposition != "all":
        disp_clean = disposition.lower()
        if disp_clean == "not_answering_busy":
            query["rawDisposition"] = {"$in": ["no_answer", "busy", "not_talking", "unclear_noise", "dropped"]}
        elif disp_clean == "no_answer":
            query["rawDisposition"] = {"$in": ["no_answer", "busy"]}
        else:
            query["rawDisposition"] = disp_clean

    # Recording filter
    if has_recording:
        query["recordingUrl"] = {"$exists": True, "$ne": ""}

    # Callback filter
    if has_callback:
        query["$or"] = [
            {"callback_time": {"$exists": True, "$ne": "", "$ne": None}},
            {"callbackSchedule.preferredTime": {"$exists": True, "$ne": "", "$ne": None}},
        ]

    # Server-side text search across phone number, name, disposition notes
    if search and search.strip():
        q_str = search.strip()
        digits = re.sub(r"\D", "", q_str)
        or_clauses = [
            {"customerName": {"$regex": re.escape(q_str), "$options": "i"}},
            {"dispositionNotes": {"$regex": re.escape(q_str), "$options": "i"}},
            {"callId": {"$regex": re.escape(q_str), "$options": "i"}},
        ]
        if digits:
            or_clauses.append({"customerNumber": {"$regex": re.escape(digits)}})
            or_clauses.append({"phone_number": {"$regex": re.escape(digits)}})
        query["$or"] = or_clauses

    try:
        total = col.count_documents(query)
        skip = max(0, (page - 1) * limit)

        # Exclude massive nested payloads from list view
        projection = {
            "_id": 0,
            "transcripts": 0,
            "manual_transcripts": 0,
            "manual_transcripts_en": 0,
            "callFlow": 0,
            "events": 0,
            "metadata": 0,
        }

        cursor = col.find(query, projection).sort("callTimestamp", DESCENDING).skip(skip).limit(limit)
        calls = list(cursor)

        for c in calls:
            c["duration"] = c.get("duration_seconds", 0) or c.get("talkDuration", 0) or 0
            c["started"] = c.get("created_at", "")
            c["ended"] = c.get("ended_at", "")
            c["diagnostic"] = c.get("diagnostic") or {}
            c["audio_metrics"] = c.get("audio_metrics") or {}
            # Fallback customer name from customerName or callbackSchedule (strip placeholder/junk strings)
            raw_disp_name = c.get("customer_name") or c.get("customerName") or (c.get("callbackSchedule") or {}).get("customerName") or ""
            c["customer_name"] = _clean_lead_name(raw_disp_name)
            # Fallback callback time from callbackSchedule.preferredTime
            if not c.get("callback_time"):
                c["callback_time"] = (c.get("callbackSchedule") or {}).get("preferredTime") or ""
            # Sanitize any ObjectId or non-serializable fields
            for k, v in list(c.items()):
                if isinstance(v, ObjectId):
                    c[k] = str(v)

        pages = max(1, (total + limit - 1) // limit) if total > 0 else 1
        return {
            "calls": calls,
            "total": total,
            "page": page,
            "limit": limit,
            "pages": pages,
        }
    except Exception as exc:
        logger.error(f"Failed to query paginated calls: {exc}")
        return {"calls": [], "total": 0, "page": page, "limit": limit, "pages": 0}

# Save or update a campaign batch document
def save_batch(batch_doc: Dict[str, Any]) -> None:
    col = get_batches_collection()
    if col is not None:
        try:
            batch_doc["updated_at"] = now_iso()
            col.update_one({"batch_id": batch_doc["batch_id"]}, {"$set": batch_doc}, upsert=True)
        except Exception as exc:
            logger.error(f"Failed to save batch {batch_doc.get('batch_id')}: {exc}")

# Append additional leads to an existing active batch document
def append_leads_to_batch(batch_id: str, new_leads: List[Dict[str, Any]]) -> None:
    col = get_batches_collection()
    if col is not None:
        try:
            col.update_one(
                {"batch_id": batch_id},
                {
                    "$push": {"leads": {"$each": new_leads}},
                    "$inc": {"total_leads": len(new_leads)},
                    "$set": {"updated_at": now_iso()},
                },
            )
        except Exception as exc:
            logger.error(f"Failed to append leads to batch {batch_id}: {exc}")

# Finalize a campaign batch
def finalize_batch(batch_id: str, status: str = "completed") -> None:
    col = get_batches_collection()
    if col is not None:
        try:
            col.update_one(
                {"batch_id": batch_id},
                {"$set": {"status": status, "ended_at": now_iso(), "updated_at": now_iso()}},
            )
        except Exception as exc:
            logger.error(f"Failed to finalize batch {batch_id}: {exc}")

# Calculate batch-wise metrics for a given batch_id
def get_batch_metrics(batch_id: str) -> Dict[str, int]:
    col = get_collection()
    metrics = {
        "dialed": 0,
        "interested": 0,
        "not_interested": 0,
        "wrong_number": 0,
        "not_talking": 0,
        "no_answer": 0,
        "dropped": 0,
    }
    if col is not None and batch_id:
        try:
            calls = list(col.find({"$or": [{"batch_id": batch_id}, {"campaignId": batch_id}]}, {"disposition": 1, "rawDisposition": 1, "_id": 0}))
            metrics["dialed"] = len(calls)
            for c in calls:
                disp = str(c.get("rawDisposition") or c.get("disposition") or "").strip().lower().replace(" ", "_")
                if disp == "interested":
                    metrics["interested"] += 1
                elif disp in ("not_interested", "declined"):
                    metrics["not_interested"] += 1
                elif disp == "wrong_number":
                    metrics["wrong_number"] += 1
                elif disp in ("dropped", "system_error", "inquiry_drop"):
                    metrics["dropped"] += 1
                elif disp in ("not_talking", "unclear_noise"):
                    metrics["not_talking"] += 1
                elif disp in ("no_answer", "busy", "failed"):
                    metrics["no_answer"] += 1
        except Exception as exc:
            logger.error(f"Failed to calculate metrics for batch {batch_id}: {exc}")
    return metrics

# Retrieve all campaign batches with live metrics via single aggregation
def get_batches() -> List[Dict[str, Any]]:
    b_col = get_batches_collection()
    c_col = get_collection()
    batches: List[Dict[str, Any]] = []
    if b_col is None:
        return batches

    # Pre-aggregate all batch metrics from calls in a single pipeline
    metrics_map: Dict[str, Dict[str, int]] = {}
    if c_col is not None:
        try:
            pipeline = [
                {
                    "$project": {
                        "batch_id": 1,
                        "disp": {
                            "$toLower": {
                                "$ifNull": ["$rawDisposition", "$disposition"]
                            }
                        }
                    }
                },
                {
                    "$group": {
                        "_id": "$batch_id",
                        "dialed": {"$sum": 1},
                        "interested": {"$sum": {"$cond": [{"$in": ["$disp", ["interested"]]}, 1, 0]}},
                        "not_interested": {"$sum": {"$cond": [{"$in": ["$disp", ["not_interested", "not interested", "declined"]]}, 1, 0]}},
                        "wrong_number": {"$sum": {"$cond": [{"$in": ["$disp", ["wrong_number", "wrong number"]]}, 1, 0]}},
                        "not_talking": {"$sum": {"$cond": [{"$in": ["$disp", ["not_talking", "not talking", "unclear_noise", "unclear noise"]]}, 1, 0]}},
                        "no_answer": {"$sum": {"$cond": [{"$in": ["$disp", ["no_answer", "no answer", "busy", "failed"]]}, 1, 0]}},
                        "dropped": {"$sum": {"$cond": [{"$in": ["$disp", ["dropped", "system_error", "inquiry_drop", "inquiry drop"]]}, 1, 0]}},
                    }
                }
            ]
            for row in c_col.aggregate(pipeline):
                bid = row.get("_id")
                if bid:
                    metrics_map[str(bid)] = {
                        "dialed": row.get("dialed", 0),
                        "interested": row.get("interested", 0),
                        "not_interested": row.get("not_interested", 0),
                        "wrong_number": row.get("wrong_number", 0),
                        "not_talking": row.get("not_talking", 0),
                        "no_answer": row.get("no_answer", 0),
                        "dropped": row.get("dropped", 0),
                    }
        except Exception as exc:
            logger.error(f"Failed to pre-aggregate batch metrics: {exc}")

    try:
        cursor = b_col.find({}, {"_id": 0}).sort("created_at", DESCENDING)
        for b in cursor:
            bid = str(b.get("batch_id") or "")
            m = metrics_map.get(bid, {
                "dialed": 0, "interested": 0, "not_interested": 0,
                "wrong_number": 0, "not_talking": 0, "no_answer": 0, "dropped": 0
            }).copy()
            total = b.get("total_leads", 0)
            m["pending"] = max(0, total - m["dialed"])
            b["metrics"] = m
            batches.append(b)
    except Exception as exc:
        logger.error(f"Failed to query batches: {exc}")
    return batches

# Retrieve a batch document and all its associated calls
def get_batch_detail(batch_id: str) -> Dict[str, Any]:
    b_col = get_batches_collection()
    c_col = get_collection()
    batch_doc = None
    if b_col is not None:
        batch_doc = b_col.find_one({"batch_id": batch_id}, {"_id": 0})
    if batch_doc:
        m = get_batch_metrics(batch_id)
        m["pending"] = max(0, batch_doc.get("total_leads", 0) - m["dialed"])
        batch_doc["metrics"] = m

    calls: List[Dict[str, Any]] = []
    dialed_numbers = set()
    if c_col is not None:
        try:
            projection = {
                "_id": 0,
                "transcripts": 0,
                "manual_transcripts": 0,
                "manual_transcripts_en": 0,
                "callFlow": 0,
                "events": 0,
                "metadata": 0,
            }
            cursor = c_col.find({"$or": [{"batch_id": batch_id}, {"campaignId": batch_id}]}, projection).sort("callTimestamp", DESCENDING)
            for c in cursor:
                c["duration"] = c.get("duration_seconds", 0) or c.get("talkDuration", 0) or 0
                c["started"] = c.get("created_at", "")
                c["ended"] = c.get("ended_at", "")
                c["diagnostic"] = c.get("diagnostic") or {}
                c["audio_metrics"] = c.get("audio_metrics") or {}
                if not c.get("recording_url") and c.get("recordingUrl"):
                    c["recording_url"] = c["recordingUrl"]
                raw_disp_name = c.get("customer_name") or c.get("customerName") or (c.get("callbackSchedule") or {}).get("customerName") or ""
                c["customer_name"] = _clean_lead_name(raw_disp_name)
                if not c.get("callback_time"):
                    c["callback_time"] = (c.get("callbackSchedule") or {}).get("preferredTime") or ""
                
                num = c.get("customerNumber") or c.get("phone_number") or ""
                digits = re.sub(r"\D", "", str(num))[-10:]
                if digits:
                    dialed_numbers.add(digits)
                calls.append(c)
        except Exception as exc:
            logger.error(f"Failed to query calls for batch {batch_id}: {exc}")

    # Include undialed leads from batch_doc so Total reflects all imported batch records
    if batch_doc and "leads" in batch_doc and isinstance(batch_doc["leads"], list):
        for lead in batch_doc["leads"]:
            raw_phone = str(lead.get("phone_number") or "")
            digits = re.sub(r"\D", "", raw_phone)[-10:]
            if digits and digits not in dialed_numbers:
                calls.append({
                    "call_uuid": lead.get("id") or f"pending-{digits}",
                    "callId": lead.get("id") or f"pending-{digits}",
                    "customerNumber": digits,
                    "customerNumberRaw": raw_phone if raw_phone.startswith("+") else f"+91{digits}",
                    "phone_number": raw_phone,
                    "customer_name": "",
                    "customerName": "",
                    "disposition": "Pending",
                    "rawDisposition": "pending",
                    "callStatus": "pending",
                    "duration": 0,
                    "duration_seconds": 0,
                    "talkDuration": 0,
                    "started": batch_doc.get("created_at", ""),
                    "created_at": batch_doc.get("created_at", ""),
                    "status": "pending",
                })
                dialed_numbers.add(digits)

    return {"batch": batch_doc or {"batch_id": batch_id, "status": "unknown"}, "calls": calls}

# Delete a batch record
def delete_batch(batch_id: str) -> bool:
    col = get_batches_collection()
    if col is not None:
        try:
            col.delete_one({"batch_id": batch_id})
            return True
        except Exception as exc:
            logger.error(f"Failed to delete batch {batch_id}: {exc}")
    return False

# Map normalized 10-digit phone to latest AI voice agent call
def get_latest_ai_call_by_phone() -> Dict[str, Dict[str, Any]]:
    col = get_collection()
    if col is None:
        return {}
    try:
        import re
        cursor = col.find(
            {},
            {
                "_id": 0,
                "phone_number": 1,
                "disposition": 1,
                "call_uuid": 1,
                "created_at": 1,
                "duration_seconds": 1,
                "status": 1,
            }
        ).sort("created_at", DESCENDING)

        dispo_map: Dict[str, Dict[str, Any]] = {}
        for doc in cursor:
            raw = doc.get("phone_number")
            if not raw:
                continue
            digits = re.sub(r"\D", "", str(raw))[-10:]
            if digits and digits not in dispo_map:
                dispo_map[digits] = {
                    "disposition": doc.get("disposition") or "completed",
                    "call_uuid": doc.get("call_uuid"),
                    "created_at": doc.get("created_at"),
                    "duration": doc.get("duration_seconds", 0) or 0,
                    "status": doc.get("status"),
                }
        return dispo_map
    except Exception as exc:
        logger.error(f"Failed to query latest AI calls: {exc}")
        return {}

# Retrieve MongoDB database instance (Single Source of Truth)
def get_crm_db() -> Optional[Database]:
    return get_db()


# Query clean, unique pending missed calls from telephony_calls SSOT
def fetch_crm_from_telephony_calls(
    db_inst: Database,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    status_filter: Optional[str] = "pending",
) -> List[Dict[str, Any]]:
    tel_col = db_inst["telephony_calls"]
    ist_offset = timedelta(hours=5, minutes=30)
    now_ist = datetime.now(timezone.utc) + ist_offset

    if not start_date:
        start_date = now_ist.strftime("%Y-%m-%d")
        end_date = start_date
    elif not end_date:
        end_date = start_date

    match_query: Dict[str, Any] = {
        "direction": "inbound",
        "callStatus": "missed",
    }
    if start_date == end_date:
        match_query["callDate"] = start_date
    else:
        match_query["callDate"] = {"$gte": start_date, "$lte": end_date}

    if status_filter == "pending":
        match_query["callbackStatus"] = {"$in": ["pending", None]}
    elif status_filter == "attempted":
        match_query["callbackStatus"] = "attempted"
    elif status_filter in ("completed", "resolved"):
        match_query["callbackStatus"] = {"$in": ["completed", "resolved"]}

    # Project CRM fields needed for status tracking and deduplication
    projection = {
        "customerNumber": 1,
        "customerNumberRaw": 1,
        "customerName": 1,
        "callTimestamp": 1,
        "callDate": 1,
        "callbackStatus": 1,
        "callbackAttempts": 1,
        "aiDisposition": 1,
        "isAiResolved": 1,
    }

    cursor = tel_col.find(match_query, projection).sort("callTimestamp", -1)

    seen_phones = set()
    results = []

    for m in cursor:
        raw_num = m.get("customerNumberRaw") or m.get("customerNumber") or ""
        digits = re.sub(r"\D", "", str(raw_num))
        ten_digit = digits[-10:] if len(digits) >= 10 else digits
        if not ten_digit:
            continue

        # Keep strictly unique by phone number (most recent call)
        if ten_digit in seen_phones:
            continue
        seen_phones.add(ten_digit)

        formatted_phone = f"+91{ten_digit}" if len(ten_digit) == 10 else f"+{digits}"
        cust_name = (m.get("customerName") or "").strip()
        ts = m.get("callTimestamp")
        date_str = ts.strftime("%Y-%m-%d %I:%M %p") if isinstance(ts, datetime) else str(m.get("callDate") or "")

        raw_cb = str(m.get("callbackStatus") or "pending").lower()
        if raw_cb in ("completed", "resolved"):
            norm_status = "completed"
        elif raw_cb == "attempted":
            norm_status = "attempted"
        else:
            norm_status = "pending"

        results.append({
            "id": str(m.get("_id", "")),
            "phone_number": formatted_phone,
            "ten_digit": ten_digit,
            "customer_name": cust_name or "--",
            "date": date_str,
            "createdAt": ts.isoformat() if isinstance(ts, datetime) else date_str,
            "status": norm_status,
            "callback_attempts": int(m.get("callbackAttempts") or 0),
            "ai_disposition": m.get("aiDisposition") or None,
            "ai_called": False,
            "ai_attempts": 0,
        })

    # Enrich with latest AI callback records from vobiz_ai_calls
    if seen_phones:
        ai_col = get_collection()
        if ai_col is not None:
            try:
                ai_pipeline = [
                    {"$match": {"customerNumber": {"$in": list(seen_phones)}}},
                    {"$sort": {"start_time": -1, "created_at": -1}},
                    {
                        "$group": {
                            "_id": "$customerNumber",
                            "ai_attempts": {"$sum": 1},
                            "disposition": {"$first": "$disposition"},
                            "rawDisposition": {"$first": "$rawDisposition"},
                            "callStatus": {"$first": "$callStatus"},
                            "call_uuid": {"$first": "$call_uuid"},
                            "created_at": {"$first": "$created_at"},
                            "duration_seconds": {"$first": "$duration_seconds"},
                        }
                    },
                ]
                ai_map = {doc["_id"]: doc for doc in ai_col.aggregate(ai_pipeline) if doc.get("_id")}
                for r in results:
                    ai_doc = ai_map.get(r["ten_digit"])
                    if ai_doc:
                        r["ai_called"] = True
                        r["ai_attempts"] = int(ai_doc.get("ai_attempts") or 1)
                        r["ai_disposition"] = ai_doc.get("disposition") or ai_doc.get("rawDisposition") or r["ai_disposition"]
                        r["ai_call_status"] = ai_doc.get("callStatus")
                        r["ai_call_uuid"] = ai_doc.get("call_uuid")
                        r["ai_call_time"] = ai_doc.get("created_at")
                        r["ai_duration"] = ai_doc.get("duration_seconds") or 0
            except Exception as exc:
                logger.warning(f"Failed to enrich CRM missed calls from vobiz_ai_calls: {exc}")

    return results

# Retrieve all unique 10-digit phone numbers already called or present in batches
def get_existing_called_numbers() -> Dict[str, Any]:
    called_numbers = set()
    col = get_collection()
    if col is not None:
        try:
            for p in col.distinct("customerNumber"):
                d = "".join(c for c in str(p or "") if c.isdigit())[-10:]
                if len(d) == 10:
                    called_numbers.add(d)
            for p in col.distinct("phone_number"):
                d = "".join(c for c in str(p or "") if c.isdigit())[-10:]
                if len(d) == 10:
                    called_numbers.add(d)
        except Exception as exc:
            logger.error(f"Failed to fetch called numbers from vobiz_ai_calls: {exc}")

    b_col = get_batches_collection()
    if b_col is not None:
        try:
            for b in b_col.find({}, {"leads.phone_number": 1, "leads.customerNumber": 1}):
                for lead in b.get("leads", []):
                    num = lead.get("phone_number") or lead.get("customerNumber")
                    d = "".join(c for c in str(num or "") if c.isdigit())[-10:]
                    if len(d) == 10:
                        called_numbers.add(d)
        except Exception as exc:
            logger.error(f"Failed to fetch batch leads for exclusion: {exc}")

    return {"numbers": list(called_numbers), "total": len(called_numbers)}

# Query inbound missed calls from telephony_calls SSOT
def fetch_crm_missed_calls(
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    status_filter: Optional[str] = "all",
) -> List[Dict[str, Any]]:
    db_inst = get_crm_db()
    if db_inst is None:
        return []
    try:
        return fetch_crm_from_telephony_calls(db_inst, start_date, end_date, status_filter)
    except Exception as exc:
        logger.error(f"Failed to fetch CRM missed calls from telephony_calls: {exc}")
        return []

def _clean_lead_name(val: Any) -> str:
    """Return a clean customer name or empty string for placeholders and non-name Excel labels."""
    name = re.sub(r"\s+", " ", str(val or "").strip())
    if not name:
        return ""
    low = name.lower()
    invalid_exact = {
        "--", "-", "unknown", "none", "null", "customer", "lead", "na", "n/a", "nil",
        "not provided", "not_provided", "no name", "sir", "madam", "ma'am", "ji",
        "bhai", "bro", "caller", "ananya", "swargaseema",
    }
    if low in invalid_exact:
        return ""
    if re.fullmatch(r"lead\s*#\d+", low):
        return ""
    # Reject spreadsheet campaign/disposition/telecaller notes mis-mapped into Name columns
    words = low.split()
    if len(words) > 4:
        return ""
    if any(tok in ("ni", "not_interested", "interested", "callback", "dropped", "missed", "news", "jad", "campaign") for tok in words):
        return ""
    return name[:80]


_NON_NAME_WORDS = {
    "ananya", "swargaseema", "shadnagar", "bangalore", "highway", "hyderabad",
    "madam", "maam", "ma'am", "sir", "ji", "garu", "andi", "amma", "anna", "bhai", "bro",
    "executive", "senior", "manager", "agent", "assistant", "team", "company",
    "yes", "no", "ok", "okay", "sure", "please", "thank", "thanks", "thankyou",
    "sorry", "alright", "fine", "good", "great", "hello", "hi", "hey", "namaste",
    "busy", "later", "today", "tomorrow", "morning", "evening", "afternoon", "night",
    "interested", "not", "plots", "plot", "open", "price", "pricing", "details",
    "brochure", "whatsapp", "number", "callback", "call", "calling", "speaking",
    "right", "now", "here", "there", "english", "hindi", "telugu", "nothing",
    "none", "null", "unknown", "provided", "available", "actually", "really",
    "just", "wait", "one", "minute", "hold", "wrong", "mistake", "disturb",
    "driving", "outside", "office", "home", "work", "meeting", "free", "from",
}


def _normalize_candidate_spoken_name(raw: str) -> str:
    """Validate and title-case a candidate caller name extracted from transcript turns."""
    cleaned = re.sub(r"[^A-Za-z\s\.]", " ", str(raw or "")).strip()
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    if not cleaned:
        return ""
    # Trim trailing polite suffixes or conjunction tails
    cleaned = re.split(r"\s+(?:and|from|speaking|calling|please|actually|right|because|so|that|who|which)\b", cleaned, maxsplit=1, flags=re.IGNORECASE)[0].strip()
    cleaned = re.sub(r"\s+(?:ji|garu|andi|sir|madam|maam)\b$", "", cleaned, flags=re.IGNORECASE).strip()
    words = [w.strip(".") for w in cleaned.split() if w.strip(".")]
    if not words or len(words) > 3:
        return ""
    if not any(len(w) >= 2 for w in words):
        return ""
    for w in words:
        wl = w.lower()
        if len(w) > 24 or wl in _NON_NAME_WORDS:
            return ""
    formatted = " ".join(w.upper() if len(w) == 1 else w.capitalize() for w in words)
    return _clean_lead_name(formatted)


def extract_spoken_caller_name_from_turns(turns: List[Dict[str, Any]]) -> Tuple[Optional[str], bool]:
    """Extract caller's spoken name from transcript turns. Returns (name, high_confidence)."""
    if not turns:
        return None, False

    def _caller_match(txt: str) -> Tuple[Optional[str], bool]:
        patterns = [
            (r"\bmy\s+(?:good\s+)?name\s+is\s+([A-Za-z][A-Za-z\s\.]{1,36})", True),
            (r"\bmy\s+self\s+([A-Za-z][A-Za-z\s\.]{1,36})", True),
            (r"\bmyself\s+([A-Za-z][A-Za-z\s\.]{1,36})", True),
            (r"\bmera\s+(?:shubh\s+)?naam\s+([A-Za-z][A-Za-z\s\.]{1,36}?)(?:\s+(?:hai|ji))?(?:[.,!\?]|$)", True),
            (r"\bnaa?\s+peru\s+([A-Za-z][A-Za-z\s\.]{1,36}?)(?:\s+(?:andi|garu))?(?:[.,!\?]|$)", True),
            (r"\bi\s+am\s+([A-Za-z]{2,20}(?:\s+[A-Za-z]{2,20})?)(?:\s+(?:speaking|calling|here))?(?:[.,!\?]|$)", False),
            (r"\bthis\s+is\s+([A-Za-z]{2,20}(?:\s+[A-Za-z]{2,20})?)(?:\s+(?:speaking|calling))?(?:[.,!\?]|$)", False),
        ]
        for pat, is_hi in patterns:
            m = re.search(pat, txt, re.IGNORECASE)
            if m:
                cand = _normalize_candidate_spoken_name(m.group(1))
                if cand:
                    return cand, is_hi
        return None, False

    # 1. Explicit self-introduction from caller ("My name is Madhavi.")
    for t in turns:
        if t.get("role") == "caller":
            cand, is_hi = _caller_match(str(t.get("text") or ""))
            if cand:
                return cand, is_hi

    # 2. Direct short answer immediately after Ananya asked for their name
    for idx in range(1, len(turns)):
        prev_t = turns[idx - 1]
        curr_t = turns[idx]
        if prev_t.get("role") == "agent" and curr_t.get("role") == "caller":
            q_txt = str(prev_t.get("text") or "").lower()
            if re.search(r"\b(?:your\s+(?:good\s+)?name|know\s+your\s+name|have\s+your\s+name|naam|peru)\b|పేరు|नाम", q_txt):
                ans_raw = str(curr_t.get("text") or "").strip()
                ans_stripped = re.sub(r"^(?:yes|yeah|haan|ha|avunu|it'?s|its|i'?m|im|this\s+is|my\s+name\s+is)[,\s]+", "", ans_raw, flags=re.IGNORECASE)
                cand = _normalize_candidate_spoken_name(ans_stripped)
                if cand:
                    return cand, True

    # 3. Agent explicit closing confirmation ("Alright Madhavi, our executive will call you...")
    caller_spoke = any(t.get("role") == "caller" and str(t.get("text") or "").strip() for t in turns)
    if caller_spoke:
        for t in turns:
            if t.get("role") == "agent":
                txt = str(t.get("text") or "")
                m = re.search(
                    r"\b(?:alright|thank\s+you|thanks|okay|ok|sure|dhanyavaad|shukriya)\s+([A-Z][a-zA-Z]{2,20}(?:\s+[A-Z][a-zA-Z]{2,20})?)(?:\s+(?:ji|garu))?[,\.!\?]",
                    txt,
                )
                if m:
                    cand = _normalize_candidate_spoken_name(m.group(1))
                    if cand:
                        return cand, False

    return None, False


def sync_spoken_name_from_transcript(call_uuid: str, turns: List[Dict[str, Any]]) -> Optional[str]:
    """Repair missing, Excel-polluted, or live-ASR-clipped caller name using transcribed turns."""
    spoken_name, high_conf = extract_spoken_caller_name_from_turns(turns)
    if not spoken_name:
        return None
    col = get_collection()
    if col is None:
        return None
    try:
        doc = find_call_doc(call_uuid, {"_id": 1, "customer_name": 1, "customerName": 1, "manual_name_edited": 1, "callbackSchedule": 1})
        if not doc or doc.get("manual_name_edited"):
            return None
        existing_raw = doc.get("customer_name") or doc.get("customerName") or ""
        existing_clean = _clean_lead_name(existing_raw)
        should_update = False
        if not existing_clean:
            should_update = True
        elif existing_clean.lower() != spoken_name.lower() and high_conf:
            should_update = True
        if should_update:
            match_query = {"_id": doc["_id"]}
            set_fields: Dict[str, Any] = {
                "customer_name": spoken_name,
                "customerName": spoken_name,
                "updated_at": now_iso(),
            }
            cb_sched = doc.get("callbackSchedule")
            if isinstance(cb_sched, dict):
                set_fields["callbackSchedule.customerName"] = spoken_name
            col.update_one(match_query, {"$set": set_fields})
            logger.info(f"[{call_uuid[:8]}] Updated caller name from transcript: {existing_raw!r} -> {spoken_name!r}")
            return spoken_name
        return existing_clean
    except Exception as exc:
        logger.warning(f"Failed syncing spoken name from transcript for {call_uuid}: {exc}")
        return None

def format_call_time_ist(raw_val: Any) -> str:
    """Format a timestamp/date string into readable IST text, keeping pre-formatted strings intact."""
    if not raw_val:
        return ""
    if isinstance(raw_val, datetime):
        dt = raw_val if raw_val.tzinfo else raw_val.replace(tzinfo=timezone.utc)
        return (dt + IST_OFFSET).strftime("%A, %d %B %Y at %I:%M %p IST")
    s = str(raw_val).strip()
    if not s or s in ("--", "None", "null"):
        return ""
    # Parse ISO-8601 UTC/offset timestamps cleanly into IST
    if "T" in s or re.fullmatch(r"\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}(:\d{2})?", s):
        try:
            iso = s.replace("Z", "+00:00")
            dt = datetime.fromisoformat(iso)
            if dt.tzinfo is not None:
                return (dt.astimezone(timezone(IST_OFFSET))).strftime("%A, %d %B %Y at %I:%M %p IST")
            return dt.strftime("%A, %d %B %Y at %I:%M %p IST")
        except Exception:
            pass
    # Parse CRM formatted string "%Y-%m-%d %I:%M %p"
    try:
        dt = datetime.strptime(s, "%Y-%m-%d %I:%M %p")
        return dt.strftime("%A, %d %B %Y at %I:%M %p IST")
    except Exception:
        pass
    return s[:64]

def extract_lead_context(raw: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Normalize lead/CRM/Excel fields into a compact context dict for Gemini."""
    if not isinstance(raw, dict):
        return {}
    nested = raw.get("lead_context") if isinstance(raw.get("lead_context"), dict) else {}
    merged = {**raw, **nested}

    ctx: Dict[str, Any] = {}
    # Do NOT copy loaded Excel/CRM Name column into customer_name — that column often holds
    # the previous telecaller/executive or campaign label; name is captured only during the live call.

    raw_time = (
        merged.get("call_time")
        or merged.get("missed_call_date")
        or merged.get("date")
        or merged.get("createdAt")
    )
    formatted_time = format_call_time_ist(raw_time)
    if formatted_time:
        ctx["call_time"] = formatted_time

    src = str(merged.get("source") or merged.get("marketing_source") or "").strip()
    if src and src not in ("--",):
        ctx["source"] = src[:80]

    prev_status = str(merged.get("crm_status") or merged.get("status") or "").strip()
    if prev_status and prev_status not in ("--", "dialing", "in_progress"):
        ctx["status"] = prev_status[:40]

    prev_disp = str(
        merged.get("crm_disposition") or merged.get("prev_disposition") or merged.get("ai_disposition") or ""
    ).strip()
    if prev_disp and prev_disp not in ("--",):
        ctx["crm_disposition"] = prev_disp[:60]

    notes = str(merged.get("notes") or "").strip()
    if notes and notes not in ("--", "Imported lead", ctx.get("crm_disposition", "")):
        ctx["notes"] = notes[:180]

    try:
        attempts = int(merged.get("callback_attempts") or 0)
        if attempts > 0:
            ctx["callback_attempts"] = attempts
    except Exception:
        pass

    extra_raw = merged.get("extra_details") or merged.get("rawRow")
    if isinstance(extra_raw, dict):
        cleaned_extra: Dict[str, str] = {}
        skip_values = {str(raw_time or "").strip().lower(), src.lower(), notes.lower()}
        for k, v in extra_raw.items():
            key = str(k or "").strip()
            val = str(v or "").strip()
            if not key or not val or val in ("--", "-", "N/A", "na"):
                continue
            if re.search(r"phone|mobile|cell|contact_no|number|ph\b|name|customer|client|caller|owner|agent|telecaller|executive", key, re.I):
                continue
            if val.lower() in skip_values:
                continue
            cleaned_extra[key[:40]] = val[:80]
            if len(cleaned_extra) >= 6:
                break
        if cleaned_extra:
            ctx["extra_details"] = cleaned_extra
    return ctx

def fetch_latest_crm_lead_by_phone(phone_number: str) -> Dict[str, Any]:
    """Look up the latest inbound missed-call record in CRM telephony_calls for a phone number."""
    digits = re.sub(r"\D", "", str(phone_number or ""))
    ten_digit = digits[-10:] if len(digits) >= 10 else digits
    if not ten_digit:
        return {}
    db_inst = get_crm_db()
    if db_inst is None:
        return {}
    try:
        doc = db_inst["telephony_calls"].find_one(
            {
                "direction": "inbound",
                "callStatus": "missed",
                "$or": [
                    {"customerNumber": ten_digit},
                    {"customerNumberRaw": {"$regex": f"{ten_digit}$"}},
                ],
            },
            {
                "customerName": 1,
                "callTimestamp": 1,
                "callDate": 1,
                "callbackStatus": 1,
                "callbackAttempts": 1,
                "aiDisposition": 1,
            },
            sort=[("callTimestamp", -1)],
        )
        if not doc:
            return {}
        return extract_lead_context({
            "customer_name": doc.get("customerName"),
            "call_time": doc.get("callTimestamp") or doc.get("callDate"),
            "source": "CRM Missed Call",
            "crm_status": doc.get("callbackStatus"),
            "callback_attempts": doc.get("callbackAttempts"),
            "crm_disposition": doc.get("aiDisposition"),
        })
    except Exception as exc:
        logger.warning(f"CRM phone lookup failed for {ten_digit}: {exc}")
        return {}

def get_caller_context_for_agent(
    call_uuid: str,
    phone_number: str = "",
    batch_id: Optional[str] = None,
    active_call: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Merge caller record context from CRM, batch lead row, call metadata, and dialer state."""
    merged: Dict[str, Any] = {}

    # 1. Lowest priority: live CRM inbound missed-call lookup by phone number
    if phone_number:
        merged.update(fetch_latest_crm_lead_by_phone(phone_number))

    # 2. Batch lead record lookup (Excel / PendingCalls / CompletedLogs batch data)
    digits = re.sub(r"\D", "", str(phone_number or ""))
    ten_digit = digits[-10:] if len(digits) >= 10 else digits
    if batch_id and ten_digit:
        b_col = get_batches_collection()
        if b_col is not None:
            try:
                b_doc = b_col.find_one({"batch_id": batch_id}, {"leads": 1})
                for lead in (b_doc or {}).get("leads", []):
                    l_digits = re.sub(r"\D", "", str(lead.get("phone_number") or lead.get("customerNumber") or ""))[-10:]
                    if l_digits == ten_digit:
                        merged.update(extract_lead_context(lead))
                        break
            except Exception as exc:
                logger.warning(f"Batch lead lookup failed for {batch_id}: {exc}")

    # 3. Call record metadata saved when call was placed
    col = get_collection()
    if col is not None and call_uuid:
        try:
            c_doc = col.find_one({"call_uuid": call_uuid}, {"metadata": 1, "customerName": 1, "customer_name": 1})
            if c_doc:
                meta = c_doc.get("metadata") or {}
                merged.update(extract_lead_context(meta))
        except Exception as exc:
            logger.warning(f"Call metadata lookup failed for {call_uuid}: {exc}")

    # 4. Highest priority: active dialer state in memory
    if isinstance(active_call, dict):
        merged.update(extract_lead_context(active_call))

    return merged
