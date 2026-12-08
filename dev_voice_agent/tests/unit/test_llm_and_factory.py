"""Mocked unit tests for SarvamLLMProvider, GeminiLLMProvider, and ProviderFactory."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from types import SimpleNamespace

import httpx
import pytest

from app.config import Settings
from app.providers.base import ToolCallRequest
from app.providers.crm_api import CRMAPIProvider
from app.providers.factory import build_provider_registry
from app.providers.gemini_llm import GeminiLLMProvider
from app.providers.sarvam_llm import SarvamLLMProvider
from app.providers.sarvam_stt import SarvamSTTProvider
from app.providers.sarvam_tts import SarvamTTSProvider
from app.providers.vobiz_telephony import VobizTelephonyProvider


def _dev_settings(**overrides) -> Settings:
    defaults = {
        "SARVAM_API_KEY": "mock_sarvam_key",
        "SARVAM_LLM_MODEL": "sarvam-105b",
        "GEMINI_API_KEY": "mock_gemini_key",
        "GEMINI_MODEL": "gemini-2.5-flash",
        "VOBIZ_AUTH_ID": "MA_TEST",
        "VOBIZ_AUTH_TOKEN": "mock_vobiz_token",
    }
    defaults.update(overrides)
    return Settings(_env_file=None, **defaults)


async def test_sarvam_llm_generate_stream_and_tools() -> None:
    seen_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        assert request.headers["api-subscription-key"] == "mock_sarvam_key"
        body = json.loads(request.content.decode())
        # Verify developer role is converted to user for Sarvam compatibility
        assert all(m["role"] != "developer" for m in body["messages"])

        if body.get("stream"):
            sse = (
                'data: {"choices":[{"delta":{"content":"नमस्कार "}}]}\n\n'
                'data: {"choices":[{"delta":{"content":"जी!"},"finish_reason":"stop"}],"usage":{"prompt_tokens":12,"completion_tokens":4,"total_tokens":16}}\n\n'
                "data: [DONE]\n\n"
            )
            return httpx.Response(200, content=sse.encode(), headers={"Content-Type": "text/event-stream"})

        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "tool_calls",
                        "message": {
                            "content": "",
                            "tool_calls": [
                                {
                                    "id": "call_1",
                                    "function": {"name": "search_properties", "arguments": '{"location":"Shadnagar"}'},
                                }
                            ],
                        },
                    }
                ],
                "usage": {"prompt_tokens":40, "completion_tokens":15, "total_tokens":55},
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        llm = SarvamLLMProvider(_dev_settings(), http_client=client)
        resp = await llm.generate_response(
            [{"role": "developer", "content": "Be polite"}, {"role": "user", "content": "Shadnagar plots?"}]
        )
        assert resp.usage.input_tokens == 40
        assert resp.usage.output_tokens == 15
        assert resp.tool_calls[0].name == "search_properties"

        tool_out = await llm.execute_tool_calls(
            resp.tool_calls,
            {"search_properties": lambda args: _async_val({"found": 2, **args})},
        )
        assert tool_out[0].ok is True
        assert tool_out[0].result["found"] == 2

        chunks = [c async for c in llm.generate_stream([{"role": "user", "content": "hi"}])]
        assert "".join(c.delta_text for c in chunks) == "नमस्कार जी!"
        assert any(c.usage and c.usage.total_tokens == 16 for c in chunks)

    assert all("/v2/chat/completions" in u for u in seen_urls)


def test_sarvam_llm_v1_routing_for_conversations_model() -> None:
    llm = SarvamLLMProvider(_dev_settings(SARVAM_LLM_MODEL="sarvam-105b-conversations"))
    assert llm._base_url == "https://api.sarvam.ai/v1"


async def test_gemini_llm_generate_stream_and_tools() -> None:
    class FakeModels:
        async def generate_content(self, *, model, contents, config):
            assert model == "gemini-2.5-flash"
            return SimpleNamespace(
                text="",
                function_calls=[SimpleNamespace(id="g_1", name="create_lead", args={"name": "Suresh"})],
                usage_metadata=SimpleNamespace(prompt_token_count=30, candidates_token_count=12, total_token_count=42),
            )

        async def generate_content_stream(self, *, model, contents, config):
            async def _gen() -> AsyncIterator[SimpleNamespace]:
                yield SimpleNamespace(text="जरूर ", function_calls=[], usage_metadata=None)
                yield SimpleNamespace(
                    text="बताइए।",
                    function_calls=[],
                    usage_metadata=SimpleNamespace(prompt_token_count=20, candidates_token_count=6, total_token_count=26),
                )

            return _gen()

    fake_client = SimpleNamespace(aio=SimpleNamespace(models=FakeModels()))
    llm = GeminiLLMProvider(_dev_settings(), genai_client=fake_client)

    resp = await llm.generate_response(
        [{"role": "system", "content": "You are Ananya"}, {"role": "user", "content": "Mera naam Suresh hai"}]
    )
    assert resp.usage.input_tokens == 30
    assert resp.tool_calls[0].name == "create_lead"

    results = await llm.execute_tool_calls(
        [ToolCallRequest(id="g_1", name="missing_tool", arguments={})],
        {},
    )
    assert results[0].ok is False

    stream_chunks = [c async for c in llm.generate_stream([{"role": "user", "content": "hello"}])]
    assert "".join(c.delta_text for c in stream_chunks) == "जरूर बताइए।"
    assert stream_chunks[-1].is_final is True
    assert stream_chunks[-1].usage and stream_chunks[-1].usage.total_tokens == 26


def test_provider_factory_selection_and_pipecat_services() -> None:
    from pipecat.services.google.llm import GoogleLLMService
    from pipecat.services.sarvam.llm import SarvamLLMService

    sarvam_reg = build_provider_registry(_dev_settings(LLM_PROVIDER="sarvam"))
    assert isinstance(sarvam_reg.stt, SarvamSTTProvider)
    assert isinstance(sarvam_reg.tts, SarvamTTSProvider)
    assert isinstance(sarvam_reg.llm, SarvamLLMProvider)
    assert isinstance(sarvam_reg.telephony, VobizTelephonyProvider)
    assert isinstance(sarvam_reg.crm, CRMAPIProvider)
    assert isinstance(sarvam_reg.llm.build_pipecat_service(system_instruction="test"), SarvamLLMService)

    gemini_reg = build_provider_registry(_dev_settings(LLM_PROVIDER="gemini"))
    assert isinstance(gemini_reg.llm, GeminiLLMProvider)
    assert isinstance(gemini_reg.llm.build_pipecat_service(system_instruction="test"), GoogleLLMService)


async def _async_val(v: dict) -> dict:
    return v
