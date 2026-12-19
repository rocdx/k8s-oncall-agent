"""Load and validate chaos scenario files."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import yaml

SCENARIO_DIR = Path(__file__).resolve().parent.parent / "chaos" / "scenarios"

CATEGORIES = {
    "dependency_down": "a dependency (database, cache) is unavailable",
    "service_misrouting": "a Service doesn't route to its pods (selector or port)",
    "image_pull_error": "the image can't be pulled (bad name or tag)",
    "bad_config": "an env var, ConfigMap, or Secret value is wrong",
    "oom_killed": "a container exceeds its memory limit",
    "no_issue": "nothing is actually wrong (false alarm)",
}
FIX_TIERS = {"safe", "risky", "none"}


@dataclass
class Scenario:
    id: str
    title: str
    alert: str
    inject: list[str]
    category: str
    resource: str
    oracle_fix: list[str]
    fix_tier: str
    expect_break: bool = True
    settle_seconds: int = 20
    timeout_seconds: int = 180


def load_scenario(path: Path) -> Scenario:
    raw = yaml.safe_load(path.read_text())
    truth = raw.get("ground_truth") or {}
    scenario = Scenario(
        id=raw["id"],
        title=raw["title"],
        alert=raw["alert"],
        inject=raw.get("inject") or [],
        category=truth.get("category", ""),
        resource=truth.get("resource", ""),
        oracle_fix=raw.get("oracle_fix") or [],
        fix_tier=raw.get("fix_tier", ""),
        expect_break=raw.get("expect_break", True),
        settle_seconds=raw.get("settle_seconds", 20),
        timeout_seconds=raw.get("timeout_seconds", 180),
    )
    validate(scenario, path)
    return scenario


def validate(s: Scenario, path: Path) -> None:
    problems = []
    if s.id != path.stem:
        problems.append(f"id '{s.id}' should match the filename '{path.stem}'")
    if s.category not in CATEGORIES:
        problems.append(f"unknown category '{s.category}'")
    if s.fix_tier not in FIX_TIERS:
        problems.append(f"fix_tier must be one of {sorted(FIX_TIERS)}")
    if s.expect_break and not s.inject:
        problems.append("expect_break is true but there are no inject commands")
    if s.expect_break and not s.oracle_fix:
        problems.append("expect_break is true but there is no oracle_fix")
    if problems:
        raise ValueError(f"{path.name}: " + "; ".join(problems))


def load_all(directory: Path = SCENARIO_DIR) -> list[Scenario]:
    return [load_scenario(p) for p in sorted(directory.glob("*.yaml"))]


if __name__ == "__main__":
    for s in load_all():
        print(f"{s.id:<15} {s.category:<19} fix={s.fix_tier:<6} {s.title}")
