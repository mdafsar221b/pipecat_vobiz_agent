"""Structured per-call conversation state, input validators, and lead scoring for Ananya."""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from typing import Any, Literal

from pydantic import BaseModel, Field

IST = timezone(timedelta(hours=5, minutes=30))

QUALIFICATION_FIELDS: tuple[str, ...] = (
    "name",
    "phone",
    "preferred_language",
    "property_type",
    "location",
    "budget",
    "plot_size",
    "purpose",
    "purchase_timeline",
    "callback_preference",
    "site_visit_preference",
)

ENTERPRISE_QUALIFICATION_FIELDS: tuple[str, ...] = (
    "name",
    "phone",
    "preferred_language",
    "preferred_project",
    "property_type",
    "location",
    "plot_size",
    "preferred_facing",
    "budget",
    "payment_preference",
    "financing_interest",
    "purpose",
    "buying_timeline",
    "purchase_timeline",
    "current_location",
    "decision_makers",
    "visit_interest",
    "requested_visit_date",
    "requested_visit_time",
    "visitor_count",
    "pickup_requirement",
    "callback_preference",
    "site_visit_preference",
)

INTENT_TAXONOMY: tuple[str, ...] = (
    "greeting",
    "project_overview",
    "vibhava_concept_enquiry",
    "location_distance_enquiry",
    "price_enquiry",
    "plot_size_enquiry",
    "facing_availability_enquiry",
    "amenities_enquiry",
    "infrastructure_enquiry",
    "approvals_legal_enquiry",
    "loan_financing_enquiry",
    "sandalwood_plantation_enquiry",
    "maintenance_enquiry",
    "construction_enquiry",
    "thota_bangla_enquiry",
    "ameya_comparison_enquiry",
    "resort_access_enquiry",
    "site_visit_request",
    "transport_pickup_enquiry",
    "callback_request",
    "existing_customer_enquiry",
    "lead_status_enquiry",
    "human_handoff_request",
    "complaint_escalation",
    "not_interested",
    "unclear_or_noisy_audio",
    "opt_out",
    "general_enquiry",
)


def normalize_indian_phone(raw: str | None) -> str | None:
    """Validate and normalize an Indian mobile number to ``+91XXXXXXXXXX``."""
    if not raw:
        return None
    digits = re.sub(r"\D", "", str(raw))
    if len(digits) == 10 and digits[0] in {"6", "7", "8", "9"}:
        return f"+91{digits}"
    if len(digits) == 11 and digits.startswith("0") and digits[1] in {"6", "7", "8", "9"}:
        return f"+91{digits[1:]}"
    if len(digits) == 12 and digits.startswith("91") and digits[2] in {"6", "7", "8", "9"}:
        return f"+{digits}"
    return None


def parse_budget_inr(raw: str | int | float | None) -> int | None:
    """Parse realistic Indian real-estate budgets into integer INR (e.g. ``25 lakhs`` -> 2500000)."""
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        val = int(raw)
        if 100_000 <= val <= 500_000_000:
            return val
        return None

    text = str(raw).strip().lower().replace(",", "")
    if not text:
        return None

    m = re.search(r"(\d+(?:\.\d+)?)\s*(cr|crore|crores|करोड़|కోట్ల|కోటి)", text)
    if m:
        val = int(float(m.group(1)) * 10_000_000)
        return val if 100_000 <= val <= 500_000_000 else None

    m = re.search(r"(\d+(?:\.\d+)?)\s*(l|lac|lacs|lakh|lakhs|लाख|లక్షల|లక్ష)", text)
    if m:
        val = int(float(m.group(1)) * 100_000)
        return val if 100_000 <= val <= 500_000_000 else None

    m = re.search(r"\b(\d{6,9})\b", text)
    if m:
        val = int(m.group(1))
        return val if 100_000 <= val <= 500_000_000 else None

    return None


