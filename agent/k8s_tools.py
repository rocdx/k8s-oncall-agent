"""Read-only Kubernetes tools for the on-call agent.

Each tool returns a short plain-text summary instead of raw JSON, because an
LLM reads it: less noise means better reasoning and fewer tokens. Nothing in
this file can change the cluster, and it refuses to look outside the allowed
namespace.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

from kubernetes import client, config
from kubernetes.client.rest import ApiException

CONTEXT = "kind-oncall"
ALLOWED_NAMESPACES = {"victim"}
MAX_CHARS = 4000

_api: dict = {}


def _connect() -> None:
    if not _api:
        config.load_kube_config(context=CONTEXT)
        _api["core"] = client.CoreV1Api()
        _api["apps"] = client.AppsV1Api()
        _api["discovery"] = client.DiscoveryV1Api()


def _check_namespace(namespace: str) -> None:
    if namespace not in ALLOWED_NAMESPACES:
        raise PermissionError(
            f"access denied: this agent may only inspect {sorted(ALLOWED_NAMESPACES)}"
        )


def _clip(text: str) -> str:
    if len(text) <= MAX_CHARS:
        return text
    return text[:MAX_CHARS] + f"\n... (truncated, {len(text) - MAX_CHARS} more characters)"


def _age(ts) -> str:
    if ts is None:
        return "?"
    secs = int((datetime.now(timezone.utc) - ts).total_seconds())
    if secs < 120:
        return f"{secs}s"
    if secs < 7200:
        return f"{secs // 60}m"
    return f"{secs // 3600}h"


def _api_error(exc: ApiException) -> str:
    try:
        return json.loads(exc.body).get("message", str(exc.reason))
    except Exception:
        return str(exc.reason)


def _state(state) -> str:
    if state is None:
        return "unknown"
    if state.running:
        return "Running"
    if state.waiting:
        return f"Waiting ({state.waiting.reason})"
    if state.terminated:
        t = state.terminated
        return f"Terminated ({t.reason}, exit code {t.exit_code})"
    return "unknown"


def _env(e) -> str:
    if e.value is not None:
        return f"{e.name}={e.value}"
    vf = e.value_from
    if vf and vf.secret_key_ref:
        return f"{e.name} from secret {vf.secret_key_ref.name} key {vf.secret_key_ref.key} (value hidden)"
    if vf and vf.config_map_key_ref:
        return f"{e.name} from configmap {vf.config_map_key_ref.name} key {vf.config_map_key_ref.key}"
    return f"{e.name} (computed)"


def _event_time(ev):
    return ev.last_timestamp or ev.event_time or ev.metadata.creation_timestamp


def _format_events(events: list, limit: int) -> str:
    events = sorted(events, key=lambda ev: _event_time(ev) or datetime.min.replace(tzinfo=timezone.utc))
    lines = []
    for ev in events[-limit:]:
        count = f" (x{ev.count})" if ev.count and ev.count > 1 else ""
        obj = ev.involved_object
        lines.append(
            f"{_age(_event_time(ev))} ago  {ev.type}  {ev.reason}  "
            f"{obj.kind.lower()}/{obj.name}: {(ev.message or '').strip()}{count}"
        )
    return "\n".join(lines) or "(no events)"


# ---------------------------------------------------------------- the tools


def list_pods(namespace: str) -> str:
    """Like `kubectl get pods`, plus each container's current and last state."""
    _check_namespace(namespace)
    pods = _api["core"].list_namespaced_pod(namespace).items
    if not pods:
        return f"No pods in namespace {namespace}."
    lines = []
    for p in sorted(pods, key=lambda p: p.metadata.name):
        statuses = p.status.container_statuses or []
        ready = sum(1 for c in statuses if c.ready)
        restarts = sum(c.restart_count for c in statuses)
        line = (
            f"{p.metadata.name}  ready={ready}/{len(p.spec.containers)}  phase={p.status.phase}  "
            f"restarts={restarts}  node={p.spec.node_name}  age={_age(p.metadata.creation_timestamp)}"
        )
        if p.metadata.deletion_timestamp:
            line += "  (terminating)"
        for c in statuses:
            line += f"\n    container {c.name}: now {_state(c.state)}"
            if c.last_state and c.last_state.terminated:
                line += f"; previous run {_state(c.last_state)}"
        for cond in p.status.conditions or []:
            if cond.status != "True" and cond.reason:
                line += f"\n    condition {cond.type}=False: {cond.reason} {cond.message or ''}".rstrip()
        lines.append(line)
    return _clip("\n".join(lines))


