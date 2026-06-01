#!/usr/bin/env python3
"""
Root-cause analysis for ReAct (direct mode) on Defects4J.

Analyzes *direct_default configuration directories under the taicen results path.
Computes stats from individual result.json files (not stale summary.json).
Parses _trace.jsonl and _agent.log for behavioral classification.

Usage:
    python3 root_cause_react.py
"""

from __future__ import annotations

import json
import os
import re
import statistics
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

# ============================================================================
#  Paths
# ============================================================================

RESULTS_DIR = Path(
    "/data/wangjian/wj_code/defects4c_dirs/agent_apr/"
    "sweagent_selfcontainedqwen_d4j_results_taicen"
)
REPORT_DIR = RESULTS_DIR / "root_cause_reports"
CONFIG_PATTERN = "*direct_default"
MODEL_SUBDIR = "openai_Qwen_Qwen3.5-397B-A17B-FP8"

# ============================================================================
#  Root cause categories
# ============================================================================

# Infrastructure
INFRA_PATCH_APPLY_FAIL = "INFRA_PATCH_APPLY_FAIL"
INFRA_AGENT_TIMEOUT = "INFRA_AGENT_TIMEOUT"

# Agent design
AGENT_NO_EDIT = "AGENT_NO_EDIT"
AGENT_NO_TEST = "AGENT_NO_TEST"
AGENT_BUDGET_EXHAUSTED = "AGENT_BUDGET_EXHAUSTED"

# Model capability
LLM_SUCCESS = "LLM_SUCCESS"
LLM_WRONG_FIX = "LLM_WRONG_FIX"
LLM_COMPILE_ERROR = "LLM_COMPILE_ERROR"
LLM_REGRESSION = "LLM_REGRESSION"

CATEGORY_DESCRIPTIONS = {
    INFRA_PATCH_APPLY_FAIL: "Infrastructure: patch could not be applied",
    INFRA_AGENT_TIMEOUT: "Infrastructure: agent timed out (may have had a fix in progress)",
    AGENT_NO_EDIT: "Agent never modified source files",
    AGENT_NO_TEST: "Agent edited source but never ran tests",
    AGENT_BUDGET_EXHAUSTED: "Agent exhausted cycle budget without finishing",
    LLM_SUCCESS: "Model produced a plausible fix (all tests pass)",
    LLM_WRONG_FIX: "Model produced a patch but trigger tests still fail",
    LLM_COMPILE_ERROR: "Model produced a patch that does not compile",
    LLM_REGRESSION: "Model produced a patch that passes trigger but fails regression",
}

CATEGORY_ORDER = [
    LLM_SUCCESS,
    LLM_COMPILE_ERROR,
    LLM_WRONG_FIX,
    LLM_REGRESSION,
    AGENT_NO_EDIT,
    AGENT_NO_TEST,
    AGENT_BUDGET_EXHAUSTED,
    INFRA_AGENT_TIMEOUT,
    INFRA_PATCH_APPLY_FAIL,
]


# ============================================================================
#  Data classes
# ============================================================================

@dataclass
class TraceInfo:
    """Parsed information from a _trace.jsonl file."""
    total_cycles: int = 0
    max_cycles: int = 0
    has_edit_cmd: bool = False
    has_compile_cmd: bool = False
    has_test_cmd: bool = False
    test_pass_in_trace: bool = False
    all_pass_session_end: Optional[bool] = None
    patch_produced_session_end: Optional[bool] = None
    commands: list = field(default_factory=list)


@dataclass
class AgentLogInfo:
    """Parsed information from _agent.log."""
    has_edit_cmd: bool = False
    has_compile_cmd: bool = False
    has_test_cmd: bool = False
    test_results: list = field(default_factory=list)  # list of (failing_count, cycle_approx)
    compile_results: list = field(default_factory=list)  # list of (ok: bool, cycle_approx)


