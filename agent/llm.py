"""Provider-agnostic chat(messages, tools) over the OpenAI chat-completions wire format.

Gemini (through Google's OpenAI-compatible endpoint), a local Qwen behind vLLM
or Ollama, or any other OpenAI-compatible server all work; only environment
variables change:

  LLM_PROVIDER          gemini (default) or openai. Picks the default base URL.
  LLM_BASE_URL          override, e.g. http://localhost:11434/v1 for Ollama.
  LLM_API_KEY           bearer token (may be empty for a local server).
  LLM_MODEL             model name. Default for gemini: DEFAULT_GEMINI_MODEL.
  LLM_REASONING_EFFORT  reasoning_effort sent to the provider (minimal, low, ...).
                        Unset: "minimal" for the default Gemini model, else not sent.
                        "default": never sent (the provider's own default).
  LLM_TIMEOUT_S         read timeout per request, seconds (default DEFAULT_TIMEOUT_S).
  LLM_MAX_RETRIES       retries on 429 / 5xx / connection errors (default 2).

`messages` and `tools` use the OpenAI shapes. The assistant message comes back
verbatim in LLMResponse.message so it can be stored and replayed: Gemini 3
attaches thought signatures to tool calls that must be sent back unchanged.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from collections.abc import Callable, Sequence
from typing import Any, Union

import httpx

# Picked by timing a one-tool-call request (2026-12-19): gemini-3.6-flash with
# reasoning_effort=minimal answered correctly in ~6-11 s; 3.7/3.8-flash took
# 15-120 s and reject "minimal" (their lowest, "low", was no faster).
DEFAULT_GEMINI_MODEL = "gemini-3.6-flash"
DEFAULT_GEMINI_REASONING_EFFORT = "minimal"
# Under load the free-tier endpoint took 37-150 s per call with the full tool
# list (2026-12-19), so 120 s lets most calls finish while still bounding a
# hung request. Read timeouts are not retried (see chat()).
DEFAULT_TIMEOUT_S = 120.0
_CONNECT_TIMEOUT_S = 10.0
_BASE_URLS = {
    "gemini": "https://generativelanguage.googleapis.com/v1beta/openai",
    "openai": "https://api.openai.com/v1",
}
_RETRY_STATUS = {429, 500, 502, 503, 504}


class LLMError(Exception):
    """The provider failed or returned something unusable. Never contains the API key."""

    def __init__(self, message: str, *, code: str) -> None:
        super().__init__(message)
        self.message = message
        self.code = code


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    # Parsed JSON object, or None when the model sent malformed arguments
    # (then `error` says why and the loop reports it back to the model).
    arguments: dict[str, Any] | None
    error: str | None = None


@dataclass(frozen=True)
class LLMResponse:
    content: str | None
    tool_calls: list[ToolCall]
    message: dict[str, Any]  # the raw assistant message, to store and replay
    latency_ms: int
    usage: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class LLMConfig:
    base_url: str
    api_key: str
    model: str
    reasoning_effort: str | None
    timeout_s: float
    max_retries: int

    @classmethod
    def from_env(cls) -> "LLMConfig":
        provider = os.environ.get("LLM_PROVIDER", "gemini").strip().lower() or "gemini"
        base_url = os.environ.get("LLM_BASE_URL", "").strip() or _BASE_URLS.get(provider)
        if not base_url:
            raise LLMError(f"unknown LLM_PROVIDER {provider!r}; set LLM_BASE_URL", code="config")
        model = os.environ.get("LLM_MODEL", "").strip() or (
            DEFAULT_GEMINI_MODEL if provider == "gemini" else ""
        )
        if not model:
            raise LLMError("LLM_MODEL is not set", code="config")
        timeout_s = float(os.environ.get("LLM_TIMEOUT_S", "") or DEFAULT_TIMEOUT_S)
        max_retries = int(os.environ.get("LLM_MAX_RETRIES", "") or 2)
        if timeout_s <= 0 or max_retries < 0:
            raise LLMError("LLM_TIMEOUT_S must be > 0 and LLM_MAX_RETRIES >= 0", code="config")
        return cls(
            base_url=base_url.rstrip("/"),
            api_key=os.environ.get("LLM_API_KEY", "").strip(),
            model=model,
            reasoning_effort=_reasoning_effort(provider, model),
            timeout_s=timeout_s,
            max_retries=max_retries,
        )


def _reasoning_effort(provider: str, model: str) -> str | None:
    value = os.environ.get("LLM_REASONING_EFFORT", "").strip().lower()
    if value == "default":
        return None
    if value:
        return value
    if provider == "gemini" and model == DEFAULT_GEMINI_MODEL:
        return DEFAULT_GEMINI_REASONING_EFFORT
    return None


def _parse_tool_calls(raw: Any) -> list[ToolCall]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise LLMError("tool_calls is not a list", code="malformed_response")
    calls = []
    for i, item in enumerate(raw):
        fn = item.get("function") if isinstance(item, dict) else None
        if not isinstance(fn, dict) or not isinstance(fn.get("name"), str) or not fn["name"]:
            raise LLMError(f"tool call {i} has no function name", code="malformed_response")
        call_id = item.get("id") if isinstance(item.get("id"), str) and item["id"] else f"call_{i}"
        args_text = fn.get("arguments")
        args: Any
        error = None
        try:
            args = args_text if isinstance(args_text, dict) else json.loads(args_text or "{}")
        except (TypeError, ValueError):
            args, error = None, "arguments are not valid JSON"
        if error is None and not isinstance(args, dict):
            args, error = None, "arguments must be a JSON object"
        calls.append(ToolCall(id=call_id, name=fn["name"], arguments=args, error=error))
    return calls


def parse_response(body: Any, latency_ms: int = 0) -> LLMResponse:
    """Turn a chat-completions response body into an LLMResponse, or raise LLMError."""
    try:
        message = body["choices"][0]["message"]
    except (KeyError, IndexError, TypeError):
        raise LLMError("response has no choices[0].message", code="malformed_response") from None
    if not isinstance(message, dict):
        raise LLMError("message is not an object", code="malformed_response")
    content = message.get("content")
    if content is not None and not isinstance(content, str):
        raise LLMError("message content is not a string", code="malformed_response")
    tool_calls = _parse_tool_calls(message.get("tool_calls"))
    if not tool_calls and not (content or "").strip():
        raise LLMError("the model returned neither text nor a tool call", code="empty_response")
    stored = {"role": "assistant", "content": content}
    if message.get("tool_calls"):
        stored["tool_calls"] = message["tool_calls"]
    usage = body.get("usage") if isinstance(body.get("usage"), dict) else {}
    return LLMResponse(content=content, tool_calls=tool_calls, message=stored, latency_ms=latency_ms, usage=usage)


def chat(
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]],
    *,
    config: LLMConfig | None = None,
    client: httpx.Client | None = None,
) -> LLMResponse:
    """One chat-completions call. Retries transient failures; raises LLMError otherwise."""
    cfg = config or LLMConfig.from_env()
    body: dict[str, Any] = {"model": cfg.model, "messages": messages}
    if tools:
        body["tools"] = tools
    if cfg.reasoning_effort:
        body["reasoning_effort"] = cfg.reasoning_effort
    headers = {"Authorization": f"Bearer {cfg.api_key}"} if cfg.api_key else {}
    timeout = httpx.Timeout(cfg.timeout_s, connect=_CONNECT_TIMEOUT_S)
    own_client = client is None
    http = client or httpx.Client(timeout=timeout)
    url = f"{cfg.base_url}/chat/completions"
    try:
        for attempt in range(cfg.max_retries + 1):
            last = attempt == cfg.max_retries
            started = time.perf_counter()
            try:
                resp = http.post(url, json=body, headers=headers, timeout=timeout)
            except httpx.TimeoutException:
                # A read timeout is not retried: the request may simply be slow,
                # and retrying would multiply the user's wait.
                raise LLMError(f"the LLM did not answer within {cfg.timeout_s:g}s", code="timeout") from None
            except httpx.TransportError as exc:
                if last:
                    raise LLMError(f"cannot reach the LLM ({type(exc).__name__})", code="unavailable") from None
                time.sleep(2**attempt)
                continue
            latency_ms = int((time.perf_counter() - started) * 1000)
            if resp.status_code == 429 and _daily_quota_exhausted(resp):
                raise LLMError(_error_text(resp), code="quota_exhausted")
            if resp.status_code in _RETRY_STATUS and not last:
                time.sleep(_retry_delay(resp, attempt))
                continue
            if resp.status_code != 200:
                raise LLMError(_error_text(resp), code=f"http_{resp.status_code}")
            try:
                payload = resp.json()
            except ValueError:
                raise LLMError("the LLM response is not JSON", code="malformed_response") from None
            return parse_response(payload, latency_ms)
        raise AssertionError("unreachable")
    finally:
        if own_client:
            http.close()


_MAX_RETRY_DELAY_S = 60.0


def _daily_quota_exhausted(resp: httpx.Response) -> bool:
    """A per-day quota 429 (e.g. Gemini free tier): retrying within seconds cannot help."""
    try:
        data = resp.json()
        if isinstance(data, list) and data:
            data = data[0]
        for detail in data["error"].get("details") or []:
            for v in detail.get("violations") or []:
                if "PerDay" in str(v.get("quotaId", "")):
                    return True
    except (ValueError, KeyError, TypeError, AttributeError, IndexError):
        pass
    return False


def _retry_delay(resp: httpx.Response, attempt: int) -> float:
    """Seconds to wait before retrying: Retry-After, else Google's RetryInfo
    retryDelay ("27s"), else 15 s per attempt for 429 (per-minute rate limits)
    and 1, 2, 4 ... s for 5xx. Capped at _MAX_RETRY_DELAY_S."""
    delay: float | None = None
    try:
        delay = float(resp.headers.get("retry-after", ""))
    except ValueError:
        pass
    if delay is None:
        try:
            data = resp.json()
            if isinstance(data, list) and data:
                data = data[0]
            for detail in data["error"].get("details") or []:
                if str(detail.get("@type", "")).endswith("RetryInfo"):
                    delay = float(str(detail["retryDelay"]).rstrip("s"))
        except (ValueError, KeyError, TypeError, AttributeError, IndexError):
            pass
    if delay is None:
        delay = 15.0 * (attempt + 1) if resp.status_code == 429 else float(2**attempt)
    return max(0.0, min(delay, _MAX_RETRY_DELAY_S))


def _error_text(resp: httpx.Response) -> str:
    """A short provider error message (the API key is never echoed in it)."""
    try:
        data = resp.json()
        if isinstance(data, list) and data:
            data = data[0]
        message = data["error"]["message"]
    except (ValueError, KeyError, TypeError, IndexError):
        message = resp.reason_phrase
    return f"LLM request failed with HTTP {resp.status_code}: {str(message)[:300]}"


# ---------------------------------------------------------------------------
# FakeLLM: a scripted stand-in with the same signature as chat(), for tests
# and the deterministic Group B evals.
# ---------------------------------------------------------------------------

def fake_reply(content: str | None = None, calls: Sequence[ToolCall] = ()) -> LLMResponse:
    """An LLMResponse as a provider would return it: text and/or tool calls."""
    raw = [
        {"id": c.id, "type": "function",
         "function": {"name": c.name, "arguments": json.dumps(c.arguments)},
         # Mimics Gemini's opaque thought signature, which must round-trip.
         "extra_content": {"google": {"thought_signature": f"sig-{c.id}"}}}
        for c in calls
    ]
    message: dict[str, Any] = {"role": "assistant", "content": content}
    if raw:
        message["tool_calls"] = raw
    return LLMResponse(content=content, tool_calls=list(calls), message=message, latency_ms=1)


FakeItem = Union[LLMResponse, Exception, Callable[[list[dict[str, Any]]], LLMResponse]]


class FakeLLM:
    """Returns scripted replies in order. Each item is an LLMResponse, an
    exception to raise (e.g. LLMError), or a callable taking the messages.
    `repeat_last=True` keeps returning the last item (a runaway model).
    Every call's messages are recorded in `seen`."""

    def __init__(self, *items: FakeItem, repeat_last: bool = False) -> None:
        self.items = list(items)
        self.repeat_last = repeat_last
        self.seen: list[list[dict[str, Any]]] = []

    def __call__(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> LLMResponse:
        self.seen.append(json.loads(json.dumps(messages, default=str)))
        if not self.items:
            raise LLMError("FakeLLM script exhausted", code="fake_exhausted")
        item = self.items[0] if (self.repeat_last and len(self.items) == 1) else self.items.pop(0)
        if isinstance(item, Exception):
            raise item
        return item(messages) if callable(item) else item
