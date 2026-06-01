#!/usr/bin/env python3
"""
Root-cause analysis for SWE-agent D4J runs (Qwen model, multiple cycle configs).

Auto-discovers *sweagent* config dirs under d4j_results/, parses result.json and
agent_output.log, classifies each bug into a root-cause category, and writes
per-config + cross-config reports to d4j_results/root_cause_reports/.

Usage:
    python root_cause_all.py
"""

from __future__ import annotations

import json
import os
import re
import sys
import textwrap
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------
SCRIPT_DIR = Path(__file__).resolve().parent
RESULTS_DIR = SCRIPT_DIR / "d4j_results"
REPORT_DIR = RESULTS_DIR / "root_cause_reports"

# Minimum number of bugs to consider a config "real" (skip 1-bug test dirs)
MIN_BUGS_THRESHOLD = 5


# ---------------------------------------------------------------------------
# Root-cause categories
# ---------------------------------------------------------------------------
class RC:
    # Infrastructure
    INFRA_AGENT_TIMEOUT = "INFRA_AGENT_TIMEOUT"
    INFRA_API_FAIL = "INFRA_API_FAIL"
    INFRA_PATCH_APPLY_FAIL = "INFRA_PATCH_APPLY_FAIL"

    # Agent design
    AGENT_NO_EDIT = "AGENT_NO_EDIT"
    AGENT_BUDGET_EXHAUSTED = "AGENT_BUDGET_EXHAUSTED"
    AGENT_OVERCAUTIOUS = "AGENT_OVERCAUTIOUS"

    # Model capability
    LLM_SUCCESS = "LLM_SUCCESS"
    LLM_WRONG_FIX = "LLM_WRONG_FIX"
    LLM_COMPILE_ERROR = "LLM_COMPILE_ERROR"
    LLM_REGRESSION = "LLM_REGRESSION"

    ALL = [
        INFRA_AGENT_TIMEOUT, INFRA_API_FAIL, INFRA_PATCH_APPLY_FAIL,
        AGENT_NO_EDIT, AGENT_BUDGET_EXHAUSTED, AGENT_OVERCAUTIOUS,
        LLM_SUCCESS, LLM_WRONG_FIX, LLM_COMPILE_ERROR, LLM_REGRESSION,
    ]

    DESCRIPTIONS = {
        INFRA_AGENT_TIMEOUT: "Agent fixed bug but wall-clock timeout before validation",
        INFRA_API_FAIL: "API gateway / 502 / connection error killed the run",
        INFRA_PATCH_APPLY_FAIL: "Patch could not be applied to the repo",
        AGENT_NO_EDIT: "Agent never edited source code",
        AGENT_BUDGET_EXHAUSTED: "Hit API call / cycle limit before producing a fix",
        AGENT_OVERCAUTIOUS: "Tests passed but agent kept exploring instead of submitting",
        LLM_SUCCESS: "Bug fixed and validated (plausible patch)",
        LLM_WRONG_FIX: "Edited code but trigger tests still fail",
        LLM_COMPILE_ERROR: "Edit broke compilation",
        LLM_REGRESSION: "Trigger tests pass but regression tests fail",
    }


# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------
@dataclass
class LogSignals:
    """Signals extracted from agent_output.log."""
    num_actions: int = 0
    num_edits: int = 0          # sed -i, edit_file, str_replace, etc.
    num_test_runs: int = 0      # defects4j test
    num_compile_runs: int = 0   # defects4j compile
    test_pass_seen: bool = False    # "Failing tests: 0" seen (not in preamble)
    test_fail_count: int = 0        # times "Failing tests: N" with N>0 seen
    submit_seen: bool = False       # agent ran submit command
    budget_exhausted: bool = False  # "Exit due to cost limit" / "exceeds limit"
    api_error: bool = False         # 502, gateway, connection errors
    patch_apply_fail: bool = False  # patch could not be applied
    has_log: bool = False


@dataclass
class BugResult:
    instance_id: str = ""
    project: str = ""
    bug_id: int = 0
    # from result.json
    final_status: str = ""
    patch_produced: bool = False
    compile_pass: Optional[bool] = None
    trigger_pass: Optional[bool] = None
    regression_pass: Optional[bool] = None
    agent_cycles: int = 0
    wall_time_s: float = 0.0
    patch_applied: Optional[bool] = None
    # from log parsing
    log: LogSignals = field(default_factory=LogSignals)
    # classification
    root_cause: str = ""
    notes: str = ""


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------
def parse_result_json(path: Path) -> Dict[str, Any]:
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return {}