@dataclass
class BugResult:
    """Combined analysis for a single bug instance."""
    instance_id: str = ""
    project: str = ""
    bug_id: int = 0
    config: str = ""
    max_cycles: int = 0

    # From result.json
    final_status: str = ""
    error_category: str = ""
    patch_produced: bool = False
    patch_applied: Optional[bool] = None
    compile_pass: Optional[bool] = None
    trigger_pass: Optional[bool] = None
    regression_pass: Optional[bool] = None
    wall_time_s: float = 0.0
    agent_cycles: int = 0

    # From trace / agent log
    trace: Optional[TraceInfo] = None
    agent_log: Optional[AgentLogInfo] = None

    # Classified
    root_cause: str = ""


# ============================================================================
#  Edit command detection
# ============================================================================

EDIT_CMD_PATTERNS = [
    re.compile(r"\bsed\s+-i\b"),
    re.compile(r"\bsed\s+.*-i\b"),
    re.compile(r"\bawk\s+-i\s+inplace\b"),
    re.compile(r"\bpatch\b"),
    re.compile(r"\bed\b"),
    re.compile(r"\bperl\s+-.*i\b"),
    re.compile(r"\bpython.*-c.*open\(.*['\"]w['\"]"),
    re.compile(r"\btee\b"),
    re.compile(r">>?\s"),  # shell redirect
    re.compile(r"\bcp\b.*\.java"),
    re.compile(r"\bmv\b.*\.java"),
    re.compile(r"\bcat\s.*>"),
    re.compile(r"\becho\s.*>"),
    re.compile(r"\bprintf\s.*>"),
]


def is_edit_command(cmd: str) -> bool:
    """Check if a command modifies source files."""
    if not cmd:
        return False
    for pat in EDIT_CMD_PATTERNS:
        if pat.search(cmd):
            return True
    return False


def is_compile_command(cmd: str) -> bool:
    if not cmd:
        return False
    return "defects4j compile" in cmd or "mvn compile" in cmd or "ant compile" in cmd


def is_test_command(cmd: str) -> bool:
    if not cmd:
        return False
    return ("defects4j test" in cmd or "mvn test" in cmd or "ant test" in cmd
            or "pytest" in cmd or "junit" in cmd.lower())


def test_passed(output: str) -> bool:
    """Check if test output indicates all tests passed."""
    if not output:
        return False
    return "Failing tests: 0" in output


# ============================================================================
#  Parsers
# ============================================================================

def parse_trace(trace_path: Path) -> Optional[TraceInfo]:
    """Parse a _trace.jsonl file."""
    if not trace_path.exists():
        return None
    info = TraceInfo()
    try:
        for line in trace_path.read_text().strip().splitlines():
            if not line.strip():
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            etype = entry.get("type", "")
            if etype == "session_start":
                info.max_cycles = entry.get("max_cycles", 0)
            elif etype == "cycle":
                info.total_cycles = max(info.total_cycles, entry.get("cycle", 0))
                cmd = entry.get("cmd", "")
                output = entry.get("output_preview", "")
                info.commands.append(cmd)
                if is_edit_command(cmd):
                    info.has_edit_cmd = True
                if is_compile_command(cmd):
                    info.has_compile_cmd = True
                if is_test_command(cmd):
                    info.has_test_cmd = True
                    if test_passed(output):
                        info.test_pass_in_trace = True
            elif etype == "done":
                info.total_cycles = max(info.total_cycles, entry.get("cycle", 0))
            elif etype == "session_end":
                info.all_pass_session_end = entry.get("all_pass")
                info.patch_produced_session_end = entry.get("patch_produced")
                info.total_cycles = max(info.total_cycles, entry.get("cycles", 0))
    except Exception:
        return None
    return info


