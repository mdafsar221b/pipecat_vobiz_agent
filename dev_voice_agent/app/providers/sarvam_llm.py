"""Text-only Sarvam LLM provider adapter implementing LLMProvider."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

import httpx
from loguru import logger

from app.compat import ensure_pipecat_windows_compat
from app.config import Settings
from app.providers.base import (
    LLMProvider,
    LLMResponse,
    LLMStreamChunk,
    TokenUsage,
    ToolCallRequest,
    ToolCallResult,
    ToolHandler,
)

# Verified against pipecat.services.sarvam.llm.SarvamLLMService._SUPPORTED_MODELS (pipecat-ai 1.17.0)
SARVAM_SUPPORTED_MODELS = frozenset(
    {"deepseekv4.1-flash", "gemma4", "glm5.3", "sarvam-105b", "sarvam-105b-conversations"}
)
SARVAM_V1_MODELS = frozenset({"sarvam-105b-conversations"})


def _normalize_messages_for_sarvam(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Convert unsupported 'developer' role to 'user', matching SarvamLLMService."""
    normalized: list[dict[str, Any]] = []
    for msg in messages:
        role = msg.get("role", "user")
        if role == "developer":
            normalized.append({**msg, "role": "user"})
        else:
            normalized.append(dict(msg))
    return normalized


def _parse_tool_calls(raw_calls: list[dict[str, Any]] | None) -> list[ToolCallRequest]:
    parsed: list[ToolCallRequest] = []
    for item in raw_calls or []:
        fn = item.get("function") or {}
        raw_args = fn.get("arguments") or "{}"
        if isinstance(raw_args, str):
            try:
                args = json.loads(raw_args) if raw_args.strip() else {}
            except json.JSONDecodeError:
                args = {"_raw": raw_args}
        elif isinstance(raw_args, dict):
            args = raw_args
        else:
            args = {}
        parsed.append(
            ToolCallRequest(
                id=str(item.get("id") or f"call_{len(parsed)}"),
                name=str(fn.get("name") or ""),
                arguments=args,
            )
        )
    return parsed