def parse_agent_log(path: Path) -> LogSignals:
    """Parse agent_output.log for behavioral signals."""
    sig = LogSignals()
    if not path.exists():
        return sig
    sig.has_log = True

    try:
        text = path.read_text(errors="replace")
    except Exception:
        return sig

    lines = text.split("\n")
    # Skip the preamble / system prompt section (first ~150 lines typically
    # contain the system message with instructions mentioning these keywords)
    preamble_end = 0
    for i, line in enumerate(lines):
        if "MODEL INPUT" in line and i > 50:
            # The second MODEL INPUT marks end of system prompt
            preamble_end = i
            break
    if preamble_end == 0:
        # Fallback: skip first 150 lines as preamble
        preamble_end = min(150, len(lines))

    body = "\n".join(lines[preamble_end:])

    # Actions
    sig.num_actions = body.count("ACTION")

    # Edits: sed -i, edit_file, str_replace_editor, apply_diff
    edit_patterns = [
        r"sed -i ",
        r"edit_file",
        r"str_replace",
        r"apply_diff",
        r"patch\s+-p",
    ]
    for pat in edit_patterns:
        sig.num_edits += len(re.findall(pat, body))

    # Test runs
    sig.num_test_runs = len(re.findall(r"defects4j test", body))
    sig.num_compile_runs = len(re.findall(r"defects4j compile", body))

    # Test results - look for "Failing tests: N" in the body (post-preamble)
    for m in re.finditer(r"Failing tests:\s*(\d+)", body):
        n = int(m.group(1))
        if n == 0:
            sig.test_pass_seen = True
        else:
            sig.test_fail_count += 1

    # Submit
    # Match standalone submit command (in code blocks or at start of line)
    # but not "submit" in prose/instructions
    submit_matches = re.findall(
        r"content='```\\nsubmit\\n```'|"
        r"content='submit'|"
        r"^            submit\s*$",
        body, re.MULTILINE
    )
    sig.submit_seen = len(submit_matches) > 0

    # Budget exhaustion
    if re.search(r"Exit due to cost limit|API calls \d+ exceeds limit", body):
        sig.budget_exhausted = True

    # API errors - search FULL text (not just body) since 502s can happen
    # before the agent even gets to act (during initial LM call retries)
    api_err_patterns = [
        r"502 Bad Gateway",
        r"BadGatewayError",
        r"Exit due to unknown error.*(?:502|Bad Gateway|APIError|ConnectionError)",
        r"litellm\.BadGatewayError",
        r"Exiting due to unknown error.*(?:502|Bad Gateway|APIError)",
    ]
    for pat in api_err_patterns:
        if re.search(pat, text):
            sig.api_error = True
            break

    # Patch apply fail
    if re.search(r"patch.*apply.*fail|could not apply|Autosubmission failed", body, re.IGNORECASE):
        sig.patch_apply_fail = True

    return sig