def parse_agent_log(log_path: Path) -> Optional[AgentLogInfo]:
    """Parse a _agent.log file for CMD/OUT blocks."""
    if not log_path.exists():
        return None
    info = AgentLogInfo()
    try:
        text = log_path.read_text(errors="replace")
    except Exception:
        return None

    # Find CMD: / OUT: blocks
    cmd_pattern = re.compile(r"^CMD:\s*(.+)$", re.MULTILINE)
    # Find RC and OUT after CMD
    block_pattern = re.compile(
        r"CMD:\s*(.+?)\nRC:\s*(\d+)\nOUT:\s*(.*?)(?=\n(?:ASSISTANT|A:|CMD:|\Z))",
        re.DOTALL,
    )

    for m in cmd_pattern.finditer(text):
        cmd = m.group(1).strip()
        if is_edit_command(cmd):
            info.has_edit_cmd = True
        if is_compile_command(cmd):
            info.has_compile_cmd = True
        if is_test_command(cmd):
            info.has_test_cmd = True

    for m in block_pattern.finditer(text):
        cmd = m.group(1).strip()
        rc = int(m.group(2))
        out = m.group(3).strip()

        if is_compile_command(cmd):
            info.compile_results.append(("OK" in out or rc == 0, 0))
        if is_test_command(cmd):
            fail_match = re.search(r"Failing tests:\s*(\d+)", out)
            if fail_match:
                info.test_results.append((int(fail_match.group(1)), 0))

    return info


# ============================================================================
#  Root cause classification
# ============================================================================

def classify_root_cause(bug: BugResult) -> str:
    """Classify root cause for a bug instance."""

    # Success
    if bug.final_status == "plausible":
        return LLM_SUCCESS

    # Infrastructure: patch apply failure
    if bug.error_category == "infrastructure":
        return INFRA_PATCH_APPLY_FAIL
    if bug.patch_applied is False and bug.patch_produced:
        return INFRA_PATCH_APPLY_FAIL

    # Agent timeout
    if bug.final_status == "agent_timeout" or bug.error_category == "agent_timeout":
        # Check if agent had a partial fix
        return INFRA_AGENT_TIMEOUT

    # Patch produced but failed at compile
    if bug.final_status == "compile_fail" or bug.error_category == "compile_error":
        return LLM_COMPILE_ERROR
    if bug.patch_produced and bug.compile_pass is False:
        return LLM_COMPILE_ERROR

    # Patch produced, compiles, but trigger tests fail
    if bug.final_status == "trigger_fail" or bug.error_category == "test_failure":
        return LLM_WRONG_FIX
    if bug.patch_produced and bug.trigger_pass is False:
        return LLM_WRONG_FIX

    # Patch produced, trigger passes, but regression
    if bug.final_status == "regression_fail" or bug.error_category == "regression":
        return LLM_REGRESSION
    if bug.patch_produced and bug.regression_pass is False:
        return LLM_REGRESSION

    # Patch produced but status unclear -- classify by available info
    if bug.final_status == "patch_produced" and bug.patch_produced:
        # Patch was produced but no validation info -- treat as wrong fix
        return LLM_WRONG_FIX

    # No patch produced -- dig into trace
    trace = bug.trace
    agent = bug.agent_log

    has_edit = False
    has_test = False
    budget_exhausted = False

    if trace:
        has_edit = has_edit or trace.has_edit_cmd
        has_test = has_test or trace.has_test_cmd
        if trace.max_cycles > 0 and trace.total_cycles >= trace.max_cycles:
            budget_exhausted = True
    if agent:
        has_edit = has_edit or agent.has_edit_cmd
        has_test = has_test or agent.has_test_cmd

    if not has_edit:
        if budget_exhausted:
            return AGENT_BUDGET_EXHAUSTED
        return AGENT_NO_EDIT

    if has_edit and not has_test:
        if budget_exhausted:
            return AGENT_BUDGET_EXHAUSTED
        return AGENT_NO_TEST

    if budget_exhausted:
        return AGENT_BUDGET_EXHAUSTED

    # Fallback: agent edited and tested but no patch produced
    # This can happen if the agent's final state didn't yield a clean diff
    return AGENT_NO_EDIT


# ============================================================================
#  Discovery and loading
# ============================================================================

def discover_configs() -> List[Path]:
    """Find all *direct_default config directories."""
    configs = sorted(RESULTS_DIR.glob(CONFIG_PATTERN))
    return configs


