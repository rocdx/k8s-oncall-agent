"""Command line for the chaos harness.

  python -m harness list                      show all scenarios
  python -m harness reset                     reset the app to a healthy state
  python -m harness run --fixer oracle        run every scenario
  python -m harness run --fixer naive --only postgres_down,selector_typo
  python -m harness run --fixer agent-fix --dry-run
  python -m harness run --fixer agent-fix --approve-risky
"""

from __future__ import annotations

import argparse
import json
import os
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
    header = f"{'scenario':<15} {'broke':<6} {'diagnosis':<10} {'recovered':<10} {'recover':<8} {'fixer':<8} actions"
    lines = [header]
    for r in results:
        if r.get("status") == "error":
            lines.append(f"{r['scenario']:<15} ERROR: {r['error'].splitlines()[0]}")
            continue
        if r["status"] == "did_not_break":
            lines.append(f"{r['scenario']:<15} {'NO':<6} (scenario is broken: fault had no effect)")
            continue
        expected_break = scenarios[r["scenario"]].expect_break
        broke = "yes" if r["broke"] else ("no" if not expected_break else "NO")
        if r.get("details", {}).get("error"):
            diag = "ERROR"
        else:
            diag = "correct" if r["diagnosis_correct"] else "wrong"
        if r["recovered"] is None:
            recovered = "n/a"
        else:
            recovered = "yes" if r["recovered"] else "no"
        rec_time = f"{r['seconds_to_recover']}s" if expected_break and r["seconds_to_recover"] is not None else "-"
        fixer_time = f"{r.get('fixer_seconds', 0):.0f}s"
        lines.append(f"{r['scenario']:<15} {broke:<6} {diag:<10} {recovered:<10} {rec_time:<8} {fixer_time:<8} {len(r['actions'])}")

    ok = [r for r in results if r.get("status") == "ok"]
    errored = [r for r in ok if r.get("details", {}).get("error")]
    scored = [r for r in ok if not r.get("details", {}).get("error")]
    broken = [r for r in scored if scenarios[r["scenario"]].expect_break]
    attempted = [r for r in broken if r["recovered"] is not None]
    fixed = [r for r in attempted if r["recovered"]]
    correct = [r for r in scored if r["diagnosis_correct"]]
    times = [r["seconds_to_recover"] for r in fixed]

    lines.append("")
    fixed_text = f"{len(fixed)}/{len(attempted)}" if attempted else "n/a (diagnose only)"
    summary = f"Fixed: {fixed_text}   Correct diagnosis: {len(correct)}/{len(scored)}"
    if errored:
        summary += f"   ({len(errored)} not scored: the fixer hit an error)"
    if times:
        summary += f"   Median time to recover: {statistics.median(times):.1f}s"
    lines.append(summary)

    tool_calls = [r["details"]["tool_calls"] for r in scored if r.get("details", {}).get("tool_calls") is not None]
    if tool_calls:
        lines.append(f"Tool calls per investigation: median {statistics.median(tool_calls):g}, max {max(tool_calls)}")

    for r in ok:
        audit = r.get("details", {}).get("audit_log") or []
        proposed = [a for a in audit if a["outcome"] == "proposed"]
        refused = [a for a in audit if a["outcome"] == "refused"]
        dry = [a for a in audit if a["outcome"] == "dry_run"]
        for a in proposed:
            lines.append(f"  {r['scenario']}: proposed for human approval: {a['detail']}")
        for a in dry:
            lines.append(f"  {r['scenario']}: dry run (not applied): {a['detail']}")
        for a in refused:
            lines.append(f"  {r['scenario']}: policy refused {a['action']}: {a['detail']}")
    for r in errored:
        error = r["details"]["error"].splitlines()[0][:160]
        lines.append(f"  {r['scenario']}: ERROR {error}")
    for r in scored:
        if not r["diagnosis_correct"] and r.get("details"):
            s = scenarios[r["scenario"]]
            said = f"{r['diagnosis']['category']} {r['diagnosis']['resource']}".strip()
            expected = f"{s.category} {s.resource}".strip()
            lines.append(f"  {r['scenario']}: said '{said}', expected '{expected}'")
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
    run_cmd.add_argument("--dry-run", action="store_true",
                         help="agent-fix: validate actions with the API server but change nothing")
    run_cmd.add_argument("--approve-risky", action="store_true",
                         help="agent-fix: simulate a human approving every risky proposal")
    args = parser.parse_args()

    if args.command == "run":
        if args.dry_run:
            os.environ["ONCALL_DRY_RUN"] = "1"
        if args.approve_risky:
            os.environ["ONCALL_APPROVE_RISKY"] = "1"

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
        error = (results[-1].get("details") or {}).get("error") or ""
        if "quota exhausted" in error:
            print("\nStopping early: the LLM's quota or spending limit is used up, so every remaining scenario would fail.")
            break

    RESULTS_DIR.mkdir(exist_ok=True)
    out = RESULTS_DIR / f"{datetime.now():%Y%m%d-%H%M%S}-{fixer.name}.jsonl"
    out.write_text("".join(json.dumps(r) + "\n" for r in results))

    print("\nCleaning up: resetting the app")
    reset()
    print()
    if os.getenv("ONCALL_DRY_RUN") == "1":
        print("DRY RUN: actions were only validated, nothing was changed, so nothing could recover.\n")
    if os.getenv("ONCALL_APPROVE_RISKY") == "1":
        print("APPROVE-RISKY: risky proposals were applied as if a human had approved them.\n")
    print(summarize(results, by_id))
    print(f"\nRaw results: {out}")


if __name__ == "__main__":
    main()
