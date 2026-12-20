"""The on-call agent: give an LLM the alert and the read-only tools, let it
investigate step by step, and collect a structured diagnosis. In "fix" mode it then
goes on to remediate, with every action passing through the policy in agent/actions.py.

Which LLM it uses is set in .env (see agent/llm.py): LLM_PROVIDER, CLAUDE_MODEL, GEMINI_MODEL.

Run it by hand against the live cluster:
  python -m agent.agent "KubePodCrashLooping: a pod of deployment victim/api is restarting repeatedly"
  python -m agent.agent --fix "KubePodCrashLooping: a pod of deployment victim/api is restarting repeatedly"
  python -m agent.agent --fix --dry-run "..."
"""

from __future__ import annotations

import json
import sys
import time
from dataclasses import dataclass, field

from dotenv import load_dotenv

from agent.actions import ACTION_DECLARATIONS, ACTIONS, ActionPolicy, wait_and_check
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
            "proposed_fix": {"type": "string", "description": "What should be done to fix it. Do not do it yet."},
        },
        "required": ["category", "resource", "root_cause", "evidence", "proposed_fix"],
    },
}


REMEDIATION_PROMPT = """

After you submit your diagnosis, you will be asked to fix the problem. Rules for fixing:
- Fix the root cause from your diagnosis, not the symptom. Use the smallest, most reversible fix.
- If a recent deploy broke something, rolling it back is the standard first fix.
- SAFE actions run immediately: rollout_undo, scale_deployment, restart_deployment.
- RISKY actions are only proposed for a human to approve: patch_service_selector, set_env_var,
  set_memory_limit. If the right fix is risky, propose it once and finish with proposed_for_approval.
- Never restart or change components that are not the root cause.
- Never raise a memory limit to hide a memory leak.
- If the real fix needs something none of your actions can do (for example, changing a Secret or
  ConfigMap), don't pretend another action fixes it. You may apply a safe action that restores
  service in the meantime, but finish with unable_to_fix and say exactly what a human must change.
- After a safe action, use wait_and_check to confirm recovery. If it did not work, you may try
  one more fix; otherwise finish with unable_to_fix so a human takes over.
- Finish by calling finish_remediation exactly once."""

REMEDIATION_BUDGET = 8


@dataclass
class Investigation:
    diagnosis: dict | None
    steps: list[dict] = field(default_factory=list)
    seconds: float = 0.0
    error: str | None = None
    tokens: dict = field(default_factory=dict)
    remediation: dict | None = None
    actions: list[dict] = field(default_factory=list)


def _empty_tokens() -> dict:
    return {"llm_calls": 0, "input": 0, "output": 0, "thinking": 0, "cached": 0}