def extract_cycle_limit(config_name: str) -> int:
    """Extract cycle limit from config dir name like ..._c50_direct_default."""
    m = re.search(r"_c(\d+)_", config_name)
    return int(m.group(1)) if m else 0


def load_config_results(config_dir: Path) -> List[BugResult]:
    """Load all bug results for a single config."""
    instances_dir = config_dir / "instances" / MODEL_SUBDIR
    if not instances_dir.exists():
        return []

    results = []
    config_name = config_dir.name
    cycle_limit = extract_cycle_limit(config_name)

    for bug_dir in sorted(instances_dir.iterdir()):
        if not bug_dir.is_dir():
            continue

        result_json = bug_dir / "result.json"
        if not result_json.exists():
            continue

        try:
            data = json.loads(result_json.read_text())
        except (json.JSONDecodeError, OSError):
            continue

        instance_id = data.get("instance_id", bug_dir.name)

        bug = BugResult(
            instance_id=instance_id,
            project=data.get("project_id", ""),
            bug_id=data.get("bug_id", 0),
            config=config_name,
            max_cycles=cycle_limit,
            final_status=data.get("final_status", ""),
            error_category=data.get("error_category", ""),
            patch_produced=data.get("patch_produced", False),
            patch_applied=data.get("patch_applied"),
            compile_pass=data.get("compile_pass"),
            trigger_pass=data.get("trigger_pass"),
            regression_pass=data.get("regression_pass"),
            wall_time_s=data.get("wall_time_s", 0.0),
            agent_cycles=data.get("agent_cycles", 0),
        )

        # Parse trace
        trace_file = bug_dir / f"{instance_id}_trace.jsonl"
        bug.trace = parse_trace(trace_file)

        # Parse agent log
        agent_log_file = bug_dir / f"{instance_id}_agent.log"
        bug.agent_log = parse_agent_log(agent_log_file)

        # Classify
        bug.root_cause = classify_root_cause(bug)

        results.append(bug)

    return results


# ============================================================================
#  Report generation
# ============================================================================

