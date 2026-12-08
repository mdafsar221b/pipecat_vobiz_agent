"""Multi-intent, multilingual conversation engine, slot extractor, and directive builder for Ananya."""

from __future__ import annotations

import re
from typing import Any, Literal

from pydantic import BaseModel, Field

from app.conversation.state import (
    CallState,
    normalize_facing,
    normalize_indian_phone,
    parse_budget_inr,
    parse_plot_size_sq_yards,
)

LANG_TO_TTS_CODE: dict[str, str] = {
    "hi": "hi-IN",
    "te": "te-IN",
    "en": "en-IN",
    "mixed": "hi-IN",
}

DIRECT_REQUEST_MARKERS = (
    "batao",
    "bataiye",
    "batayein",
    "बताओ",
    "बताइए",
    "चेप्पंडी",
    "చెప్పండి",
    "cheppandi",
    "detail",
    "details",
    "explain",
    "tell me",
    "share",
    "kya hai",
    "kitna",
    "price",
    "entha",
    "rate",
    "info",
    "about vibhava",
)

HINDI_LATIN_MARKERS = (
    "kya",
    "kitna",
    "batao",
    "bataiye",
    "chahiye",
    "mujhe",
    "aap",
    "ji",
    "kaise",
    "kahan",
    "kar",
    "hai",
    "mein",
    "dijiye",
)

TELUGU_LATIN_MARKERS = (
    "cheppandi",
    "entha",
    "gajalu",
    "ekkada",
    "kavali",
    "andi",
    "meeru",
    "naku",
    "nenu",
    "eppudu",
    "undi",
    "vastanu",
    "chudali",
    "vibhava",
    "thota",
)

OPT_OUT_PATTERNS = (
    "do not call",
    "don't call",
    "dont call",
    "stop calling",
    "not interested at all",
    "remove my number",
    "dnd",
    "मत कॉल",
    "कॉल मत",
    "ఫోన్ చేయకండి",
    "కాల్ చేయొద్దు",
)

NOT_INTERESTED_PATTERNS = (
    "not interested",
    "no thanks",
    "no need",
    "not looking now",
    "wrong number",
    "లేదు అవసరం లేదు",
    "నచ్చలేదు",
    "नहीं चाहिए",
)

HANDOFF_PATTERNS = (
    "speak to human",
    "speak to a human",
    "talk to human",
    "talk to a human",
    "human agent",
    "sales manager",
    "senior executive",
    "real person",
    "transfer call",
    "transfer me",
    "manager se baat",
    "executive se baat",
    "इंसान से बात",
    "మేనేజర్ తో మాట్లాడాలి",
    "మాట్లాడాలి ఎగ్జిక్యూటివ్",
)

COMPLAINT_PATTERNS = (
    "complaint",
    "issue with",
    "problem with",
    "refund",
    "delay in registration",
    "cheating",
    "not responding",
    "dispute",
    "సమస్య ఉంది",
    "शिकायत",
)

SHORT_ACK_WORDS = {
    "ok",
    "okay",
    "yes",
    "yeah",
    "yep",
    "ji",
    "haan",
    "ha",
    "hm",
    "hmm",
    "avunu",
    "sare",
    "సరే",
    "అవును",
    "हाँ",
    "जी",
    "ठीक",
    "hello",
    "hi",
}

