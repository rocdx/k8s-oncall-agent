"""Health checks: is the victim app actually working right now?"""

from __future__ import annotations

import time
import urllib.error
import urllib.request

from harness.kube import NAMESPACE, ensure_safe_context, kubectl_json

HEALTH_URL = "http://localhost:8080/health"


def deployments_ready(namespace: str = NAMESPACE) -> tuple[bool, str]:
    """Every deployment has finished rolling out and has all its pods available."""
    data = kubectl_json(f"get deployments -n {namespace}")
    problems = []
    for d in data["items"]:
        name = d["metadata"]["name"]
        want = d["spec"].get("replicas", 1)
        st = d.get("status", {})
        if st.get("observedGeneration", 0) < d["metadata"]["generation"]:
            problems.append(f"{name}: change not processed yet")
        elif st.get("updatedReplicas", 0) != want or st.get("replicas", 0) != want:
            problems.append(f"{name}: rollout not finished")
        elif st.get("availableReplicas", 0) != want:
            problems.append(f"{name}: {st.get('availableReplicas', 0)}/{want} available")
    return (not problems, "; ".join(problems) or "all ready")


def http_ok(url: str = HEALTH_URL) -> tuple[bool, str]:
    """A real request through the Service, like a user would make."""
    try:
        with urllib.request.urlopen(url, timeout=3) as resp:
            return resp.status == 200, f"HTTP {resp.status}"
    except urllib.error.HTTPError as e:
        return False, f"HTTP {e.code}"
    except Exception as e:
        return False, f"no response ({e.__class__.__name__})"


def is_healthy() -> tuple[bool, str]:
    ok_deploy, deploy_detail = deployments_ready()
    ok_http, http_detail = http_ok()
    return ok_deploy and ok_http, f"deployments: {deploy_detail} | http: {http_detail}"


def wait_until_healthy(
    timeout: float, sustain: float = 20, interval: float = 2
) -> tuple[bool, float | None, str]:
    """Poll until the app is healthy continuously for `sustain` seconds.

    Returns (recovered, seconds until the healthy stretch began, last detail).
    """
    start = time.monotonic()
    healthy_since = None
    detail = ""
    while time.monotonic() - start < timeout:
        ok, detail = is_healthy()
        now = time.monotonic()
        if ok:
            if healthy_since is None:
                healthy_since = now
            if now - healthy_since >= sustain:
                return True, healthy_since - start, detail
        else:
            healthy_since = None
        time.sleep(interval)
    return False, None, detail


if __name__ == "__main__":
    ensure_safe_context()
    print(is_healthy())
