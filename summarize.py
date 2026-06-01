"""
summarize.py — Result summarization for Defects4J APR experiments.

Produces per-instance and aggregate summaries.

Usage:
    python summarize.py d4j_results/all_results.json
    python summarize.py d4j_results/ --format markdown
"""

import argparse
import json
import os
import sys
from collections import Counter
from pathlib import Path
from typing import List


def summarize_results(results: List[dict]) -> dict:
    """Compute aggregate summary from per-instance results."""
    total = len(results)
    if total == 0:
        return {"total": 0}

    warmup_ok = sum(1 for r in results if r.get("warmup_fl_success"))
    patch_produced = sum(1 for r in results if r.get("patch_produced"))
    compile_ok = sum(1 for r in results if r.get("compile_pass") is True)
    trigger_ok = sum(1 for r in results if r.get("trigger_pass") is True)
    regression_ok = sum(1 for r in results if r.get("regression_pass") is True)
    plausible = sum(1 for r in results if r.get("final_status") == "plausible")

    status_counts = Counter(r.get("final_status", "unknown") for r in results)
    error_counts = Counter(r.get("error_category", "unknown") for r in results)

    wall_times = [r.get("wall_time_s", 0) for r in results if r.get("wall_time_s", 0) > 0]
    avg_time = sum(wall_times) / len(wall_times) if wall_times else 0
    max_time = max(wall_times) if wall_times else 0

    return {
        "total_instances": total,
        "warmup_success": warmup_ok,
        "patch_produced": patch_produced,
        "compile_success": compile_ok,
        "trigger_success": trigger_ok,
        "regression_success": regression_ok,
        "plausible_patches": plausible,
        "status_counts": dict(status_counts),
        "error_category_counts": dict(error_counts),
        "avg_wall_time_s": round(avg_time, 1),
        "max_wall_time_s": round(max_time, 1),
        "plausible_rate": round(plausible / total * 100, 1) if total > 0 else 0,
    }


def print_summary(results: List[dict]):
    """Print a formatted summary to stdout."""
    s = summarize_results(results)
    total = s.get("total_instances", 0)
    if total == 0:
        print("No results to summarize.")
        return

    print("\n" + "=" * 60)
    print("  DEFECTS4J APR EXPERIMENT SUMMARY")
    print("=" * 60)

    print(f"\n  Total instances:       {total}")
    print(f"  Warmup FL success:     {s['warmup_success']}/{total}")
    print(f"  Patches produced:      {s['patch_produced']}/{total}")
    print(f"  Compile success:       {s['compile_success']}/{total}")
    print(f"  Trigger test pass:     {s['trigger_success']}/{total}")
    print(f"  Regression pass:       {s['regression_success']}/{total}")
    print(f"  Plausible patches:     {s['plausible_patches']}/{total} ({s['plausible_rate']}%)")

    print(f"\n  Avg wall time:         {s['avg_wall_time_s']}s")
    print(f"  Max wall time:         {s['max_wall_time_s']}s")

    if s.get("status_counts"):
        print(f"\n  Status breakdown:")
        for status, count in sorted(s["status_counts"].items()):
            bar = "█" * int(count / total * 30) if total > 0 else ""
            print(f"    {status:<20s} {count:>3d} {bar}")

    if s.get("error_category_counts"):
        print(f"\n  Error categories:")
        for cat, count in sorted(s["error_category_counts"].items()):
            if cat != "none":
                print(f"    {cat:<20s} {count:>3d}")

    # Per-instance table
    print(f"\n  {'─' * 56}")
    print(f"  {'Instance':<20s} {'Patch':>6s} {'Comp':>6s} {'Trig':>6s} {'Regr':>6s} {'Status':<16s}")
    print(f"  {'─' * 56}")
    for r in results:
        inst = f"{r['project_id']}_{r['bug_id']}"
        patch = "✓" if r.get("patch_produced") else "✗"
        comp = _sym(r.get("compile_pass"))
        trig = _sym(r.get("trigger_pass"))
        regr = _sym(r.get("regression_pass"))
        status = r.get("final_status", "?")
        print(f"  {inst:<20s} {patch:>6s} {comp:>6s} {trig:>6s} {regr:>6s} {status:<16s}")
    print(f"  {'─' * 56}")

    print("=" * 60)


def _sym(val):
    if val is None:
        return "—"
    return "✓" if val else "✗"


def format_markdown(results: List[dict]) -> str:
    """Format results as markdown table."""
    s = summarize_results(results)
    lines = [
        "# Defects4J APR Experiment Results\n",
        f"**Total instances**: {s['total_instances']}  ",
        f"**Plausible patches**: {s['plausible_patches']} ({s['plausible_rate']}%)\n",
        "## Per-Instance Results\n",
        "| Instance | Patch | Compile | Trigger | Regression | Status |",
        "|----------|-------|---------|---------|------------|--------|",
    ]
    for r in results:
        inst = f"{r['project_id']}_{r['bug_id']}"
        patch = "✓" if r.get("patch_produced") else "✗"
        comp = _sym(r.get("compile_pass"))
        trig = _sym(r.get("trigger_pass"))
        regr = _sym(r.get("regression_pass"))
        status = r.get("final_status", "?")
        lines.append(f"| {inst} | {patch} | {comp} | {trig} | {regr} | {status} |")

    lines.extend([
        "",
        "## Aggregate",
        f"- Warmup success: {s['warmup_success']}/{s['total_instances']}",
        f"- Patches produced: {s['patch_produced']}/{s['total_instances']}",
        f"- Compile success: {s['compile_success']}/{s['total_instances']}",
        f"- Trigger pass: {s['trigger_success']}/{s['total_instances']}",
        f"- Regression pass: {s['regression_success']}/{s['total_instances']}",
        f"- Plausible: {s['plausible_patches']}/{s['total_instances']}",
        f"- Avg time: {s['avg_wall_time_s']}s",
    ])
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser(description="Summarize Defects4J APR results")
    ap.add_argument("input", help="Path to results JSON or results directory")
    ap.add_argument("--format", choices=["text", "json", "markdown"], default="text")
    ap.add_argument("--output", default="", help="Output file (default: stdout)")
    args = ap.parse_args()

    # Load results
    input_path = args.input
    if os.path.isdir(input_path):
        # Look for all_results.json or final_results.json
        for name in ["final_results.json", "all_results.json"]:
            p = os.path.join(input_path, name)
            if os.path.exists(p):
                input_path = p
                break

    with open(input_path) as f:
        results = json.load(f)

    if args.format == "text":
        print_summary(results)
    elif args.format == "json":
        s = summarize_results(results)
        output = json.dumps(s, indent=2)
        if args.output:
            with open(args.output, "w") as f:
                f.write(output)
        else:
            print(output)
    elif args.format == "markdown":
        md = format_markdown(results)
        if args.output:
            with open(args.output, "w") as f:
                f.write(md)
        else:
            print(md)


if __name__ == "__main__":
    main()
