"""Runs one scenario end to end: reset, inject, confirm broken, fix, wait, record."""

from __future__ import annotations

import time
from datetime import datetime, timezone
from pathlib import Path

from harness.checks import is_healthy, wait_until_healthy
from harness.fixers import Incident
from harness.kube import NAMESPACE, KubeError, ensure_safe_context, run
from harness.scenario import Scenario

BASE_DIR = Path(__file__).resolve().parent.parent / "k8s" / "base"
SUSTAIN_SECONDS = 20

KIND_ALIASES = {
    "deploy": "deployment",
    "deployments": "deployment",
    "deployment.apps": "deployment",
    "deployments.apps": "deployment",
    "svc": "service",
    "services": "service",
    "po": "pod",
    "pods": "pod",
}


def reset() -> None:
    """Delete the whole namespace and redeploy it from k8s/base."""
    run(
        f"kubectl delete namespace {NAMESPACE} --ignore-not-found --wait=true --timeout=180s",
        timeout=200,
    )
    run(f"kubectl apply -k {BASE_DIR}")
    ok, _, detail = wait_until_healthy(timeout=240, sustain=5)
    if not ok:
        raise KubeError(f"app did not become healthy after reset: {detail}")


def normalize_resource(resource: str) -> str:
    """'deploy/api', 'deployments.apps/api' and 'Deployment/api' all become 'deployment/api'."""
    resource = resource.strip().lower()
    if "/" not in resource:
        return resource
    kind, name = resource.split("/", 1)
    return f"{KIND_ALIASES.get(kind, kind)}/{name}"


def run_scenario(scenario: Scenario, fixer, log=print) -> dict:
    ensure_safe_context()
    result = {
        "scenario": scenario.id,
        "fixer": fixer.name,
        "started_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }

    log(f"[{scenario.id}] resetting app")
    reset()

    log(f"[{scenario.id}] injecting fault, then waiting {scenario.settle_seconds}s")
    for cmd in scenario.inject:
        run(cmd)
    time.sleep(scenario.settle_seconds)

    healthy, detail = is_healthy()
    result["broke"] = not healthy
    result["broken_state"] = detail
    if scenario.expect_break and healthy:
        log(f"[{scenario.id}] WARNING: the fault did not break anything")
        result.update(status="did_not_break", recovered=None, seconds_to_recover=None,
                      diagnosis_correct=None, actions=[])
        return result

    log(f"[{scenario.id}] handing incident to fixer '{fixer.name}'")
    incident = Incident(id=f"{scenario.id}-{int(time.time())}", alert=scenario.alert)
    t0 = time.monotonic()
    fix = fixer.handle(incident, scenario)
    fixer_seconds = round(time.monotonic() - t0, 1)

    correct = (
        fix.category == scenario.category
        and normalize_resource(fix.resource) == normalize_resource(scenario.resource)
    )

    if getattr(fixer, "diagnose_only", False):
        log(f"[{scenario.id}] diagnose-only fixer, so not waiting for a recovery")
        recovered, seconds_to_recover = None, None
        final = is_healthy()[1]
    else:
        remaining = max(scenario.timeout_seconds - (time.monotonic() - t0), 0)
        log(f"[{scenario.id}] waiting up to {remaining:.0f}s for a stable recovery")
        wait_started = time.monotonic() - t0
        recovered, healthy_after, final = wait_until_healthy(
            timeout=remaining + SUSTAIN_SECONDS, sustain=SUSTAIN_SECONDS
        )
        seconds_to_recover = round(wait_started + healthy_after, 1) if recovered else None

    result.update(
        status="ok",
        recovered=recovered,
        seconds_to_recover=seconds_to_recover,
        fixer_seconds=fixer_seconds,
        final_state=final,
        diagnosis={"category": fix.category, "resource": fix.resource, "summary": fix.summary},
        diagnosis_correct=correct,
        actions=fix.actions,
        details=fix.details,
    )
    log(f"[{scenario.id}] diagnosis_correct={correct} recovered={recovered}")
    return result
