"""Enterprise tests for Vibhava prompt modules, multi-intent engine, CRM honesty, rate limits, and summaries."""

from __future__ import annotations

from app.config import Settings
from app.conversation.manager import ConversationManager
from app.conversation.state import CallState
from app.db.repository import InMemoryCallRepository
from app.prompts.ananya_prompt import (
    MODULAR_FILES,
    load_ananya_prompt_config,
    render_ananya_prompt,
)
from app.prompts.vibhava_kb import get_vibhava_topic_snippet
from app.providers.local_knowledge_crm import LocalKnowledgeCRMProvider
from app.security import SlidingWindowRateLimiter
from app.services.events import CallEvent, CallEventManager, wire_repository_handlers
from app.tools.crm_tools import CRMToolkit


def _settings() -> Settings:
    return Settings(_env_file=None, CRM_PROVIDER="local", CRM_TIMEOUT_SEC=2.0)


def test_modular_vibhava_prompt_and_knowledge_completeness() -> None:
    cfg = load_ananya_prompt_config()
    for mod in MODULAR_FILES:
        assert mod in cfg.modules

    te_opening = cfg.get_mandatory_opening("te")
    hi_opening = cfg.get_mandatory_opening("hi")
    en_opening = cfg.get_mandatory_opening("en")
    assert "విభవ" in te_opening and "నమస్తే అండి!" in te_opening
    assert "विभवा" in hi_opening and "नमस्ते जी!" in hi_opening
    assert "Vibhava" in en_opening

    rendered = render_ananya_prompt(call_direction="inbound")
    for required_fact in (
        "Breathing Is My Birth Right",
        "81 acres",
        "999 plots",
        "Selayerlu",
        "166.66",
        "500",
        "Regional Ring Road (RRR)",
        "NH-44",
        "Microsoft Data Center",
        "2017",
        "2,000+",
        "Mission Bhagiradha",
        "MUDA",
        "ICICI Bank",
        "750+",
        "50,000",
        "4,900",
        "4,400",
        "470 SFT",
        "445 sq yards",
        "800 SFT",
        "Toto",
        "Jaquar",
        "Polycab",
        "Ameya",
        "42 Lakhs",
    ):
        assert required_fact in rendered

    assert "Breathing Is My Birth Right" in get_vibhava_topic_snippet("vibhava_concept_enquiry")
    assert "445 sq yards" in get_vibhava_topic_snippet("thota_bangla_enquiry")
    assert "ICICI Bank" in get_vibhava_topic_snippet("loan_financing_enquiry")


def test_multi_intent_extraction_lead_scoring_and_language_stability() -> None:
    state = CallState(call_id="call-vibhava-1", caller_phone="+919876543210")
    mgr = ConversationManager(state)

    # Spurious non-target Indic noise must not flip language away from caller language
    noisy = mgr.ingest_caller_utterance("ଆଉ?")
    assert noisy.detected_language == "te"
    assert noisy.tts_language == "te-IN"

    # Explicit / natural Hindi switch updates both preferred_language and live TTS code
    d_hi = mgr.ingest_caller_utterance("Hindi mein batao, Vibhava kahan hai?")
    assert d_hi.detected_language == "hi"
    assert d_hi.tts_language == "hi-IN"

    # Explicit / natural English switch updates to en-IN
    d_en = mgr.ingest_caller_utterance("Please speak in English, what are the plot sizes?")
    assert d_en.detected_language == "en"
    assert d_en.tts_language == "en-IN"

    # Multi-intent Telugu/English utterance switches back cleanly to te-IN
    d = mgr.ingest_caller_utterance(
        "My name is Kiran, Vibhava lo 250 sq yards East facing open plot price entha, loan untunda, site visit Sunday kavali"
    )
    assert d.tts_language == "te-IN"
    assert "site_visit_request" in ({d.primary_intent} | set(d.secondary_intents))
    assert "price_enquiry" in ({d.primary_intent} | set(d.secondary_intents))
    assert "loan_financing_enquiry" in ({d.primary_intent} | set(d.secondary_intents))
    assert state.name == "Kiran"
    assert state.preferred_project == "Vibhava"
    assert state.plot_size_sq_yards == 250
    assert state.preferred_facing == "East"
    assert state.financing_interest is True
    assert state.visit_interest is True
    assert state.compute_lead_temperature() == "hot"

    summary = state.build_structured_summary()
    assert summary["lead_temperature"] == "hot"
    assert summary["qualification"]["preferred_facing"] == "East"
    assert summary["site_visit_status"] == "requested_pending_details"

    live_block = mgr.format_live_state_block()
    assert "CURRENT CALL STATE" in live_block
    assert "East" in live_block


