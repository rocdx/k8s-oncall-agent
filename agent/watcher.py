"""The watcher: notices problems on its own and hands them to the agent.

Every few seconds it checks the cluster for symptoms (crash-looping pods, stuck
rollouts, missing replicas, a failing health check). A symptom must last FOR_SECONDS
before it counts, so a normal deploy doesn't page anyone. Everything firing at once
becomes one incident, which goes to the agent in fix mode. The watcher then keeps
watching until the symptoms clear, and writes an incident report.

  python -m agent.watcher                 watch and fix
  python -m agent.watcher --dry-run       watch, but the agent's actions change nothing
  python -m agent.watcher --diagnose-only watch and diagnose, never act
Stop it with Ctrl+C.
"""

from __future__ import annotations

import argparse
import json
import time
import urllib.request
from datetime import datetime
from pathlib import Path

from agent.k8s_tools import _api, _connect

NAMESPACE = "victim"
HEALTH_URL = "http://localhost:8080/health"
INTERVAL_SECONDS = 5
FOR_SECONDS = 20
COOLDOWN_SECONDS = 60
MAX_ATTEMPTS = 2
INCIDENT_DIR = Path(__file__).resolve().parent.parent / "incidents"


def now() -> str:
    return datetime.now().strftime("%H:%M:%S")


# ------------------------------------------------------------ symptoms


def _health_ok() -> bool:
    try:
        with urllib.request.urlopen(HEALTH_URL, timeout=3) as resp:
            return resp.status == 200
    except Exception:
        return False


def collect_symptoms(namespace: str = NAMESPACE) -> dict[str, str]:
    """Return {symptom key: alert text} for everything that looks wrong right now."""
    _connect()
    deployments = _api["apps"].list_namespaced_deployment(namespace).items
    if not deployments:
        return {}  # nothing deployed (for example, mid-reset), so nothing to alert on
    symptoms: dict[str, str] = {}

    for pod in _api["core"].list_namespaced_pod(namespace).items:
        owner = (pod.metadata.labels or {}).get("app", pod.metadata.name)
        for c in pod.status.container_statuses or []:
            waiting = c.state.waiting.reason if c.state and c.state.waiting else None
            if waiting == "CrashLoopBackOff" or (c.restart_count >= 3 and not c.ready):
                symptoms[f"crashloop:{owner}"] = (
                    f"KubePodCrashLooping: a pod of deployment {namespace}/{owner} is restarting repeatedly")

    for d in deployments:
        name, want, st = d.metadata.name, d.spec.replicas or 0, d.status
        if (st.updated_replicas or 0) < want or (st.replicas or 0) > want:
            symptoms[f"rollout:{name}"] = (
                f"KubeDeploymentRolloutStuck: deployment {namespace}/{name} rollout is not progressing")
        available = st.available_replicas or 0
        if available < want:
            symptoms[f"replicas:{name}"] = (
                f"KubeDeploymentReplicasMismatch: deployment {namespace}/{name} has {available} of {want} pods ready")

    if not _health_ok():
        symptoms["health:api"] = f"APIUnreachable: synthetic health check on {namespace}/api is failing"
    return symptoms


# ------------------------------------------------------------ incidents


def write_report(incident: dict) -> Path:
    INCIDENT_DIR.mkdir(exist_ok=True)
    base = INCIDENT_DIR / incident["id"]
    base.with_suffix(".json").write_text(json.dumps(incident, indent=2, default=str))

    lines = [f"# Incident {incident['id']}", "", f"**Status:** {incident['status']}", ""]
    t = incident["timeline"]
    lines += ["## Timeline", f"- First symptom: {t.get('first_symptom')}", f"- Alert fired: {t.get('alert_fired')}"]
    for i, attempt in enumerate(incident["attempts"], 1):
        lines.append(f"- Attempt {i}: agent finished at {attempt['finished']} ({attempt['seconds']}s)")
    if t.get("resolved"):
        lines.append(f"- Resolved: {t['resolved']} ({incident.get('seconds_to_resolve')}s after the alert, "
                     f"{incident.get('seconds_from_first_symptom')}s after the first symptom)")
    lines += ["", "## Alerts", *[f"- {a}" for a in incident["alerts"]], ""]

    for i, attempt in enumerate(incident["attempts"], 1):
        d = attempt.get("diagnosis") or {}
        lines += [f"## Attempt {i}", "",
                  f"**Diagnosis:** `{d.get('category')}` on `{d.get('resource')}`", "",
                  d.get("root_cause", attempt.get("error") or ""), "", "**Evidence:**",
                  *[f"- {e}" for e in d.get("evidence", [])], "", "**Actions (audit log):**"]
        lines += [f"- [{a['outcome']}] {a['tier']} `{a['action']}`: {a['detail']}" for a in attempt["actions"]] or ["- none"]
        r = attempt.get("remediation") or {}
        lines += ["", f"**Outcome:** {r.get('outcome')}: {r.get('summary', '')}", ""]
        proposals = [a for a in attempt["actions"] if a["outcome"] == "proposed"]
        if proposals:
            lines += ["**Waiting for human approval:**", *[f"- {a['detail']}" for a in proposals], ""]
        lines += ["**Investigation steps:** " + ", ".join(s["tool"] for s in attempt["steps"]), ""]

    md = base.with_suffix(".md")
    md.write_text("\n".join(lines))
    return md


