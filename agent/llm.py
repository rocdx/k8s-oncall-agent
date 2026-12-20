"""Adapters that let the agent talk to different LLM providers the same way.

The agent loop only ever calls: start(), step(), add_tool_results(), add_user_text().
Each adapter keeps the conversation in its provider's own format, because the
providers attach things to their replies (Gemini's thought signatures, Claude's
content blocks) that must be sent back exactly as received.

Pick the provider and model in .env:
  LLM_PROVIDER=claude        (or gemini)
  CLAUDE_MODEL=claude-haiku-5-5
  GEMINI_MODEL=gemini-3.8-flash
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field

REQUEST_TIMEOUT_SECONDS = 300


@dataclass
class ToolCall:
    id: str
    name: str
    args: dict


@dataclass
class Turn:
    """One reply from the model, in a provider-neutral shape."""

    calls: list[ToolCall] = field(default_factory=list)
    text: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    thinking_tokens: int = 0
    cached_tokens: int = 0


class QuotaExhausted(Exception):
    """A limit that waiting a minute won't fix: a daily quota or a spending limit."""


# --------------------------------------------------------------------- Claude


class ClaudeLLM:
    provider = "claude"

    def __init__(self, system: str, tools: list[dict], model: str | None = None):
        import anthropic

        self._anthropic = anthropic
        # No api_key argument: the SDK uses ANTHROPIC_API_KEY if it's set, otherwise
        # the sign-in saved by `ant auth login`. max_retries=0 because the agent does
        # its own retrying, so every retry gets logged.
        self.client = anthropic.Anthropic(max_retries=0, timeout=REQUEST_TIMEOUT_SECONDS)
        self.model = model or os.getenv("CLAUDE_MODEL", "claude-haiku-5-5")
        self.system = system
        # Same JSON Schema as the Gemini declarations, under Claude's key name.
        self.tools = [
            {"name": t["name"], "description": t["description"], "input_schema": t["parameters"]}
            for t in tools
        ]
        self.messages: list[dict] = []

    def start(self, user_text: str) -> None:
        self.messages = [{"role": "user", "content": user_text}]

    def step(self) -> Turn:
        response = self.client.messages.create(
            model=self.model,
            max_tokens=4096,
            system=self.system,
            tools=self.tools,
            messages=self.messages,
            # Cache the conversation so far. Every step resends everything before it,
            # and cached input costs a fraction of normal input.
            cache_control={"type": "ephemeral"},
        )
        self.messages.append({"role": "assistant", "content": response.content})
        usage = response.usage
        details = getattr(usage, "output_tokens_details", None)
        cached = (usage.cache_read_input_tokens or 0) + (usage.cache_creation_input_tokens or 0)
        return Turn(
            calls=[
                ToolCall(id=b.id, name=b.name, args=dict(b.input or {}))
                for b in response.content
                if b.type == "tool_use"
            ],
            text="".join(b.text for b in response.content if b.type == "text"),
            input_tokens=usage.input_tokens + cached,
            output_tokens=usage.output_tokens,
            thinking_tokens=(details.thinking_tokens or 0) if details else 0,
            cached_tokens=usage.cache_read_input_tokens or 0,
        )

    def add_tool_results(self, results: list[tuple[ToolCall, str]]) -> None:
        self.messages.append({
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": call.id, "content": output}
                for call, output in results
            ],
        })

    def add_user_text(self, text: str) -> None:
        self.messages.append({"role": "user", "content": text})

    def classify_error(self, exc: Exception) -> str:
        """'retry' for temporary problems, 'quota' for limits that won't clear soon, else 'fatal'."""
        a = self._anthropic
        message = str(exc).lower()
        if "spend limit" in message or "credit balance" in message:
            return "quota"
        if isinstance(exc, (a.RateLimitError, a.APIConnectionError, a.APITimeoutError, a.InternalServerError)):
            return "retry"
        if isinstance(exc, a.APIStatusError) and exc.status_code in (429, 500, 502, 503, 504, 529):
            return "retry"
        return "fatal"


# --------------------------------------------------------------------- Gemini


class GeminiLLM:
    provider = "gemini"

    def __init__(self, system: str, tools: list[dict], model: str | None = None):
        from google import genai
        from google.genai import errors, types

        self._types = types
        self._errors = errors
        self.client = genai.Client(http_options=types.HttpOptions(timeout=REQUEST_TIMEOUT_SECONDS * 1000))
        self.model = model or os.getenv("GEMINI_MODEL", "gemini-3.8-flash")
        thinking = os.getenv("GEMINI_THINKING", "").upper() or None
        self.config = types.GenerateContentConfig(
            system_instruction=system,
            tools=[types.Tool(function_declarations=tools)],
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
            thinking_config=types.ThinkingConfig(thinking_level=thinking) if thinking else None,
        )
        self.contents: list = []

    def start(self, user_text: str) -> None:
        t = self._types
        self.contents = [t.Content(role="user", parts=[t.Part.from_text(text=user_text)])]

    def step(self) -> Turn:
        response = self.client.models.generate_content(
            model=self.model, contents=self.contents, config=self.config
        )
        if not response.candidates or response.candidates[0].content is None:
            raise RuntimeError("Gemini returned no content")
        # Appending the original object keeps Gemini's thought signatures intact.
        self.contents.append(response.candidates[0].content)
        usage = response.usage_metadata
        parts = response.candidates[0].content.parts or []
        return Turn(
            calls=[
                ToolCall(id=c.id or c.name, name=c.name, args=dict(c.args or {}))
                for c in (response.function_calls or [])
            ],
            text="".join(p.text for p in parts if getattr(p, "text", None)),
            input_tokens=(usage.prompt_token_count or 0) if usage else 0,
            output_tokens=(usage.candidates_token_count or 0) if usage else 0,
            thinking_tokens=(usage.thoughts_token_count or 0) if usage else 0,
            cached_tokens=(usage.cached_content_token_count or 0) if usage else 0,
        )

    def add_tool_results(self, results: list[tuple[ToolCall, str]]) -> None:
        t = self._types
        self.contents.append(t.Content(role="user", parts=[
            t.Part.from_function_response(name=call.name, response={"result": output}, id=call.id)
            for call, output in results
        ]))

    def add_user_text(self, text: str) -> None:
        t = self._types
        self.contents.append(t.Content(role="user", parts=[t.Part.from_text(text=text)]))

    def classify_error(self, exc: Exception) -> str:
        if isinstance(exc, self._errors.APIError):
            if exc.code == 429 and "per day" in str(exc).lower():
                return "quota"
            return "retry" if exc.code in (429, 500, 503, 504) else "fatal"
        if isinstance(exc, OSError) or "Connect" in type(exc).__name__ or "Timeout" in type(exc).__name__:
            return "retry"
        return "fatal"


def make_llm(system: str, tools: list[dict]):
    provider = os.getenv("LLM_PROVIDER", "claude").lower()
    if provider == "claude":
        return ClaudeLLM(system, tools)
    if provider == "gemini":
        return GeminiLLM(system, tools)
    raise ValueError(f"LLM_PROVIDER must be 'claude' or 'gemini', not '{provider}'")
