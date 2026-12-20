"""The on-call agent: hand Gemini the alert and the read-only tools, let it
investigate step by step, and collect a structured diagnosis.

Which LLM it uses is set in .env (see agent/llm.py): LLM_PROVIDER, CLAUDE_MODEL, GEMINI_MODEL.

Run it by hand against the live cluster:
  python -m agent.agent "KubePodCrashLooping: a pod of deployment victim/api is restarting repeatedly"
"""

from __future__ import annotations

import json
import sys
import time
from dataclasses import dataclass, field

from dotenv import load_dotenv

from agent.k8s_tools import TOOL_DECLARATIONS, run_tool
from agent.llm import QuotaExhausted, Turn, make_llm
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
    tokens: dict = field(default_factory=dict)


def _empty_tokens() -> dict:
    return {"llm_calls": 0, "input": 0, "output": 0, "thinking": 0, "cached": 0}


class OnCallAgent:
    def __init__(self, max_tool_calls: int = MAX_TOOL_CALLS, verbose: bool = True):
        load_dotenv()
        self.llm = make_llm(SYSTEM_PROMPT, TOOL_DECLARATIONS + [SUBMIT_DECLARATION])
        self.max_tool_calls = max_tool_calls
        self.verbose = verbose
        self._tokens = _empty_tokens()

    @property
    def model(self) -> str:
        return f"{self.llm.provider}/{self.llm.model}"

    def _log(self, message: str) -> None:
        if self.verbose:
            print(message, flush=True)

    def _step(self) -> Turn:
        """Ask the model for its next move, waiting and retrying on temporary problems."""
        for attempt in range(7):
            started = time.monotonic()
            try:
                turn = self.llm.step()
            except Exception as exc:
                kind = self.llm.classify_error(exc)
                if kind == "quota":
                    raise QuotaExhausted(f"{self.model}: {exc}") from exc
                if kind == "fatal" or attempt == 6:
                    raise
                wait = min(5 * 2**attempt, 60)
                self._log(f"  ({exc.__class__.__name__}, retrying in {wait}s)")
                time.sleep(wait)
                continue
            self._tokens["llm_calls"] += 1
            self._tokens["input"] += turn.input_tokens
            self._tokens["output"] += turn.output_tokens
            self._tokens["thinking"] += turn.thinking_tokens
            self._tokens["cached"] += turn.cached_tokens
            self._log(
                f"     [{self.llm.provider} {time.monotonic() - started:.1f}s, "
                f"{turn.input_tokens} in ({turn.cached_tokens} cached), {turn.output_tokens} out]"
            )
            return turn
        raise RuntimeError("unreachable")

    def investigate(self, alert: str, namespace: str) -> Investigation:
        self._tokens = _empty_tokens()
        start = time.monotonic()
        result = self._investigate(alert, namespace)
        result.seconds = round(time.monotonic() - start, 1)
        result.tokens = dict(self._tokens)
        return result

    def _investigate(self, alert: str, namespace: str) -> Investigation:
        steps: list[dict] = []
        self.llm.start(f"ALERT: {alert}\nNamespace: {namespace}\nInvestigate and submit your diagnosis.")
        nudged = False

        for _ in range(self.max_tool_calls + 3):
            try:
                turn = self._step()
            except QuotaExhausted as exc:
                return Investigation(None, steps, error=f"quota exhausted: {exc}")
            except Exception as exc:
                return Investigation(None, steps, error=f"LLM call failed: {exc.__class__.__name__}: {exc}")

            if not turn.calls:
                if nudged:
                    break
                self._log("  (model answered without submitting; asking it to call submit_diagnosis)")
                self.llm.add_user_text("Please finish by calling submit_diagnosis with your best diagnosis.")
                nudged = True
                continue

            results = []
            for call in turn.calls:
                if call.name == "submit_diagnosis":
                    self._log(f"  -> submit_diagnosis: {call.args.get('category')} {call.args.get('resource')}")
                    return Investigation(call.args, steps)
                if len(steps) >= self.max_tool_calls:
                    output = "Tool budget used up. Call submit_diagnosis now with your best diagnosis."
                else:
                    arg_text = ", ".join(f"{k}={v}" for k, v in call.args.items())
                    self._log(f"  -> {call.name}({arg_text})")
                    output = run_tool(call.name, call.args)
                    steps.append({"tool": call.name, "args": call.args, "result": output[:1500]})
                results.append((call, output))
            self.llm.add_tool_results(results)

        return Investigation(None, steps, error="agent never submitted a diagnosis")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit('usage: python -m agent.agent "ALERT TEXT" [namespace]')
    alert_text = sys.argv[1]
    ns = sys.argv[2] if len(sys.argv) > 2 else "victim"
    agent = OnCallAgent()
    print(f"Investigating with {agent.model}: {alert_text}\n")
    result = agent.investigate(alert_text, ns)
    t = result.tokens
    print(
        f"\nFinished in {result.seconds}s: {len(result.steps)} tool calls, {t['llm_calls']} LLM calls, "
        f"{t['input']} input tokens ({t['cached']} from cache), {t['output']} output tokens"
    )
    if result.error:
        print(f"ERROR: {result.error}")
    else:
        print(json.dumps(result.diagnosis, indent=2))
