"""Model-provider abstraction (Part 29) with a scripted mock and a Claude implementation.

The provider only talks to the model. It never executes tools: tool calls it returns are
handed by the runtime to the ActionGateway, and results come back through
`continue_with_tool_result`. Model names come from configuration (ModelProfile).

The Claude provider:
- reads the API key from the environment variable named in models.yaml (never logged,
  never in repr);
- runs adaptive thinking (default on current models) with `output_config.effort` from the profile;
- appends the full assistant content (including thinking blocks) to the conversation, as
  the API requires;
- does not use native JSON-schema output for the structured-response schema (free-form
  `parameters` objects are not supported there); the runtime validates the JSON in code;
- does not switch models: server-side refusal fallback is used only when models.yaml enables
  it, and any model switch is reported on the ModelTurn so the runtime can audit it.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Mapping, Protocol, Sequence

from .errors import CommandCenterError, ConfigurationError
from .usage import TokenUsage


class ModelProviderError(CommandCenterError):
    def __init__(self, message: str, *, retryable: bool, provider: str, model: str):
        super().__init__(message)
        self.retryable = retryable
        self.provider = provider
        self.model = model


@dataclass(frozen=True)
class ToolDefinition:
    name: str
    description: str
    input_schema: Mapping[str, Any]


@dataclass(frozen=True)
class ToolCallRequest:
    call_id: str
    name: str
    input: Mapping[str, Any]


@dataclass(frozen=True)
class ModelTurn:
    text: str
    tool_calls: tuple[ToolCallRequest, ...]
    stop_reason: str
    usage: TokenUsage
    provider: str
    model: str                       # model actually serving this turn
    refused: bool = False
    fallback_used: bool = False


@dataclass
class ModelSession:
    """Provider-neutral conversation state; `messages` holds provider-native entries."""

    provider: str
    model: str
    max_tokens: int
    effort: str | None
    system: str
    tools: tuple[ToolDefinition, ...] = ()
    messages: list[Any] = field(default_factory=list)
    response_schema: Mapping[str, Any] | None = None
    # Enforce response_schema natively for this call even when native_json_schema is off globally
    # (the operational agents' one-shot calls need the exact field names).
    strict_schema: bool = False
    # Per-request timeout for one-shot calls (None: the provider's default).
    timeout_seconds: float | None = None


class ModelProvider(Protocol):
    name: str

    def generate(self, session: ModelSession, user_message: str) -> ModelTurn: ...
    def generate_structured(self, session: ModelSession, user_message: str, schema: Mapping[str, Any]) -> ModelTurn: ...
    def continue_with_tool_result(self, session: ModelSession, turn: ModelTurn,
                                  results: Sequence[Mapping[str, Any]]) -> ModelTurn: ...


# ---------------------------------------------------------------------------------------
# mock
# ---------------------------------------------------------------------------------------
Script = Callable[[ModelSession, str], ModelTurn]


@dataclass
class MockModelProvider:
    """Deterministic provider for tests and dry runs. `script` is a list of turns or callables
    (session, last_input) -> ModelTurn. Raises when the script is exhausted (never invents output)."""

    script: list[Any] = field(default_factory=list)
    name: str = "mock"
    responder: Any = None   # callable(session, last_input) used when the script is empty
    calls: list[dict[str, Any]] = field(default_factory=list)
    fail_with: list[ModelProviderError] = field(default_factory=list)

    def _next(self, session: ModelSession, last: str) -> ModelTurn:
        self.calls.append({"model": session.model, "input": last, "system_len": len(session.system),
                           "tools": [t.name for t in session.tools]})
        if self.fail_with:
            raise self.fail_with.pop(0)
        if not self.script and self.responder is None:
            raise ModelProviderError("mock script exhausted", retryable=False, provider=self.name, model=session.model)
        item = self.script.pop(0) if self.script else self.responder
        turn = item(session, last) if callable(item) else item
        turn = replace(turn, provider=self.name, model=session.model)   # report what actually served it
        session.messages.append({"role": "assistant", "text": turn.text,
                                 "tool_calls": [c.call_id for c in turn.tool_calls]})
        return turn

    def generate(self, session: ModelSession, user_message: str) -> ModelTurn:
        session.messages.append({"role": "user", "text": user_message})
        return self._next(session, user_message)

    def generate_structured(self, session: ModelSession, user_message: str, schema: Mapping[str, Any]) -> ModelTurn:
        session.response_schema = schema
        return self.generate(session, user_message)

    def continue_with_tool_result(self, session: ModelSession, turn: ModelTurn,
                                  results: Sequence[Mapping[str, Any]]) -> ModelTurn:
        payload = json.dumps(list(results), default=str)
        session.messages.append({"role": "tool_results", "results": list(results)})
        return self._next(session, payload)


def mock_turn(text: str = "", tool_calls: Sequence[ToolCallRequest] = (), *, model: str = "mock-model",
              input_tokens: int = 100, output_tokens: int = 50, refused: bool = False) -> ModelTurn:
    return ModelTurn(text, tuple(tool_calls), "refusal" if refused else ("tool_use" if tool_calls else "end_turn"),
                     TokenUsage(input_tokens, output_tokens, 0, 0), "mock", model, refused)


# ---------------------------------------------------------------------------------------
# Claude
# ---------------------------------------------------------------------------------------
class ClaudeModelProvider:
    name = "anthropic"

    def __init__(self, *, api_key_env: str = "ANTHROPIC_API_KEY", timeout_seconds: float = 600.0,
                 sdk_max_retries: int = 0, server_side_refusal_fallback: bool = False,
                 native_json_schema: bool = False, client: Any = None, env: Mapping[str, str] | None = None):
        self._fallback = server_side_refusal_fallback
        self._native_json = native_json_schema
        if client is not None:          # injected (tests); no credential handling needed
            self._client = client
            return
        env = os.environ if env is None else env
        key = env.get(api_key_env)
        if not key:
            raise ConfigurationError(f"Claude provider: credential {api_key_env} is not set")
        import anthropic
        self._client = anthropic.Anthropic(api_key=key, timeout=timeout_seconds, max_retries=sdk_max_retries)

    def __repr__(self) -> str:
        return f"ClaudeModelProvider(fallback={self._fallback})"   # never includes the key

    # -- request -----------------------------------------------------------------------
    def _call(self, session: ModelSession) -> ModelTurn:
        import anthropic

        kwargs: dict[str, Any] = {"model": session.model, "max_tokens": session.max_tokens,
                                  "system": session.system, "messages": session.messages}
        if session.effort:
            kwargs["output_config"] = {"effort": session.effort}
        if session.tools:
            kwargs["tools"] = [{"name": t.name, "description": t.description, "input_schema": dict(t.input_schema)}
                               for t in session.tools]
        if session.response_schema is not None and self._native_json:
            kwargs.setdefault("output_config", {})["format"] = {"type": "json_schema",
                                                                "schema": dict(session.response_schema)}
        try:
            if self._fallback:
                response = self._client.beta.messages.create(betas=["server-side-fallback-2026-07-01"],
                                                             fallbacks="default", **kwargs)
            else:
                response = self._client.messages.create(**kwargs)
        except anthropic.RateLimitError as exc:
            raise ModelProviderError(f"rate limited: {exc.message}", retryable=True, provider=self.name,
                                     model=session.model) from None
        except anthropic.APIStatusError as exc:
            raise ModelProviderError(f"API error {exc.status_code}: {exc.message}",
                                     retryable=exc.status_code >= 500, provider=self.name, model=session.model) from None
        except anthropic.APIConnectionError as exc:  # includes timeouts
            raise ModelProviderError(f"connection error: {type(exc).__name__}", retryable=True, provider=self.name,
                                     model=session.model) from None

        # Keep the full content (thinking blocks included) for the next request.
        session.messages.append({"role": "assistant", "content": response.content})
        text = "".join(b.text for b in response.content if getattr(b, "type", None) == "text")
        calls = tuple(ToolCallRequest(b.id, b.name, dict(b.input))
                      for b in response.content if getattr(b, "type", None) == "tool_use")
        u = response.usage
        usage = TokenUsage(u.input_tokens, u.output_tokens, getattr(u, "cache_read_input_tokens", None),
                           getattr(u, "cache_creation_input_tokens", None))
        served = getattr(response, "model", session.model) or session.model
        iterations = getattr(u, "iterations", None) or []
        switched = served != session.model or any(getattr(i, "type", None) == "fallback_message" for i in iterations)
        return ModelTurn(text, calls, response.stop_reason or "", usage, self.name, served,
                         refused=response.stop_reason == "refusal", fallback_used=switched)

    def generate(self, session: ModelSession, user_message: str) -> ModelTurn:
        session.messages.append({"role": "user", "content": user_message})
        return self._call(session)

    def generate_structured(self, session: ModelSession, user_message: str, schema: Mapping[str, Any]) -> ModelTurn:
        session.response_schema = schema
        return self.generate(session, user_message)

    def continue_with_tool_result(self, session: ModelSession, turn: ModelTurn,
                                  results: Sequence[Mapping[str, Any]]) -> ModelTurn:
        # All results for one assistant turn go back in a single user message.
        blocks = [{"type": "tool_result", "tool_use_id": r["tool_call_id"],
                   "content": json.dumps(r, default=str), "is_error": r.get("status") not in ("OK", "PARTIAL", "STALE")}
                  for r in results]
        session.messages.append({"role": "user", "content": blocks})
        return self._call(session)


# ---------------------------------------------------------------------------------------
# Gemini
# ---------------------------------------------------------------------------------------
_GEMINI_REFUSALS = frozenset({"SAFETY", "RECITATION", "BLOCKLIST", "PROHIBITED_CONTENT", "SPII"})


def _is_transport_error(exc: BaseException) -> bool:
    """HTTP client timeouts and connection failures (httpx and similar raise their own classes)."""
    names = {c.__name__ for c in type(exc).__mro__}
    return bool(names & {"TimeoutException", "TransportError", "NetworkError", "ConnectError", "ReadTimeout",
                         "RemoteProtocolError", "ProtocolError"})


class GeminiModelProvider:
    """Google Gemini through the google-genai SDK.

    - reads the API key from the environment variable named in models.yaml (never logged, never in repr);
    - keeps the model's full returned content in the conversation, so Gemini's thought signatures go
      back with the next request, as the API requires for function calling;
    - maps `effort` to a thinking level; a model that rejects thinking settings is retried once without
      them, and later calls skip them;
    - thinking tokens are billed as output, so they are counted as output tokens.
    """

    name = "gemini"

    def __init__(self, *, api_key_env: str = "GEMINI_API_KEY", timeout_seconds: float = 600.0,
                 native_json_schema: bool = False, client: Any = None, env: Mapping[str, str] | None = None):
        self._native_json = native_json_schema
        self._thinking_ok = True
        if client is not None:          # injected (tests)
            self._client = client
            return
        env = os.environ if env is None else env
        key = env.get(api_key_env)
        if not key:
            raise ConfigurationError(f"Gemini provider: credential {api_key_env} is not set")
        from google import genai
        from google.genai import types
        self._client = genai.Client(api_key=key, http_options=types.HttpOptions(timeout=int(timeout_seconds * 1000)))

    def __repr__(self) -> str:
        return "GeminiModelProvider()"   # never includes the key

    @staticmethod
    def _thinking(effort: str | None) -> Any:
        from google.genai import types
        if not effort:
            return None
        level = types.ThinkingLevel.LOW if effort in ("low", "minimal") else types.ThinkingLevel.HIGH
        return types.ThinkingConfig(thinking_level=level)

    def _config(self, session: ModelSession, *, thinking: bool) -> Any:
        from google.genai import types
        kwargs: dict[str, Any] = {"system_instruction": session.system, "max_output_tokens": session.max_tokens}
        if session.tools:
            kwargs["tools"] = [types.Tool(function_declarations=[
                types.FunctionDeclaration(name=t.name, description=t.description,
                                          parameters_json_schema=dict(t.input_schema)) for t in session.tools])]
            kwargs["automatic_function_calling"] = types.AutomaticFunctionCallingConfig(disable=True)
        if session.response_schema is not None and not session.tools:
            kwargs["response_mime_type"] = "application/json"
            if self._native_json or session.strict_schema:
                kwargs["response_json_schema"] = dict(session.response_schema)
        if session.timeout_seconds:
            kwargs["http_options"] = types.HttpOptions(timeout=int(session.timeout_seconds * 1000))
        if thinking and self._thinking_ok:
            cfg = self._thinking(session.effort)
            if cfg is not None:
                kwargs["thinking_config"] = cfg
        return types.GenerateContentConfig(**kwargs)

    def _send(self, session: ModelSession, *, thinking: bool) -> Any:
        return self._client.models.generate_content(model=session.model, contents=session.messages,
                                                    config=self._config(session, thinking=thinking))

    def _call(self, session: ModelSession) -> ModelTurn:
        from google.genai import errors as gerrors
        try:
            try:
                response = self._send(session, thinking=True)
            except gerrors.ClientError as exc:
                if exc.code == 400 and self._thinking_ok and session.effort and "thinking" in str(exc).lower():
                    self._thinking_ok = False
                    response = self._send(session, thinking=False)
                else:
                    raise
        except gerrors.APIError as exc:
            code = getattr(exc, "code", 0) or 0
            raise ModelProviderError(f"API error {code}: {getattr(exc, 'message', None) or type(exc).__name__}",
                                     retryable=code == 429 or code >= 500, provider=self.name,
                                     model=session.model) from None
        except (TimeoutError, ConnectionError, OSError) as exc:
            raise ModelProviderError(f"connection error: {type(exc).__name__}", retryable=True, provider=self.name,
                                     model=session.model) from None
        except Exception as exc:
            if not _is_transport_error(exc):
                raise
            raise ModelProviderError(f"connection error: {type(exc).__name__}", retryable=True, provider=self.name,
                                     model=session.model) from None

        candidate = (response.candidates or [None])[0]
        content = getattr(candidate, "content", None)
        parts = list(getattr(content, "parts", None) or [])
        if content is not None:
            session.messages.append(content)             # keeps thought signatures for the next request
        text = "".join(p.text for p in parts if getattr(p, "text", None) and not getattr(p, "thought", False))
        calls = []
        for i, p in enumerate(parts):
            fc = getattr(p, "function_call", None)
            if fc is not None:
                calls.append(ToolCallRequest(fc.id or f"call_{len(session.messages)}_{i}", fc.name, dict(fc.args or {})))
        finish = getattr(getattr(candidate, "finish_reason", None), "name", None) or str(
            getattr(candidate, "finish_reason", "") or "")
        u = response.usage_metadata
        out_tokens = (getattr(u, "candidates_token_count", 0) or 0) + (getattr(u, "thoughts_token_count", 0) or 0)
        usage = TokenUsage(getattr(u, "prompt_token_count", 0) or 0, out_tokens,
                           getattr(u, "cached_content_token_count", None), None)
        served = response.model_version if str(response.model_version or "").startswith("gemini-") else session.model
        stop = "tool_use" if calls else ("refusal" if finish in _GEMINI_REFUSALS else (finish.lower() or "end_turn"))
        return ModelTurn(text, tuple(calls), stop, usage, self.name, served, refused=finish in _GEMINI_REFUSALS
                         or (candidate is None and getattr(response, "prompt_feedback", None) is not None),
                         fallback_used=served != session.model and not served.startswith(session.model))

    def generate(self, session: ModelSession, user_message: str) -> ModelTurn:
        from google.genai import types
        session.messages.append(types.Content(role="user", parts=[types.Part(text=user_message)]))
        return self._call(session)

    def generate_structured(self, session: ModelSession, user_message: str, schema: Mapping[str, Any]) -> ModelTurn:
        session.response_schema = schema
        return self.generate(session, user_message)

    # -- single-shot helpers used by the operational agents ---------------------------------
    def _one_shot(self, model: str, contents: Any, config: Any) -> Any:
        from google.genai import errors as gerrors
        try:
            return self._client.models.generate_content(model=model, contents=contents, config=config)
        except gerrors.APIError as exc:
            code = getattr(exc, "code", 0) or 0
            raise ModelProviderError(f"API error {code}: {getattr(exc, 'message', None) or type(exc).__name__}",
                                     retryable=code == 429 or code >= 500, provider=self.name, model=model) from None
        except (TimeoutError, ConnectionError, OSError) as exc:
            raise ModelProviderError(f"connection error: {type(exc).__name__}", retryable=True, provider=self.name,
                                     model=model) from None
        except Exception as exc:
            if not _is_transport_error(exc):
                raise
            raise ModelProviderError(f"connection error: {type(exc).__name__}", retryable=True, provider=self.name,
                                     model=model) from None

    def research(self, model: str, system: str, prompt: str, *, max_tokens: int = 8000) -> tuple[str, list[dict]]:
        """Answer with Google Search grounding. Returns (text, sources) where each source is
        {"title", "url"}. JSON output mode cannot be combined with the search tool, so callers ask for
        JSON in the prompt and parse the text."""
        from google.genai import types
        config = types.GenerateContentConfig(system_instruction=system, max_output_tokens=max_tokens,
                                             tools=[types.Tool(google_search=types.GoogleSearch())],
                                             http_options=types.HttpOptions(timeout=150_000))
        response = self._one_shot(model, prompt, config)
        candidate = (response.candidates or [None])[0]
        parts = list(getattr(getattr(candidate, "content", None), "parts", None) or [])
        text = "".join(p.text for p in parts if getattr(p, "text", None) and not getattr(p, "thought", False))
        sources: list[dict] = []
        meta = getattr(candidate, "grounding_metadata", None)
        for chunk in getattr(meta, "grounding_chunks", None) or []:
            web = getattr(chunk, "web", None)
            if web is not None and getattr(web, "uri", None):
                item = {"title": str(getattr(web, "title", "") or web.uri)[:200], "url": str(web.uri)}
                if item not in sources:
                    sources.append(item)
        return text, sources[:20]

    def transcribe(self, model: str, audio: bytes, mime_type: str) -> str:
        """Transcript of a recorded call, speaker-labelled where the model can tell speakers apart."""
        from google.genai import types
        prompt = ("Transcribe this phone call recording. Write one line per turn, starting with the speaker "
                  "(for example 'Staff:' and 'Client:'). Keep the original meaning; translate to English if another "
                  "language is spoken. Output only the transcript.")
        response = self._one_shot(model, [types.Part.from_bytes(data=audio, mime_type=mime_type), prompt],
                                  types.GenerateContentConfig(max_output_tokens=16000))
        candidate = (response.candidates or [None])[0]
        parts = list(getattr(getattr(candidate, "content", None), "parts", None) or [])
        return "".join(p.text for p in parts if getattr(p, "text", None) and not getattr(p, "thought", False)).strip()

    def read_document(self, model: str, data: bytes, mime_type: str) -> str:
        """Plain text of a document the model can see but that has no text layer (a scanned PDF)."""
        from google.genai import types
        prompt = ("Copy out all the text in this document, page by page, keeping headings, lists and tables "
                  "readable. Translate to English if another language is used. Output only the text.")
        response = self._one_shot(model, [types.Part.from_bytes(data=data, mime_type=mime_type), prompt],
                                  types.GenerateContentConfig(max_output_tokens=16000))
        candidate = (response.candidates or [None])[0]
        parts = list(getattr(getattr(candidate, "content", None), "parts", None) or [])
        return "".join(p.text for p in parts if getattr(p, "text", None) and not getattr(p, "thought", False)).strip()

    def continue_with_tool_result(self, session: ModelSession, turn: ModelTurn,
                                  results: Sequence[Mapping[str, Any]]) -> ModelTurn:
        from google.genai import types
        names = {c.call_id: c.name for c in turn.tool_calls}
        parts = [types.Part(function_response=types.FunctionResponse(
            id=r["tool_call_id"], name=names.get(r["tool_call_id"], r.get("tool_name", "tool")),
            response={"result": json.loads(json.dumps(r, default=str))})) for r in results]
        session.messages.append(types.Content(role="user", parts=parts))
        return self._call(session)


@dataclass
class ProviderRegistry:
    """Provider instances by name. A provider is created only when configured."""

    providers: dict[str, ModelProvider] = field(default_factory=dict)

    def get(self, name: str) -> ModelProvider:
        if name not in self.providers:
            raise ConfigurationError(f"model provider {name!r} is not configured")
        return self.providers[name]

    @classmethod
    def from_config(cls, models: Any, *, env: Mapping[str, str] | None = None,
                    mock: MockModelProvider | None = None) -> "ProviderRegistry":
        reg = cls()
        for name, prov in models.providers.items():
            if name == "mock":
                if mock is not None:
                    reg.providers["mock"] = mock
                continue
            if name == "anthropic":
                used = any(p.provider == "anthropic" for p in models.profiles.values())
                if used:
                    reg.providers["anthropic"] = ClaudeModelProvider(
                        api_key_env=prov.api_key_env or "ANTHROPIC_API_KEY", timeout_seconds=prov.timeout_seconds,
                        sdk_max_retries=prov.sdk_max_retries,
                        server_side_refusal_fallback=models.fallback.server_side_refusal_fallback,
                        native_json_schema=models.native_json_schema, env=env)
            if name == "gemini":
                used = any(p.provider == "gemini" for p in models.profiles.values())
                if used:
                    reg.providers["gemini"] = GeminiModelProvider(
                        api_key_env=prov.api_key_env or "GEMINI_API_KEY", timeout_seconds=prov.timeout_seconds,
                        native_json_schema=models.native_json_schema, env=env)
        return reg