def get_pod_logs(namespace: str, pod: str, previous: bool = False, tail_lines: int = 40) -> str:
    """Like `kubectl logs [--previous] --tail=N`."""
    _check_namespace(namespace)
    try:
        text = _api["core"].read_namespaced_pod_log(
            pod, namespace, previous=previous, tail_lines=min(int(tail_lines), 200)
        )
    except ApiException as exc:
        return f"Could not get logs: {_api_error(exc)}"
    return _clip(text or "(no log output)")


def describe_pod(namespace: str, pod: str) -> str:
    """The useful parts of `kubectl describe pod`: config, states, exit codes, events."""
    _check_namespace(namespace)
    try:
        p = _api["core"].read_namespaced_pod(pod, namespace)
    except ApiException as exc:
        return f"Could not describe pod: {_api_error(exc)}"
    out = [
        f"Pod {pod}  node={p.spec.node_name}  phase={p.status.phase}",
        f"Labels: {p.metadata.labels}",
    ]
    statuses = {c.name: c for c in (p.status.container_statuses or [])}
    for c in p.spec.containers:
        out.append(f"Container {c.name}: image={c.image}")
        if c.command:
            out.append(f"  command: {' '.join(c.command)}")
        for e in c.env or []:
            out.append(f"  env {_env(e)}")
        for ef in c.env_from or []:
            if ef.config_map_ref:
                out.append(f"  env loaded from configmap {ef.config_map_ref.name}")
            if ef.secret_ref:
                out.append(f"  env loaded from secret {ef.secret_ref.name} (values hidden)")
        if c.resources:
            out.append(f"  resources: requests={c.resources.requests} limits={c.resources.limits}")
        for kind, probe in (("liveness", c.liveness_probe), ("readiness", c.readiness_probe)):
            if probe and probe.http_get:
                out.append(f"  {kind} probe: GET {probe.http_get.path} port {probe.http_get.port}")
        st = statuses.get(c.name)
        if st:
            out.append(f"  ready={st.ready} restarts={st.restart_count} now {_state(st.state)}")
            if st.last_state and st.last_state.terminated:
                out.append(f"  previous run: {_state(st.last_state)}")
    events = _api["core"].list_namespaced_event(
        namespace, field_selector=f"involvedObject.name={pod}"
    ).items
    out.append("Events:")
    out.append(_format_events(events, limit=10))
    return _clip("\n".join(out))


def get_events(namespace: str, warnings_only: bool = True) -> str:
    """Like `kubectl get events`, most recent last."""
    _check_namespace(namespace)
    events = _api["core"].list_namespaced_event(namespace).items
    if warnings_only:
        events = [ev for ev in events if ev.type == "Warning"]
    return _clip(_format_events(events, limit=25))


def list_deployments(namespace: str) -> str:
    """Like `kubectl get deployments`, plus image, revision and any unhealthy conditions."""
    _check_namespace(namespace)
    deps = _api["apps"].list_namespaced_deployment(namespace).items
    lines = []
    for d in sorted(deps, key=lambda d: d.metadata.name):
        st = d.status
        images = ", ".join(c.image for c in d.spec.template.spec.containers)
        revision = (d.metadata.annotations or {}).get("deployment.kubernetes.io/revision", "?")
        line = (
            f"{d.metadata.name}: want={d.spec.replicas} updated={st.updated_replicas or 0} "
            f"ready={st.ready_replicas or 0} available={st.available_replicas or 0} "
            f"total={st.replicas or 0}  image={images}  revision={revision}"
        )
        for cond in st.conditions or []:
            if cond.status != "True" or cond.reason == "ProgressDeadlineExceeded":
                line += f"\n    condition {cond.type}={cond.status}: {cond.reason}: {cond.message}"
        lines.append(line)
    return _clip("\n".join(lines) or "No deployments.")


_SERIALIZER = client.ApiClient()
_ANNOTATION_NOISE = {"deployment.kubernetes.io/revision"}


def _plain(obj) -> dict:
    return _SERIALIZER.sanitize_for_serialization(obj) or {}


def _short(value) -> str:
    text = json.dumps(value, sort_keys=True) if not isinstance(value, str) else repr(value)
    return text if len(text) <= 160 else text[:157] + "..."