def new_incident(alerts: list[str], first_symptom: float, fired: float) -> dict:
    incident = {
        "id": datetime.now().strftime("%Y%m%d-%H%M%S"),
        "status": "investigating",
        "alerts": alerts,
        "timeline": {"first_symptom": datetime.fromtimestamp(first_symptom).isoformat(timespec="seconds"),
                     "alert_fired": datetime.fromtimestamp(fired).isoformat(timespec="seconds")},
        "attempts": [],
        "fired_at": fired,
        "first_symptom_at": first_symptom,
    }
    return incident


def run_attempt(agent, incident: dict) -> None:
    alert_text = "\n".join(incident["alerts"])
    result = agent.investigate(alert_text, NAMESPACE)
    incident["attempts"].append({
        "finished": now(),
        "seconds": result.seconds,
        "diagnosis": result.diagnosis,
        "remediation": result.remediation,
        "actions": result.actions,
        "steps": [{"tool": s["tool"], "args": s["args"]} for s in result.steps],
        "tokens": result.tokens,
        "error": result.error,
    })


# ------------------------------------------------------------ the loop


def watch(mode: str = "fix", dry_run: bool = False, interval: int = INTERVAL_SECONDS,
          for_seconds: int = FOR_SECONDS, max_loops: int | None = None) -> None:
    from agent.agent import OnCallAgent  # imported here so tests can swap it out

    agent = OnCallAgent(mode=mode, dry_run=dry_run or None, verbose=True)
    print(f"{now()} watching namespace '{NAMESPACE}' every {interval}s "
          f"(alert after {for_seconds}s; agent {agent.model}, mode {mode}{', DRY RUN' if dry_run else ''})")
    first_seen: dict[str, float] = {}
    incident: dict | None = None
    quiet_until = 0.0
    loops = 0

    while max_loops is None or loops < max_loops:
        loops += 1
        t = time.time()
        try:
            symptoms = collect_symptoms()
        except Exception as exc:
            print(f"{now()} could not read the cluster: {exc}")
            time.sleep(interval)
            continue

        for key in list(first_seen):
            if key not in symptoms:
                del first_seen[key]
        for key in symptoms:
            first_seen.setdefault(key, t)

        # An open incident is resolved once every symptom has cleared.
        if incident and not symptoms:
            incident["status"] = "resolved"
            incident["timeline"]["resolved"] = datetime.fromtimestamp(t).isoformat(timespec="seconds")
            incident["seconds_to_resolve"] = round(t - incident["fired_at"], 1)
            incident["seconds_from_first_symptom"] = round(t - incident["first_symptom_at"], 1)
            report = write_report(incident)
            print(f"{now()} RESOLVED {incident['id']} {incident['seconds_to_resolve']}s after the alert. Report: {report}")
            incident = None

        firing = {k: v for k, v in symptoms.items() if t - first_seen[k] >= for_seconds}
        if firing and t >= quiet_until:
            if incident is None:
                incident = new_incident(sorted(set(firing.values())), min(first_seen[k] for k in firing), t)
                print(f"{now()} ALERT {incident['id']}:")
                for a in incident["alerts"]:
                    print(f"           {a}")
            if incident["status"] == "needs_human":
                pass  # already escalated; wait for a human or for the symptoms to clear
            elif len(incident["attempts"]) >= MAX_ATTEMPTS:
                incident["status"] = "needs_human"
                report = write_report(incident)
                print(f"{now()} ESCALATED {incident['id']}: still failing after {MAX_ATTEMPTS} attempts, "
                      f"a human needs to take over. Report: {report}")
            else:
                print(f"{now()} handing {incident['id']} to the agent (attempt {len(incident['attempts']) + 1})")
                run_attempt(agent, incident)
                last = incident["attempts"][-1]
                outcome = (last.get("remediation") or {}).get("outcome") or last.get("error") or "diagnosed only"
                if mode == "diagnose" or last.get("error") or outcome in ("proposed_for_approval", "unable_to_fix"):
                    # The agent can't (or won't) fix this one itself, so retrying won't help.
                    incident["status"] = "needs_human"
                    report = write_report(incident)
                    print(f"{now()} NEEDS A HUMAN {incident['id']} ({outcome}). Report: {report}")
                else:
                    incident["status"] = "monitoring"
                    write_report(incident)
                    print(f"{now()} agent finished ({outcome}); watching for recovery")
                quiet_until = time.time() + COOLDOWN_SECONDS

        time.sleep(max(0.0, interval - (time.time() - t)))


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m agent.watcher")
    parser.add_argument("--dry-run", action="store_true", help="the agent's actions are validated but not applied")
    parser.add_argument("--diagnose-only", action="store_true", help="diagnose incidents but never act")
    parser.add_argument("--interval", type=int, default=INTERVAL_SECONDS)
    parser.add_argument("--for-seconds", type=int, default=FOR_SECONDS)
    args = parser.parse_args()
    try:
        watch(mode="diagnose" if args.diagnose_only else "fix", dry_run=args.dry_run,
              interval=args.interval, for_seconds=args.for_seconds)
    except KeyboardInterrupt:
        print(f"\n{now()} watcher stopped")


if __name__ == "__main__":
    main()
