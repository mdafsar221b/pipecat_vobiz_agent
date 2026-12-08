"""Text-only Google Gemini LLM provider adapter implementing LLMProvider."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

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


def _split_system_and_contents(messages: list[dict[str, Any]]) -> tuple[str | None, list[dict[str, Any]]]:
    """Separate system/developer instructions from conversational turns."""
    system_parts: list[str] = []
    contents: list[dict[str, Any]] = []
    for msg in messages:
        role = str(msg.get("role") or "user").lower()
        text = str(msg.get("content") or "")
        if role in ("system", "developer"):
            if text.strip():
                system_parts.append(text.strip())
        else:
            gemini_role = "model" if role == "assistant" else "user"
            contents.append({"role": gemini_role, "parts": [{"text": text}]})
    system_instruction = "\n\n".join(system_parts) if system_parts else None
    return system_instruction, contents


def _extract_gemini_usage(response: Any) -> TokenUsage:
    meta = getattr(response, "usage_metadata", None)
    if meta is None:
        return TokenUsage()
    in_tok = int(getattr(meta, "prompt_token_count", 0) or 0)
    out_tok = int(getattr(meta, "candidates_token_count", 0) or 0)
    total_tok = int(getattr(meta, "total_token_count", 0) or (in_tok + out_tok))
    return TokenUsage(input_tokens=in_tok, output_tokens=out_tok, total_tokens=total_tok)


def _extract_gemini_tool_calls(response: Any) -> list[ToolCallRequest]:
    calls: list[ToolCallRequest] = []
    fn_calls = getattr(response, "function_calls", None) or []
    for idx, fc in enumerate(fn_calls):
        name = str(getattr(fc, "name", "") or "")
        args = getattr(fc, "args", None) or {}
        if not isinstance(args, dict):
            args = dict(args)
        fc_id = str(getattr(fc, "id", None) or f"gemini_tc_{idx}")
        if name:
            calls.append(ToolCallRequest(id=fc_id, name=name, arguments=args))
    return calls


class GeminiLLMProvider(LLMProvider):
    """Text-only Gemini LLM adapter using ``google-genai`` and Pipecat ``GoogleLLMService``."""

    def __init__(
        self,
        settings: Settings,
        *,
        genai_client: Any | None = None,
    ) -> None:
        self._settings = settings
        self._api_key = settings.GEMINI_API_KEY.get_secret_value()
        self._model = settings.GEMINI_MODEL.strip()
        if "live" in self._model.lower():
            raise ValueError(f"GeminiLLMProvider requires a text-only model, got '{self._model}'.")
        self._client = genai_client

    def _get_client(self) -> Any:
        if self._client is None:
            from google import genai

            self._client = genai.Client(api_key=self._api_key)
        return self._client

    def _build_config(
        self,
        *,
        system_instruction: str | None,
        tools: list[dict[str, Any]] | None,
        temperature: float,
        max_tokens: int,
    ) -> Any:
        from google.genai import types

        kwargs: dict[str, Any] = {
            "temperature": temperature,
            "max_output_tokens": max_tokens,
        }
        if system_instruction:
            kwargs["system_instruction"] = system_instruction
        if tools:
            kwargs["tools"] = tools
        return types.GenerateContentConfig(**kwargs)

    async def generate_response(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        temperature: float = 0.3,
        max_tokens: int = 256,
    ) -> LLMResponse:
        system_instruction, contents = _split_system_and_contents(messages)
        config = self._build_config(
            system_instruction=system_instruction,
            tools=tools,
            temperature=temperature,
            max_tokens=max_tokens,
        )
        client = self._get_client()
        response = await client.aio.models.generate_content(
            model=self._model,
            contents=contents,
            config=config,
        )
        return LLMResponse(
            content=str(getattr(response, "text", None) or ""),
            tool_calls=_extract_gemini_tool_calls(response),
            finish_reason="stop",
            usage=_extract_gemini_usage(response),
            model=self._model,
        )

    async def generate_stream(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        temperature: float = 0.3,
        max_tokens: int = 256,
    ) -> AsyncIterator[LLMStreamChunk]:
        system_instruction, contents = _split_system_and_contents(messages)
        config = self._build_config(
            system_instruction=system_instruction,
            tools=tools,
            temperature=temperature,
            max_tokens=max_tokens,
        )
        client = self._get_client()
        stream = await client.aio.models.generate_content_stream(
            model=self._model,
            contents=contents,
            config=config,
        )
        last_usage: TokenUsage | None = None
        async for chunk in stream:
            delta = str(getattr(chunk, "text", None) or "")
            tool_calls = _extract_gemini_tool_calls(chunk)
            if getattr(chunk, "usage_metadata", None) is not None:
                last_usage = _extract_gemini_usage(chunk)
            if delta or tool_calls:
                yield LLMStreamChunk(
                    delta_text=delta,
                    tool_calls=tool_calls,
                    is_final=False,
                    usage=None,
                )
        yield LLMStreamChunk(delta_text="", is_final=True, usage=last_usage)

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
                logger.warning(f"Gemini tool '{tc.name}' failed: {exc}")
                results.append(
                    ToolCallResult(tool_call_id=tc.id, name=tc.name, ok=False, error=str(exc))
                )
        return results

    def build_pipecat_service(
        self,
        *,
        system_instruction: str | None = None,
        tools: list[dict[str, Any]] | None = None,
    ) -> Any:
        """Build Pipecat 1.17.0 ``GoogleLLMService`` for text-only Gemini."""
        ensure_pipecat_windows_compat()
        from pipecat.services.google.llm import GoogleLLMService

        settings_kwargs: dict[str, Any] = {
            "model": self._model,
            "system_instruction": system_instruction,
        }
        if "gemini-3" in self._model.lower():
            settings_kwargs["thinking"] = GoogleLLMService.ThinkingConfig(
                thinking_level="minimal"
            )
        elif "2.5" in self._model:
            settings_kwargs["thinking"] = GoogleLLMService.ThinkingConfig(
                thinking_budget=self._settings.GEMINI_THINKING_BUDGET
            )
        settings_obj = GoogleLLMService.Settings(**settings_kwargs)
        return GoogleLLMService(
            api_key=self._api_key,
            settings=settings_obj,
            tools=tools,
        )