def make_config_report(config_name: str, bugs: List[BugResult]) -> str:
    """Generate a markdown report for a single config."""
    lines = []
    cycle_limit = extract_cycle_limit(config_name)
    lines.append(f"# ReAct Root Cause Analysis: {config_name}")
    lines.append(f"")
    lines.append(f"- **Cycle limit:** {cycle_limit}")
    lines.append(f"- **Total bugs:** {len(bugs)}")
    lines.append("")

    # Overall status distribution
    status_counts = Counter(b.final_status for b in bugs)
    lines.append("## Final Status Distribution")
    lines.append("")
    lines.append("| Status | Count | % |")
    lines.append("|--------|------:|----:|")
    for status, count in sorted(status_counts.items(), key=lambda x: -x[1]):
        pct = 100.0 * count / len(bugs) if bugs else 0
        lines.append(f"| {status} | {count} | {pct:.1f}% |")
    lines.append("")

    # Root cause distribution
    rc_counts = Counter(b.root_cause for b in bugs)
    lines.append("## Root Cause Distribution")
    lines.append("")
    lines.append("| Root Cause | Description | Count | % |")
    lines.append("|------------|-------------|------:|----:|")
    for rc in CATEGORY_ORDER:
        count = rc_counts.get(rc, 0)
        if count == 0:
            continue
        pct = 100.0 * count / len(bugs) if bugs else 0
        desc = CATEGORY_DESCRIPTIONS.get(rc, "")
        lines.append(f"| {rc} | {desc} | {count} | {pct:.1f}% |")
    lines.append("")

    # Success rate
    success_count = rc_counts.get(LLM_SUCCESS, 0)
    lines.append(f"## Key Metrics")
    lines.append("")
    lines.append(f"- **Plausible fixes:** {success_count}/{len(bugs)} "
                 f"({100.0 * success_count / len(bugs):.1f}%)" if bugs else "")

    # Patch production rate
    patch_count = sum(1 for b in bugs if b.patch_produced)
    lines.append(f"- **Patches produced:** {patch_count}/{len(bugs)} "
                 f"({100.0 * patch_count / len(bugs):.1f}%)" if bugs else "")

    # Of patches produced, how many compile
    patches_with_compile = [b for b in bugs if b.patch_produced and b.compile_pass is not None]
    compile_ok = sum(1 for b in patches_with_compile if b.compile_pass)
    if patches_with_compile:
        lines.append(f"- **Compile rate (of patches):** {compile_ok}/{len(patches_with_compile)} "
                     f"({100.0 * compile_ok / len(patches_with_compile):.1f}%)")

    # Wall time stats
    times = [b.wall_time_s for b in bugs if b.wall_time_s > 0]
    if times:
        lines.append(f"- **Avg wall time:** {statistics.mean(times):.1f}s "
                     f"(median {statistics.median(times):.1f}s, "
                     f"max {max(times):.1f}s)")
    lines.append("")

    # Cycle usage from trace
    cycle_usages = []
    for b in bugs:
        if b.trace and b.trace.total_cycles > 0:
            cycle_usages.append(b.trace.total_cycles)
    if cycle_usages:
        lines.append(f"## Cycle Usage (from trace)")
        lines.append("")
        lines.append(f"- **Avg cycles used:** {statistics.mean(cycle_usages):.1f} / {cycle_limit}")
        lines.append(f"- **Median cycles:** {statistics.median(cycle_usages):.1f}")
        lines.append(f"- **Max cycles:** {max(cycle_usages)}")
        lines.append(f"- **Bugs at cycle limit:** "
                     f"{sum(1 for c in cycle_usages if c >= cycle_limit)}")
        lines.append("")

    # Per-project breakdown
    project_bugs = defaultdict(list)
    for b in bugs:
        project_bugs[b.project].append(b)

    lines.append("## Per-Project Results")
    lines.append("")
    lines.append("| Project | Total | Plausible | Rate | No Patch | Compile Fail "
                 "| Wrong Fix | Regression | Timeout |")
    lines.append("|---------|------:|----------:|-----:|---------:|-------------:"
                 "|-----------:|-----------:|--------:|")
    for proj in sorted(project_bugs.keys()):
        pbugs = project_bugs[proj]
        total = len(pbugs)
        plausible = sum(1 for b in pbugs if b.root_cause == LLM_SUCCESS)
        rate = 100.0 * plausible / total if total else 0
        no_patch = sum(1 for b in pbugs if b.root_cause in
                       (AGENT_NO_EDIT, AGENT_NO_TEST, AGENT_BUDGET_EXHAUSTED))
        compile_fail = sum(1 for b in pbugs if b.root_cause == LLM_COMPILE_ERROR)
        wrong_fix = sum(1 for b in pbugs if b.root_cause == LLM_WRONG_FIX)
        regression = sum(1 for b in pbugs if b.root_cause == LLM_REGRESSION)
        timeout = sum(1 for b in pbugs if b.root_cause == INFRA_AGENT_TIMEOUT)
        lines.append(f"| {proj} | {total} | {plausible} | {rate:.0f}% | "
                     f"{no_patch} | {compile_fail} | {wrong_fix} | {regression} | {timeout} |")
    lines.append("")

    # Failure details: list each failed bug
    failed_bugs = [b for b in bugs if b.root_cause != LLM_SUCCESS]
    if failed_bugs:
        lines.append("## Failure Details")
        lines.append("")
        lines.append("| Instance | Root Cause | Status | Patch? | Compile? | "
                     "Trigger? | Regression? | Cycles | Time(s) |")
        lines.append("|----------|-----------|--------|--------|----------|"
                     "----------|-------------|-------:|--------:|")
        for b in sorted(failed_bugs, key=lambda x: (x.root_cause, x.instance_id)):
            patch = "Y" if b.patch_produced else "N"
            comp = {True: "Y", False: "N", None: "-"}.get(b.compile_pass, "-")
            trig = {True: "Y", False: "N", None: "-"}.get(b.trigger_pass, "-")
            regr = {True: "Y", False: "N", None: "-"}.get(b.regression_pass, "-")
            cycles = b.trace.total_cycles if b.trace else b.agent_cycles
            lines.append(f"| {b.instance_id} | {b.root_cause} | {b.final_status} | "
                         f"{patch} | {comp} | {trig} | {regr} | {cycles} | "
                         f"{b.wall_time_s:.0f} |")
        lines.append("")

    return "\n".join(lines)