INTENT_PATTERNS: list[tuple[str, tuple[str, ...]]] = [
    ("opt_out", OPT_OUT_PATTERNS),
    ("complaint_escalation", COMPLAINT_PATTERNS),
    ("human_handoff_request", HANDOFF_PATTERNS),
    ("not_interested", NOT_INTERESTED_PATTERNS),
    ("thota_bangla_enquiry", ("thota bangla", "thota", "bangla", "1 bhk", "800 sft", "toto", "jaquar", "445")),
    ("ameya_comparison_enquiry", ("ameya", "30 days", "one month", "1 month house", "42 lakh")),
    (
        "construction_enquiry",
        ("construction", "house", "villa", "slab", "pankullu", "4400", "4900", "500 sft", "470", "build"),
    ),
    (
        "site_visit_request",
        ("site visit", "visit", "see plot", "see the site", "chudali", "choodali", "sunday", "saturday", "weekend", "dekhna"),
    ),
    ("transport_pickup_enquiry", ("pickup", "pick up", "cab", "car", "transport", "drop", "office nunchi", "free cab")),
    ("callback_request", ("callback", "call back", "call me later", "call later", "evening call", "మళ్ళీ కాల్", "वापस कॉल")),
    ("existing_customer_enquiry", ("already bought", "existing customer", "my plot", "already booked", "plot number", "agreement")),
    ("lead_status_enquiry", ("status", "my enquiry", "earlier enquiry", "followup", "follow up")),
    ("loan_financing_enquiry", ("loan", "icici", "emi", "cibil", "finance", "bank", "installment", "mortgage", "లోన్")),
    ("approvals_legal_enquiry", ("rera", "muda", "dtcp", "approval", "legal", "title", "registration", "spot registration", "doc")),
    ("sandalwood_plantation_enquiry", ("sandalwood", "trees", "plantation", "srivibha", "drip", "return", "wood", "గంధపు")),
    ("maintenance_enquiry", ("maintenance", "free maintenance", "lifetime", "charges", "upkeep", "మెయింటెనెన్స్")),
    ("resort_access_enquiry", ("resort", "clubhouse", "club house", "swimming", "no smoking", "no drinking", "selayerlu")),
    ("amenities_enquiry", ("amenities", "park", "parks", "theme park", "children", "open gym", "jogging", "temple")),
    ("infrastructure_enquiry", ("road", "roads", "bt road", "60 feet", "40 feet", "water", "bhagiradha", "electricity", "security")),
    (
        "location_distance_enquiry",
        ("where", "location", "distance", "shadnagar", "rrr", "nh-44", "highway", "airport", "microsoft", "kothur", "ekkada", "kahan"),
    ),
    ("facing_availability_enquiry", ("facing", "east", "west", "north", "south", "corner", "available plots", "vacant")),
    ("plot_size_enquiry", ("size", "sq yard", "sq yards", "gaj", "gajalu", "166", "200", "250", "300", "400", "500", "dimensions")),
    ("price_enquiry", ("price", "cost", "rate", "budget", "how much", "kitna", "entha", "ధర", "రేటు", "कीमत")),
    (
        "vibhava_concept_enquiry",
        ("breathing", "birth right", "33%", "67%", "nature", "concept", "81 acre", "78 acre", "999"),
    ),
    (
        "project_overview",
        ("vibhava", "venture", "project", "swargaseema", "company", "details", "batao", "cheppandi", "about"),
    ),
]


class TurnDirective(BaseModel):
    """Structured guidance produced by ``ConversationManager`` for each caller turn."""

    action: Literal[
        "answer_and_qualify",
        "answer_directly",
        "clarify",
        "offer_callback_on_unclear",
        "transfer_to_agent",
        "escalate_complaint",
        "opt_out",
        "silence_checkin",
        "silence_goodbye",
    ]
    detected_language: Literal["hi", "te", "en", "mixed"]
    tts_language: str
    primary_intent: str = "general_enquiry"
    secondary_intents: list[str] = Field(default_factory=list)
    conversation_stage: str = "discovery"
    lead_temperature: str = "unknown"
    answer_directly: bool = False
    next_question_field: str | None = None
    updated_fields: list[str] = Field(default_factory=list)
    recommended_tools: list[str] = Field(default_factory=list)
    guidance: str


