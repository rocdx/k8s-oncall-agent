"""Thin wrapper around kubectl, plus a safety lock on which cluster we talk to."""

from __future__ import annotations

import json
import subprocess

EXPECTED_CONTEXT = "kind-oncall"
NAMESPACE = "victim"


class KubeError(RuntimeError):
    pass


def run(cmd: str, check: bool = True, timeout: int = 120) -> subprocess.CompletedProcess:
    proc = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=timeout)
    if check and proc.returncode != 0:
        raise KubeError(f"command failed ({proc.returncode}): {cmd}\n{proc.stderr.strip()}")
    return proc


def kubectl_json(args: str) -> dict:
    return json.loads(run(f"kubectl {args} -o json").stdout)


def ensure_safe_context() -> None:
    ctx = run("kubectl config current-context", check=False).stdout.strip()
    if ctx != EXPECTED_CONTEXT:
        raise KubeError(
            f"refusing to run: kubectl is pointed at '{ctx}', expected '{EXPECTED_CONTEXT}'"
        )