def make_cross_config_report(
    all_results: Dict[str, List[BugResult]],
) -> str:
    """Generate a cross-config comparison report."""
    lines = []
    lines.append("# ReAct Cross-Config Root Cause Analysis")
    lines.append("")
    lines.append(f"**Model:** {MODEL_SUBDIR}")
    lines.append(f"**Configs analyzed:** {len(all_results)}")
    lines.append("")

    # Sort configs by cycle limit
    sorted_configs = sorted(all_results.keys(), key=lambda c: extract_cycle_limit(c))

    # ---- Summary table ----
    lines.append("## Summary by Cycle Limit")
    lines.append("")
    lines.append("| Cycle Limit | Total | Plausible | Rate | Patches | "
                 "Compile Fail | Wrong Fix | Regression | No Edit | No Test | "
                 "Budget Exhaust | Timeout | Infra |")
    lines.append("|------------:|------:|----------:|-----:|--------:|"
                 "-------------:|-----------:|-----------:|--------:|--------:|"
                 "---------------:|--------:|------:|")

    for config in sorted_configs:
        bugs = all_results[config]
        cl = extract_cycle_limit(config)
        total = len(bugs)
        rc = Counter(b.root_cause for b in bugs)
        plausible = rc.get(LLM_SUCCESS, 0)
        rate = 100.0 * plausible / total if total else 0
        patches = sum(1 for b in bugs if b.patch_produced)
        lines.append(
            f"| {cl} | {total} | {plausible} | {rate:.1f}% | {patches} | "
            f"{rc.get(LLM_COMPILE_ERROR, 0)} | {rc.get(LLM_WRONG_FIX, 0)} | "
            f"{rc.get(LLM_REGRESSION, 0)} | {rc.get(AGENT_NO_EDIT, 0)} | "
            f"{rc.get(AGENT_NO_TEST, 0)} | {rc.get(AGENT_BUDGET_EXHAUSTED, 0)} | "
            f"{rc.get(INFRA_AGENT_TIMEOUT, 0)} | {rc.get(INFRA_PATCH_APPLY_FAIL, 0)} |"
        )
    lines.append("")

    # ---- Root cause proportions ----
    lines.append("## Root Cause Proportions by Cycle Limit")
    lines.append("")
    header = "| Root Cause |"
    sep = "|------------|"
    for config in sorted_configs:
        cl = extract_cycle_limit(config)
        header += f" c{cl} |"
        sep += "------:|"
    lines.append(header)
    lines.append(sep)

    for rc_cat in CATEGORY_ORDER:
        row = f"| {rc_cat} |"
        for config in sorted_configs:
            bugs = all_results[config]
            count = sum(1 for b in bugs if b.root_cause == rc_cat)
            pct = 100.0 * count / len(bugs) if bugs else 0
            row += f" {pct:.1f}% |"
        lines.append(row)
    lines.append("")

    # ---- Wall time comparison ----
    lines.append("## Wall Time by Cycle Limit")
    lines.append("")
    lines.append("| Cycle Limit | Mean(s) | Median(s) | P90(s) | Max(s) |")
    lines.append("|------------:|--------:|----------:|-------:|-------:|")
    for config in sorted_configs:
        bugs = all_results[config]
        cl = extract_cycle_limit(config)
        times = sorted([b.wall_time_s for b in bugs if b.wall_time_s > 0])
        if times:
            mean_t = statistics.mean(times)
            med_t = statistics.median(times)
            p90_idx = int(0.9 * len(times))
            p90_t = times[min(p90_idx, len(times) - 1)]
            max_t = max(times)
            lines.append(f"| {cl} | {mean_t:.1f} | {med_t:.1f} | {p90_t:.1f} | {max_t:.1f} |")
    lines.append("")

    # ---- Per-project cross-config ----
    # Collect all projects
    all_projects = set()
    for bugs in all_results.values():
        for b in bugs:
            all_projects.add(b.project)
    all_projects = sorted(all_projects)

    lines.append("## Per-Project Plausible Rate by Cycle Limit")
    lines.append("")
    header = "| Project |"
    sep = "|---------|"
    for config in sorted_configs:
        cl = extract_cycle_limit(config)
        header += f" c{cl} |"
        sep += "------:|"
    lines.append(header)
    lines.append(sep)

    for proj in all_projects:
        row = f"| {proj} |"
        for config in sorted_configs:
            pbugs = [b for b in all_results[config] if b.project == proj]
            if pbugs:
                plausible = sum(1 for b in pbugs if b.root_cause == LLM_SUCCESS)
                row += f" {plausible}/{len(pbugs)} |"
            else:
                row += " - |"
        lines.append(row)
    lines.append("")

    # ---- Bug-level cross-config (which bugs are fixed by which config) ----
    lines.append("## Bug Fix Consistency Across Configs")
    lines.append("")

    # Collect per-bug fix status
    bug_fix_map: Dict[str, Dict[str, bool]] = defaultdict(dict)
    for config in sorted_configs:
        for b in all_results[config]:
            bug_fix_map[b.instance_id][config] = (b.root_cause == LLM_SUCCESS)

    # Find bugs fixed by at least one config
    any_fixed = {bid for bid, fixes in bug_fix_map.items() if any(fixes.values())}
    lines.append(f"- **Bugs fixed by at least one config:** {len(any_fixed)}")

    # Fixed by all configs
    all_fixed = {bid for bid, fixes in bug_fix_map.items()
                 if len(fixes) == len(sorted_configs) and all(fixes.values())}
    lines.append(f"- **Bugs fixed by ALL configs:** {len(all_fixed)}")

    # Fixed only by highest config
    only_highest = set()
    highest_config = sorted_configs[-1] if sorted_configs else None
    if highest_config:
        for bid in any_fixed:
            fixes = bug_fix_map[bid]
            if fixes.get(highest_config) and sum(fixes.values()) == 1:
                only_highest.add(bid)
        cl = extract_cycle_limit(highest_config)
        lines.append(f"- **Bugs fixed ONLY by c{cl}:** {len(only_highest)}")
    lines.append("")

    # Detailed fix matrix for bugs fixed by at least one config
    if any_fixed:
        lines.append("### Fix Matrix (bugs fixed by at least one config)")
        lines.append("")
        header = "| Instance |"
        sep = "|----------|"
        for config in sorted_configs:
            cl = extract_cycle_limit(config)
            header += f" c{cl} |"
            sep += "------|"
        lines.append(header)
        lines.append(sep)

        for bid in sorted(any_fixed):
            row = f"| {bid} |"
            for config in sorted_configs:
                fixed = bug_fix_map[bid].get(config)
                if fixed is None:
                    row += " - |"
                elif fixed:
                    row += " PASS |"
                else:
                    row += " FAIL |"
            lines.append(row)
        lines.append("")

    # ---- Agent behavior patterns ----
    lines.append("## Agent Behavior Patterns")
    lines.append("")
    lines.append("| Cycle Limit | Avg Cycles | Edit Rate | Test Rate | "
                 "Compile Rate | Test-Pass-in-Trace Rate |")
    lines.append("|------------:|-----------:|----------:|----------:|"
                 "-------------:|------------------------:|")
    for config in sorted_configs:
        bugs = all_results[config]
        cl = extract_cycle_limit(config)
        cycles = [b.trace.total_cycles for b in bugs if b.trace and b.trace.total_cycles > 0]
        avg_c = statistics.mean(cycles) if cycles else 0
        traced = [b for b in bugs if b.trace]
        edit_rate = (100.0 * sum(1 for b in traced if b.trace.has_edit_cmd) / len(traced)
                     if traced else 0)
        test_rate = (100.0 * sum(1 for b in traced if b.trace.has_test_cmd) / len(traced)
                     if traced else 0)
        compile_rate = (100.0 * sum(1 for b in traced if b.trace.has_compile_cmd) / len(traced)
                        if traced else 0)
        test_pass_rate = (100.0 * sum(1 for b in traced if b.trace.test_pass_in_trace) / len(traced)
                          if traced else 0)
        lines.append(f"| {cl} | {avg_c:.1f} | {edit_rate:.1f}% | {test_rate:.1f}% | "
                     f"{compile_rate:.1f}% | {test_pass_rate:.1f}% |")
    lines.append("")

    return "\n".join(lines)


