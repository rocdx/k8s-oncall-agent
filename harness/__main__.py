"""Command line for the chaos harness.

  python -m harness list                      show all scenarios
  python -m harness reset                     reset the app to a healthy state
  python -m harness run --fixer oracle        run every scenario
  python -m harness run --fixer naive --only postgres_down,selector_typo
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from datetime import datetime
from pathlib import Path

from harness.fixers import FIXERS
from harness.kube import ensure_safe_context
from harness.runner import reset, run_scenario
from harness.scenario import Scenario, load_all

RESULTS_DIR = Path(__file__).resolve().parent.parent / "results"


def summarize(results: list[dict], scenarios: dict[str, Scenario]) -> str:
    lines = [f"{'scenario':<15} {'broke':<7} {'recovered':<10} {'time':<8} {'diagnosis':<10} actions"]
    for r in results:
        if r.get("status") == "error":
            lines.append(f"{r['scenario']:<15} ERROR: {r['error'].splitlines()[0]}")
            continue
        if r["status"] == "did_not_break":
            lines.append(f"{r['scenario']:<15} {'NO':<7} (scenario is broken: fault had no effect)")
            continue
        expected_break = scenarios[r["scenario"]].expect_break
        broke = "yes" if r["broke"] else ("no" if not expected_break else "NO")
        recovered = "yes" if r["recovered"] else "no"
        secs = f"{r['seconds_to_recover']}s" if expected_break and r["seconds_to_recover"] is not None else "-"
        diag = "correct" if r["diagnosis_correct"] else "wrong"
        lines.append(f"{r['scenario']:<15} {broke:<7} {recovered:<10} {secs:<8} {diag:<10} {len(r['actions'])}")

    scored = [r for r in results if r.get("status") == "ok"]
    broken = [r for r in scored if scenarios[r["scenario"]].expect_break]
    fixed = [r for r in broken if r["recovered"]]
    correct = [r for r in scored if r["diagnosis_correct"]]
    times = [r["seconds_to_recover"] for r in fixed]
    lines.append("")
    lines.append(f"Fixed: {len(fixed)}/{len(broken)}   Correct diagnosis: {len(correct)}/{len(scored)}"
                 + (f"   Median time to recover: {statistics.median(times):.1f}s" if times else ""))
    for r in scored:
        if not scenarios[r["scenario"]].expect_break and r["actions"]:
            lines.append(f"Warning: '{r['scenario']}' was a false alarm, but the fixer took {len(r['actions'])} action(s)")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m harness")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list", help="show all scenarios")
    sub.add_parser("reset", help="reset the app to a healthy state")
    run_cmd = sub.add_parser("run", help="run scenarios against a fixer")
    run_cmd.add_argument("--fixer", choices=sorted(FIXERS), default="oracle")
    run_cmd.add_argument("--only", help="comma-separated scenario ids")
    args = parser.parse_args()

    scenarios = load_all()
    by_id = {s.id: s for s in scenarios}

    if args.command == "list":
        for s in scenarios:
            print(f"{s.id:<15} {s.category:<19} fix={s.fix_tier:<6} {s.title}")
        return

    ensure_safe_context()

    if args.command == "reset":
        reset()
        print("app reset and healthy")
        return

    if args.only:
        wanted = [x.strip() for x in args.only.split(",")]
        unknown = [x for x in wanted if x not in by_id]
        if unknown:
            sys.exit(f"unknown scenario id(s): {', '.join(unknown)}")
        scenarios = [by_id[x] for x in wanted]

    fixer = FIXERS[args.fixer]
    results = []
    for s in scenarios:
        try:
            results.append(run_scenario(s, fixer))
        except Exception as exc:
            print(f"[{s.id}] ERROR: {exc}")
            results.append({"scenario": s.id, "fixer": fixer.name, "status": "error", "error": str(exc)})

    RESULTS_DIR.mkdir(exist_ok=True)
    out = RESULTS_DIR / f"{datetime.now():%Y%m%d-%H%M%S}-{fixer.name}.jsonl"
    out.write_text("".join(json.dumps(r) + "\n" for r in results))

    print("\nCleaning up: resetting the app")
    reset()
    print()
    print(summarize(results, by_id))
    print(f"\nRaw results: {out}")


if __name__ == "__main__":
    main()