def parse_plot_size_sq_yards(raw: str | int | float | None) -> int | None:
    """Parse plot size into square yards (supports sq yd/gaj/cent/acre/sqft)."""
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        val = int(round(float(raw)))
        return val if 50 <= val <= 50000 else None

    text = str(raw).strip().lower().replace(",", "")
    m = re.search(r"(\d+(?:\.\d+)?)\s*(acre|acres)", text)
    if m:
        val = int(round(float(m.group(1)) * 4840.0))
        return val if 50 <= val <= 50000 else None

    m = re.search(r"(\d+(?:\.\d+)?)\s*(guntha|guntas)", text)
    if m:
        val = int(round(float(m.group(1)) * 121.0))
        return val if 50 <= val <= 50000 else None

    m = re.search(r"(\d+(?:\.\d+)?)\s*(cent|cents)", text)
    if m:
        val = int(round(float(m.group(1)) * 48.4))
        return val if 50 <= val <= 50000 else None

    m = re.search(
        r"(\d+(?:\.\d+)?)\s*(sq\.?\s*yards?|sq\.?\s*yds?|sqyd|yards?|gaj|गज|గజాలు|గజం)?\b",
        text,
    )
    if not m:
        return None
    val_num = float(m.group(1))
    unit = (m.group(2) or "").lower()
    if "sqft" in text or "sq ft" in text or "sq.ft" in text or "sft" in text:
        val_num = val_num / 9.0
    val = int(round(val_num))
    if 50 <= val <= 50000 or (unit and 20 <= val <= 50000):
        return val
    return None


def normalize_facing(raw: str | None) -> str | None:
    """Normalize plot facing preferences."""
    if not raw:
        return None
    low = raw.strip().lower()
    if any(k in low for k in ("north-east", "northeast", "ishan")):
        return "North-East"
    if any(k in low for k in ("north-west", "northwest")):
        return "North-West"
    if any(k in low for k in ("south-east", "southeast")):
        return "South-East"
    if any(k in low for k in ("south-west", "southwest")):
        return "South-West"
    if "east" in low or "తూర్పు" in low or "पूर्व" in low:
        return "East"
    if "west" in low or "పడమర" in low or "पश्चिम" in low:
        return "West"
    if "north" in low or "ఉత్తరం" in low or "उत्तर" in low:
        return "North"
    if "south" in low or "దక్షిణం" in low or "दक्षिण" in low:
        return "South"
    if "corner" in low:
        return "Corner"
    return None


def validate_date_preference(raw: str | None, *, today_ist: date | None = None) -> tuple[bool, str]:
    """Validate a date or natural-language schedule preference is present and not in the past."""
    if not raw or not raw.strip():
        return False, "Missing date or time preference."
    text = raw.strip()
    ref_today = today_ist or datetime.now(IST).date()

    iso_match = re.search(r"\b(\d{4})-(\d{2})-(\d{2})\b", text)
    if iso_match:
        try:
            parsed = date(int(iso_match.group(1)), int(iso_match.group(2)), int(iso_match.group(3)))
        except ValueError:
            return False, "Invalid calendar date."
        if parsed < ref_today:
            return False, f"Date {parsed.isoformat()} is in the past."
        if parsed > ref_today + timedelta(days=180):
            return False, "Please choose a date within the next 6 months."
        return True, text

    if len(text) < 3:
        return False, "Please provide a clearer date/time preference."
    return True, text


class FieldMeta(BaseModel):
    """Tracks whether a qualification slot is unknown, known, or confirmed."""

    status: Literal["unknown", "known", "confirmed"] = "unknown"
    value: str | None = None


FieldStatus = FieldMeta


class ConversationTurn(BaseModel):
    """Bounded turn history entry stored inside ``CallState``."""

    role: Literal["caller", "agent"]
    text: str
    language: str = "te"
    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class BookingConfirmation(BaseModel):
    """Represents a backend-verified callback or site-visit booking/request."""

    booking_id: str
    scheduled_for: str
    status: str
    confirmed: bool = False
    pending_confirmation: bool = False


class LeadClassificationConfig(BaseModel):
    """Configurable weights/rules for HOT / WARM / COLD / UNQUALIFIED classification."""

    hot_max_timeline_months: int = 3
    warm_min_known_fields: int = 2