def _diff_templates(old, new) -> list[str]:
    """Compare two pod templates: every container field, pod-level settings, and annotations."""
    changes = []
    a_containers = {c["name"]: c for c in _plain(old).get("spec", {}).get("containers", [])}
    b_containers = {c["name"]: c for c in _plain(new).get("spec", {}).get("containers", [])}
    old_env_lookup = {c.name: c for c in old.spec.containers}
    new_env_lookup = {c.name: c for c in new.spec.containers}
    for name in sorted(set(a_containers) | set(b_containers)):
        if name not in a_containers or name not in b_containers:
            changes.append(f"container {name} {'added' if name in b_containers else 'removed'}")
            continue
        a, b = a_containers[name], b_containers[name]
        for key in sorted((set(a) | set(b)) - {"env", "name"}):
            if a.get(key) != b.get(key):
                changes.append(f"container {name} {key}: {_short(a.get(key))} -> {_short(b.get(key))}")
        old_env = {_env(e) for e in (old_env_lookup[name].env or [])}
        new_env = {_env(e) for e in (new_env_lookup[name].env or [])}
        for e in sorted(new_env - old_env):
            changes.append(f"container {name} env added/changed: {e}")
        for e in sorted(old_env - new_env):
            changes.append(f"container {name} env removed/old value: {e}")

    a_spec = {k: v for k, v in _plain(old).get("spec", {}).items() if k != "containers"}
    b_spec = {k: v for k, v in _plain(new).get("spec", {}).items() if k != "containers"}
    for key in sorted(set(a_spec) | set(b_spec)):
        if a_spec.get(key) != b_spec.get(key):
            changes.append(f"pod {key}: {_short(a_spec.get(key))} -> {_short(b_spec.get(key))}")

    a_ann = (old.metadata.annotations or {}) if old.metadata else {}
    b_ann = (new.metadata.annotations or {}) if new.metadata else {}
    for key in sorted((set(a_ann) | set(b_ann)) - _ANNOTATION_NOISE):
        if a_ann.get(key) != b_ann.get(key):
            note = " (set by `kubectl rollout restart`: a restart, not a config change)" \
                if key == "kubectl.kubernetes.io/restartedAt" else ""
            changes.append(f"pod annotation {key}: {a_ann.get(key)!r} -> {b_ann.get(key)!r}{note}")
    return changes


def get_rollout_history(namespace: str, deployment: str) -> str:
    """Like `kubectl rollout history`, plus exactly what changed in the latest revision."""
    _check_namespace(namespace)
    rss = _api["apps"].list_namespaced_replica_set(namespace).items
    owned = [
        rs for rs in rss
        if any(o.kind == "Deployment" and o.name == deployment for o in (rs.metadata.owner_references or []))
    ]
    if not owned:
        return f"No rollout history found for deployment {deployment}."

    def revision(rs) -> int:
        return int((rs.metadata.annotations or {}).get("deployment.kubernetes.io/revision", 0))

    owned.sort(key=revision)
    lines = [f"Revisions of deployment {deployment} (oldest first):"]
    for rs in owned:
        images = ", ".join(c.image for c in rs.spec.template.spec.containers)
        lines.append(
            f"  revision {revision(rs)}: replicaset {rs.metadata.name} "
            f"want={rs.spec.replicas} ready={rs.status.ready_replicas or 0} "
            f"image={images} age={_age(rs.metadata.creation_timestamp)}"
        )
    if len(owned) >= 2:
        prev, latest = owned[-2], owned[-1]
        changes = _diff_templates(prev.spec.template, latest.spec.template)
        lines.append(f"Changes from revision {revision(prev)} to {revision(latest)}:")
        if changes:
            lines.extend(f"  - {c}" for c in changes)
        else:
            lines.append("  (none detected)")
    return _clip("\n".join(lines))


def get_service_routing(namespace: str, service: str) -> str:
    """A Service's selector, which pods match it, and which endpoints are ready."""
    _check_namespace(namespace)
    try:
        svc = _api["core"].read_namespaced_service(service, namespace)
    except ApiException as exc:
        return f"Could not read service: {_api_error(exc)}"
    selector = svc.spec.selector or {}
    ports = ", ".join(f"{p.port}->{p.target_port}" for p in svc.spec.ports or [])
    lines = [f"Service {service}: type={svc.spec.type} selector={selector} ports={ports}"]

    label_selector = ",".join(f"{k}={v}" for k, v in selector.items())
    matching = _api["core"].list_namespaced_pod(namespace, label_selector=label_selector).items if selector else []
    lines.append(f"Pods matching the selector: {len(matching)} {[p.metadata.name for p in matching]}")

    slices = _api["discovery"].list_namespaced_endpoint_slice(
        namespace, label_selector=f"kubernetes.io/service-name={service}"
    ).items
    ready, not_ready = [], []
    for s in slices:
        for ep in s.endpoints or []:
            who = ep.target_ref.name if ep.target_ref else ",".join(ep.addresses)
            (ready if ep.conditions and ep.conditions.ready else not_ready).append(who)
    lines.append(f"Ready endpoints: {ready or 'NONE'}")
    if not_ready:
        lines.append(f"Not-ready endpoints: {not_ready}")

    label_counts: dict[str, int] = {}
    for p in _api["core"].list_namespaced_pod(namespace).items:
        key = ",".join(f"{k}={v}" for k, v in sorted((p.metadata.labels or {}).items()) if k != "pod-template-hash")
        label_counts[key] = label_counts.get(key, 0) + 1
    lines.append("Pod labels in this namespace: " + "; ".join(f"{k} ({n} pods)" for k, n in sorted(label_counts.items())))
    return _clip("\n".join(lines))


