"""The on-call agent: hand Gemini the alert and the read-only tools, let it
investigate step by step, and collect a structured diagnosis.

Run it by hand against the live cluster:
  python -m agent.agent "KubePodCrashLooping: a pod of deployment victim/api is restarting repeatedly"
"""

from __future__ import annotations

import json
import os
import sys
import time
from dataclasses import dataclass, field

from dotenv import load_dotenv
from google import genai
from google.genai import errors, types

from agent.k8s_tools import TOOL_DECLARATIONS, run_tool
from harness.scenario import CATEGORIES

MAX_TOOL_CALLS = 15

SYSTEM_PROMPT = f"""You are an on-call site reliability engineer for a Kubernetes cluster.
An alert has fired. Investigate with the read-only tools, find the ROOT CAUSE, and submit a diagnosis.

How to investigate:
- The alert describes a symptom. The broken component is often a different one
  (for example, the API is unready because the database it needs is down). Follow the evidence.
- Start broad (list_pods, list_deployments), then dig into anything unhealthy.
- For crash loops, read the crashed container's logs with previous=true, and use describe_pod
  for the exit code and reason (exit code 137 / OOMKilled means it ran out of memory).
- If a rollout is stuck or new pods are failing, use get_rollout_history to see what changed
  in the latest revision.
- If every pod looks healthy but the app is unreachable, use get_service_routing.
- Alerts can be false alarms. If everything is healthy, say so with category no_issue.
  Never invent a problem the evidence doesn't show.
- Be efficient: you have at most {MAX_TOOL_CALLS} tool calls.

When you are confident, call submit_diagnosis exactly once. The resource must be the object that
is actually broken and needs fixing, written as kind/name (for example deployment/postgres or
service/api), not the component that is only showing the symptom."""

SUBMIT_DECLARATION = {
    "name": "submit_diagnosis",
    "description": "Submit your final diagnosis. Call this exactly once, when you are done investigating.",
    "parameters": {
        "type": "object",
        "properties": {
            "category": {
                "type": "string",
                "enum": list(CATEGORIES),
                "description": "Root cause category. " + " ".join(f"{k}: {v}." for k, v in CATEGORIES.items()),
            },
            "resource": {
                "type": "string",
                "description": "The broken object as kind/name, e.g. deployment/postgres. Empty string for no_issue.",
            },
            "root_cause": {"type": "string", "description": "One or two sentences: what is wrong and why."},
            "evidence": {
                "type": "array",
                "items": {"type": "string"},
                "description": "The key facts from your investigation that prove the root cause.",
            },
            "proposed_fix": {"type": "string", "description": "What should be done to fix it. Do not do it."},
        },
        "required": ["category", "resource", "root_cause", "evidence", "proposed_fix"],
    },
}


@dataclass
class Investigation:
    diagnosis: dict | None
    steps: list[dict] = field(default_factory=list)
    seconds: float = 0.0
    error: str | None = None
    tokens: dict = field(default_factory=lambda: {"total": 0, "thinking": 0, "gemini_calls": 0})