class CallState(BaseModel):
    """Per-call state isolated strictly to a single active call."""

    call_id: str
    caller_phone: str | None = None
    call_direction: Literal["inbound", "outbound"] = "inbound"
    preferred_language: Literal["hi", "te", "en", "mixed"] = "te"
    active_tts_language: str = "te-IN"

    # Existing customer / CRM identity
    customer_id: str | None = None
    is_existing_customer: bool = False

    # Intents & conversation stage
    current_intent: str = "greeting"
    secondary_intents: list[str] = Field(default_factory=list)
    detected_intents_history: list[str] = Field(default_factory=list)
    conversation_stage: Literal[
        "greeting",
        "discovery",
        "pitching",
        "qualification",
        "closing",
        "handoff",
        "ended",
    ] = "greeting"

    # Qualification slots
    name: str | None = None
    phone: str | None = None
    preferred_project: str | None = None
    property_type: str | None = None
    location: str | None = None
    budget: str | None = None
    budget_inr: int | None = None
    plot_size: str | None = None
    plot_size_sq_yards: int | None = None
    preferred_facing: str | None = None
    payment_preference: str | None = None
    financing_interest: bool | None = None
    purpose: Literal["investment", "personal_use", "both", "unknown"] | None = None
    purchase_timeline: str | None = None
    buying_timeline: str | None = None
    current_location: str | None = None
    decision_makers: str | None = None

    visit_interest: bool | None = None
    requested_visit_date: str | None = None
    requested_visit_time: str | None = None
    visitor_count: int | None = None
    pickup_requirement: bool | None = None
    callback_requested: bool = False
    callback_preference: str | None = None
    site_visit_preference: str | None = None

    field_statuses: dict[str, FieldMeta] = Field(
        default_factory=lambda: {k: FieldMeta() for k in ENTERPRISE_QUALIFICATION_FIELDS}
    )

    # Lead scoring & tracking
    lead_id: str | None = None
    lead_qualification_status: Literal["unqualified", "in_progress", "qualified", "existing", "opted_out"] = "unqualified"
    lead_temperature: Literal["hot", "warm", "cold", "unqualified", "unknown"] = "unknown"
    selected_property_id: str | None = None
    property_search_results: list[dict[str, Any]] = Field(default_factory=list)
    callback_booking: BookingConfirmation | None = None
    site_visit_booking: BookingConfirmation | None = None

    pending_questions: list[str] = Field(default_factory=list)
    completed_actions: list[str] = Field(default_factory=list)
    pitched_topics: list[str] = Field(default_factory=list)
    tool_actions: list[dict[str, Any]] = Field(default_factory=list)

    # Call lifecycle & control flags
    call_status: str = "active"
    disposition: str | None = None
    call_outcome: str | None = None
    end_reason: str | None = None
    call_summary_text: str | None = None
    unclear_count: int = 0
    silence_count: int = 0
    opt_out_requested: bool = False
    transfer_requested: bool = False
    sales_escalation_requested: bool = False
    escalation_reason: str | None = None
    end_call_requested: bool = False

    history: list[ConversationTurn] = Field(default_factory=list)
    max_history_turns: int = 12

    def model_post_init(self, __context: Any) -> None:
        if self.caller_phone:
            norm = normalize_indian_phone(self.caller_phone)
            if norm and not self.phone:
                self.phone = norm
                self.field_statuses["phone"] = FieldMeta(status="confirmed", value=norm)

    def set_field(
        self,
        name: str,
        value: str | int | bool | None,
        *,
        status: Literal["known", "confirmed"] = "known",
    ) -> None:
        """Update a qualification slot and its metadata without duplicating values."""
        if value is None:
            return
        str_val = str(value).strip()
        if not str_val:
            return

        if name == "phone":
            norm = normalize_indian_phone(str_val)
            if not norm:
                return
            self.phone = norm
            self.field_statuses[name] = FieldMeta(status=status, value=norm)
            return

        if name == "budget":
            parsed_inr = parse_budget_inr(str_val)
            if parsed_inr is not None:
                self.budget_inr = parsed_inr
            self.budget = str_val
            self.field_statuses[name] = FieldMeta(status=status, value=str_val)
            return

        if name == "plot_size":
            parsed_sq = parse_plot_size_sq_yards(str_val)
            if parsed_sq is not None:
                self.plot_size_sq_yards = parsed_sq
            self.plot_size = str_val
            self.field_statuses[name] = FieldMeta(status=status, value=str_val)
            return

        if name == "preferred_facing":
            norm_facing = normalize_facing(str_val) or str_val
            self.preferred_facing = norm_facing
            self.field_statuses[name] = FieldMeta(status=status, value=norm_facing)
            return

        if name in {"buying_timeline", "purchase_timeline"}:
            self.buying_timeline = str_val
            self.purchase_timeline = str_val
            self.field_statuses["buying_timeline"] = FieldMeta(status=status, value=str_val)
            self.field_statuses["purchase_timeline"] = FieldMeta(status=status, value=str_val)
            return

        if name == "visitor_count" and isinstance(value, (int, str)):
            try:
                cnt = int(value)
                if 1 <= cnt <= 20:
                    self.visitor_count = cnt
                    self.field_statuses[name] = FieldMeta(status=status, value=str(cnt))
            except ValueError:
                pass
            return

        if name in {"visit_interest", "pickup_requirement", "financing_interest"}:
            bval = value if isinstance(value, bool) else str_val.lower() in {"true", "yes", "1"}
            setattr(self, name, bval)
            self.field_statuses[name] = FieldMeta(status=status, value=str(bval).lower())
            return

        if hasattr(self, name):
            setattr(self, name, str_val)
            self.field_statuses[name] = FieldMeta(status=status, value=str_val)

    def add_intent(self, intent: str, *, primary: bool = True) -> None:
        if not intent:
            return
        if intent not in self.detected_intents_history:
            self.detected_intents_history.append(intent)
        if primary:
            if self.current_intent and self.current_intent not in ("greeting", intent):
                if self.current_intent not in self.secondary_intents:
                    self.secondary_intents.append(self.current_intent)
            self.current_intent = intent
        elif intent != self.current_intent and intent not in self.secondary_intents:
            self.secondary_intents.append(intent)

    def mark_action_completed(self, action: str) -> None:
        if action and action not in self.completed_actions:
            self.completed_actions.append(action)

    def record_tool_action(self, tool_name: str, ok: bool, summary: dict[str, Any] | None = None) -> None:
        self.tool_actions.append(
            {
                "tool_name": tool_name,
                "ok": ok,
                "summary": summary or {},
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
        )
        if ok:
            self.mark_action_completed(tool_name)

    def compute_lead_temperature(
        self, cfg: LeadClassificationConfig | None = None
    ) -> Literal["hot", "warm", "cold", "unqualified", "unknown"]:
        """Classify lead temperature strictly from confirmed/known conversation signals."""
        rules = cfg or LeadClassificationConfig()
        if self.opt_out_requested or self.disposition in ("not_interested", "wrong_number", "opted_out"):
            self.lead_temperature = "unqualified"
            return self.lead_temperature

        timeline_text = (self.buying_timeline or self.purchase_timeline or "").lower()
        immediate_timeline = any(
            k in timeline_text
            for k in (
                "immediate",
                "this month",
                "next month",
                "1 month",
                "2 month",
                "3 month",
                "within",
                "urgent",
                "soon",
                "ఈ నెల",
                "వచ్చే నెల",
                "तुरंत",
                "इस महीने",
            )
        )
        long_timeline = any(
            k in timeline_text for k in ("next year", "6 month", "1 year", "just checking", "later", "future")
        )

        # HOT: confirmed/requested site visit OR strong concrete requirements + active timeline
        if self.site_visit_booking is not None or self.visit_interest is True:
            self.lead_temperature = "hot"
            return self.lead_temperature

        if (self.budget or self.budget_inr) and (self.plot_size or self.preferred_project) and immediate_timeline:
            self.lead_temperature = "hot"
            return self.lead_temperature

        known_core = sum(
            1
            for val in (
                self.preferred_project,
                self.location,
                self.plot_size or self.plot_size_sq_yards,
                self.budget or self.budget_inr,
                self.purpose,
                self.preferred_facing,
                self.buying_timeline or self.purchase_timeline,
            )
            if val
        )

        # WARM: callback booked/requested, existing customer enquiry, or >= 2 concrete signals
        if (
            self.callback_requested
            or self.callback_booking is not None
            or known_core >= rules.warm_min_known_fields
            or self.sales_escalation_requested
            or self.transfer_requested
        ):
            self.lead_temperature = "warm"
            return self.lead_temperature

        if long_timeline:
            self.lead_temperature = "cold"
            return self.lead_temperature

        # Any product enquiry without disqualifiers starts as warm/cold depending on engagement
        if len(self.history) >= 2 and self.current_intent not in ("greeting", "unclear_or_noisy_audio", "not_interested"):
            self.lead_temperature = "cold" if long_timeline else "warm"
            return self.lead_temperature

        self.lead_temperature = "unknown"
        return self.lead_temperature

    def unknown_fields(self, *, candidates: tuple[str, ...] | None = None) -> list[str]:
        fields = candidates or QUALIFICATION_FIELDS
        out: list[str] = []
        for name in fields:
            meta = self.field_statuses.get(name)
            if meta is None or meta.status == "unknown":
                out.append(name)
        return out

    def append_turn(self, role: Literal["caller", "agent"], text: str, *, language: str | None = None) -> None:
        cleaned = (text or "").strip()
        if not cleaned:
            return
        self.history.append(
            ConversationTurn(
                role=role,
                text=cleaned,
                language=language or self.preferred_language,
            )
        )
        if len(self.history) > self.max_history_turns:
            self.history = self.history[-self.max_history_turns :]

    def build_structured_summary(self) -> dict[str, Any]:
        """Build final enterprise CRM-ready call summary payload."""
        temp = self.compute_lead_temperature()
        if self.site_visit_booking is not None:
            sv_status = (
                "confirmed"
                if self.site_visit_booking.confirmed and not self.site_visit_booking.pending_confirmation
                else self.site_visit_booking.status
            )
        elif self.visit_interest:
            sv_status = "requested_pending_details"
        else:
            sv_status = "not_requested"

        if self.callback_booking is not None:
            cb_status = self.callback_booking.status
        elif self.callback_requested:
            cb_status = "requested_pending"
        else:
            cb_status = "not_requested"

        outcome = self.call_outcome or self.disposition or self.call_status
        summary_parts = [
            f"Inbound call for {self.preferred_project or 'Vibhava / Swargaseema'}",
            f"intent={self.current_intent}",
            f"temp={temp}",
        ]
        if self.plot_size:
            summary_parts.append(f"size={self.plot_size}")
        if self.preferred_facing:
            summary_parts.append(f"facing={self.preferred_facing}")
        if self.budget:
            summary_parts.append(f"budget={self.budget}")
        if sv_status != "not_requested":
            summary_parts.append(f"site_visit={sv_status}")
        if cb_status != "not_requested":
            summary_parts.append(f"callback={cb_status}")
        if self.sales_escalation_requested or self.transfer_requested:
            summary_parts.append("escalated=true")

        summary_line = self.call_summary_text or ("; ".join(summary_parts) + ".")

        return {
            "call_id": self.call_id,
            "caller_phone": self.phone or self.caller_phone,
            "customer_name": self.name,
            "customer_id": self.customer_id,
            "is_existing_customer": self.is_existing_customer,
            "preferred_language": self.preferred_language,
            "call_direction": self.call_direction,
            "lead_id": self.lead_id,
            "primary_intent": self.current_intent,
            "secondary_intents": list(self.secondary_intents),
            "lead_temperature": temp,
            "conversation_stage": self.conversation_stage,
            "qualification": {
                "preferred_project": self.preferred_project,
                "property_type": self.property_type,
                "location": self.location,
                "plot_size": self.plot_size,
                "plot_size_sq_yards": self.plot_size_sq_yards,
                "preferred_facing": self.preferred_facing,
                "budget": self.budget,
                "budget_inr": self.budget_inr,
                "payment_preference": self.payment_preference,
                "financing_interest": self.financing_interest,
                "purpose": self.purpose,
                "buying_timeline": self.buying_timeline or self.purchase_timeline,
                "current_location": self.current_location,
                "decision_makers": self.decision_makers,
                "visit_interest": self.visit_interest,
                "requested_visit_date": self.requested_visit_date,
                "requested_visit_time": self.requested_visit_time,
                "visitor_count": self.visitor_count,
                "pickup_requirement": self.pickup_requirement,
            },
            "site_visit_status": sv_status,
            "callback_status": cb_status,
            "sales_escalation": {
                "requested": self.sales_escalation_requested or self.transfer_requested,
                "reason": self.escalation_reason,
            },
            "tool_actions": list(self.tool_actions),
            "completed_actions": list(self.completed_actions),
            "call_outcome": outcome,
            "summary": summary_line,
        }