def test_complaint_escalation_and_unqualified_classification() -> None:
    s1 = CallState(call_id="c-comp", caller_phone="+919876543210")
    m1 = ConversationManager(s1)
    d1 = m1.ingest_caller_utterance("I have a complaint about registration delay, please escalate")
    assert d1.action == "escalate_complaint"
    assert s1.sales_escalation_requested is True

    s2 = CallState(call_id="c-opt", caller_phone="+919876543210")
    m2 = ConversationManager(s2)
    d2 = m2.ingest_caller_utterance("Please stop calling me")
    assert d2.action == "opt_out"
    assert s2.compute_lead_temperature() == "unqualified"


async def test_local_crm_honesty_existing_lead_lookup_and_escalations() -> None:
    crm = LocalKnowledgeCRMProvider()
    state = CallState(call_id="call-crm-ent", caller_phone="+919876543210", name="Suresh")
    toolkit = CRMToolkit(settings=_settings(), state=state, crm_provider=crm)

    # Search projects returns verified Vibhava & Thota Bangla entries
    proj_res = await toolkit.search_projects({"project_name": "Vibhava"})
    assert proj_res["ok"] is True
    assert any("Vibhava" in p["project_name"] for p in proj_res["properties"])

    # Live unit-level plot search NEVER fabricates plot numbers in local mode
    plot_res = await toolkit.search_available_plots({"plot_size": "250 sq yards", "facing": "East"})
    assert plot_res["ok"] is False
    assert plot_res["live_inventory_verified"] is False
    assert plot_res["plots"] == []

    # Create lead then find existing lead by phone
    c_res = await toolkit.create_lead({"preferred_project": "Vibhava", "plot_size": "200 sq yards"})
    assert c_res["ok"] is True
    found_res = await toolkit.find_existing_lead({"phone": "+919876543210"})
    assert found_res["found"] is True
    assert found_res["lead_id"] == c_res["lead_id"]

    # Site visit check + submission explicitly keeps pending_confirmation=True
    avail = await toolkit.check_site_visit_availability({"preferred_date": "2026-12-20"})
    assert avail["available"] is False
    assert avail["status"] == "pending_confirmation"

    sv = await toolkit.schedule_site_visit(
        {"preferred_date": "2026-12-20", "preferred_time": "10:30 AM", "visitor_count": 3, "pickup_required": True}
    )
    assert sv["ok"] is True
    assert sv["pending_confirmation"] is True
    assert sv["status"] == "pending_confirmation"

    # Sales escalation tool
    esc = await toolkit.create_sales_escalation({"reason": "Caller requested custom corner plot discount approval", "priority": "high"})
    assert esc["ok"] is True
    assert esc["escalation_id"].startswith("DEV-ESC-")