def detect_language(text: str, current_lang: Literal["hi", "te", "en", "mixed"] = "te") -> Literal["hi", "te", "en", "mixed"]:
    """Detect caller language (hi, te, en, mixed) with explicit switch support and noise resilience."""
    stripped = (text or "").strip()
    if not stripped:
        return current_lang

    low = stripped.lower()
    # Explicit caller language-switch commands take highest precedence
    if any(p in low for p in ("हिंदी में", "hindi mein", "hindi me ", "speak in hindi", "talk in hindi", "in hindi", "speak hindi")):
        return "hi"
    if any(p in low for p in ("తెలుగులో", "telugu lo", "speak in telugu", "talk in telugu", "in telugu", "speak telugu")):
        return "te"
    if any(p in low for p in ("speak in english", "talk in english", "english please", "in english", "speak english", "इंग्लिश में", "ఇంగ్లీష్ లో")):
        return "en"

    has_devanagari = bool(re.search(r"[\u0900-\u097F]", stripped))
    has_telugu = bool(re.search(r"[\u0C00-\u0C7F]", stripped))
    has_latin = bool(re.search(r"[A-Za-z]", stripped))
    # Ignore unrelated scripts (e.g. accidental STT mis-script on background noise)
    has_other_indic = bool(re.search(r"[\u0B00-\u0B7F\u0B80-\u0BFF\u0C80-\u0CFF\u0D00-\u0D7F]", stripped))

    tokens = set(re.findall(r"[A-Za-z]+", low))
    if len(stripped) <= 6 and (tokens <= SHORT_ACK_WORDS or not (has_devanagari or has_telugu or has_latin)):
        return current_lang
    if has_other_indic and not (has_devanagari or has_telugu or has_latin):
        return current_lang

    if has_telugu and not has_devanagari:
        return "te"
    if has_devanagari and not has_telugu:
        return "hi"
    if has_telugu and has_devanagari:
        return "mixed"

    hi_hits = sum(1 for w in HINDI_LATIN_MARKERS if re.search(rf"\b{re.escape(w)}\b", low))
    te_hits = sum(1 for w in TELUGU_LATIN_MARKERS if re.search(rf"\b{re.escape(w)}\b", low))
    en_hits = len(tokens - set(HINDI_LATIN_MARKERS) - set(TELUGU_LATIN_MARKERS))

    if te_hits > 0 and hi_hits == 0:
        return "mixed" if en_hits >= 3 else "te"
    if hi_hits > 0:
        return "mixed" if en_hits >= 3 else "hi"
    if has_latin:
        return "en"
    return current_lang


def resolve_tts_language(text: str, lang: Literal["hi", "te", "en", "mixed"]) -> str:
    """Resolve regional TTS voice code (te-IN / hi-IN / en-IN), keeping Tenglish on te-IN."""
    if lang in ("hi", "te", "en"):
        return LANG_TO_TTS_CODE[lang]
    low = (text or "").lower()
    has_telugu = bool(re.search(r"[\u0C00-\u0C7F]", text or ""))
    has_devanagari = bool(re.search(r"[\u0900-\u097F]", text or ""))
    te_hits = sum(1 for w in TELUGU_LATIN_MARKERS if re.search(rf"\b{re.escape(w)}\b", low))
    hi_hits = sum(1 for w in HINDI_LATIN_MARKERS if re.search(rf"\b{re.escape(w)}\b", low))
    if (has_telugu or te_hits > 0) and not has_devanagari and hi_hits == 0:
        return "te-IN"
    return "hi-IN"


