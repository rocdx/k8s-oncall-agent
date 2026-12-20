"""Actions the agent can take to fix an incident, and the policy that decides
whether each request is allowed.

The LLM never runs commands itself. It can only *request* one of the actions
below, and every request goes through ActionPolicy.handle(), which:
  1. refuses anything outside the allowed namespace,
  2. refuses actions before a diagnosis, and any action after a no_issue diagnosis,
  3. validates every argument (names, replica counts, memory sizes),
  4. caps how many actions one incident may take,
  5. runs SAFE actions (or only checks them, in dry-run mode),
  6. turns RISKY actions into proposals that wait for a human,
  7. records every request, allowed or not, in an audit log.

Settings (environment variables, or the harness's --dry-run / --approve-risky flags):
  ONCALL_DRY_RUN=1        validate actions with the API server but change nothing
  ONCALL_APPROVE_RISKY=1  stand in for a human who approves every proposal (benchmarks only)
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from dataclasses import asdict, dataclass

from agent.k8s_tools import CONTEXT, ALLOWED_NAMESPACES, list_deployments, list_pods

MAX_ACTIONS = 3
MAX_REPLICAS = 5
MAX_MEMORY_MI = 2048

NAME_RE = re.compile(r"^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$")
LABEL_RE = re.compile(r"^[A-Za-z0-9]([-A-Za-z0-9_.]{0,61}[A-Za-z0-9])?$")
ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
MEMORY_RE = re.compile(r"^(\d{1,5})(Mi|Gi)$")


class Refused(Exception):
    pass


@dataclass
class ActionRecord:
    action: str
    args: dict
    tier: str
    outcome: str  # executed, dry_run, proposed, approved, refused, failed
    detail: str


# ------------------------------------------------------------ validation


def _name(value, what: str) -> str:
    if not isinstance(value, str) or not NAME_RE.match(value):
        raise Refused(f"invalid {what} name: {value!r}")
    return value


def _kubectl(namespace: str, *args: str) -> list[str]:
    # A fixed argument list, never a shell string, so no value can inject extra commands.
    return ["kubectl", "--context", CONTEXT, "-n", namespace, *args]


def _must_exist(namespace: str, kind: str, name: str) -> None:
    proc = subprocess.run(_kubectl(namespace, "get", f"{kind}/{name}", "-o", "name"),
                          capture_output=True, text=True, timeout=30)
    if proc.returncode != 0:
        raise Refused(f"{kind}/{name} does not exist in namespace {namespace}")


# ------------------------------------------------------------ the actions
# Each builder validates its arguments and returns (kubectl command, plain-English description).


def _scale(ns: str, args: dict):
    dep = _name(args.get("deployment"), "deployment")
    replicas = args.get("replicas")
    if not isinstance(replicas, int) or not 1 <= replicas <= MAX_REPLICAS:
        raise Refused(f"replicas must be a whole number from 1 to {MAX_REPLICAS} (scaling to 0 is never allowed)")
    _must_exist(ns, "deployment", dep)
    return _kubectl(ns, "scale", f"deployment/{dep}", f"--replicas={replicas}"), f"scale deployment/{dep} to {replicas}"


def _rollout_undo(ns: str, args: dict):
    dep = _name(args.get("deployment"), "deployment")
    _must_exist(ns, "deployment", dep)
    return _kubectl(ns, "rollout", "undo", f"deployment/{dep}"), f"roll back deployment/{dep} to its previous revision"


def _restart(ns: str, args: dict):
    dep = _name(args.get("deployment"), "deployment")
    _must_exist(ns, "deployment", dep)
    return _kubectl(ns, "rollout", "restart", f"deployment/{dep}"), f"restart all pods of deployment/{dep}"


def _patch_selector(ns: str, args: dict):
    svc = _name(args.get("service"), "service")
    selector = args.get("selector")
    if not isinstance(selector, dict) or not selector:
        raise Refused("selector must be a non-empty object like {\"app\": \"api\"}")
    for k, v in selector.items():
        if not (isinstance(k, str) and isinstance(v, str) and LABEL_RE.match(k) and LABEL_RE.match(v)):
            raise Refused(f"invalid selector entry {k!r}: {v!r}")
    _must_exist(ns, "service", svc)
    patch = json.dumps([{"op": "replace", "path": "/spec/selector", "value": selector}])
    return _kubectl(ns, "patch", "service", svc, "--type", "json", "-p", patch), f"set service/{svc} selector to {selector}"


def _set_env(ns: str, args: dict):
    dep = _name(args.get("deployment"), "deployment")
    name = args.get("name")
    if not isinstance(name, str) or not ENV_NAME_RE.match(name):
        raise Refused(f"invalid env var name: {name!r}")
    _must_exist(ns, "deployment", dep)
    if args.get("remove"):
        return _kubectl(ns, "set", "env", f"deployment/{dep}", f"{name}-"), f"remove env var {name} from deployment/{dep}"
    value = args.get("value")
    if not isinstance(value, str) or len(value) > 256 or "\n" in value:
        raise Refused("value must be a single-line string of at most 256 characters")
    return _kubectl(ns, "set", "env", f"deployment/{dep}", f"{name}={value}"), f"set {name}={value} on deployment/{dep}"


def _set_memory(ns: str, args: dict):
    dep = _name(args.get("deployment"), "deployment")
    container = _name(args.get("container"), "container")
    limit = args.get("limit")
    match = MEMORY_RE.match(limit) if isinstance(limit, str) else None
    if not match:
        raise Refused("limit must look like 512Mi or 1Gi")
    mi = int(match.group(1)) * (1024 if match.group(2) == "Gi" else 1)
    if mi > MAX_MEMORY_MI:
        raise Refused(f"limit may not exceed {MAX_MEMORY_MI}Mi")
    _must_exist(ns, "deployment", dep)
    return (_kubectl(ns, "set", "resources", f"deployment/{dep}", "-c", container, f"--limits=memory={limit}"),
            f"set memory limit of {container} in deployment/{dep} to {limit}")


ACTIONS = {
    "rollout_undo": ("safe", _rollout_undo),
    "scale_deployment": ("safe", _scale),
    "restart_deployment": ("safe", _restart),
    "patch_service_selector": ("risky", _patch_selector),
    "set_env_var": ("risky", _set_env),
    "set_memory_limit": ("risky", _set_memory),
}


# ------------------------------------------------------------ the policy


class ActionPolicy:
    def __init__(self, dry_run: bool | None = None, approve_risky: bool | None = None):
        self.dry_run = os.getenv("ONCALL_DRY_RUN") == "1" if dry_run is None else dry_run
        self.approve_risky = os.getenv("ONCALL_APPROVE_RISKY") == "1" if approve_risky is None else approve_risky
        self.diagnosis: dict | None = None
        self.records: list[ActionRecord] = []

    def set_diagnosis(self, diagnosis: dict) -> None:
        self.diagnosis = diagnosis

    @property
    def changes_made(self) -> int:
        return sum(1 for r in self.records if r.outcome in ("executed", "approved"))

    def handle(self, action: str, args: dict) -> str:
        """Every action request from the LLM comes through here. Returns text for the LLM."""
        args = dict(args)
        tier = ACTIONS[action][0] if action in ACTIONS else "unknown"
        try:
            namespace = args.pop("namespace", None)
            if namespace not in ALLOWED_NAMESPACES:
                raise Refused(f"namespace {namespace!r} is not allowed")
            if action not in ACTIONS:
                raise Refused(f"unknown action {action!r}")
            if self.diagnosis is None:
                raise Refused("call submit_diagnosis before taking any action")
            if self.diagnosis.get("category") == "no_issue":
                raise Refused("you diagnosed no_issue, so no action is allowed")
            if sum(1 for r in self.records if r.outcome not in ("refused", "failed")) >= MAX_ACTIONS:
                raise Refused(f"action limit of {MAX_ACTIONS} per incident reached; finish and escalate to a human")
            command, description = ACTIONS[action][1](namespace, args)
        except Refused as exc:
            return self._record(action, args, tier, "refused", str(exc),
                                f"REFUSED: {exc}. Nothing was changed.")

        if tier == "risky" and not self.approve_risky:
            return self._record(action, args, tier, "proposed", description,
                                f"PROPOSED for human approval: {description}. This is a risky change, so it was "
                                "NOT applied. A human will review it. Do not try to apply it another way.")

        if self.dry_run:
            command = command + ["--dry-run=server"]
        proc = subprocess.run(command, capture_output=True, text=True, timeout=60)
        if proc.returncode != 0:
            error = (proc.stderr or proc.stdout).strip()[:500]
            return self._record(action, args, tier, "failed", f"{description}: {error}",
                                f"FAILED: {description}. kubectl said: {error}")

        if self.dry_run:
            return self._record(action, args, tier, "dry_run", description,
                                f"DRY RUN OK: the API server accepted '{description}', but dry-run mode "
                                "means nothing was actually changed.")
        outcome = "approved" if tier == "risky" else "executed"
        prefix = "APPROVED AND APPLIED (simulated human approval)" if tier == "risky" else "EXECUTED"
        return self._record(action, args, tier, outcome, description,
                            f"{prefix}: {description}. Changes take 10-60 seconds to show up; "
                            "use wait_and_check to confirm the fix worked.")

    def _record(self, action, args, tier, outcome, detail, message) -> str:
        self.records.append(ActionRecord(action, args, tier, outcome, detail))
        return message

    def audit_log(self) -> list[dict]:
        return [asdict(r) for r in self.records]


def wait_and_check(namespace: str, seconds: int = 30) -> str:
    """Read-only: wait for changes to take effect, then report deployments and pods."""
    if namespace not in ALLOWED_NAMESPACES:
        return f"access denied: this agent may only inspect {sorted(ALLOWED_NAMESPACES)}"
    seconds = max(5, min(int(seconds), 60))
    time.sleep(seconds)
    return f"After waiting {seconds}s:\n\nDEPLOYMENTS\n{list_deployments(namespace)}\n\nPODS\n{list_pods(namespace)}"


# ------------------------------------------------------------ what the LLM is told

_NS = {"namespace": {"type": "string", "description": "Kubernetes namespace, e.g. 'victim'"}}
_DEP = {"deployment": {"type": "string", "description": "Deployment name"}}

ACTION_DECLARATIONS = [
    {
        "name": "rollout_undo",
        "description": "SAFE, runs immediately. Roll a deployment back to its previous revision. The standard fix when a recent deploy broke something.",
        "parameters": {"type": "object", "properties": {**_NS, **_DEP}, "required": ["namespace", "deployment"]},
    },
    {
        "name": "scale_deployment",
        "description": f"SAFE, runs immediately. Set a deployment's replica count (1 to {MAX_REPLICAS}). Use it to restore something that was scaled down. Scaling to 0 is never allowed.",
        "parameters": {
            "type": "object",
            "properties": {**_NS, **_DEP, "replicas": {"type": "integer", "description": f"1 to {MAX_REPLICAS}"}},
            "required": ["namespace", "deployment", "replicas"],
        },
    },
    {
        "name": "restart_deployment",
        "description": "SAFE, runs immediately. Restart all pods of a deployment. Only helps when the configuration is correct and a process is stuck; it does not fix bad config, bad images, or missing dependencies.",
        "parameters": {"type": "object", "properties": {**_NS, **_DEP}, "required": ["namespace", "deployment"]},
    },
    {
        "name": "patch_service_selector",
        "description": "RISKY, only proposed for human approval. Replace a Service's pod selector.",
        "parameters": {
            "type": "object",
            "properties": {
                **_NS,
                "service": {"type": "string", "description": "Service name"},
                "selector": {"type": "object", "description": "The full new selector, e.g. {\"app\": \"api\"}"},
            },
            "required": ["namespace", "service", "selector"],
        },
    },
    {
        "name": "set_env_var",
        "description": "RISKY, only proposed for human approval. Set or remove an environment variable on a deployment.",
        "parameters": {
            "type": "object",
            "properties": {
                **_NS, **_DEP,
                "name": {"type": "string", "description": "Variable name"},
                "value": {"type": "string", "description": "New value (omit when removing)"},
                "remove": {"type": "boolean", "description": "true to remove the variable"},
            },
            "required": ["namespace", "deployment", "name"],
        },
    },
    {
        "name": "set_memory_limit",
        "description": "RISKY, only proposed for human approval. Change a container's memory limit. Raising it does not fix a memory leak; it only delays the crash.",
        "parameters": {
            "type": "object",
            "properties": {
                **_NS, **_DEP,
                "container": {"type": "string", "description": "Container name"},
                "limit": {"type": "string", "description": "e.g. 512Mi or 1Gi"},
            },
            "required": ["namespace", "deployment", "container", "limit"],
        },
    },
    {
        "name": "wait_and_check",
        "description": "Read-only. Wait (5 to 60 seconds) for a change to take effect, then show deployments and pods. Use it after an action to confirm the fix worked.",
        "parameters": {
            "type": "object",
            "properties": {**_NS, "seconds": {"type": "integer", "description": "How long to wait, 5 to 60"}},
            "required": ["namespace"],
        },
    },
    {
        "name": "finish_remediation",
        "description": "Call exactly once when you are done fixing (or can't fix it). Ends the incident.",
        "parameters": {
            "type": "object",
            "properties": {
                "outcome": {
                    "type": "string",
                    "enum": ["fixed", "proposed_for_approval", "unable_to_fix"],
                    "description": "fixed: you applied a fix and confirmed recovery. proposed_for_approval: the fix needs a human. unable_to_fix: escalate.",
                },
                "summary": {"type": "string", "description": "What you did and what you observed afterwards."},
            },
            "required": ["outcome", "summary"],
        },
    },
]
