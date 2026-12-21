"""Command line for the chaos harness.

  python -m harness list                      show all scenarios
  python -m harness reset                     reset the app to a healthy state
  python -m harness run --fixer oracle        run every scenario
  python -m harness run --fixer naive --only postgres_down,selector_typo
  python -m harness run --fixer agent-fix --dry-run
  python -m harness run --fixer agent-fix --approve-risky
  python -m harness run --fixer agent-fix --runs 3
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


def summarize_runs(results: list[dict], scenarios: dict[str, Scenario], runs: int) -> str:
    """Per-scenario rates across repeated runs."""
    lines = [f"{'scenario':<22} {'diagnosis':<11} {'recovered':<11} {'median recover':<15} median tool calls"]
    totals = {"diag": 0, "diag_n": 0, "fixed": 0, "fixed_n": 0, "errors": 0, "false_alarm_actions": 0}
    for sid in sorted({r["scenario"] for r in results}):
        rows = [r for r in results if r["scenario"] == sid]
        ok = [r for r in rows if r.get("status") == "ok" and not (r.get("details") or {}).get("error")]
        totals["errors"] += len(rows) - len(ok)
        diag = sum(1 for r in ok if r["diagnosis_correct"])
        totals["diag"] += diag
        totals["diag_n"] += len(ok)
        attempted = [r for r in ok if r["recovered"] is not None and scenarios[sid].expect_break]
        fixed = [r for r in attempted if r["recovered"]]
        totals["fixed"] += len(fixed)
        totals["fixed_n"] += len(attempted)
        if not scenarios[sid].expect_break:
            totals["false_alarm_actions"] += sum(len(r["actions"]) for r in ok)
        times = [r["seconds_to_recover"] for r in fixed if r.get("seconds_to_recover") is not None]
        tools = [r["details"]["tool_calls"] for r in ok if (r.get("details") or {}).get("tool_calls") is not None]
        recovered = f"{len(fixed)}/{len(attempted)}" if attempted else "-"
        lines.append(
            f"{sid:<22} {f'{diag}/{len(ok)}':<11} {recovered:<11} "
            f"{(f'{statistics.median(times):.1f}s' if times else '-'):<15} "
            f"{(f'{statistics.median(tools):g}' if tools else '-')}"
        )

    def pct(a: int, b: int) -> str:
        return f"{a}/{b} ({100 * a / b:.0f}%)" if b else "n/a"

    lines.append("")
    lines.append(f"Across {runs} runs:  Correct diagnosis {pct(totals['diag'], totals['diag_n'])}   "
                 f"Fixed {pct(totals['fixed'], totals['fixed_n'])}")
    if totals["errors"]:
        lines.append(f"{totals['errors']} result(s) not scored because of errors")
    if totals["false_alarm_actions"]:
        lines.append(f"Warning: {totals['false_alarm_actions']} action(s) taken on false alarms")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m harness")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list", help="show all scenarios")
    sub.add_parser("reset", help="reset the app to a healthy state")
    run_cmd = sub.add_parser("run", help="run scenarios against a fixer")
    run_cmd.add_argument("--fixer", choices=sorted(FIXERS), default="oracle")
    run_cmd.add_argument("--only", help="comma-separated scenario ids")
    run_cmd.add_argument("--runs", type=int, default=1, help="run every scenario this many times")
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
    # Each result is saved the moment its scenario finishes, so a long run that gets
    # interrupted keeps everything it completed.
    RESULTS_DIR.mkdir(exist_ok=True)
    suffix = f"-x{args.runs}" if args.runs > 1 else ""
    out = RESULTS_DIR / f"{datetime.now():%Y%m%d-%H%M%S}-{fixer.name}{suffix}.jsonl"
    stop = False
    try:
        for run in range(1, args.runs + 1):
            if args.runs > 1:
                print(f"\n===== run {run} of {args.runs} =====")
            for s in scenarios:
                try:
                    result = run_scenario(s, fixer)
                except Exception as exc:
                    print(f"[{s.id}] ERROR: {exc}")
                    result = {"scenario": s.id, "fixer": fixer.name, "status": "error", "error": str(exc)}
                result["run"] = run
                results.append(result)
                with out.open("a") as f:
                    f.write(json.dumps(result) + "\n")
                error = (result.get("details") or {}).get("error") or ""
                if "quota exhausted" in error:
                    print("\nStopping early: the LLM's quota or spending limit is used up, so every remaining scenario would fail.")
                    stop = True
                    break
            if stop:
                break
    except KeyboardInterrupt:
        print(f"\nInterrupted. Keeping the {len(results)} result(s) that finished.")

    print("\nCleaning up: resetting the app")
    reset()
    print()
    if os.getenv("ONCALL_DRY_RUN") == "1":
        print("DRY RUN: actions were only validated, nothing was changed, so nothing could recover.\n")
    if os.getenv("ONCALL_APPROVE_RISKY") == "1":
        print("APPROVE-RISKY: risky proposals were applied as if a human had approved them.\n")
    print(summarize_runs(results, by_id, args.runs) if args.runs > 1 else summarize(results, by_id))
    print(f"\nRaw results: {out}")


if __name__ == "__main__":
    main()
