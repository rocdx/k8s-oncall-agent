"""Fixers: anything that gets handed an incident and tries to resolve it.

Today these are simple baselines. Later the LLM agent becomes one more fixer
with the same handle() method, so the harness scores everything the same way.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from harness.kube import NAMESPACE, kubectl_json, run
from harness.scenario import Scenario


@dataclass
class Incident:
    id: str
    alert: str
    namespace: str = NAMESPACE


@dataclass
class FixResult:
    category: str = "unknown"
    resource: str = ""
    summary: str = ""
    actions: list[str] = field(default_factory=list)
    details: dict = field(default_factory=dict)


class NoopFixer:
    """Does nothing. Shows which failures heal on their own (none should)."""

    name = "noop"

    def handle(self, incident: Incident, scenario: Scenario) -> FixResult:
        return FixResult(summary="did nothing")


class OracleFixer:
    """Cheats by reading the answer key. Only used to check that the harness works."""

    name = "oracle"

    def handle(self, incident: Incident, scenario: Scenario) -> FixResult:
        for cmd in scenario.oracle_fix:
            run(cmd)
        return FixResult(
            category=scenario.category,
            resource=scenario.resource,
            summary="applied the known fix",
            actions=list(scenario.oracle_fix),
        )


class NaiveFixer:
    """'Have you tried turning it off and on again?' Deletes every pod that isn't ready."""

    name = "naive"

    def handle(self, incident: Incident, scenario: Scenario) -> FixResult:
        pods = kubectl_json(f"get pods -n {incident.namespace}")["items"]
        actions = []
        for pod in pods:
            if not _pod_ready(pod):
                cmd = f"kubectl delete pod {pod['metadata']['name']} -n {incident.namespace} --wait=false"
                run(cmd, check=False)
                actions.append(cmd)
        return FixResult(summary=f"deleted {len(actions)} unready pod(s)", actions=actions)


class AgentFixer:
    """The LLM on-call agent in diagnose-only mode: it investigates but changes nothing."""

    name = "agent"
    diagnose_only = True
    mode = "diagnose"

    def __init__(self) -> None:
        self._agent = None

    def handle(self, incident: Incident, scenario: Scenario) -> FixResult:
        if self._agent is None:
            # Imported here, not at the top, so the other fixers work without an LLM.
            from agent.agent import OnCallAgent

            self._agent = OnCallAgent(mode=self.mode)
        investigation = self._agent.investigate(incident.alert, incident.namespace)
        diagnosis = investigation.diagnosis or {}
        changes = [a for a in investigation.actions if a["outcome"] in ("executed", "approved")]
        return FixResult(
            category=diagnosis.get("category", "unknown"),
            resource=diagnosis.get("resource", ""),
            summary=diagnosis.get("root_cause") or investigation.error or "",
            actions=[f"{a['action']}: {a['detail']}" for a in changes],
            details={
                "proposed_fix": diagnosis.get("proposed_fix"),
                "evidence": diagnosis.get("evidence", []),
                "error": investigation.error,
                "tool_calls": len(investigation.steps),
                "seconds": investigation.seconds,
                "tokens": investigation.tokens,
                "remediation": investigation.remediation,
                "audit_log": investigation.actions,
                "steps": investigation.steps,
            },
        )


class AgentFixFixer(AgentFixer):
    """The LLM on-call agent in fix mode: it diagnoses, then remediates through the action policy."""

    name = "agent-fix"
    diagnose_only = False
    mode = "fix"


def _pod_ready(pod: dict) -> bool:
    for condition in pod.get("status", {}).get("conditions", []):
        if condition["type"] == "Ready":
            return condition["status"] == "True"
    return False


FIXERS = {f.name: f for f in (NoopFixer(), OracleFixer(), NaiveFixer(), AgentFixer(), AgentFixFixer())}