# ------------------------------------------------- what the LLM is told

TOOLS = {
    "list_pods": list_pods,
    "get_pod_logs": get_pod_logs,
    "describe_pod": describe_pod,
    "get_events": get_events,
    "list_deployments": list_deployments,
    "get_rollout_history": get_rollout_history,
    "get_service_routing": get_service_routing,
}

_NS = {"namespace": {"type": "string", "description": "Kubernetes namespace, e.g. 'victim'"}}
_POD = {"pod": {"type": "string", "description": "Exact pod name from list_pods"}}

TOOL_DECLARATIONS = [
    {
        "name": "list_pods",
        "description": "List pods with readiness, phase, restart count, node, age, and each container's current and previous state (including exit codes and reasons like OOMKilled or ImagePullBackOff).",
        "parameters": {"type": "object", "properties": {**_NS}, "required": ["namespace"]},
    },
    {
        "name": "get_pod_logs",
        "description": "Get the last lines of a pod's logs. Set previous=true to read the logs of the container that crashed before the current one (essential for crash loops).",
        "parameters": {
            "type": "object",
            "properties": {
                **_NS, **_POD,
                "previous": {"type": "boolean", "description": "Read the previous (crashed) container's logs"},
                "tail_lines": {"type": "integer", "description": "How many lines from the end (default 40, max 200)"},
            },
            "required": ["namespace", "pod"],
        },
    },
    {
        "name": "describe_pod",
        "description": "Describe one pod: image, command, env vars (secret values hidden), resource limits, probes, container states, last exit code and reason, and the pod's recent events (probe failures, image pull errors, scheduling problems).",
        "parameters": {"type": "object", "properties": {**_NS, **_POD}, "required": ["namespace", "pod"]},
    },
    {
        "name": "get_events",
        "description": "Recent events in the namespace, most recent last. Warnings only by default.",
        "parameters": {
            "type": "object",
            "properties": {**_NS, "warnings_only": {"type": "boolean", "description": "Only Warning events (default true)"}},
            "required": ["namespace"],
        },
    },
    {
        "name": "list_deployments",
        "description": "List deployments with desired/updated/ready/available replica counts, image, current revision, and any unhealthy conditions such as a stuck rollout.",
        "parameters": {"type": "object", "properties": {**_NS}, "required": ["namespace"]},
    },
    {
        "name": "get_rollout_history",
        "description": "A deployment's revisions (one ReplicaSet per revision) and exactly what changed between the previous and the latest revision: image, env vars, command, resources.",
        "parameters": {
            "type": "object",
            "properties": {**_NS, "deployment": {"type": "string", "description": "Deployment name"}},
            "required": ["namespace", "deployment"],
        },
    },
    {
        "name": "get_service_routing",
        "description": "Check whether a Service can route traffic: its selector, which pods match the selector, which endpoints are ready, and the labels pods actually have.",
        "parameters": {
            "type": "object",
            "properties": {**_NS, "service": {"type": "string", "description": "Service name"}},
            "required": ["namespace", "service"],
        },
    },
]


def run_tool(name: str, args: dict) -> str:
    """Run a tool by name. Errors come back as text so the agent can read them and adjust."""
    if name not in TOOLS:
        return f"Unknown tool '{name}'. Available: {sorted(TOOLS)}"
    try:
        _connect()
        return TOOLS[name](**args)
    except PermissionError as exc:
        return str(exc)
    except TypeError as exc:
        return f"Bad arguments for {name}: {exc}"
    except ApiException as exc:
        return f"Kubernetes API error: {_api_error(exc)}"
    except Exception as exc:
        return f"Tool {name} failed: {exc.__class__.__name__}: {exc}"


if __name__ == "__main__":
    import sys

    if len(sys.argv) < 2:
        print("usage: python -m agent.k8s_tools <tool> [key=value ...]")
        print("tools:", ", ".join(TOOLS))
        sys.exit(1)
    kwargs = {}
    for pair in sys.argv[2:]:
        key, value = pair.split("=", 1)
        kwargs[key] = {"true": True, "false": False}.get(value.lower(), int(value) if value.isdigit() else value)
    kwargs.setdefault("namespace", "victim")
    print(run_tool(sys.argv[1], kwargs))