# ---------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------
def classify(br: BugResult) -> Tuple[str, str]:
    """Classify a bug result into a root-cause category. Returns (category, notes)."""
    status = br.final_status
    sig = br.log

    # 1. Success
    if status == "plausible":
        return RC.LLM_SUCCESS, "Plausible patch produced"

    # 2. Infrastructure: timeout mismatch (agent fixed it, but timeout hit)
    if status == "agent_timeout":
        if sig.test_pass_seen and sig.submit_seen:
            return RC.INFRA_AGENT_TIMEOUT, (
                "Agent got Failing tests: 0 and submitted, "
                "but wall-clock timeout before validation completed"
            )
        if sig.test_pass_seen and not sig.submit_seen:
            return RC.AGENT_OVERCAUTIOUS, (
                "Tests passed during exploration but agent did not submit before timeout"
            )
        if sig.budget_exhausted:
            return RC.AGENT_BUDGET_EXHAUSTED, "Hit API call limit during agent_timeout run"
        if sig.api_error:
            return RC.INFRA_API_FAIL, "API error during agent_timeout run"
        if sig.num_edits == 0:
            return RC.AGENT_NO_EDIT, "Timed out without ever editing source"
        # Edited but tests still failing at timeout
        return RC.LLM_WRONG_FIX, "Edited code but could not fix before timeout"

    # 3. API / infra errors (check before other no_patch/timeout causes)
    if sig.api_error and status in ("no_patch", "agent_timeout"):
        return RC.INFRA_API_FAIL, "API error (502/Bad Gateway/connection) killed the run"

    # 4. Compile failure
    if status == "compile_fail":
        return RC.LLM_COMPILE_ERROR, "Patch broke compilation"

    # 5. Trigger test failure
    if status == "trigger_fail":
        return RC.LLM_WRONG_FIX, "Patch produced but trigger tests still fail"

    # 6. Regression failure
    if status == "regression_fail":
        return RC.LLM_REGRESSION, "Trigger tests pass but regression tests fail"

    # 7. No patch
    if status == "no_patch":
        if sig.budget_exhausted:
            if sig.num_edits > 0:
                return RC.AGENT_BUDGET_EXHAUSTED, (
                    f"Edited {sig.num_edits}x but hit cycle limit before producing patch"
                )
            return RC.AGENT_BUDGET_EXHAUSTED, "Hit cycle limit without producing a fix"
        if sig.num_edits == 0:
            return RC.AGENT_NO_EDIT, "Never edited source code"
        if sig.patch_apply_fail:
            return RC.INFRA_PATCH_APPLY_FAIL, "Patch could not be applied"
        # Edited but no patch survived
        return RC.LLM_WRONG_FIX, (
            f"Made {sig.num_edits} edit(s) but reverted / no patch survived"
        )

    # 8. Patch apply failure
    if status == "patch_apply_fail":
        return RC.INFRA_PATCH_APPLY_FAIL, "Patch could not be applied to repo"

    # Fallback
    return RC.LLM_WRONG_FIX, f"Unclassified status: {status}"


# ---------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------
def discover_configs(results_dir: Path) -> List[Path]:
    """Find sweagent config dirs, skipping test dirs (< MIN_BUGS_THRESHOLD bugs)."""
    configs = []
    for d in sorted(results_dir.iterdir()):
        if not d.is_dir():
            continue
        if "sweagent" not in d.name:
            continue
        # Find instance subdirs
        instances_dir = d / "instances"
        if not instances_dir.exists():
            continue
        # Find the model subdir
        model_dirs = [x for x in instances_dir.iterdir() if x.is_dir()]
        if not model_dirs:
            continue
        bug_count = sum(1 for x in model_dirs[0].iterdir() if x.is_dir())
        if bug_count < MIN_BUGS_THRESHOLD:
            print(f"  Skipping {d.name} ({bug_count} bugs < {MIN_BUGS_THRESHOLD} threshold)")
            continue
        configs.append(d)
    return configs


def extract_cycle_count(config_name: str) -> Optional[int]:
    """Extract cycle count from config dir name like ..._c30_sweagent_..."""
    m = re.search(r"_c(\d+)_", config_name)
    return int(m.group(1)) if m else None


