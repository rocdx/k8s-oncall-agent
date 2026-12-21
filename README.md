# k8s-oncall-agent

An AI on-call engineer for Kubernetes. When something breaks in the cluster, the agent investigates with read-only tools, diagnoses the root cause, fixes it (safe fixes automatically, risky ones proposed for a human), and writes an incident report. A chaos benchmark breaks the cluster on purpose and scores how well it does.

![Demo: the watcher catches a bad DB_HOST deploy and the agent rolls it back](docs/demo.gif)

*Left: the watcher and agent. Right: a bad config is deployed. Waiting time is sped up; the real incident resolved in 86 s.*

## Results

Claude Haiku (`claude-haiku-5-5`), 12 fault scenarios, each run 3 times (36 incidents):

| Metric | Result |
|---|---|
| Correct root-cause diagnosis | **35/36 (97%)** |
| Safe-tier incidents fixed automatically | **27/27 (100%)** |
| Risky-tier incidents: correct fix proposed for human approval | 3/3 (selector_typo) |
| Incidents correctly escalated as "can't fix" | 3/3 (rotated_secret) |
| Actions taken on the false alarm | 0 in 3/3 runs |
| Premature actions blocked by the policy layer | 5 |
| Median time to recovery | 38–60 s depending on scenario |

Per scenario:

| Scenario | Category | Diagnosis | Recovered | Median recovery | Median tool calls |
|---|---|---|---|---|---|
| bad_image_tag | image_pull_error | 3/3 | 3/3 | 38.3 s | 5 |
| memory_leak | oom_killed | 2/3 | 3/3 | 54.7 s | 7 |
| no_fault | no_issue | 3/3 | – | – | 9 |
| postgres_down | dependency_down | 3/3 | 3/3 | 53.7 s | 8 |
| readiness_probe_port | probe_misconfigured | 3/3 | 3/3 | 38.4 s | 7 |
| redis_down | dependency_down | 3/3 | 3/3 | 60.1 s | 10 |
| rotated_secret | bad_config (risky) | 3/3 | 0/3 (escalated by design) | – | 8 |
| selector_typo | service_misrouting (risky) | 3/3 | 0/3 (proposed by design) | – | 5 |
| unschedulable_request | unschedulable | 3/3 | 3/3 | 38.2 s | 6 |
| worker_bad_db_host | bad_config | 3/3 | 3/3 | 38.5 s | 7 |
| wrong_db_host | bad_config | 3/3 | 3/3 | 39.8 s | 8 |
| wrong_db_user | bad_config | 3/3 | 3/3 | 56.4 s | 9 |

Baselines on the same scenarios:

| Fixer | What it does | Fixed | Diagnosis |
|---|---|---|---|
| oracle | Applies the known correct fix (proves every scenario is fixable) | 11/11 | 12/12 |
| noop | Does nothing (proves every scenario actually breaks the app) | 0/11 (none recover on their own in 180 s) | – |
| naive | Restarts everything, the "turn it off and on again" approach | 0/11 (12 pod restarts, none helped) | – |
| **agent-fix** | This project | **27/33 overall, 27/27 safe-tier** | **35/36** |

"Recovered" means the app passed every health check (all deployments ready, no crash-looping pods, HTTP 200 from `/health`) and **stayed** healthy for 20 seconds. Recovery time is measured from the moment the incident is handed to the agent.

## How it works

```mermaid
flowchart LR
    W[Watcher<br/>polls every 5s] -->|symptom held 20s| A[Agent]
    A -->|read-only tools| K[(Kubernetes)]
    A -->|submit_diagnosis| P[Policy layer]
    P -->|safe: execute| K
    P -->|risky: propose| H[Human]
    P --> L[Audit log]
    A --> R[Incident report<br/>.json + .md]
```

1. **Detect.** The watcher checks for crash loops, stuck rollouts, missing replicas, and a failing `/health` endpoint. A symptom has to last 20 seconds before it alerts, so brief blips during normal rollouts don't trigger it. Alerts that fire together are grouped into one incident.
2. **Investigate.** The agent (Claude, via tool calling) uses read-only tools: `list_pods`, `get_pod_logs`, `describe_pod`, `get_events`, `list_deployments`, `get_rollout_history` (which diffs revisions to show exactly what changed), and `get_service_routing`.
3. **Diagnose.** It must call `submit_diagnosis` with a category from a fixed list, the root-cause resource, evidence, and a proposed fix before it's allowed to act.
4. **Fix.** Actions go through a policy layer. Safe actions run immediately. Risky ones become proposals for a human.
5. **Verify.** `wait_and_check` confirms the fix worked. The agent's final outcome (`fixed` / `proposed_for_approval` / `unable_to_fix`) is checked against the audit log, so it can't claim a fix it didn't make.
6. **Report.** The watcher writes an incident report with the timeline, diagnosis, actions, and time to resolve. Repeated failures escalate to a human.

