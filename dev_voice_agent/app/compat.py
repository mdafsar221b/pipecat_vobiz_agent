"""Runtime compatibility helpers (e.g. Windows AppLocker fallback for unsigned C extensions)."""

from __future__ import annotations

import decimal
import json
import re
import sys
from types import ModuleType
from typing import Any


class _FallbackLosslessFloat:
    """Pure-Python fallback for ``jiter.LosslessFloat`` on Windows AppLocker systems."""

    def __init__(self, json_float: bytes) -> None:
        self._raw = bytes(json_float)

    def as_decimal(self) -> decimal.Decimal:
        return decimal.Decimal(self._raw.decode("utf-8"))

    def __float__(self) -> float:
        return float(self._raw.decode("utf-8"))

    def __bytes__(self) -> bytes:
        return self._raw


def _close_partial_json(raw: str) -> str:
    """Close unclosed JSON string/brackets minimally for partial streaming mode."""
    in_str = False
    escaped = False
    stack: list[str] = []
    for ch in raw:
        if escaped:
            escaped = False
            continue
        if in_str:
            if ch == "\\":
                escaped = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            stack.append("}")
        elif ch == "[":
            stack.append("]")
        elif ch in ("}", "]") and stack and stack[-1] == ch:
            stack.pop()
    suffix = ('"' if in_str else "") + "".join(reversed(stack))
    return raw.rstrip().rstrip(",") + suffix


def _fallback_from_json(
    json_data: bytes | bytearray | str,
    /,
    *,
    allow_inf_nan: bool = True,
    cache_mode: Any = "all",
    partial_mode: Any = False,
    catch_duplicate_keys: bool = False,
    float_mode: str = "float",
) -> Any:
    del cache_mode
    raw = json_data.decode("utf-8") if isinstance(json_data, (bytes, bytearray)) else str(json_data)
    kwargs: dict[str, Any] = {}
    if float_mode == "decimal":
        kwargs["parse_float"] = decimal.Decimal
    elif float_mode == "lossless-float":
        kwargs["parse_float"] = lambda s: _FallbackLosslessFloat(s.encode("utf-8"))
    if not allow_inf_nan:
        def _reject_constant(val: str) -> Any:
            raise ValueError(f"Out of range float constant '{val}' not allowed")
        kwargs["parse_constant"] = _reject_constant
    if catch_duplicate_keys:
        def _no_dupes(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
            out: dict[str, Any] = {}
            for k, v in pairs:
                if k in out:
                    raise ValueError(f"Duplicate key: {k}")
                out[k] = v
            return out
        kwargs["object_pairs_hook"] = _no_dupes

    try:
        return json.loads(raw, **kwargs)
    except json.JSONDecodeError:
        if partial_mode in (True, "on", "trailing-strings"):
            repaired = _close_partial_json(raw)
            try:
                return json.loads(repaired, **kwargs)
            except json.JSONDecodeError:
                return {}
        raise


def build_jiter_fallback_module() -> ModuleType:
    """Build a pure-Python ``jiter`` compatible module when native ``jiter.pyd`` is blocked."""
    fake_jiter = ModuleType("jiter")
    fake_jiter.from_json = _fallback_from_json  # type: ignore[attr-defined]
    fake_jiter.cache_clear = lambda: None  # type: ignore[attr-defined]
    fake_jiter.cache_usage = lambda: 0  # type: ignore[attr-defined]
    fake_jiter.LosslessFloat = _FallbackLosslessFloat  # type: ignore[attr-defined]
    fake_jiter.__all__ = ["from_json", "cache_clear", "cache_usage", "LosslessFloat"]  # type: ignore[attr-defined]
    return fake_jiter


def ensure_pipecat_windows_compat() -> None:
    """Install safe Python fallbacks if Windows AppLocker blocks unsigned extensions.

    On Linux/Docker (Python 3.12 deployment target), native extensions must load
    normally (fail fast on missing system libraries rather than silently using stubs).
    """
    if sys.platform != "win32":
        return

    if "jiter" not in sys.modules:
        try:
            import jiter  # noqa: F401
        except (ImportError, OSError):
            sys.modules["jiter"] = build_jiter_fallback_module()

    if "loudness" not in sys.modules:
        try:
            import loudness  # noqa: F401
        except (ImportError, OSError):
            fake_loudness = ModuleType("loudness")
            fake_loudness.integrated_loudness = lambda audio, rate: -50.0  # type: ignore[attr-defined]
            sys.modules["loudness"] = fake_loudness

    if "sentencex" not in sys.modules:
        try:
            import sentencex  # noqa: F401
        except (ImportError, OSError):
            fake_sentencex = ModuleType("sentencex")
            fake_sentencex.segment = lambda lang, text: [  # type: ignore[attr-defined]
                s.strip() for s in re.split(r"(?<=[.!?\n])\s+", text) if s.strip()
            ]
            sys.modules["sentencex"] = fake_sentencex

    if "pipecat_resampler" not in sys.modules:
        try:
            import pipecat_resampler  # noqa: F401
        except (ImportError, OSError):
            class _FallbackResampler:
                def __init__(self, in_rate: int, out_rate: int) -> None:
                    self.in_rate = in_rate
                    self.out_rate = out_rate

                def resample(self, audio: bytes) -> bytes:
                    from app.audio.converter import resample_pcm16

                    return resample_pcm16(audio, self.in_rate, self.out_rate)

                def process(self, audio: bytes) -> bytes:
                    return self.resample(audio)

                def flush(self) -> bytes:
                    return b""

                def reset(self) -> None:
                    return None

            fake_resampler = ModuleType("pipecat_resampler")
            fake_resampler.Resampler = _FallbackResampler  # type: ignore[attr-defined]
            fake_resampler.StreamResampler = _FallbackResampler  # type: ignore[attr-defined]
            sys.modules["pipecat_resampler"] = fake_resampler