def load_config_results(config_dir: Path) -> List[BugResult]:
    """Load all bug results for a config."""
    instances_dir = config_dir / "instances"
    model_dirs = [x for x in instances_dir.iterdir() if x.is_dir()]
    if not model_dirs:
        return []

    model_dir = model_dirs[0]
    results = []

    for bug_dir in sorted(model_dir.iterdir()):
        if not bug_dir.is_dir():
            continue

        br = BugResult()
        br.instance_id = bug_dir.name

        # Parse project and bug_id from instance_id like "Chart_16"
        parts = bug_dir.name.rsplit("_", 1)
        if len(parts) == 2:
            br.project = parts[0]
            try:
                br.bug_id = int(parts[1])
            except ValueError:
                br.bug_id = 0

        # Parse result.json
        rj = parse_result_json(bug_dir / "result.json")
        if rj:
            br.final_status = rj.get("final_status", "")
            br.patch_produced = rj.get("patch_produced", False)
            br.compile_pass = rj.get("compile_pass")
            br.trigger_pass = rj.get("trigger_pass")
            br.regression_pass = rj.get("regression_pass")
            br.agent_cycles = rj.get("agent_cycles", 0)
            br.wall_time_s = rj.get("wall_time_s", 0.0)
            br.patch_applied = rj.get("patch_applied")

        # Parse agent_output.log
        br.log = parse_agent_log(bug_dir / "agent_output.log")

        # Classify
        br.root_cause, br.notes = classify(br)

        results.append(br)

    return results


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------
def format_table(headers: List[str], rows: List[List[str]], align: Optional[List[str]] = None) -> str:
    """Simple ASCII table formatter."""
    if not rows:
        return "(no data)\n"

    col_widths = [len(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            if i < len(col_widths):
                col_widths[i] = max(col_widths[i], len(str(cell)))

    if align is None:
        align = ["<"] * len(headers)

    sep = "+-" + "-+-".join("-" * w for w in col_widths) + "-+"
    hdr = "| " + " | ".join(
        f"{h:{a}{w}}" for h, w, a in zip(headers, col_widths, align)
    ) + " |"

    lines = [sep, hdr, sep]
    for row in rows:
        cells = []
        for i, (cell, w, a) in enumerate(zip(row, col_widths, align)):
            cells.append(f"{str(cell):{a}{w}}")
        lines.append("| " + " | ".join(cells) + " |")
    lines.append(sep)
    return "\n".join(lines) + "\n"


def generate_config_report(config_name: str, results: List[BugResult], cycle_count: Optional[int]) -> str:
    """Generate a per-config report."""
    lines = []
    lines.append(f"{'='*80}")
    lines.append(f"CONFIG: {config_name}")
    if cycle_count is not None:
        lines.append(f"Cycle limit: {cycle_count}")
    lines.append(f"Total bugs: {len(results)}")
    lines.append(f"{'='*80}\n")

    # --- Status distribution ---
    status_counts = Counter(br.final_status for br in results)
    lines.append("## Final Status Distribution")
    rows = sorted(status_counts.items(), key=lambda x: -x[1])
    total = len(results)
    table_rows = []
    for status, cnt in rows:
        table_rows.append([status, str(cnt), f"{100*cnt/total:.1f}%"])
    lines.append(format_table(
        ["Status", "Count", "Pct"],
        table_rows,
        ["<", ">", ">"]
    ))

    # --- Root-cause distribution ---
    rc_counts = Counter(br.root_cause for br in results)
    lines.append("## Root-Cause Distribution")
    rc_rows = []
    for rc in RC.ALL:
        cnt = rc_counts.get(rc, 0)
        if cnt > 0:
            rc_rows.append([rc, str(cnt), f"{100*cnt/total:.1f}%", RC.DESCRIPTIONS[rc]])
    lines.append(format_table(
        ["Root Cause", "Count", "Pct", "Description"],
        rc_rows,
        ["<", ">", ">", "<"]
    ))

    # --- Category groups ---
    groups = {
        "Infrastructure": [RC.INFRA_AGENT_TIMEOUT, RC.INFRA_API_FAIL, RC.INFRA_PATCH_APPLY_FAIL],
        "Agent Design": [RC.AGENT_NO_EDIT, RC.AGENT_BUDGET_EXHAUSTED, RC.AGENT_OVERCAUTIOUS],
        "Model Capability (success)": [RC.LLM_SUCCESS],
        "Model Capability (failure)": [RC.LLM_WRONG_FIX, RC.LLM_COMPILE_ERROR, RC.LLM_REGRESSION],
    }
    lines.append("## Category Groups")
    group_rows = []
    for gname, cats in groups.items():
        cnt = sum(rc_counts.get(c, 0) for c in cats)
        group_rows.append([gname, str(cnt), f"{100*cnt/total:.1f}%"])
    lines.append(format_table(
        ["Group", "Count", "Pct"],
        group_rows,
        ["<", ">", ">"]
    ))

    # --- Per-project fix rates ---
    project_stats: Dict[str, Dict[str, int]] = defaultdict(lambda: {"total": 0, "fixed": 0})
    for br in results:
        project_stats[br.project]["total"] += 1
        if br.root_cause == RC.LLM_SUCCESS:
            project_stats[br.project]["fixed"] += 1

    lines.append("## Per-Project Fix Rates")
    proj_rows = []
    for proj in sorted(project_stats.keys()):
        s = project_stats[proj]
        rate = 100 * s["fixed"] / s["total"] if s["total"] > 0 else 0
        proj_rows.append([proj, str(s["total"]), str(s["fixed"]), f"{rate:.1f}%"])
    lines.append(format_table(
        ["Project", "Bugs", "Fixed", "Rate"],
        proj_rows,
        ["<", ">", ">", ">"]
    ))

    # --- Timeout mismatches (INFRA_AGENT_TIMEOUT) ---
    timeouts = [br for br in results if br.root_cause == RC.INFRA_AGENT_TIMEOUT]
    if timeouts:
        lines.append("## Timeout Mismatches (agent fixed but result.json says timeout)")
        tm_rows = []
        for br in timeouts:
            tm_rows.append([
                br.instance_id,
                f"{br.wall_time_s:.0f}s",
                str(br.log.num_test_runs),
                "Yes" if br.log.submit_seen else "No",
                br.notes,
            ])
        lines.append(format_table(
            ["Bug", "Wall Time", "Test Runs", "Submitted", "Notes"],
            tm_rows,
            ["<", ">", ">", "<", "<"]
        ))

    # --- Agent behavior stats ---
    lines.append("## Agent Behavior Statistics")
    edit_counts = [br.log.num_edits for br in results if br.log.has_log]
    test_counts = [br.log.num_test_runs for br in results if br.log.has_log]
    compile_counts = [br.log.num_compile_runs for br in results if br.log.has_log]
    wall_times = [br.wall_time_s for br in results if br.wall_time_s > 0]

    def stats_line(name, vals):
        if not vals:
            return f"  {name}: no data"
        return (
            f"  {name}: mean={sum(vals)/len(vals):.1f}, "
            f"median={sorted(vals)[len(vals)//2]:.1f}, "
            f"min={min(vals):.1f}, max={max(vals):.1f}"
        )

    lines.append(stats_line("Edits per bug", edit_counts))
    lines.append(stats_line("Test runs per bug", test_counts))
    lines.append(stats_line("Compile runs per bug", compile_counts))
    lines.append(stats_line("Wall time (s)", wall_times))
    lines.append("")

    # --- Detailed per-bug table ---
    lines.append("## Per-Bug Details")
    bug_rows = []
    for br in sorted(results, key=lambda x: (x.project, x.bug_id)):
        bug_rows.append([
            br.instance_id,
            br.final_status,
            br.root_cause,
            str(br.log.num_edits),
            str(br.log.num_test_runs),
            "Y" if br.log.test_pass_seen else "N",
            "Y" if br.log.submit_seen else "N",
            f"{br.wall_time_s:.0f}s",
        ])
    lines.append(format_table(
        ["Bug", "Status", "Root Cause", "Edits", "Tests", "Pass?", "Submit?", "Time"],
        bug_rows,
        ["<", "<", "<", ">", ">", "<", "<", ">"]
    ))

    return "\n".join(lines)


def generate_cross_config_report(
    all_results: Dict[str, List[BugResult]],
    cycle_counts: Dict[str, Optional[int]],
) -> str:
    """Generate cross-config comparison report."""
    lines = []
    lines.append("=" * 80)
    lines.append("CROSS-CONFIG COMPARISON REPORT")
    lines.append(f"Generated: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    lines.append("=" * 80)
    lines.append("")

    # Sort configs by cycle count
    sorted_configs = sorted(
        all_results.keys(),
        key=lambda c: (cycle_counts.get(c) or 999, c)
    )

    # --- Overview table ---
    lines.append("## Config Overview")
    overview_rows = []
    for cfg in sorted_configs:
        results = all_results[cfg]
        total = len(results)
        fixed = sum(1 for br in results if br.root_cause == RC.LLM_SUCCESS)
        timeout_mismatch = sum(1 for br in results if br.root_cause == RC.INFRA_AGENT_TIMEOUT)
        compile_err = sum(1 for br in results if br.root_cause == RC.LLM_COMPILE_ERROR)
        wrong_fix = sum(1 for br in results if br.root_cause == RC.LLM_WRONG_FIX)
        no_edit = sum(1 for br in results if br.root_cause == RC.AGENT_NO_EDIT)
        budget = sum(1 for br in results if br.root_cause == RC.AGENT_BUDGET_EXHAUSTED)
        cc = cycle_counts.get(cfg)
        cc_str = str(cc) if cc else "?"
        avg_time = sum(br.wall_time_s for br in results) / total if total > 0 else 0

        overview_rows.append([
            cfg.split("_c")[1].split("_")[0] if "_c" in cfg else cfg[:30],
            cc_str,
            str(total),
            f"{fixed} ({100*fixed/total:.1f}%)",
            str(timeout_mismatch),
            str(wrong_fix),
            str(compile_err),
            str(no_edit),
            str(budget),
            f"{avg_time:.0f}s",
        ])
    lines.append(format_table(
        ["Config", "Cycles", "Bugs", "Fixed", "Timeout+", "WrongFix", "CompErr", "NoEdit", "Budget", "AvgTime"],
        overview_rows,
        ["<", ">", ">", ">", ">", ">", ">", ">", ">", ">"]
    ))

    # --- Root-cause comparison ---
    lines.append("## Root-Cause Distribution Across Configs")
    rc_headers = ["Root Cause"] + [
        cfg.split("_c")[1].split("_")[0] if "_c" in cfg else cfg[:15]
        for cfg in sorted_configs
    ]
    rc_rows = []
    for rc in RC.ALL:
        row = [rc]
        for cfg in sorted_configs:
            cnt = sum(1 for br in all_results[cfg] if br.root_cause == rc)
            total = len(all_results[cfg])
            if cnt > 0:
                row.append(f"{cnt} ({100*cnt/total:.0f}%)")
            else:
                row.append("-")
        # Only show rows that have at least one non-zero entry
        if any(cell != "-" for cell in row[1:]):
            rc_rows.append(row)
    lines.append(format_table(
        rc_headers,
        rc_rows,
        ["<"] + [">"] * len(sorted_configs)
    ))

    # --- Per-project fix rates across configs ---
    lines.append("## Per-Project Fix Rates Across Configs")
    all_projects = sorted(set(
        br.project for results in all_results.values() for br in results
    ))
    proj_headers = ["Project"] + [
        f"c{cycle_counts.get(cfg, '?')}"
        for cfg in sorted_configs
    ]
    proj_rows = []
    for proj in all_projects:
        row = [proj]
        for cfg in sorted_configs:
            proj_bugs = [br for br in all_results[cfg] if br.project == proj]
            total = len(proj_bugs)
            fixed = sum(1 for br in proj_bugs if br.root_cause == RC.LLM_SUCCESS)
            if total > 0:
                row.append(f"{fixed}/{total}")
            else:
                row.append("-")
        proj_rows.append(row)
    lines.append(format_table(proj_headers, proj_rows, ["<"] + [">"] * len(sorted_configs)))

    # --- Bug-level comparison: which bugs are fixed across configs ---
    lines.append("## Bug Fixability Across Configs")
    all_bugs = sorted(set(
        br.instance_id for results in all_results.values() for br in results
    ))
    fix_counts = {}
    for bug in all_bugs:
        fix_counts[bug] = sum(
            1 for cfg in sorted_configs
            for br in all_results[cfg]
            if br.instance_id == bug and br.root_cause == RC.LLM_SUCCESS
        )

    # Easy bugs (fixed in all configs)
    num_configs = len(sorted_configs)
    always_fixed = [b for b, c in fix_counts.items() if c == num_configs]
    never_fixed = [b for b, c in fix_counts.items() if c == 0]
    sometimes_fixed = [b for b, c in fix_counts.items() if 0 < c < num_configs]

    lines.append(f"  Always fixed ({len(always_fixed)} bugs):")
    for b in always_fixed:
        lines.append(f"    {b}")
    lines.append(f"\n  Never fixed ({len(never_fixed)} bugs):")
    for b in never_fixed:
        # Show dominant root cause
        rc_for_bug = Counter(
            br.root_cause for cfg in sorted_configs for br in all_results[cfg]
            if br.instance_id == b
        )
        dominant = rc_for_bug.most_common(1)[0] if rc_for_bug else ("?", 0)
        lines.append(f"    {b:30s}  dominant cause: {dominant[0]}")
    lines.append(f"\n  Sometimes fixed ({len(sometimes_fixed)} bugs):")
    for b in sorted(sometimes_fixed, key=lambda x: -fix_counts[x]):
        fixed_in = [
            f"c{cycle_counts.get(cfg, '?')}"
            for cfg in sorted_configs
            for br in all_results[cfg]
            if br.instance_id == b and br.root_cause == RC.LLM_SUCCESS
        ]
        lines.append(f"    {b:30s}  fixed in: {', '.join(fixed_in)} ({fix_counts[b]}/{num_configs})")
    lines.append("")

    # --- Scaling analysis: does more cycles help? ---
    lines.append("## Scaling Analysis: Fix Rate vs Cycle Limit")
    scale_rows = []
    for cfg in sorted_configs:
        cc = cycle_counts.get(cfg)
        results = all_results[cfg]
        total = len(results)
        fixed = sum(1 for br in results if br.root_cause == RC.LLM_SUCCESS)
        budget_exh = sum(1 for br in results if br.root_cause == RC.AGENT_BUDGET_EXHAUSTED)
        timeout_mismatch = sum(1 for br in results if br.root_cause == RC.INFRA_AGENT_TIMEOUT)
        effective_fixed = fixed + timeout_mismatch  # agent-fixed including timeout mismatches
        avg_time = sum(br.wall_time_s for br in results) / total if total > 0 else 0
        scale_rows.append([
            str(cc) if cc else "?",
            f"{fixed}/{total} ({100*fixed/total:.1f}%)",
            f"{effective_fixed}/{total} ({100*effective_fixed/total:.1f}%)",
            str(budget_exh),
            f"{avg_time:.0f}s",
        ])
    lines.append(format_table(
        ["Cycles", "Fix Rate", "Effective Fix Rate*", "Budget Exhausted", "Avg Time"],
        scale_rows,
        [">", ">", ">", ">", ">"]
    ))
    lines.append("  * Effective Fix Rate includes INFRA_AGENT_TIMEOUT cases where agent actually fixed the bug\n")

    # --- Key insights ---
    lines.append("## Key Insights")
    # Find best config
    best_cfg = max(sorted_configs, key=lambda c: sum(
        1 for br in all_results[c] if br.root_cause == RC.LLM_SUCCESS
    ))
    best_fixed = sum(1 for br in all_results[best_cfg] if br.root_cause == RC.LLM_SUCCESS)
    best_total = len(all_results[best_cfg])
    best_cc = cycle_counts.get(best_cfg, "?")
    lines.append(f"  - Best config: c{best_cc} with {best_fixed}/{best_total} "
                 f"({100*best_fixed/best_total:.1f}%) fix rate")

    total_timeout_mismatches = sum(
        sum(1 for br in all_results[cfg] if br.root_cause == RC.INFRA_AGENT_TIMEOUT)
        for cfg in sorted_configs
    )
    lines.append(f"  - Total timeout mismatches across all configs: {total_timeout_mismatches}")

    # Hardest project
    proj_fix_rates = {}
    for proj in all_projects:
        total_bugs = 0
        total_fixed = 0
        for cfg in sorted_configs:
            for br in all_results[cfg]:
                if br.project == proj:
                    total_bugs += 1
                    if br.root_cause == RC.LLM_SUCCESS:
                        total_fixed += 1
        if total_bugs > 0:
            proj_fix_rates[proj] = total_fixed / total_bugs
    if proj_fix_rates:
        hardest = min(proj_fix_rates, key=proj_fix_rates.get)
        easiest = max(proj_fix_rates, key=proj_fix_rates.get)
        lines.append(f"  - Hardest project: {hardest} ({100*proj_fix_rates[hardest]:.1f}% avg fix rate)")
        lines.append(f"  - Easiest project: {easiest} ({100*proj_fix_rates[easiest]:.1f}% avg fix rate)")

    lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main():
    print(f"Root-cause analysis for SWE-agent D4J runs")
    print(f"Results dir: {RESULTS_DIR}")
    print(f"Report dir:  {REPORT_DIR}")
    print()

    if not RESULTS_DIR.exists():
        print(f"ERROR: Results directory not found: {RESULTS_DIR}")
        sys.exit(1)

    # Discover configs
    print("Discovering configs...")
    configs = discover_configs(RESULTS_DIR)
    if not configs:
        print("ERROR: No sweagent config dirs found")
        sys.exit(1)

    print(f"Found {len(configs)} config(s):")
    for c in configs:
        print(f"  {c.name}")
    print()

    # Load and classify all results
    all_results: Dict[str, List[BugResult]] = {}
    cycle_counts: Dict[str, Optional[int]] = {}

    for config_dir in configs:
        name = config_dir.name
        print(f"Processing {name}...")
        results = load_config_results(config_dir)
        all_results[name] = results
        cycle_counts[name] = extract_cycle_count(name)
        fixed = sum(1 for br in results if br.root_cause == RC.LLM_SUCCESS)
        print(f"  {len(results)} bugs, {fixed} fixed ({100*fixed/len(results):.1f}%)")

    print()

    # Create report directory
    REPORT_DIR.mkdir(parents=True, exist_ok=True)

    # Generate per-config reports
    for name, results in all_results.items():
        cc = cycle_counts[name]
        report = generate_config_report(name, results, cc)
        report_path = REPORT_DIR / f"root_cause_{name}.txt"
        report_path.write_text(report)
        print(f"Wrote {report_path.name}")

    # Generate cross-config report
    cross_report = generate_cross_config_report(all_results, cycle_counts)
    cross_path = REPORT_DIR / "root_cause_cross_config.txt"
    cross_path.write_text(cross_report)
    print(f"Wrote {cross_path.name}")

    # Generate JSON summary for programmatic use
    json_summary = {}
    for name, results in all_results.items():
        rc_counts = Counter(br.root_cause for br in results)
        status_counts = Counter(br.final_status for br in results)
        project_fix = defaultdict(lambda: {"total": 0, "fixed": 0})
        for br in results:
            project_fix[br.project]["total"] += 1
            if br.root_cause == RC.LLM_SUCCESS:
                project_fix[br.project]["fixed"] += 1

        json_summary[name] = {
            "cycle_limit": cycle_counts[name],
            "total_bugs": len(results),
            "root_cause_counts": dict(rc_counts),
            "status_counts": dict(status_counts),
            "fix_rate": sum(1 for br in results if br.root_cause == RC.LLM_SUCCESS) / len(results) if results else 0,
            "effective_fix_rate": sum(
                1 for br in results
                if br.root_cause in (RC.LLM_SUCCESS, RC.INFRA_AGENT_TIMEOUT)
            ) / len(results) if results else 0,
            "per_project": dict(project_fix),
            "per_bug": {
                br.instance_id: {
                    "final_status": br.final_status,
                    "root_cause": br.root_cause,
                    "notes": br.notes,
                    "edits": br.log.num_edits,
                    "test_runs": br.log.num_test_runs,
                    "test_pass_seen": br.log.test_pass_seen,
                    "submit_seen": br.log.submit_seen,
                    "wall_time_s": br.wall_time_s,
                }
                for br in results
            },
        }

    json_path = REPORT_DIR / "root_cause_summary.json"
    with open(json_path, "w") as f:
        json.dump(json_summary, f, indent=2, default=str)
    print(f"Wrote {json_path.name}")

    print(f"\nAll reports saved to {REPORT_DIR}/")

    # Print quick summary to stdout
    print("\n" + "=" * 60)
    print("QUICK SUMMARY")
    print("=" * 60)
    for cfg in sorted(all_results.keys(), key=lambda c: (cycle_counts.get(c) or 999, c)):
        results = all_results[cfg]
        total = len(results)
        fixed = sum(1 for br in results if br.root_cause == RC.LLM_SUCCESS)
        timeout_fix = sum(1 for br in results if br.root_cause == RC.INFRA_AGENT_TIMEOUT)
        cc = cycle_counts.get(cfg, "?")
        short = f"c{cc}"
        print(f"  {short:>5s}: {fixed:3d}/{total} fixed ({100*fixed/total:5.1f}%) "
              f"+ {timeout_fix} timeout-mismatches "
              f"= {fixed+timeout_fix}/{total} effective ({100*(fixed+timeout_fix)/total:5.1f}%)")


if __name__ == "__main__":
    main()