class OnCallAgent:
    def __init__(self, model: str | None = None, max_tool_calls: int = MAX_TOOL_CALLS, verbose: bool = True):
        load_dotenv()
        # Fail with a clear error if one Gemini call takes longer than 5 minutes (milliseconds).
        self.client = genai.Client(http_options=types.HttpOptions(timeout=300_000))
        self.model = model or os.getenv("GEMINI_MODEL", "gemini-3.8-flash")
        self.thinking = os.getenv("GEMINI_THINKING", "").upper() or None
        self.max_tool_calls = max_tool_calls
        self.verbose = verbose
        self.config = types.GenerateContentConfig(
            system_instruction=SYSTEM_PROMPT,
            tools=[types.Tool(function_declarations=TOOL_DECLARATIONS + [SUBMIT_DECLARATION])],
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
            thinking_config=types.ThinkingConfig(thinking_level=self.thinking) if self.thinking else None,
        )
        self._tokens = {"total": 0, "thinking": 0, "gemini_calls": 0}

    def _log(self, message: str) -> None:
        if self.verbose:
            print(message, flush=True)

    def _generate(self, contents: list) -> types.GenerateContentResponse:
        """Call Gemini, waiting and retrying on rate limits, server errors, and network blips."""
        for attempt in range(7):
            try:
                started = time.monotonic()
                response = self.client.models.generate_content(
                    model=self.model, contents=contents, config=self.config
                )
                usage = getattr(response, "usage_metadata", None)
                thinking = (usage.thoughts_token_count or 0) if usage else 0
                self._tokens["gemini_calls"] += 1
                self._tokens["thinking"] += thinking
                self._tokens["total"] += (usage.total_token_count or 0) if usage else 0
                self._log(f"     [gemini {time.monotonic() - started:.1f}s, {thinking} thinking tokens]")
                return response
            except errors.APIError as exc:
                if exc.code == 429 and "per day" in str(exc).lower():
                    # A daily quota won't reset for hours, so waiting a minute is pointless.
                    raise RuntimeError(f"daily quota exhausted for {self.model}: {exc.message}") from exc
                if exc.code not in (429, 500, 503, 504) or attempt == 6:
                    raise
                reason = f"Gemini returned {exc.code}"
            except Exception as exc:
                # Network problems (DNS failure, dropped connection) are usually brief.
                if attempt == 6:
                    raise
                reason = f"network error: {exc.__class__.__name__}"
            wait = min(5 * 2**attempt, 60)
            self._log(f"  ({reason}, retrying in {wait}s)")
            time.sleep(wait)
        raise RuntimeError("unreachable")

    def investigate(self, alert: str, namespace: str) -> Investigation:
        result = self._investigate(alert, namespace)
        result.tokens = dict(self._tokens)
        result.seconds = round(result.seconds, 1)
        return result

    def _investigate(self, alert: str, namespace: str) -> Investigation:
        self._tokens = {"total": 0, "thinking": 0, "gemini_calls": 0}
        start = time.monotonic()
        steps: list[dict] = []
        contents = [
            types.Content(
                role="user",
                parts=[types.Part.from_text(
                    text=f"ALERT: {alert}\nNamespace: {namespace}\nInvestigate and submit your diagnosis."
                )],
            )
        ]
        nudged = False

        for _ in range(self.max_tool_calls + 3):
            try:
                response = self._generate(contents)
            except Exception as exc:
                return Investigation(None, steps, time.monotonic() - start, f"Gemini call failed: {exc}")
            if not response.candidates or response.candidates[0].content is None:
                return Investigation(None, steps, time.monotonic() - start, "Gemini returned no content")

            contents.append(response.candidates[0].content)
            calls = response.function_calls or []

            if not calls:
                if nudged:
                    break
                self._log("  (model answered without submitting; asking it to call submit_diagnosis)")
                contents.append(types.Content(role="user", parts=[types.Part.from_text(
                    text="Please finish by calling submit_diagnosis with your best diagnosis."
                )]))
                nudged = True
                continue

            results = []
            for call in calls:
                args = dict(call.args or {})
                if call.name == "submit_diagnosis":
                    self._log(f"  -> submit_diagnosis: {args.get('category')} {args.get('resource')}")
                    return Investigation(args, steps, round(time.monotonic() - start, 1))
                if len(steps) >= self.max_tool_calls:
                    output = "Tool budget used up. Call submit_diagnosis now with your best diagnosis."
                else:
                    arg_text = ", ".join(f"{k}={v}" for k, v in args.items())
                    self._log(f"  -> {call.name}({arg_text})")
                    output = run_tool(call.name, args)
                    steps.append({"tool": call.name, "args": args, "result": output[:1500]})
                results.append(types.Part.from_function_response(
                    name=call.name, response={"result": output}, id=call.id
                ))
            contents.append(types.Content(role="user", parts=results))

        return Investigation(None, steps, round(time.monotonic() - start, 1), "agent never submitted a diagnosis")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit('usage: python -m agent.agent "ALERT TEXT" [namespace]')
    alert_text = sys.argv[1]
    ns = sys.argv[2] if len(sys.argv) > 2 else "victim"
    agent = OnCallAgent()
    print(f"Investigating with {agent.model} (thinking: {agent.thinking or 'model default'}): {alert_text}\n")
    result = agent.investigate(alert_text, ns)
    t = result.tokens
    print(f"\nFinished in {result.seconds}s: {len(result.steps)} tool calls, {t['gemini_calls']} Gemini calls, "
          f"{t['total']} tokens ({t['thinking']} of them thinking)")
    if result.error:
        print(f"ERROR: {result.error}")
    else:
        print(json.dumps(result.diagnosis, indent=2))