async def test_rate_limiter_and_call_summary_persistence() -> None:
    limiter = SlidingWindowRateLimiter(max_requests=2, window_seconds=60.0)
    assert limiter.check("127.0.0.1") is True
    assert limiter.check("127.0.0.1") is True
    assert limiter.check("127.0.0.1") is False

    repo = InMemoryCallRepository()
    ev_mgr = CallEventManager()
    wire_repository_handlers(ev_mgr, repo)
    await ev_mgr.start()

    state = CallState(call_id="call-sum-1", caller_phone="+919876543210", preferred_language="te")
    state.set_field("preferred_project", "Vibhava")
    state.set_field("plot_size", "250 sq yards")
    summary = state.build_structured_summary()

    ev_mgr.enqueue(CallEvent(event_id="s1", event_type="call_start", call_id="call-sum-1", payload={"direction": "inbound"}))
    ev_mgr.enqueue(
        CallEvent(
            event_id="e1",
            event_type="call_end",
            call_id="call-sum-1",
            payload={
                "status": "completed",
                "disposition": "interested",
                "preferred_language": "te",
                "duration_seconds": 42.5,
                "call_summary": summary,
            },
        )
    )
    await ev_mgr.stop()

    rec = await repo.get_call("call-sum-1")
    assert rec is not None
    assert rec.preferred_language == "te"
    assert rec.metadata["lead_temperature"] == summary["lead_temperature"]
    assert rec.metadata["call_summary"]["qualification"]["plot_size"] == "250 sq yards"


async def test_tts_sanitizer_drops_punctuation_and_routes_languages() -> None:
    from pipecat.frames.frames import LLMTextFrame, TTSUpdateSettingsFrame
    from pipecat.processors.frame_processor import FrameDirection
    from pipecat.transcriptions.language import Language
    from app.pipeline.voice_pipeline import _TTSTextSanitizerAndLanguageRouter

    cfg = Settings(
        _env_file=None,
        SARVAM_TTS_SPEAKER="aparna_hi_customer",
        SARVAM_TTS_SPEAKER_HI="aparna_hi_customer",
        SARVAM_TTS_SPEAKER_TE="kavitha_te_conversation",
        SARVAM_TTS_SPEAKER_EN="simran_en_customer",
    )
    router = _TTSTextSanitizerAndLanguageRouter(cfg, initial_language="te-IN")
    pushed: list[object] = []

    async def _capture(frame: object, direction: FrameDirection = FrameDirection.DOWNSTREAM) -> None:
        pushed.append(frame)

    router.push_frame = _capture  # type: ignore[method-assign]

    # Standalone punctuation must be dropped cleanly
    await router.process_frame(LLMTextFrame("."), FrameDirection.DOWNSTREAM)
    await router.process_frame(LLMTextFrame("**"), FrameDirection.DOWNSTREAM)
    assert pushed == []

    # Pure English triggers synchronous TTS language switch to EN_IN BEFORE text frame
    await router.process_frame(LLMTextFrame("**Welcome** to Vibhava."), FrameDirection.DOWNSTREAM)
    assert isinstance(pushed[0], TTSUpdateSettingsFrame)
    assert pushed[0].settings["language"] == Language.EN_IN
    assert pushed[0].settings["voice"] == "simran_en_customer"
    assert isinstance(pushed[1], LLMTextFrame)
    assert pushed[1].text == "Welcome to Vibhava."

    # Devanagari triggers HI_IN switch before text frame
    await router.process_frame(LLMTextFrame("विभवा में आपका स्वागत है।"), FrameDirection.DOWNSTREAM)
    assert isinstance(pushed[2], TTSUpdateSettingsFrame)
    assert pushed[2].settings["language"] == Language.HI_IN
    assert pushed[2].settings["voice"] == "aparna_hi_customer"
    assert isinstance(pushed[3], LLMTextFrame)

    # Telugu switches right back to TE_IN
    await router.process_frame(LLMTextFrame("విభవ వెంచర్ వివరాలు"), FrameDirection.DOWNSTREAM)
    assert isinstance(pushed[4], TTSUpdateSettingsFrame)
    assert pushed[4].settings["language"] == Language.TE_IN
    assert pushed[4].settings["voice"] == "kavitha_te_conversation"
    assert isinstance(pushed[5], LLMTextFrame)
