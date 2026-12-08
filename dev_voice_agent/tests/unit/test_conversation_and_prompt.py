"""Unit tests for Ananya system prompt, CallState validators, and ConversationManager."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

from app.conversation.manager import ConversationManager
from app.conversation.state import (
    CallState,
    normalize_indian_phone,
    parse_budget_inr,
    parse_plot_size_sq_yards,
    validate_date_preference,
)
from app.prompts.ananya_prompt import load_ananya_prompt_config, render_ananya_prompt


def test_ananya_prompt_greeting_uses_namaste_and_guardrails() -> None:
    cfg = load_ananya_prompt_config()
    hi_greeting = cfg.get_greeting("hi")
    assert "नमस्ते" in hi_greeting
    assert "नमस्कार" not in hi_greeting
    assert "నమస్తే" in cfg.get_greeting("te")
    assert "Hello" in cfg.get_greeting("en")

    rendered = render_ananya_prompt(
        call_direction="inbound",
        now_ist=datetime(2026, 12, 3, 15, 30, tzinfo=timezone(timedelta(hours=5, minutes=30))),
    )
    assert "नमस्ते" in rendered
    assert "NEVER invent" in rendered
    assert "OTPs" in rendered
    assert "Thursday, 03 December 2026" in rendered


def test_validators_phone_budget_size_and_dates() -> None:
    assert normalize_indian_phone("9876543210") == "+919876543210"
    assert normalize_indian_phone("09876543210") == "+919876543210"
    assert normalize_indian_phone("+91 98765-43210") == "+919876543210"
    assert normalize_indian_phone("12345") is None

    assert parse_budget_inr("25 lakhs") == 2_500_000
    assert parse_budget_inr("1.5 crore") == 15_000_000
    assert parse_budget_inr("500") is None

    assert parse_plot_size_sq_yards("200 sq yards") == 200
    assert parse_plot_size_sq_yards("1800 sqft") == 200
    assert parse_plot_size_sq_yards("5") is None

    ok_future, _ = validate_date_preference("2026-12-10", today_ist=date(2026, 12, 3))
    assert ok_future is True
    ok_past, msg_past = validate_date_preference("2026-12-01", today_ist=date(2026, 12, 3))
    assert ok_past is False
    assert "past" in msg_past.lower()


def test_multilingual_detection_and_continuity() -> None:
    mgr = ConversationManager(CallState(call_id="c-lang", caller_phone="+919876543210"))

    d_hi = mgr.ingest_caller_utterance("मुझे शादनगर में प्लॉट देखना है")
    assert d_hi.detected_language == "hi"
    assert d_hi.tts_language == "hi-IN"

    d_te = mgr.ingest_caller_utterance("షాద్‌నగర్ లో ఓపెన్ ప్లాట్స్ వివరాలు చెప్పండి")
    assert d_te.detected_language == "te"
    assert d_te.tts_language == "te-IN"
    assert d_te.answer_directly is True

    d_mix = mgr.ingest_caller_utterance("Please share Shadnagar plot price details bataiye")
    assert d_mix.detected_language == "mixed"
    assert d_mix.tts_language == "hi-IN"

    d_en = mgr.ingest_caller_utterance("Could you schedule a site visit this Sunday please?")
    assert d_en.detected_language == "en"
    assert d_en.tts_language == "en-IN"

    # Short ambiguous reply preserves current language
    d_short = mgr.ingest_caller_utterance("ok")
    assert d_short.detected_language == "en"


def test_batao_direct_answer_and_no_repeated_questions() -> None:
    state = CallState(call_id="c-batao", caller_phone="+919876543210")
    mgr = ConversationManager(state)

    d1 = mgr.ingest_caller_utterance("Shadnagar mein open plot chahiye, budget 25 lakhs hai, 200 sq yards")
    assert "location" in d1.updated_fields
    assert "property_type" in d1.updated_fields
    assert "budget" in d1.updated_fields
    assert "plot_size" in d1.updated_fields

    # Already-provided slots must NOT be returned by next_question_hint
    next_q = mgr.next_question_hint()
    assert next_q not in ("location", "property_type", "budget", "plot_size", "phone")

    # Caller says "बताओ" -> answer_directly=True and directive instructs LLM not to re-ask permission
    d2 = mgr.ingest_caller_utterance("बताओ")
    assert d2.action == "answer_directly"
    assert d2.answer_directly is True

    prompt = render_ananya_prompt()
    msgs = mgr.build_llm_messages(prompt, directive=d2)
    assert "DIRECT REQUEST" in msgs[0]["content"]
    assert "25 lakhs" in msgs[0]["content"]

    # Caller correction updates slot cleanly
    mgr.ingest_caller_utterance("Actually budget 35 lakhs kar dijiye")
    assert state.budget_inr == 3_500_000


def test_bounded_history_silence_unclear_optout_and_handoff() -> None:
    state = CallState(call_id="c-ctrl", max_history_turns=4)
    mgr = ConversationManager(state)

    for i in range(6):
        mgr.ingest_caller_utterance(f"Turn {i} plot enquiry")
    assert len(state.history) == 4

    # Unclear speech -> clarify, then offer callback
    u1 = mgr.ingest_caller_utterance("...")
    assert u1.action == "clarify"
    u2 = mgr.ingest_caller_utterance("???")
    assert u2.action == "offer_callback_on_unclear"

    # Silence progression
    s1 = mgr.handle_silence()
    s2 = mgr.handle_silence()
    assert s1.action == "silence_checkin"
    assert s2.action == "silence_goodbye"

    # Handoff request
    h = mgr.ingest_caller_utterance("Can I speak to a human sales executive?")
    assert h.action == "transfer_to_agent"
    assert state.transfer_requested is True

    # Opt-out request
    o = mgr.ingest_caller_utterance("Please stop calling me")
    assert o.action == "opt_out"
    assert state.opt_out_requested is True
    assert state.call_status == "opted_out"