# ============================================================================
#  Main
# ============================================================================

def main():
    print(f"Discovering configs in: {RESULTS_DIR}")
    configs = discover_configs()
    if not configs:
        print("ERROR: No *direct_default configs found.")
        return

    print(f"Found {len(configs)} direct_default configs:")
    for c in configs:
        print(f"  - {c.name}")

    # Load all results
    all_results: Dict[str, List[BugResult]] = {}
    for config_dir in configs:
        print(f"\nLoading {config_dir.name}...")
        bugs = load_config_results(config_dir)
        print(f"  Loaded {len(bugs)} bug instances")
        all_results[config_dir.name] = bugs

        # Quick summary
        rc_counts = Counter(b.root_cause for b in bugs)
        for rc in CATEGORY_ORDER:
            count = rc_counts.get(rc, 0)
            if count > 0:
                print(f"    {rc}: {count}")

    # Create report directory
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    print(f"\nWriting reports to: {REPORT_DIR}")

    # Per-config reports
    for config_name, bugs in all_results.items():
        report = make_config_report(config_name, bugs)
        report_file = REPORT_DIR / f"root_cause_{config_name}.md"
        report_file.write_text(report)
        print(f"  Wrote: {report_file.name}")

    # Cross-config report
    cross_report = make_cross_config_report(all_results)
    cross_file = REPORT_DIR / "root_cause_cross_config.md"
    cross_file.write_text(cross_report)
    print(f"  Wrote: {cross_file.name}")

    # Also write a JSON dump of all classifications
    json_data = {}
    for config_name, bugs in all_results.items():
        json_data[config_name] = {
            "cycle_limit": extract_cycle_limit(config_name),
            "total_bugs": len(bugs),
            "root_cause_counts": dict(Counter(b.root_cause for b in bugs)),
            "status_counts": dict(Counter(b.final_status for b in bugs)),
            "bugs": [
                {
                    "instance_id": b.instance_id,
                    "project": b.project,
                    "bug_id": b.bug_id,
                    "root_cause": b.root_cause,
                    "final_status": b.final_status,
                    "patch_produced": b.patch_produced,
                    "compile_pass": b.compile_pass,
                    "trigger_pass": b.trigger_pass,
                    "regression_pass": b.regression_pass,
                    "cycles_used": b.trace.total_cycles if b.trace else None,
                    "wall_time_s": b.wall_time_s,
                }
                for b in bugs
            ],
        }
    json_file = REPORT_DIR / "root_cause_all.json"
    json_file.write_text(json.dumps(json_data, indent=2))
    print(f"  Wrote: {json_file.name}")

    # Print summary
    print("\n" + "=" * 70)
    print("SUMMARY")
    print("=" * 70)
    sorted_configs = sorted(all_results.keys(), key=lambda c: extract_cycle_limit(c))
    for config in sorted_configs:
        bugs = all_results[config]
        cl = extract_cycle_limit(config)
        plausible = sum(1 for b in bugs if b.root_cause == LLM_SUCCESS)
        print(f"  c{cl:>3}: {plausible:>3}/{len(bugs)} plausible "
              f"({100.0 * plausible / len(bugs):.1f}%)")

    print("\nDone.")


if __name__ == "__main__":
    main()