class SarvamLLMProvider(LLMProvider):
    """Text-only Sarvam LLM adapter using OpenAI-compatible ``/v2`` (or ``/v1``) endpoints."""

    BASE_HOST = "https://api.sarvam.ai"

    def __init__(
        self,
        settings: Settings,
        *,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._settings = settings
        self._api_key = settings.SARVAM_API_KEY.get_secret_value()
        self._model = settings.SARVAM_LLM_MODEL.strip()
        if self._model not in SARVAM_SUPPORTED_MODELS:
            allowed = ", ".join(sorted(SARVAM_SUPPORTED_MODELS))
            raise ValueError(f"Unsupported Sarvam LLM model '{self._model}'. Allowed: {allowed}.")
        api_ver = "v1" if self._model in SARVAM_V1_MODELS else "v2"
        self._base_url = f"{self.BASE_HOST}/{api_ver}"
        self._external_client = http_client

    def _headers(self) -> dict[str, str]:
        return {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self._api_key}",
            "api-subscription-key": self._api_key,
        }

    def _get_client(self) -> tuple[httpx.AsyncClient, bool]:
        if self._external_client is not None:
            return self._external_client, False
        return httpx.AsyncClient(timeout=25.0), True

    async def generate_response(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        temperature: float = 0.3,
        max_tokens: int = 256,
    ) -> LLMResponse:
        body: dict[str, Any] = {
            "model": self._model,
            "messages": _normalize_messages_for_sarvam(messages),
            "temperature": temperature,
            "max_tokens": max_tokens,
            "stream": False,
        }
        if tools:
            body["tools"] = tools

        client, owns_client = self._get_client()
        try:
            resp = await client.post(
                f"{self._base_url}/chat/completions",
                json=body,
                headers=self._headers(),
            )
            resp.raise_for_status()
            data = resp.json()
            choice = (data.get("choices") or [{}])[0]
            message = choice.get("message") or {}
            usage_raw = data.get("usage") or {}
            in_tok = int(usage_raw.get("prompt_tokens") or 0)
            out_tok = int(usage_raw.get("completion_tokens") or 0)
            return LLMResponse(
                content=str(message.get("content") or ""),
                tool_calls=_parse_tool_calls(message.get("tool_calls")),
                finish_reason=str(choice.get("finish_reason") or "stop"),
                usage=TokenUsage(
                    input_tokens=in_tok,
                    output_tokens=out_tok,
                    total_tokens=int(usage_raw.get("total_tokens") or (in_tok + out_tok)),
                ),
                model=self._model,
            )
        finally:
            if owns_client:
                await client.aclose()

    async def generate_stream(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        temperature: float = 0.3,
        max_tokens: int = 256,
    ) -> AsyncIterator[LLMStreamChunk]:
        body: dict[str, Any] = {
            "model": self._model,
            "messages": _normalize_messages_for_sarvam(messages),
            "temperature": temperature,
            "max_tokens": max_tokens,
            "stream": True,
        }
        if tools:
            body["tools"] = tools

        client, owns_client = self._get_client()
        try:
            async with client.stream(
                "POST",
                f"{self._base_url}/chat/completions",
                json=body,
                headers=self._headers(),
            ) as resp:
                resp.raise_for_status()
                async for line in resp.aiter_lines():
                    if not line or not line.startswith("data:"):
                        continue
                    data_str = line[5:].strip()
                    if data_str == "[DONE]":
                        yield LLMStreamChunk(delta_text="", is_final=True)
                        break
                    chunk_json = json.loads(data_str)
                    choice = (chunk_json.get("choices") or [{}])[0]
                    delta = choice.get("delta") or {}
                    text_delta = str(delta.get("content") or "")
                    usage_raw = chunk_json.get("usage")
                    usage_obj = None
                    if isinstance(usage_raw, dict):
                        in_t = int(usage_raw.get("prompt_tokens") or 0)
                        out_t = int(usage_raw.get("completion_tokens") or 0)
                        usage_obj = TokenUsage(
                            input_tokens=in_t,
                            output_tokens=out_t,
                            total_tokens=int(usage_raw.get("total_tokens") or (in_t + out_t)),
                        )
                    yield LLMStreamChunk(
                        delta_text=text_delta,
                        tool_calls=_parse_tool_calls(delta.get("tool_calls")),
                        is_final=bool(choice.get("finish_reason")),
                        usage=usage_obj,
                    )
        finally:
            if owns_client:
                await client.aclose()

    async def execute_tool_calls(
        self,
        tool_calls: list[ToolCallRequest],
        handlers: dict[str, ToolHandler],
    ) -> list[ToolCallResult]:
        results: list[ToolCallResult] = []
        for tc in tool_calls:
            handler = handlers.get(tc.name)
            if handler is None:
                results.append(
                    ToolCallResult(
                        tool_call_id=tc.id,
                        name=tc.name,
                        ok=False,
                        error=f"Tool '{tc.name}' is not registered.",
                    )
                )
                continue
            try:
                out = await handler(tc.arguments)
                results.append(ToolCallResult(tool_call_id=tc.id, name=tc.name, ok=True, result=out))
            except Exception as exc:
                logger.warning(f"Tool '{tc.name}' failed: {exc}")
                results.append(
                    ToolCallResult(tool_call_id=tc.id, name=tc.name, ok=False, error=str(exc))
                )
        return results

    def build_pipecat_service(self, *, system_instruction: str | None = None) -> Any:
        """Build Pipecat 1.17.0 ``SarvamLLMService``."""
        ensure_pipecat_windows_compat()
        from pipecat.services.sarvam.llm import SarvamLLMService

        settings_obj = SarvamLLMService.Settings(
            model=self._model,
            system_instruction=system_instruction,
        )
        return SarvamLLMService(
            api_key=self._api_key,
            base_url=self._base_url,
            settings=settings_obj,
        )