class ConversationManager:
    """Stateful turn processor maintaining Vibhava intents, slots, and response guidance."""

    def __init__(self, state: CallState) -> None:
        self.state = state
        self._last_directive: TurnDirective | None = None

    @staticmethod
    def _is_unclear_utterance(text: str) -> bool:
        cleaned = re.sub(r"[^\w\u0900-\u097F\u0C00-\u0C7F]+", "", text or "")
        return len(cleaned) < 2

    def classify_intents(self, text: str) -> tuple[str, list[str]]:
        """Classify primary + secondary intents across a potentially multi-intent utterance."""
        low = (text or "").strip().lower()
        if not low or self._is_unclear_utterance(text):
            return "unclear_or_noisy_audio", []

        tokens = set(re.findall(r"[A-Za-z\u0900-\u097F\u0C00-\u0C7F]+", low))
        if len(tokens) <= 2 and tokens <= SHORT_ACK_WORDS:
            if self.state.current_intent == "greeting":
                return "greeting", []
            return self.state.current_intent, []

        matched: list[str] = []
        for intent_name, patterns in INTENT_PATTERNS:
            if any(p in low for p in patterns):
                if intent_name not in matched:
                    matched.append(intent_name)

        if not matched:
            return "general_enquiry", []
        return matched[0], matched[1:]

    def _extract_inline_slots(self, text: str) -> list[str]:
        """Extract domain entities from a single caller utterance safely."""
        updated: list[str] = []
        low = text.lower()

        # Project
        if "vibhava" in low or "విభవ" in low or "विभव" in low:
            self.state.set_field("preferred_project", "Vibhava", status="known")
            updated.append("preferred_project")
        elif "ameya" in low or "అమేయ" in low or "अमेया" in low:
            self.state.set_field("preferred_project", "Ameya", status="known")
            updated.append("preferred_project")

        # Location
        for loc_kw, loc_val in (
            ("shadnagar", "Shadnagar"),
            ("షాద్", "Shadnagar"),
            ("शादनगर", "Shadnagar"),
            ("maheshwaram", "Maheshwaram"),
            ("shamshabad", "Shamshabad"),
            ("kothur", "Kothur"),
            ("adibatla", "Adibatla"),
            ("hyderabad", "Hyderabad"),
            ("బెంగళూరు", "Bangalore Highway"),
            ("bangalore highway", "Bangalore Highway"),
        ):
            if loc_kw in low:
                self.state.set_field("location", loc_val, status="known")
                updated.append("location")
                break

        # Property type
        if any(k in low for k in ("thota bangla", "farm house", "farmhouse", "bangla")):
            self.state.set_field("property_type", "thota_bangla", status="known")
            updated.append("property_type")
        elif any(k in low for k in ("open plot", "open plots", "ఓపెన్ ప్లాట్", "प्लॉट", "plot", "plots")):
            self.state.set_field("property_type", "open_plot", status="known")
            updated.append("property_type")
        elif any(k in low for k in ("farm plot", "farm land", "farmland", "sandalwood")):
            self.state.set_field("property_type", "farm_plot", status="known")
            updated.append("property_type")
        elif any(k in low for k in ("house", "independent house", "villa", "makaan")):
            self.state.set_field("property_type", "house", status="known")
            updated.append("property_type")

        # Plot size
        size_match = re.search(
            r"(\d+(?:\.\d+)?)\s*(sq\.?\s*yards?|sq\.?\s*yds?|sqyd|sqft|sq\.?\s*ft|sft|gaj|gajalu|yards?|గజాలు|గజం|गज|acres?|cents?)",
            text,
            re.IGNORECASE,
        )
        if size_match:
            parsed_sz = parse_plot_size_sq_yards(size_match.group(0))
            if parsed_sz is not None:
                self.state.set_field("plot_size", f"{parsed_sz} sq yards", status="known")
                updated.append("plot_size")

        # Facing
        facing = normalize_facing(text)
        if facing:
            self.state.set_field("preferred_facing", facing, status="known")
            updated.append("preferred_facing")

        # Budget
        budget_match = re.search(
            r"(\d+(?:\.\d+)?)\s*(crores?|cr|lakhs?|lacs?|lac|l|लाख|करोड़|లక్షల|లక్ష|కోట్ల|కోటి)\b",
            text,
            re.IGNORECASE,
        )
        if budget_match:
            parsed_b = parse_budget_inr(budget_match.group(0))
            if parsed_b is not None:
                self.state.set_field("budget", budget_match.group(0).strip(), status="known")
                updated.append("budget")

        # Purpose
        if any(k in low for k in ("invest", "investment", "resale", "పెట్టుబడి", "निवेश")):
            self.state.set_field("purpose", "investment", status="known")
            updated.append("purpose")
        elif any(k in low for k in ("personal", "self use", "own house", "living", "staying", "ఉండటానికి", "रहने")):
            self.state.set_field("purpose", "personal_use", status="known")
            updated.append("purpose")

        # Financing / payment preference
        if any(k in low for k in ("loan", "emi", "icici", "bank loan", "financing", "లోన్")):
            self.state.set_field("financing_interest", True, status="known")
            self.state.set_field("payment_preference", "loan", status="known")
            updated.append("financing_interest")
        elif any(k in low for k in ("full payment", "one time", "outright", "cash")):
            self.state.set_field("financing_interest", False, status="known")
            self.state.set_field("payment_preference", "full_payment", status="known")
            updated.append("payment_preference")

        # Timeline
        for t_kw, t_val in (
            ("this week", "this week"),
            ("immediate", "immediate"),
            ("this month", "this month"),
            ("next month", "next month"),
            ("within 3 months", "within 3 months"),
            ("3 months", "within 3 months"),
            ("6 months", "6 months"),
            ("next year", "next year"),
            ("इस महीने", "this month"),
            ("ఈ నెల", "this month"),
        ):
            if t_kw in low:
                self.state.set_field("buying_timeline", t_val, status="known")
                updated.append("buying_timeline")
                break

        # Decision makers
        if any(k in low for k in ("with family", "my wife", "husband", "spouse", "parents", "father", "brother")):
            self.state.set_field("decision_makers", "family", status="known")
            updated.append("decision_makers")

        # Site visit signals
        if any(k in low for k in ("site visit", "visit", "chudali", "choodali")):
            self.state.set_field("visit_interest", True, status="known")
            updated.append("visit_interest")

        date_kw_match = re.search(
            r"\b(\d{4}-\d{2}-\d{2}|tomorrow|today|this sunday|next sunday|sunday|saturday|weekend|రేపు|ఆదివారం)\b",
            low,
        )
        if date_kw_match and (self.state.visit_interest or "visit" in low or "callback" in low):
            val = date_kw_match.group(1)
            if "callback" in low:
                self.state.set_field("callback_preference", val, status="known")
                self.state.callback_requested = True
                updated.append("callback_preference")
            else:
                self.state.set_field("requested_visit_date", val, status="known")
                self.state.set_field("site_visit_preference", val, status="known")
                updated.append("requested_visit_date")

        time_match = re.search(r"\b(\d{1,2}(?::\d{2})?\s*(?:am|pm)|morning|afternoon|evening)\b", low)
        if time_match and (self.state.visit_interest or "visit" in low or "callback" in low):
            tval = time_match.group(1).strip()
            if "callback" in low:
                self.state.set_field("callback_preference", f"{self.state.callback_preference or ''} {tval}".strip(), status="known")
                updated.append("callback_preference")
            else:
                self.state.set_field("requested_visit_time", tval, status="known")
                updated.append("requested_visit_time")

        vis_match = re.search(r"\b(\d{1,2})\s*(?:people|persons|members|visitors|family members|mandi|लोग)\b", low)
        if vis_match:
            self.state.set_field("visitor_count", int(vis_match.group(1)), status="known")
            updated.append("visitor_count")

        if any(k in low for k in ("pickup", "pick up", "cab needed", "arrange cab", "transport needed")):
            self.state.set_field("pickup_requirement", True, status="known")
            updated.append("pickup_requirement")

        # Phone in utterance
        phone_match = re.search(r"(?:\+?91[\s\-]?)?[6-9]\d{4}[\s\-]?\d{5}", text)
        if phone_match:
            norm = normalize_indian_phone(phone_match.group(0))
            if norm:
                self.state.set_field("phone", norm, status="known")
                updated.append("phone")

        # Caller name patterns
        name_match = re.search(
            r"\b(?:my name is|i am|this is|mera naam|naa peru|నా పేరు)\s+([A-Za-z][A-Za-z\s]{1,30}?)(?:\s+(?:and|hai|andi|garu|from|calling|lo)\b|[,.!?]|$)",
            text,
            re.IGNORECASE,
        )
        if name_match:
            candidate = name_match.group(1).strip()
            if len(candidate) >= 2 and candidate.lower() not in {"calling", "interested", "looking", "speaking"}:
                self.state.set_field("name", candidate, status="confirmed")
                updated.append("name")

        # Deduplicate preserving order
        seen: list[str] = []
        for f in updated:
            if f not in seen:
                seen.append(f)
        return seen

    def _recommended_tools(self, primary: str, secondary: list[str]) -> list[str]:
        all_intents = {primary, *secondary}
        tools: list[str] = []
        if all_intents & {"project_overview", "vibhava_concept_enquiry", "location_distance_enquiry", "amenities_enquiry", "infrastructure_enquiry"}:
            tools.append("get_project_details")
        if all_intents & {"facing_availability_enquiry", "plot_size_enquiry", "price_enquiry"}:
            tools.append("search_available_plots")
        if all_intents & {"existing_customer_enquiry", "lead_status_enquiry"}:
            tools.append("find_existing_lead")
        if "site_visit_request" in all_intents:
            tools.extend(["check_site_visit_availability", "create_site_visit_request"])
        if "callback_request" in all_intents:
            tools.append("create_callback_request")
        if "human_handoff_request" in all_intents:
            tools.append("request_human_handoff")
        if "complaint_escalation" in all_intents:
            tools.append("create_sales_escalation")
        if self.state.name or self.state.plot_size or self.state.budget or self.state.preferred_facing:
            tools.append("create_lead" if not self.state.lead_id else "update_lead")
        return list(dict.fromkeys(tools))

    def _update_stage(self, primary: str) -> None:
        if self.state.opt_out_requested or self.state.end_call_requested:
            self.state.conversation_stage = "ended"
        elif primary in ("human_handoff_request", "complaint_escalation"):
            self.state.conversation_stage = "handoff"
        elif primary in ("site_visit_request", "callback_request", "transport_pickup_enquiry") or self.state.site_visit_booking or self.state.callback_booking:
            self.state.conversation_stage = "closing"
        elif primary in ("price_enquiry", "plot_size_enquiry", "facing_availability_enquiry", "loan_financing_enquiry"):
            self.state.conversation_stage = "qualification"
        elif len(self.state.history) >= 2:
            self.state.conversation_stage = "pitching"
        else:
            self.state.conversation_stage = "discovery"

    def next_question_hint(self) -> str | None:
        """Select ONE high-value unknown qualification field without repeating known fields."""
        if self.state.visit_interest:
            visit_order = ("name", "requested_visit_date", "requested_visit_time", "visitor_count", "pickup_requirement")
            for field in visit_order:
                meta = self.state.field_statuses.get(field)
                if meta is None or meta.status == "unknown":
                    return field

        priority_order = (
            "purpose",
            "plot_size",
            "preferred_facing",
            "budget",
            "buying_timeline",
            "name",
            "visit_interest",
            "phone",
        )
        for field in priority_order:
            meta = self.state.field_statuses.get(field)
            if meta is None or meta.status == "unknown":
                return field
        return None

    def ingest_caller_utterance(self, text: str) -> TurnDirective:
        """Process one caller utterance: language, intents, slots, temperature & directive."""
        cleaned = (text or "").strip()
        lang = detect_language(cleaned, self.state.preferred_language)
        self.state.preferred_language = lang
        self.state.active_tts_language = resolve_tts_language(cleaned, lang)
        self.state.silence_count = 0

        if self._is_unclear_utterance(cleaned):
            self.state.unclear_count += 1
            self.state.add_intent("unclear_or_noisy_audio", primary=True)
            temp = self.state.compute_lead_temperature()
            if self.state.unclear_count >= 2:
                return TurnDirective(
                    action="offer_callback_on_unclear",
                    detected_language=lang,
                    tts_language=self.state.active_tts_language,
                    primary_intent="unclear_or_noisy_audio",
                    conversation_stage=self.state.conversation_stage,
                    lead_temperature=temp,
                    recommended_tools=["create_callback_request"],
                    guidance=(
                        "Audio has been unclear twice. Politely say voice is breaking, apologize briefly, "
                        "and offer to arrange a callback from a Vibhava sales executive."
                    ),
                )
            return TurnDirective(
                action="clarify",
                detected_language=lang,
                tts_language=self.state.active_tts_language,
                primary_intent="unclear_or_noisy_audio",
                conversation_stage=self.state.conversation_stage,
                lead_temperature=temp,
                guidance="Ask the caller once very politely to repeat clearly in 1 short sentence.",
            )

        self.state.unclear_count = 0
        self.state.append_turn("caller", cleaned, language=lang)
        primary_intent, secondary_intents = self.classify_intents(cleaned)
        self.state.add_intent(primary_intent, primary=True)
        for sec in secondary_intents:
            self.state.add_intent(sec, primary=False)

        updated = self._extract_inline_slots(cleaned)

        if primary_intent == "opt_out":
            self.state.opt_out_requested = True
            self.state.call_status = "opted_out"
            self.state.disposition = "opted_out"
            self._update_stage(primary_intent)
            return TurnDirective(
                action="opt_out",
                detected_language=lang,
                tts_language=self.state.active_tts_language,
                primary_intent=primary_intent,
                secondary_intents=secondary_intents,
                conversation_stage=self.state.conversation_stage,
                lead_temperature=self.state.compute_lead_temperature(),
                updated_fields=updated,
                recommended_tools=["end_call"],
                guidance="Acknowledge opt-out respectfully in one brief sentence, apologize for inconvenience, and call end_call(disposition='opted_out').",
            )

        if primary_intent == "complaint_escalation":
            self.state.sales_escalation_requested = True
            self.state.escalation_reason = "Customer complaint or issue raised during inbound call"
            self._update_stage(primary_intent)
            return TurnDirective(
                action="escalate_complaint",
                detected_language=lang,
                tts_language=self.state.active_tts_language,
                primary_intent=primary_intent,
                secondary_intents=secondary_intents,
                conversation_stage=self.state.conversation_stage,
                lead_temperature=self.state.compute_lead_temperature(),
                updated_fields=updated,
                recommended_tools=["create_sales_escalation", "request_human_handoff"],
                guidance=(
                    "Customer raised a complaint or urgent issue. Empathize politely without arguing, "
                    "log a high-priority escalation via create_sales_escalation, and offer immediate senior executive callback or handoff."
                ),
            )

        if primary_intent == "human_handoff_request":
            self.state.transfer_requested = True
            self.state.sales_escalation_requested = True
            self.state.escalation_reason = "Caller requested human sales executive"
            self._update_stage(primary_intent)
            return TurnDirective(
                action="transfer_to_agent",
                detected_language=lang,
                tts_language=self.state.active_tts_language,
                primary_intent=primary_intent,
                secondary_intents=secondary_intents,
                conversation_stage=self.state.conversation_stage,
                lead_temperature=self.state.compute_lead_temperature(),
                updated_fields=updated,
                recommended_tools=["request_human_handoff", "create_callback_request"],
                guidance=(
                    "Caller requested a human sales executive. Call request_human_handoff; "
                    "if live transfer is unavailable, confirm a priority callback time smoothly."
                ),
            )

        if primary_intent == "callback_request":
            self.state.callback_requested = True

        self._update_stage(primary_intent)
        temp = self.state.compute_lead_temperature()
        rec_tools = self._recommended_tools(primary_intent, secondary_intents)
        low = cleaned.lower()
        answer_directly = (
            any(m in low for m in DIRECT_REQUEST_MARKERS)
            or "?" in cleaned
            or primary_intent not in ("greeting", "general_enquiry")
        )
        next_q = self.next_question_hint()
        self.state.pending_questions = [next_q] if next_q else []

        if answer_directly:
            guidance = (
                f"DIRECT REQUEST (primary_intent={primary_intent}, secondary={secondary_intents}, stage={self.state.conversation_stage}, temp={temp}): "
                "Answer the caller's exact question(s) concisely in 1-3 warm spoken sentences using approved Vibhava facts or CRM tool output. "
                "NEVER ask permission like 'Kya main aapko bataun?' / 'Should I tell you?'. Never repeat already-known fields. "
                f"Ask at most ONE natural follow-up question ({next_q or 'none needed'})."
            )
            action: Literal["answer_directly", "answer_and_qualify"] = "answer_directly"
        else:
            guidance = (
                f"Continue naturally in language '{lang}' (stage={self.state.conversation_stage}, temp={temp}). "
                "Briefly introduce Vibhava highlights relevant to the caller and ask at most ONE missing detail "
                f"({next_q or 'whether they would like to schedule a site visit'})."
            )
            action = "answer_and_qualify"

        directive = TurnDirective(
            action=action,
            detected_language=lang,
            tts_language=self.state.active_tts_language,
            primary_intent=primary_intent,
            secondary_intents=secondary_intents,
            conversation_stage=self.state.conversation_stage,
            lead_temperature=temp,
            answer_directly=True,
            next_question_field=next_q,
            updated_fields=updated,
            recommended_tools=rec_tools,
            guidance=guidance,
        )
        self._last_directive = directive
        return directive

    def format_live_state_block(self, directive: TurnDirective | None = None) -> str:
        """Render concise live state + directive block suitable for appending to system prompt."""
        active_dir = directive or self._last_directive
        known_parts: list[str] = []
        for field in (
            "name",
            "phone",
            "preferred_project",
            "property_type",
            "location",
            "budget",
            "plot_size",
            "preferred_facing",
            "payment_preference",
            "purpose",
            "buying_timeline",
            "decision_makers",
            "requested_visit_date",
            "requested_visit_time",
            "visitor_count",
            "pickup_requirement",
            "callback_preference",
        ):
            val = getattr(self.state, field, None)
            if val is not None and str(val).strip():
                known_parts.append(f"{field}={val}")
        if self.state.lead_id:
            known_parts.append(f"lead_id={self.state.lead_id}")
        if self.state.customer_id:
            known_parts.append(f"customer_id={self.state.customer_id}")

        block = (
            "\n\n[CURRENT CALL STATE - DO NOT RE-ASK KNOWN DETAILS]\n"
            f"- call_direction: {self.state.call_direction}\n"
            f"- preferred_language: {self.state.preferred_language}\n"
            f"- primary_intent: {self.state.current_intent} | secondary: {', '.join(self.state.secondary_intents) or 'none'}\n"
            f"- stage: {self.state.conversation_stage} | lead_temperature: {self.state.compute_lead_temperature()}\n"
            f"- known_slots: {', '.join(known_parts) if known_parts else 'none yet'}\n"
            f"- missing_next_priority: {self.next_question_hint() or 'none'}"
        )
        if active_dir:
            block += (
                f"\n- directive_action: {active_dir.action}"
                f"\n- recommended_tools: {', '.join(active_dir.recommended_tools) or 'none'}"
                f"\n- directive_guidance: {active_dir.guidance}"
            )
        return block

    def record_agent_utterance(self, text: str) -> None:
        self.state.append_turn("agent", text, language=self.state.preferred_language)

    def handle_silence(self) -> TurnDirective:
        self.state.silence_count += 1
        lang = self.state.preferred_language
        tts_lang = self.state.active_tts_language
        temp = self.state.compute_lead_temperature()
        if self.state.silence_count == 1:
            return TurnDirective(
                action="silence_checkin",
                detected_language=lang,
                tts_language=tts_lang,
                primary_intent=self.state.current_intent,
                conversation_stage=self.state.conversation_stage,
                lead_temperature=temp,
                guidance="Caller is silent. Gently check in once (e.g., 'Hello andi, line lo unnara? / Am I audible?').",
            )
        return TurnDirective(
            action="silence_goodbye",
            detected_language=lang,
            tts_language=tts_lang,
            primary_intent=self.state.current_intent,
            conversation_stage="ended",
            lead_temperature=temp,
            recommended_tools=["end_call"],
            guidance="Caller remained silent. Politely close saying Swargaseema team will be happy to assist anytime and call end_call(disposition='unavailable').",
        )

    def handle_interruption(self) -> None:
        self.state.silence_count = 0

    def build_llm_messages(self, system_prompt: str, directive: TurnDirective | None = None) -> list[dict[str, Any]]:
        """Assemble bounded LLM prompt with live CallState summary and TurnDirective."""
        known_parts: list[str] = []
        for field in (
            "name",
            "phone",
            "preferred_project",
            "property_type",
            "location",
            "budget",
            "plot_size",
            "preferred_facing",
            "payment_preference",
            "purpose",
            "buying_timeline",
            "decision_makers",
            "requested_visit_date",
            "requested_visit_time",
            "visitor_count",
            "pickup_requirement",
            "callback_preference",
        ):
            val = getattr(self.state, field, None)
            if val is not None and str(val).strip():
                known_parts.append(f"{field}={val}")
        if self.state.lead_id:
            known_parts.append(f"lead_id={self.state.lead_id}")
        if self.state.customer_id:
            known_parts.append(f"customer_id={self.state.customer_id}")

        state_summary = (
            "\n\n[CURRENT CALL STATE - DO NOT RE-ASK KNOWN DETAILS]\n"
            f"- call_direction: {self.state.call_direction}\n"
            f"- preferred_language: {self.state.preferred_language}\n"
            f"- primary_intent: {self.state.current_intent} | secondary: {', '.join(self.state.secondary_intents) or 'none'}\n"
            f"- stage: {self.state.conversation_stage} | lead_temperature: {self.state.compute_lead_temperature()}\n"
            f"- known_slots: {', '.join(known_parts) if known_parts else 'none yet'}\n"
            f"- missing_next_priority: {self.next_question_hint() or 'none'}"
        )
        if directive:
            state_summary += (
                f"\n- directive_action: {directive.action}"
                f"\n- recommended_tools: {', '.join(directive.recommended_tools) or 'none'}"
                f"\n- directive_guidance: {directive.guidance}"
            )

        messages: list[dict[str, Any]] = [{"role": "system", "content": f"{system_prompt}{state_summary}"}]
        for turn in self.state.history:
            messages.append(
                {
                    "role": "user" if turn.role == "caller" else "assistant",
                    "content": turn.text,
                }
            )
        return messages