class OnCallAgent:
    def __init__(self, mode: str = "diagnose", max_tool_calls: int = MAX_TOOL_CALLS, verbose: bool = True,
                 dry_run: bool | None = None, approve_risky: bool | None = None):
        if mode not in ("diagnose", "fix"):
            raise ValueError("mode must be 'diagnose' or 'fix'")
        load_dotenv()
        self.mode = mode
        self.dry_run = dry_run
        self.approve_risky = approve_risky
        # Least privilege: in diagnose mode the model is never even told the action tools exist.
        tools = TOOL_DECLARATIONS + [SUBMIT_DECLARATION]
        system = SYSTEM_PROMPT
        if mode == "fix":
            tools = tools + ACTION_DECLARATIONS
            system = SYSTEM_PROMPT + REMEDIATION_PROMPT
        self.llm = make_llm(system, tools)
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
        self.policy = ActionPolicy(dry_run=self.dry_run, approve_risky=self.approve_risky)
        start = time.monotonic()
        result = self._run(alert, namespace)
        result.seconds = round(time.monotonic() - start, 1)
        result.tokens = dict(self._tokens)
        result.actions = self.policy.audit_log()
        return result

    def _run_tool(self, name: str, args: dict) -> str:
        if name in ACTIONS:
            return self.policy.handle(name, args)
        if name == "wait_and_check":
            return wait_and_check(args.get("namespace", ""), args.get("seconds", 30))
        return run_tool(name, args)

    def _check_finish(self, args: dict) -> str | None:
        """The outcome the agent reports must match what the audit log says actually happened."""
        outcome = args.get("outcome")
        records = self.policy.records
        if outcome == "fixed" and not any(r.outcome in ("executed", "approved") for r in records):
            return ("you reported 'fixed', but no change was applied. Apply a fix, "
                    "or finish with a different outcome.")
        if outcome == "proposed_for_approval" and not any(r.outcome == "proposed" for r in records):
            return ("you reported 'proposed_for_approval', but nothing has been proposed. Call the risky "
                    "action (for example patch_service_selector) so the exact change is filed for a human, "
                    "then finish.")
        return None

    def _run(self, alert: str, namespace: str) -> Investigation:
        steps: list[dict] = []
        diagnosis: dict | None = None
        remediation_steps = 0
        nudged = False
        self.llm.start(f"ALERT: {alert}\nNamespace: {namespace}\nInvestigate and submit your diagnosis.")

        for _ in range(self.max_tool_calls + REMEDIATION_BUDGET + 4):
            try:
                turn = self._step()
            except QuotaExhausted as exc:
                return Investigation(diagnosis, steps, error=f"quota exhausted: {exc}")
            except Exception as exc:
                return Investigation(diagnosis, steps, error=f"LLM call failed: {exc.__class__.__name__}: {exc}")

            if not turn.calls:
                if nudged:
                    break
                finish = "finish_remediation" if diagnosis else "submit_diagnosis"
                self._log(f"  (model answered without calling {finish}; reminding it)")
                self.llm.add_user_text(f"Please continue by calling {finish}.")
                nudged = True
                continue

            results = []
            for call in turn.calls:
                if call.name == "submit_diagnosis" and diagnosis is None:
                    diagnosis = call.args
                    self.policy.set_diagnosis(diagnosis)
                    self._log(f"  -> submit_diagnosis: {diagnosis.get('category')} {diagnosis.get('resource')}")
                    if self.mode == "diagnose":
                        return Investigation(diagnosis, steps)
                    if diagnosis.get("category") == "no_issue":
                        self._log("  (no_issue: nothing to fix, so no actions are allowed)")
                        return Investigation(diagnosis, steps, remediation={
                            "outcome": "no_action_needed", "summary": "Diagnosed no_issue; took no action."})
                    output = ("Diagnosis recorded. Now fix the root cause using the action tools, "
                              "confirm with wait_and_check, then call finish_remediation.")
                elif call.name == "finish_remediation":
                    problem = "Submit your diagnosis first." if diagnosis is None else self._check_finish(call.args)
                    if problem:
                        self._log(f"  -> finish_remediation({call.args.get('outcome')}) rejected: {problem}")
                        output = f"REJECTED: {problem}"
                    else:
                        self._log(f"  -> finish_remediation: {call.args.get('outcome')}")
                        return Investigation(diagnosis, steps, remediation=call.args)
                else:
                    over_budget = (remediation_steps >= REMEDIATION_BUDGET) if diagnosis else (len(steps) >= self.max_tool_calls)
                    if over_budget:
                        finish = "finish_remediation" if diagnosis else "submit_diagnosis"
                        output = f"Tool budget used up. Call {finish} now."
                    else:
                        arg_text = ", ".join(f"{k}={v}" for k, v in call.args.items())
                        self._log(f"  -> {call.name}({arg_text})")
                        output = self._run_tool(call.name, call.args)
                        if call.name in ACTIONS:
                            self._log(f"     {output.split('.')[0]}")
                        steps.append({"tool": call.name, "args": call.args, "result": output[:1500],
                                      "phase": "remediate" if diagnosis else "investigate"})
                        if diagnosis:
                            remediation_steps += 1
                results.append((call, output))
            self.llm.add_tool_results(results)

        error = "agent never finished remediation" if diagnosis else "agent never submitted a diagnosis"
        return Investigation(diagnosis, steps, error=error)


if __name__ == "__main__":
    flags = {a for a in sys.argv[1:] if a.startswith("--")}
    rest = [a for a in sys.argv[1:] if not a.startswith("--")]
    if not rest:
        sys.exit('usage: python -m agent.agent [--fix] [--dry-run] [--approve-risky] "ALERT TEXT" [namespace]')
    agent = OnCallAgent(
        mode="fix" if "--fix" in flags else "diagnose",
        dry_run=True if "--dry-run" in flags else None,
        approve_risky=True if "--approve-risky" in flags else None,
    )
    alert_text = rest[0]
    ns = rest[1] if len(rest) > 1 else "victim"
    print(f"Investigating with {agent.model} (mode: {agent.mode}): {alert_text}\n")
    result = agent.investigate(alert_text, ns)
    t = result.tokens
    print(
        f"\nFinished in {result.seconds}s: {len(result.steps)} tool calls, {t['llm_calls']} LLM calls, "
        f"{t['input']} input tokens ({t['cached']} from cache), {t['output']} output tokens"
    )
    if result.error:
        print(f"ERROR: {result.error}")
    print("\nDIAGNOSIS")
    print(json.dumps(result.diagnosis, indent=2))
    if agent.mode == "fix":
        print("\nREMEDIATION")
        print(json.dumps(result.remediation, indent=2))
        print("\nAUDIT LOG (every action request, allowed or not)")
        for a in result.actions:
            print(f"  [{a['outcome'].upper()}] {a['tier']} {a['action']}: {a['detail']}")