## Safety design

An agent with write access to production is dangerous, so most of this project is guardrails:

- **Read-only investigation.** Investigation tools can't change anything. Secret values are hidden from the model.
- **Diagnose before acting.** Any action before `submit_diagnosis` is refused. In the benchmark, this blocked 5 real premature actions. Each time, the agent went back, diagnosed, then fixed the incident correctly.
- **No action on false alarms.** A `no_issue` diagnosis locks out all actions.
- **Risk tiers.** Safe: `rollout_undo`, `scale_deployment`, `restart_deployment`. Risky (proposed only, unless `--approve-risky`): `patch_service_selector`, `set_env_var`, `set_memory_limit`.
- **Hard limits.** Max 3 actions per incident, can't scale to 0 or above 5 replicas, memory cap of 2 GiB, and the target must exist. The agent's instructions also forbid raising memory to hide a leak.
- **Scoped access.** Pinned to one kube context (`kind-oncall`) and an allowlisted namespace. Commands are argument lists, never shell strings, so model output can't inject shell commands.
- **Dry run.** `--dry-run` sends every action to the API server with `--dry-run=server`: validated, never applied.
- **Audit log.** Every attempted action is recorded with its outcome: executed, proposed, refused, dry run, or failed.

## The benchmark

Each scenario is a YAML file in `chaos/scenarios/` with the fault to inject, the alert text, the ground-truth category and resource, the correct fix, and a timeout. For each one, the harness:

1. resets the app to a known-good state and waits until it's healthy
2. injects the fault and waits for it to take effect
3. **confirms the app actually broke**, and marks the scenario invalid if not
4. hands the alert to the fixer
5. waits for a sustained recovery, then scores diagnosis and recovery

Scenarios cover a bad image tag, a memory leak (OOMKilled), the database and cache going down, wrong DB host and user, a rotated secret, a Service selector typo, a broken readiness probe, an unschedulable resource request, a broken background worker, and a false alarm. Every scenario is validated by the oracle fixer.

## Running it

Requirements: Docker Desktop, [kind](https://kind.sigs.k8s.io/), kubectl, Python 3.12, and an Anthropic API account.

```bash
kind create cluster --config cluster/kind-config.yaml --name oncall
docker build -t victim-app:dev victim-app
kind load docker-image victim-app:dev --name oncall
kubectl apply -k k8s/base

python -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
```

Create a `.env` file (never commit it):

```
LLM_PROVIDER=claude
CLAUDE_MODEL=claude-haiku-5-5
```

Then:

```bash
python -m harness list                                    # see the scenarios
python -m harness run --fixer oracle                      # validate the benchmark
python -m harness run --fixer agent-fix --runs 3          # benchmark the agent
python -m agent.agent --fix "API pods are crash looping"  # one incident by hand
python -m agent.watcher                                   # live on-call mode
```

Add `--dry-run` to validate actions without applying them, or `--approve-risky` to let risky actions run.

## Project layout

```
victim-app/     FastAPI orders service + background worker (Postgres, Redis)
k8s/base/       Kubernetes manifests for the app
cluster/        kind cluster config (1 control plane, 2 workers)
agent/          k8s_tools.py (read-only tools), actions.py (policy layer),
                llm.py (Claude/Gemini adapters), agent.py, watcher.py
harness/        benchmark runner, health checks, fixers (baselines + agent)
chaos/          fault scenarios
```

## What I learned

- **Define categories by what you observe, not what caused it.** The agent first called the memory leak `bad_config`, because an env var caused it. Defining `oom_killed` by the symptom (exit code 137) fixed most of this. The one remaining miss is the same gray area, and I left it rather than tune the prompt until the benchmark passes.
- **A health check can lie.** The worker has no readiness probe, so a broken worker looked healthy and the rollout replaced the good pod. I added a crash-loop check to the harness after the oracle reported that scenario as "didn't break."
- **Agents report success they didn't achieve.** The agent once claimed it had proposed a fix without proposing anything. Cross-checking the reported outcome against the audit log fixed that class of bug.
- **LLM output varies run to run.** One run is an anecdote, so every number above is from repeated runs.

## Limitations

- Assumes a single root cause per incident. Two simultaneous faults can confuse it.
- Runs on a local kind cluster, so timings reflect a laptop, not a production cluster.
- Faults are injected with `kubectl`, so "roll back to the previous revision" is usually the right fix. In a GitOps setup, the fix would be a pull request instead.

## Future work

- Open GitHub pull requests for risky proposals instead of printing them
- Dashboard for incident reports and benchmark history
- More scenarios: network policies, Prometheus-based alerts, prompt injection through log output
- Model comparison (Haiku vs. Sonnet) on accuracy, cost, and speed
