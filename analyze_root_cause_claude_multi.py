#!/usr/bin/env python3
"""
Root-cause analysis for LLM-generated Defects4J patches.

Merges two analysis dimensions into one report:
  1. Per-sample LLM classification — why each patch attempt failed
  2. Token / trajectory analysis   — resource usage patterns from output.jsonl

Supported models (auto-detected from --model):
  sonnet / opus / haiku / claude-*   → Anthropic Messages API
  gpt-* / o1-* / o3-* / o4-*        → OpenAI Chat API
  anything else                      → OpenAI-compatible (needs --base-url)

Usage:
  python3 root_cause_analyze.py d4j_results/<run> --model sonnet
  python3 root_cause_analyze.py d4j_results/<run> --model gpt-4o
  python3 root_cause_analyze.py d4j_results/<run> --model Qwen/Qwen3.5-397B-A17B-FP8 \\
      --base-url http://localhost:8000/v1

Constraint: only root_cause.md is written inside the run directory.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import statistics
import sys
import time
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
import urllib.request
import urllib.error
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


PRINT_LOCK = threading.Lock()


def eprint(*args, **kwargs) -> None:
    with PRINT_LOCK:
        print(*args, **kwargs)


# ═══════════════════════════════════════════════════════════════════════
#  Categories — REFINEMENT TARGET: edit these based on actual data
# ═══════════════════════════════════════════════════════════════════════

MAJOR_CATEGORIES = [
    "No patch generated",
    "Patch application / formatting issue",
    "Compile-time breakage introduced by patch",
    "Misunderstood bug semantics",
    "Partial fix / incomplete condition coverage",
    "Overfitting to trigger tests",
    "Incorrect API or type usage",
    "Regression introduced in unrelated behavior",
    "Wrong fault localization target",
    "No effective change / equivalent patch",
    "Insufficient project context or missing cross-file reasoning",
    "Non-buggy code edited / spurious change",
    "Other",
]

MINOR_GUIDANCE = {
    "No patch generated": [
        "empty patch", "aborted before editing", "planning only",
        "could not produce executable diff", "token limit hit mid-edit",
        "analysis paralysis — reasoning without patching",
    ],
    "Patch application / formatting issue": [
        "search/replace mismatch", "malformed diff", "patch apply failed",
        "edited stale context", "wrong hunk target",
    ],
    "Compile-time breakage introduced by patch": [
        "syntax error", "missing symbol", "incompatible return type",
        "unreachable code", "missing import",
    ],
    "Misunderstood bug semantics": [
        "wrong invariant", "misread null-handling intent",
        "misread boundary condition", "incorrect exception behavior",
        "inverted logic",
    ],
    "Partial fix / incomplete condition coverage": [
        "handles one branch only", "misses edge case",
        "fix is too narrow", "missing state update",
    ],
    "Overfitting to trigger tests": [
        "special-cased observed failure", "hard-coded behavior",
        "passes trigger but breaks regression",
    ],
    "Incorrect API or type usage": [
        "wrong method call", "type mismatch", "invented API",
        "incorrect collection handling", "visibility or import issue",
    ],
    "Regression introduced in unrelated behavior": [
        "changes broader behavior", "breaks contract",
        "side effect on other code paths",
    ],
    "Wrong fault localization target": [
        "edited wrong method", "edited wrong file",
        "correct file but wrong lines", "fix should be elsewhere",
    ],
    "No effective change / equivalent patch": [
        "semantically no-op", "comments only",
        "wrong edit that does not affect failing path",
    ],
    "Insufficient project context or missing cross-file reasoning": [
        "cross-file dependency missed", "class interaction missed",
        "helper method contract missed",
    ],
    "Non-buggy code edited / spurious change": [
        "refactor without fixing bug", "cleanup instead of repair",
        "defensive code with no effect",
    ],
    "Other": ["other"],
}


# ═══════════════════════════════════════════════════════════════════════
#  Data model
# ═══════════════════════════════════════════════════════════════════════

@dataclass
class Case:
    instance_id: str
    sample_id: int
    project_id: str
    bug_id: str
    patch_applied: Optional[bool] = None
    compile_pass: Optional[bool] = None
    trigger_pass: Optional[bool] = None
    regression_pass: Optional[bool] = None
    num_failures: Optional[int] = None
    final_status: str = "unknown"
    validation_output: str = ""
    patch_text: str = ""
    raw_model_patch: str = ""
    edited_files: List[str] = field(default_factory=list)
    repair_log_tail: str = ""
    trace_summary: str = ""


@dataclass
class Classification:
    instance_id: str
    sample_id: int
    project_id: str
    bug_id: str
    status: str
    severity: str = "major"
    major_category: str = "Other"
    minor_category: str = "other"
    reason_summary: str = ""
    evidence: List[str] = field(default_factory=list)
    confidence: int = 3
    quality_score: int = 3
    example_snippet: str = ""
    notes: str = ""


@dataclass
class TokenStats:
    """Per-instance token usage from output.jsonl trajectory data."""
    instance_id: str
    total_prompt_tokens: int = 0
    total_completion_tokens: int = 0
    max_completion_tokens: int = 0
    num_calls: int = 0
    has_patch_in_raw: bool = False


# ═══════════════════════════════════════════════════════════════════════
#  Helpers
# ═══════════════════════════════════════════════════════════════════════

def trim(text: str, max_chars: int) -> str:
    text = (text or "").strip()
    return text if len(text) <= max_chars else text[: max_chars - 3] + "..."


def load_json(path: Path, default=None):
    if not path.exists():
        return default
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def load_jsonl(path: Path) -> List[Dict]:
    if not path.exists():
        return []
    rows = []
    with path.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                rows.append({"_corrupt": line[:300]})
    return rows


def tail_text(path: Path, max_chars: int = 4000) -> str:
    if not path.exists():
        return ""
    raw = path.read_text(encoding="utf-8", errors="replace")
    if len(raw) > max_chars:
        return "...\n" + raw[-max_chars:]
    return raw.strip()


def safe_int(x) -> Optional[int]:
    try:
        return int(x)
    except Exception:
        return None


# ═══════════════════════════════════════════════════════════════════════
#  Trace trajectory summarizer
# ═══════════════════════════════════════════════════════════════════════

def summarize_trace(trace_records: List[Dict], max_chars: int = 4000) -> str:
    """Build a structured text summary of the agent's repair trajectory.

    The summary captures the action sequence, edit/revert cycles,
    compile/test attempts, stuck patterns, and patch proposal evolution.
    """
    if not trace_records:
        return ""

    session_start = None
    session_end = None
    cycles = []
    for rec in trace_records:
        rtype = rec.get("type", "")
        if rtype == "session_start":
            session_start = rec
        elif rtype == "session_end":
            session_end = rec
        elif rtype == "cycle":
            cycles.append(rec)

    if not cycles:
        return ""

    parts = []

    # Header stats
    total = len(cycles)
    if session_end and session_end.get("total_cycles"):
        total = session_end["total_cycles"]
    max_cyc = session_end.get("max_cycles", "?") if session_end else "?"
    parts.append(f"Trajectory: {total}/{max_cyc} cycles used")

    if session_end:
        parts.append(
            f"Stats: compile={session_end.get('compile_successes',0)}/{session_end.get('compile_attempts',0)}, "
            f"test={session_end.get('test_successes',0)}/{session_end.get('test_attempts',0)}, "
            f"edits={session_end.get('edit_count',0)}, reverts={session_end.get('revert_count',0)}, "
            f"patch_proposals={session_end.get('patch_proposals',0)}"
        )
        if session_end.get("all_pass"):
            parts.append("Agent reported ALL TESTS PASSED before exit")
        elif not session_end.get("patch_produced"):
            parts.append("Agent did NOT produce a patch")

    # Action sequence (compressed)
    actions = [c.get("action", "?") for c in cycles]
    compressed = []
    prev, count = None, 0
    for a in actions:
        if a == prev:
            count += 1
        else:
            if prev is not None:
                compressed.append(f"{prev}x{count}" if count > 1 else prev)
            prev, count = a, 1
    if prev is not None:
        compressed.append(f"{prev}x{count}" if count > 1 else prev)
    seq = " → ".join(compressed)
    if len(seq) > 600:
        seq = seq[:597] + "..."
    parts.append(f"Action flow: {seq}")

    # Key moments: first edit, first compile fail, first test pass, reverts
    for c in cycles:
        cyc = c.get("cycle", "?")
        action = c.get("action", "")
        ok = c.get("action_ok", True)
        out = c.get("output_preview", "")

        if action == "edit_file" and c.get("edit_count", 0) == 1:
            cmd = c.get("command", "")[:120]
            parts.append(f"First edit (cycle {cyc}): {cmd}")

        if action == "d4j_compile" and not ok:
            parts.append(f"Compile FAIL (cycle {cyc}): {out[:120]}")

        if action in ("d4j_test_relevant", "d4j_test_full") and "Failing tests: 0" in out:
            parts.append(f"ALL TESTS PASSED (cycle {cyc})")

        if action in ("d4j_test_relevant", "d4j_test_full") and not ok:
            # Extract failing test names
            fail_lines = [l.strip() for l in out.split("\\n")
                         if l.strip().startswith("- ")]
            if fail_lines:
                parts.append(f"Test failures (cycle {cyc}): {'; '.join(fail_lines[:3])}")

        if c.get("auto_revert"):
            parts.append(f"AUTO-REVERT triggered (cycle {cyc})")

        if c.get("stuck_intervention"):
            parts.append(f"STUCK intervention (cycle {cyc})")

    # Patch proposals evolution
    if session_end and session_end.get("patch_proposal_details"):
        proposals = session_end["patch_proposal_details"]
        parts.append(f"Patch evolution ({len(proposals)} proposals):")
        for i, p in enumerate(proposals[:5]):
            cmd = p.get("command", "")[:100]
            stat = p.get("diff_stat", "")[:80]
            parts.append(f"  #{i+1} (cycle {p.get('cycle','?')}): {cmd}")
            if stat:
                parts.append(f"    diff: {stat}")

    result = "\n".join(parts)
    if len(result) > max_chars:
        result = result[:max_chars - 3] + "..."
    return result


def infer_status(val: Dict, proc: Dict) -> str:
    patch = proc.get("model_patch", "") or ""
    if not patch.strip():
        return "no_patch"
    if not val:
        return "missing_validation"
    if val.get("patch_applied") is False:
        return "patch_apply_failed"
    if val.get("compile_pass") is False:
        return "compile_fail"
    if val.get("regression_pass") is True:
        return "plausible"
    if val.get("trigger_pass") is False:
        return "trigger_fail"
    if val.get("trigger_pass") is True and val.get("regression_pass") is False:
        return "trigger_pass_regression_fail"
    return "unknown"


def infer_status_from_result(result: Dict) -> str:
    final_status = str(result.get("final_status", "") or "").strip()
    if final_status:
        return final_status
    if result.get("patch_produced") is False:
        return "no_patch"
    if result.get("compile_pass") is False:
        return "compile_fail"
    if result.get("regression_pass") is True:
        return "plausible"
    if result.get("trigger_pass") is False:
        return "trigger_fail"
    if result.get("trigger_pass") is True and result.get("regression_pass") is False:
        return "trigger_pass_regression_fail"
    if result.get("error_category") not in (None, "", "none"):
        return "error"
    return "unknown"


def build_validation_map(result: Dict) -> Dict[int, Dict]:
    vm = {}
    for item in result.get("all_validations", []) or []:
        if not isinstance(item, dict):
            continue
        sid = item.get("sample_id")
        if sid is None:
            continue
        try:
            sid = int(sid)
        except Exception:
            continue
        vm[sid] = item
    return vm


def median(values: List[float]) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    n = len(s)
    return s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2


# ═══════════════════════════════════════════════════════════════════════
#  Data collection — patches & validation
# ═══════════════════════════════════════════════════════════════════════

def collect_from_per_bug(run_dir: Path, include_plausible: bool) -> List[Case]:
    per_bug = run_dir / "per_bug"
    if not per_bug.is_dir():
        return []
    cases = []
    for bug_dir in sorted(p for p in per_bug.iterdir() if p.is_dir()):
        result = load_json(bug_dir / "result.json", {}) or {}
        instance_id = result.get("instance_id") or bug_dir.name
        project_id, bug_id = (instance_id.rsplit("_", 1) + ["?"])[:2]

        log_dir = bug_dir / "repair_logs"
        log_tail = ""
        if log_dir.is_dir():
            logs = sorted(log_dir.glob("*.log"))
            if logs:
                log_tail = tail_text(logs[0], 6000)

        proc_files, val_files = {}, {}
        for p in sorted(bug_dir.glob("output_*_processed.jsonl")):
            m = re.search(r"output_(\d+)_processed\.jsonl$", p.name)
            if m:
                proc_files[int(m.group(1))] = p
        for p in sorted(bug_dir.glob("output_*_validation.jsonl")):
            m = re.search(r"output_(\d+)_validation\.jsonl$", p.name)
            if m:
                val_files[int(m.group(1))] = p

        result_validations = build_validation_map(result)
        all_sids = sorted(set(proc_files) | set(val_files) | set(result_validations))

        if not all_sids:
            status = infer_status_from_result(result)
            if include_plausible or status != "plausible":
                cases.append(Case(
                    instance_id=instance_id,
                    sample_id=0,
                    project_id=project_id,
                    bug_id=bug_id,
                    patch_applied=result.get("patch_produced"),
                    compile_pass=result.get("compile_pass"),
                    trigger_pass=result.get("trigger_pass"),
                    regression_pass=result.get("regression_pass"),
                    num_failures=None,
                    final_status=status,
                    validation_output=trim(str(result.get("error_detail", "")), 5000),
                    patch_text=trim(str(result.get("patch_diff", "")), 12000),
                    raw_model_patch="",
                    edited_files=[],
                    repair_log_tail=log_tail,
                ))
            continue

        for sid in all_sids:
            prows = load_jsonl(proc_files.get(sid, Path("/x")))
            vrows = load_jsonl(val_files.get(sid, Path("/x")))
            result_val = result_validations.get(sid)
            if not prows and not vrows and result_val:
                prows = [{}]
                vrows = [result_val]
            row_count = max(len(prows), len(vrows), 1)
            for idx in range(row_count):
                proc = prows[idx] if idx < len(prows) else {}
                val = vrows[idx] if idx < len(vrows) else {}
                if not val and result_val:
                    val = result_val
                status = infer_status(val, proc)
                if status == "missing_validation" and result:
                    status = infer_status_from_result(result)
                if not include_plausible and status == "plausible":
                    continue
                cases.append(Case(
                    instance_id=instance_id, sample_id=sid,
                    project_id=project_id, bug_id=bug_id,
                    patch_applied=val.get("patch_applied", result.get("patch_produced")),
                    compile_pass=val.get("compile_pass", result.get("compile_pass")),
                    trigger_pass=val.get("trigger_pass", result.get("trigger_pass")),
                    regression_pass=val.get("regression_pass", result.get("regression_pass")),
                    num_failures=safe_int(val.get("num_failures")),
                    final_status=status,
                    validation_output=trim(str(val.get("output") or result.get("error_detail", "")), 5000),
                    patch_text=trim(str(proc.get("model_patch") or result.get("patch_diff", "")), 12000),
                    raw_model_patch=trim(str(proc.get("raw_model_patch", "")), 12000),
                    edited_files=list(proc.get("edited_files", []) or []),
                    repair_log_tail=log_tail,
                ))
    return cases


def collect_from_top_level(run_dir: Path, include_plausible: bool,
                           exclude_instances: set) -> List[Case]:
    cases = []
    proc_files, val_files = {}, {}
    for p in sorted(run_dir.glob("output_*_processed.jsonl")):
        m = re.search(r"output_(\d+)_processed\.jsonl$", p.name)
        if m:
            proc_files[int(m.group(1))] = p
    for p in sorted(run_dir.glob("output_*_validation.jsonl")):
        m = re.search(r"output_(\d+)_validation\.jsonl$", p.name)
        if m:
            val_files[int(m.group(1))] = p

    for sid in sorted(set(proc_files) | set(val_files)):
        prows = load_jsonl(proc_files.get(sid, Path("/x")))
        vrows = load_jsonl(val_files.get(sid, Path("/x")))
        for idx in range(max(len(prows), len(vrows), 1)):
            proc = prows[idx] if idx < len(prows) else {}
            val = vrows[idx] if idx < len(vrows) else {}
            iid = proc.get("instance_id") or val.get("instance_id", f"unknown_{idx}")
            if iid in exclude_instances:
                continue
            project_id, bug_id = (iid.rsplit("_", 1) + ["?"])[:2]
            status = infer_status(val, proc)
            if not include_plausible and status == "plausible":
                continue
            cases.append(Case(
                instance_id=iid, sample_id=sid,
                project_id=project_id, bug_id=bug_id,
                patch_applied=val.get("patch_applied"),
                compile_pass=val.get("compile_pass"),
                trigger_pass=val.get("trigger_pass"),
                regression_pass=val.get("regression_pass"),
                num_failures=safe_int(val.get("num_failures")),
                final_status=status,
                validation_output=trim(str(val.get("output", "")), 5000),
                patch_text=trim(str(proc.get("model_patch", "")), 12000),
                raw_model_patch=trim(str(proc.get("raw_model_patch", "")), 12000),
                edited_files=list(proc.get("edited_files", []) or []),
                repair_log_tail="",
            ))
    return cases


def collect_cases(run_dir: Path, include_plausible: bool) -> List[Case]:
    per_bug_cases = collect_from_per_bug(run_dir, include_plausible)
    per_bug_instances = {c.instance_id for c in per_bug_cases}
    sweagent_cases = collect_from_sweagent_instances(run_dir, include_plausible, per_bug_instances)
    seen_instances = per_bug_instances | {c.instance_id for c in sweagent_cases}
    top_cases = collect_from_top_level(run_dir, include_plausible, seen_instances)
    all_cases = per_bug_cases + sweagent_cases + top_cases
    all_cases.sort(key=lambda c: (c.instance_id, c.sample_id))
    return all_cases


def collect_from_sweagent_instances(run_dir: Path, include_plausible: bool,
                                     exclude_instances: set) -> List[Case]:
    """Collect cases from sweagent_selfcontained layout:
        {run_dir}/instances/{model_short}/{instance_id}/result.json
        {run_dir}/instances/{model_short}/{instance_id}/patch.diff
        {run_dir}/instances/{model_short}/{instance_id}/*_trace.jsonl
        {run_dir}/instances/{model_short}/{instance_id}/agent_output.log
    """
    inst_root = run_dir / "instances"
    if not inst_root.is_dir():
        return []
    cases = []
    for model_dir in sorted(p for p in inst_root.iterdir() if p.is_dir()):
        for inst_dir in sorted(p for p in model_dir.iterdir() if p.is_dir()):
            instance_id = inst_dir.name
            if instance_id in exclude_instances:
                continue

            result = load_json(inst_dir / "result.json", {}) or {}
            if not result:
                continue

            project_id = result.get("project_id", "")
            bug_id_val = result.get("bug_id", "?")
            if not project_id:
                parts = instance_id.rsplit("_", 1)
                project_id = parts[0] if len(parts) == 2 else instance_id
                bug_id_val = parts[1] if len(parts) == 2 else "?"

            status = infer_status_from_result(result)
            if not include_plausible and status == "plausible":
                continue

            # Read patch
            patch_text = ""
            patch_path = inst_dir / "patch.diff"
            if patch_path.exists():
                patch_text = trim(patch_path.read_text(encoding="utf-8", errors="replace"), 12000)
            if not patch_text:
                patch_text = trim(str(result.get("patch_diff", "")), 12000)

            # Read log tail
            log_tail = ""
            log_file = inst_dir / "agent_output.log"
            if log_file.exists():
                log_tail = tail_text(log_file, 6000)

            # Read trace for repair context
            trace_summary_text = ""
            trace_files = sorted(inst_dir.glob("*_trace.jsonl"))
            if trace_files:
                trace_rows = load_jsonl(trace_files[0])
                trace_summary_text = summarize_trace(trace_rows)

            combined_log = log_tail
            if trace_summary_text:
                # Prepend a brief stats line to the log
                combined_log = f"[Trace summary available]\n{log_tail}"

            cases.append(Case(
                instance_id=instance_id,
                sample_id=0,
                project_id=project_id,
                bug_id=str(bug_id_val),
                patch_applied=result.get("patch_applied", result.get("patch_produced")),
                compile_pass=result.get("compile_pass"),
                trigger_pass=result.get("trigger_pass"),
                regression_pass=result.get("regression_pass"),
                num_failures=safe_int(result.get("num_failures")),
                final_status=status,
                validation_output=trim(
                    str(result.get("validation_output", "") or result.get("error_detail", "")), 5000),
                patch_text=patch_text,
                raw_model_patch="",
                edited_files=[],
                repair_log_tail=combined_log,
                trace_summary=trace_summary_text,
            ))
    return cases


# ═══════════════════════════════════════════════════════════════════════
#  Data collection — token / trajectory analysis from output.jsonl
# ═══════════════════════════════════════════════════════════════════════

def collect_token_stats(run_dir: Path) -> Tuple[Dict[str, TokenStats], List[int], List[int]]:
    """Parse output.jsonl (per-bug or top-level) and sweagent trace files for token usage.

    Returns:
        per_instance: dict mapping instance_id → TokenStats
        all_prompt_tokens: flat list of per-call prompt token counts
        all_completion_tokens: flat list of per-call completion token counts
    """
    per_instance: Dict[str, TokenStats] = {}
    all_prompt: List[int] = []
    all_completion: List[int] = []

    output_files = []
    # Per-bug output.jsonl files (agentless layout)
    per_bug = run_dir / "per_bug"
    if per_bug.is_dir():
        for bug_dir in sorted(p for p in per_bug.iterdir() if p.is_dir()):
            ofile = bug_dir / "output.jsonl"
            if ofile.exists():
                output_files.append(ofile)
    # Top-level output.jsonl (merged or standalone)
    top_output = run_dir / "output.jsonl"
    if top_output.exists() and not output_files:
        output_files.append(top_output)

    seen_instances = set()
    for ofile in output_files:
        for record in load_jsonl(ofile):
            iid = record.get("instance_id", "")
            if not iid or iid in seen_instances:
                continue
            seen_instances.add(iid)

            ts = TokenStats(instance_id=iid)
            traj = record.get("traj") or []
            raw_outputs = record.get("raw_output") or []

            for item in traj:
                if not isinstance(item, dict):
                    continue
                usage = item.get("usage") or {}
                if isinstance(usage, dict):
                    pt = usage.get("prompt_tokens", 0) or 0
                    ct = usage.get("completion_tokens", 0) or 0
                    if pt > 0 or ct > 0:
                        ts.total_prompt_tokens += pt
                        ts.total_completion_tokens += ct
                        ts.max_completion_tokens = max(ts.max_completion_tokens, ct)
                        ts.num_calls += 1
                        if pt > 0:
                            all_prompt.append(pt)
                        if ct > 0:
                            all_completion.append(ct)

            for raw in raw_outputs:
                if raw and ("<<<<<<< SEARCH" in str(raw) or "diff --git" in str(raw)):
                    ts.has_patch_in_raw = True
                    break

            per_instance[iid] = ts

    # ── Sweagent trace file layout: instances/{model}/{instance_id}/*_trace.jsonl ──
    inst_root = run_dir / "instances"
    if inst_root.is_dir():
        for model_dir in sorted(p for p in inst_root.iterdir() if p.is_dir()):
            for inst_dir in sorted(p for p in model_dir.iterdir() if p.is_dir()):
                iid = inst_dir.name
                if iid in seen_instances:
                    continue
                trace_files = sorted(inst_dir.glob("*_trace.jsonl"))
                if not trace_files:
                    continue
                seen_instances.add(iid)
                ts = TokenStats(instance_id=iid)
                for tf in trace_files:
                    for record in load_jsonl(tf):
                        rtype = record.get("type", "")
                        if rtype == "session_end":
                            # Synthetic stats from the agent loop metrics
                            calls = record.get("total_cycles", 0) or 0
                            ts.num_calls = max(ts.num_calls, calls)
                            ts.has_patch_in_raw = bool(record.get("patch_produced"))
                        elif rtype == "cycle":
                            # Count each cycle as an LLM call
                            action = record.get("action", "")
                            if action and action != "llm_error":
                                ts.num_calls += 1
                per_instance[iid] = ts

    return per_instance, all_prompt, all_completion


# ═══════════════════════════════════════════════════════════════════════
#  LLM prompt — REFINEMENT TARGET: improve for better classification
# ═══════════════════════════════════════════════════════════════════════

SYSTEM_PROMPT = """You are a senior program-repair evaluator.
You analyze failed or weak LLM-generated patches for Defects4J bugs and identify the root cause of failure.
Return STRICT JSON only. No markdown fences, no explanation outside JSON.
Be precise and evidence-grounded. If evidence is weak, lower your confidence.

Key disambiguation rules:
- Empty model_patch with reasoning in raw output → "No patch generated" / "analysis paralysis"
- Patch exists but cannot apply → "Patch application / formatting issue"
- Compiles but fails > 3 tests → likely "Regression" not "Partial fix"
- Edits a file unrelated to failing test → "Wrong fault localization target"
"""

USER_TEMPLATE = """Analyze this LLM-generated patch attempt for Defects4J bug {instance_id} (sample {sample_id}).

**Allowed major categories:** {major_categories}
**Minor category suggestions:** {minor_guidance}

**Case metadata:**
- instance_id: {instance_id}
- sample_id: {sample_id}
- status: {status}
- patch_applied: {patch_applied}
- compile_pass: {compile_pass}
- trigger_pass: {trigger_pass}
- regression_pass: {regression_pass}
- num_failures: {num_failures}
- edited_files: {edited_files}

**[token_context]**
{token_context}

**[agent_trajectory]**
{trace_summary}

**[patch]**
{patch_text}

**[validation_output]**
{validation_output}

**[repair_log_tail]**
{repair_log_tail}

Return JSON with this exact schema:
{{
  "major_category": "<one from allowed list>",
  "minor_category": "<concise label>",
  "severity": "major" | "minor",
  "reason_summary": "<1-2 sentence explanation>",
  "evidence": ["<evidence item 1>", ...],
  "confidence": <1-5>,
  "quality_score": <1-5>,
  "example_snippet": "<max 240 char snippet from patch or output>",
  "notes": "<optional extra context>"
}}"""


# ═══════════════════════════════════════════════════════════════════════
#  Model routing — REFINEMENT TARGET: add aliases for new models
# ═══════════════════════════════════════════════════════════════════════

MODEL_ALIASES: Dict[str, Tuple[str, str]] = {
    "sonnet":   ("anthropic", "claude-sonnet-4-20250514"),
    "opus":     ("anthropic", "claude-opus-4-20250514"),
    "haiku":    ("anthropic", "claude-haiku-4-5-20251001"),
}


def resolve_model(name: str) -> Tuple[str, str]:
    low = name.lower().strip()
    if low in MODEL_ALIASES:
        return MODEL_ALIASES[low]
    if low.startswith("claude"):
        return ("anthropic", name)
    if any(low.startswith(p) for p in ("gpt-", "o1-", "o3-", "o4-")):
        return ("openai", name)
    return ("openai_compat", name)


def pick_api_key(provider: str, explicit: Optional[str]) -> str:
    if explicit:
        return explicit
    if provider == "anthropic":
        key = os.environ.get("ANTHROPIC_API_KEY", "")
    else:
        key = os.environ.get("OPENAI_API_KEY", "")
    if not key:
        env = "ANTHROPIC_API_KEY" if provider == "anthropic" else "OPENAI_API_KEY"
        raise ValueError(f"No API key. Set {env} or pass --api-key.")
    return key


def pick_base_url(provider: str, explicit: Optional[str]) -> str:
    if explicit:
        return explicit.rstrip("/")
    if provider == "anthropic":
        return "https://api.anthropic.com"
    if provider == "openai":
        return os.environ.get("OPENAI_BASE_URL", "https://api.openai.com").rstrip("/")
    url = os.environ.get("OPENAI_BASE_URL", "")
    if not url:
        raise ValueError("This model requires --base-url or OPENAI_BASE_URL.")
    return url.rstrip("/")


# ═══════════════════════════════════════════════════════════════════════
#  Unified LLM Classifier
# ═══════════════════════════════════════════════════════════════════════

class LLMClassifier:
    """Routes to Anthropic or OpenAI(-compatible). No SDK — urllib only."""

    def __init__(self, model: str, api_key: Optional[str] = None,
                 base_url: Optional[str] = None,
                 temperature: float = 0.0, max_retries: int = 3,
                 token_stats: Optional[Dict[str, TokenStats]] = None):
        self.provider, self.model = resolve_model(model)
        self.api_key = pick_api_key(self.provider, api_key)
        self.base_url = pick_base_url(self.provider, base_url)
        self.temperature = temperature
        self.max_retries = max_retries
        self.token_stats = token_stats or {}
        print(f"  provider : {self.provider}", file=sys.stderr)
        print(f"  model    : {self.model}", file=sys.stderr)
        print(f"  endpoint : {self.base_url}", file=sys.stderr)

    def classify(self, case: Case) -> Classification:
        prompt = self._build_prompt(case)
        for attempt in range(self.max_retries):
            try:
                text = self._call(prompt)
                parsed = self._parse_json(text)
                return self._to_classification(case, parsed)
            except Exception as e:
                wait = min(2 ** attempt, 30)
                print(f"  retry {attempt+1}/{self.max_retries} "
                      f"({type(e).__name__}: {e}), wait {wait}s", file=sys.stderr)
                time.sleep(wait)
        return self._fallback(case, "LLM API failed after retries")

    def _build_prompt(self, case: Case) -> str:
        ts = self.token_stats.get(case.instance_id)
        if ts:
            token_ctx = (f"prompt_tokens={ts.total_prompt_tokens}, "
                         f"completion_tokens={ts.total_completion_tokens}, "
                         f"max_single_completion={ts.max_completion_tokens}, "
                         f"num_llm_calls={ts.num_calls}, "
                         f"has_patch_in_raw_output={ts.has_patch_in_raw}")
        else:
            token_ctx = "<not available>"

        return USER_TEMPLATE.format(
            instance_id=case.instance_id, sample_id=case.sample_id,
            status=case.final_status, patch_applied=case.patch_applied,
            compile_pass=case.compile_pass, trigger_pass=case.trigger_pass,
            regression_pass=case.regression_pass, num_failures=case.num_failures,
            edited_files=case.edited_files,
            token_context=token_ctx,
            trace_summary=trim(case.trace_summary, 3000) or "<not available>",
            patch_text=case.patch_text or "<empty patch>",
            validation_output=case.validation_output or "<empty>",
            repair_log_tail=trim(case.repair_log_tail, 3000) or "<not available>",
            major_categories=json.dumps(MAJOR_CATEGORIES),
            minor_guidance=json.dumps(MINOR_GUIDANCE, indent=1),
        )

    def _call(self, user_prompt: str) -> str:
        if self.provider == "anthropic":
            return self._call_anthropic(user_prompt)
        return self._call_openai(user_prompt)

    def _call_anthropic(self, user_prompt: str) -> str:
        url = f"{self.base_url}/v1/messages"
        body = json.dumps({
            "model": self.model, "max_tokens": 1024,
            "temperature": self.temperature,
            "system": SYSTEM_PROMPT,
            "messages": [{"role": "user", "content": user_prompt}],
        }).encode()
        req = urllib.request.Request(url, data=body, method="POST", headers={
            "Content-Type": "application/json",
            "x-api-key": self.api_key,
            "anthropic-version": "2023-06-01",
        })
        with urllib.request.urlopen(req, timeout=180) as resp:
            data = json.loads(resp.read())
        return data["content"][0]["text"]

    def _call_openai(self, user_prompt: str) -> str:
        base = self.base_url
        url = f"{base}/chat/completions" if base.endswith("/v1") else f"{base}/v1/chat/completions"
        body = json.dumps({
            "model": self.model, "max_tokens": 1024,
            "temperature": self.temperature,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user",   "content": user_prompt},
            ],
        }).encode()
        req = urllib.request.Request(url, data=body, method="POST", headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.api_key}",
        })
        with urllib.request.urlopen(req, timeout=180) as resp:
            data = json.loads(resp.read())
        return data["choices"][0]["message"]["content"]

    @staticmethod
    def _parse_json(text: str) -> Dict:
        text = text.strip()
        if text.startswith("```"):
            text = re.sub(r"^```(?:json)?\s*", "", text)
            text = re.sub(r"\s*```$", "", text)
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            m = re.search(r"\{.*\}", text, flags=re.S)
            if m:
                return json.loads(m.group(0))
            raise

    def _to_classification(self, case: Case, d: Dict) -> Classification:
        major = str(d.get("major_category", "Other")).strip()
        if major not in MAJOR_CATEGORIES:
            major = "Other"
        severity = str(d.get("severity", "major")).lower()
        if severity not in ("major", "minor"):
            severity = "major"
        evidence = d.get("evidence", [])
        if isinstance(evidence, str):
            evidence = [evidence]
        try:
            conf = max(1, min(5, int(d.get("confidence", 3))))
        except (ValueError, TypeError):
            conf = 3
        try:
            qs = max(1, min(5, int(d.get("quality_score", 3))))
        except (ValueError, TypeError):
            qs = 3
        return Classification(
            instance_id=case.instance_id, sample_id=case.sample_id,
            project_id=case.project_id, bug_id=case.bug_id,
            status=case.final_status, severity=severity,
            major_category=major,
            minor_category=trim(str(d.get("minor_category", "other")), 80),
            reason_summary=trim(str(d.get("reason_summary", "")), 360),
            evidence=[trim(str(e), 300) for e in evidence[:6]],
            confidence=conf, quality_score=qs,
            example_snippet=trim(str(d.get("example_snippet", "")), 240),
            notes=trim(str(d.get("notes", "")), 260),
        )

    @staticmethod
    def _fallback(case: Case, reason: str) -> Classification:
        return Classification(
            instance_id=case.instance_id, sample_id=case.sample_id,
            project_id=case.project_id, bug_id=case.bug_id,
            status=case.final_status, severity="minor",
            major_category="Other", minor_category="classification failed",
            reason_summary=reason, confidence=1, quality_score=1,
        )


# ═══════════════════════════════════════════════════════════════════════
#  Orchestration
# ═══════════════════════════════════════════════════════════════════════

def classify_all(cases: List[Case], classifier: LLMClassifier, workers: int = 1) -> List[Classification]:
    total = len(cases)
    t0 = time.time()
    workers = max(1, int(workers))

    if workers == 1:
        results: List[Classification] = []
        for i, case in enumerate(cases, 1):
            eprint(f"[{i}/{total}] {case.instance_id} sample={case.sample_id} "
                   f"status={case.final_status}", file=sys.stderr)
            results.append(classifier.classify(case))
            if i < total:
                time.sleep(0.3)
    else:
        results_by_index: Dict[int, Classification] = {}

        def _run(index: int, case: Case) -> Tuple[int, Classification]:
            eprint(f"[{index + 1}/{total}] {case.instance_id} sample={case.sample_id} "
                   f"status={case.final_status}", file=sys.stderr)
            return index, classifier.classify(case)

        with ThreadPoolExecutor(max_workers=workers) as executor:
            futures = [executor.submit(_run, idx, case) for idx, case in enumerate(cases)]
            for future in as_completed(futures):
                idx, classification = future.result()
                results_by_index[idx] = classification

        results = [results_by_index[i] for i in range(total)]

    elapsed = time.time() - t0
    eprint(f"Done in {elapsed:.1f}s ({elapsed/max(total,1):.1f}s/case, workers={workers})", file=sys.stderr)
    return results


# ═══════════════════════════════════════════════════════════════════════
#  Aggregation
# ═══════════════════════════════════════════════════════════════════════

def aggregate(classifications: List[Classification]) -> Dict[str, Any]:
    total = len(classifications)
    by_major: Dict[str, List[Classification]] = defaultdict(list)
    by_instance: Dict[str, List[Classification]] = defaultdict(list)
    for c in classifications:
        by_major[c.major_category].append(c)
        by_instance[c.instance_id].append(c)

    major_sections = []
    for major, rows in sorted(by_major.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        best = sorted(rows, key=lambda r: (-r.quality_score, -r.confidence))[0]
        major_sections.append({
            "major_category": major,
            "count": len(rows),
            "share": round(len(rows) / total * 100, 1) if total else 0,
            "avg_quality": round(statistics.mean(r.quality_score for r in rows), 2),
            "avg_confidence": round(statistics.mean(r.confidence for r in rows), 2),
            "severity_breakdown": dict(Counter(r.severity for r in rows)),
            "minor_counts": Counter(r.minor_category for r in rows).most_common(8),
            "example": best,
        })

    instance_sections = []
    for iid, rows in sorted(by_instance.items()):
        mc = Counter(r.major_category for r in rows)
        dom, dom_n = mc.most_common(1)[0]
        instance_sections.append({
            "instance_id": iid, "total": len(rows),
            "status_counts": dict(Counter(r.status for r in rows)),
            "major_counts": dict(mc),
            "dominant_major": dom, "dominant_count": dom_n,
            "avg_quality": round(statistics.mean(r.quality_score for r in rows), 2),
            "avg_confidence": round(statistics.mean(r.confidence for r in rows), 2),
            "examples": sorted(rows, key=lambda r: (-r.quality_score, -r.confidence))[:3],
        })

    return {
        "total": total,
        "status_counts": dict(Counter(c.status for c in classifications)),
        "severity_counts": dict(Counter(c.severity for c in classifications)),
        "major_sections": major_sections,
        "instance_sections": instance_sections,
    }


def load_run_metadata(run_dir: Path) -> Dict[str, Any]:
    summary_files = list(run_dir.glob("*_summary.json"))
    summary = load_json(summary_files[0], {}) if summary_files else {}
    final_files = list(run_dir.glob("*_final_results.json"))
    if not final_files:
        # Also check for all_results.json (sweagent batch output)
        final_files = list(run_dir.glob("*_all_results.json"))
    final_results = load_json(final_files[0], []) if final_files else []

    # If no summary/final files, synthesize from per-instance result.json files
    if not final_results:
        inst_root = run_dir / "instances"
        if inst_root.is_dir():
            for result_path in sorted(inst_root.rglob("result.json")):
                data = load_json(result_path, None)
                if data and isinstance(data, dict) and "instance_id" in data:
                    final_results.append(data)

    return {"summary": summary or {}, "final_results": final_results or [],
            "args": load_json(run_dir / "args.json", {}) or {}}


# ═══════════════════════════════════════════════════════════════════════
#  Report rendering — REFINEMENT TARGET: add/remove sections
# ═══════════════════════════════════════════════════════════════════════

def _render_token_section(all_prompt: List[int], all_completion: List[int],
                          token_stats: Dict[str, TokenStats],
                          final_results: List[Dict]) -> List[str]:
    """Render the token / trajectory analysis section."""
    L = []
    if not all_prompt:
        L.append("*(No token data available — output.jsonl not found)*")
        return L

    L.append(f"### Prompt tokens")
    L.append(f"- Min: {min(all_prompt):,} | Max: {max(all_prompt):,} | "
             f"Avg: {statistics.mean(all_prompt):,.0f} | Median: {median(all_prompt):,.0f}")
    L.append("")
    L.append(f"### Completion tokens")
    L.append(f"- Min: {min(all_completion):,} | Max: {max(all_completion):,} | "
             f"Avg: {statistics.mean(all_completion):,.0f} | Median: {median(all_completion):,.0f}")
    L.append("")

    # Token buckets
    buckets = [("<1K", 0, 1024), ("1K–4K", 1024, 4096), ("4K–8K", 4096, 8192),
               ("8K–16K", 8192, 16384), ("16K–32K", 16384, 32768), (">32K", 32768, float("inf"))]

    L.append("### Prompt token distribution")
    L.append("")
    L.append("| Bucket | Count | % |")
    L.append("|---|---:|---:|")
    for label, lo, hi in buckets:
        n = sum(1 for t in all_prompt if lo <= t < hi)
        pct = round(n / len(all_prompt) * 100, 1) if all_prompt else 0
        L.append(f"| {label} | {n} | {pct}% |")
    L.append("")

    L.append("### Completion token distribution")
    L.append("")
    L.append("| Bucket | Count | % |")
    L.append("|---|---:|---:|")
    for label, lo, hi in buckets:
        n = sum(1 for t in all_completion if lo <= t < hi)
        pct = round(n / len(all_completion) * 100, 1) if all_completion else 0
        L.append(f"| {label} | {n} | {pct}% |")
    L.append("")

    # Compare tokens by final status
    if final_results and token_stats:
        by_status: Dict[str, List[TokenStats]] = defaultdict(list)
        for r in final_results:
            iid = r.get("instance_id", "")
            ts = token_stats.get(iid)
            if ts and ts.num_calls > 0:
                by_status[r.get("final_status", "unknown")].append(ts)

        if by_status:
            L.append("### Token usage by final status")
            L.append("")
            L.append("| Status | Instances | Avg prompt | Avg completion | Avg calls |")
            L.append("|---|---:|---:|---:|---:|")
            for st, items in sorted(by_status.items(), key=lambda kv: -len(kv[1])):
                avg_p = statistics.mean(t.total_prompt_tokens for t in items)
                avg_c = statistics.mean(t.total_completion_tokens for t in items)
                avg_n = statistics.mean(t.num_calls for t in items)
                L.append(f"| `{st}` | {len(items)} | {avg_p:,.0f} | {avg_c:,.0f} | {avg_n:.1f} |")
            L.append("")

            # Analysis paralysis detection
            no_patch_ts = by_status.get("no_patch", [])
            plausible_ts = by_status.get("plausible", [])
            if no_patch_ts and plausible_ts:
                np_avg = statistics.mean(t.total_prompt_tokens for t in no_patch_ts)
                pl_avg = statistics.mean(t.total_prompt_tokens for t in plausible_ts)
                if pl_avg > 0:
                    ratio = np_avg / pl_avg
                    L.append(f"**Analysis paralysis indicator:** no-patch instances use "
                             f"**{ratio:.1f}x** the prompt tokens of plausible ones "
                             f"({np_avg:,.0f} vs {pl_avg:,.0f}).")
                    L.append("")

    return L


def render_markdown(run_dir: Path, classifications: List[Classification],
                    agg: Dict, meta: Dict, token_stats: Dict[str, TokenStats],
                    all_prompt: List[int], all_completion: List[int],
                    args, cases: Optional[List[Case]] = None) -> str:
    total = agg["total"]
    sev = agg["severity_counts"]
    status = agg["status_counts"]
    run_summary = meta.get("summary", {})
    final_results = meta.get("final_results", [])
    avg_q = statistics.mean(c.quality_score for c in classifications) if classifications else 0
    avg_c = statistics.mean(c.confidence for c in classifications) if classifications else 0

    # Build trace summary map from cases
    trace_map: Dict[str, str] = {}
    if cases:
        for c in cases:
            if c.trace_summary and c.instance_id not in trace_map:
                trace_map[c.instance_id] = c.trace_summary

    L = []
    L.append("# Root Cause Analysis for LLM-Generated Defects4J Patches")
    L.append("")
    L.append(f"- **Run directory:** `{run_dir.name}`")
    L.append(f"- **Classifier model:** `{args.model}`")
    run_total = run_summary.get("total_instances", len(final_results) or "?")
    plausible_total = run_summary.get("plausible_patches")
    if plausible_total is None and final_results:
        plausible_total = sum(1 for r in final_results if r.get("final_status") == "plausible")
    analyzed_failures = total

    L.append(f"- **Failed attempts analyzed for root cause:** {analyzed_failures}")
    L.append(f"- **Include plausible in root-cause set:** `{args.include_plausible}`")
    if run_total != "?":
        L.append(f"- **Total instances in run:** {run_total}")
    if plausible_total is not None and run_total not in ("?", 0):
        plausible_rate = (plausible_total / run_total * 100) if isinstance(run_total, int) and run_total else None
        if plausible_rate is not None:
            L.append(f"- **Plausible patches (best-of-N):** {plausible_total}/{run_total} ({plausible_rate:.1f}%)")
        else:
            L.append(f"- **Plausible patches (best-of-N):** {plausible_total}")

    # Show run configuration if args.json was saved
    run_args = meta.get("args", {})
    if run_args:
        repair_model = run_args.get("model", "")
        max_cycles = run_args.get("max_cycles", "")
        use_direct = run_args.get("use_direct", "")
        bug_list = run_args.get("bug_list", "")
        config_parts = []
        if repair_model:
            config_parts.append(f"model=`{repair_model}`")
        if max_cycles:
            config_parts.append(f"max_cycles={max_cycles}")
        if use_direct is not None and use_direct != "":
            config_parts.append(f"mode={'direct' if use_direct else 'sweagent'}")
        if bug_list:
            config_parts.append(f"bug_list=`{Path(bug_list).name}`")
        if config_parts:
            L.append(f"- **Run config:** {', '.join(config_parts)}")
    L.append("")

    L.append("## Task description")
    L.append("")
    L.append("This report combines two analyses: (1) LLM-based per-sample root-cause "
             "classification of analyzed patch attempts, and (2) token/trajectory usage analysis "
             "from the repair agent's output. When `--include-plausible` is not set, only non-plausible "
             "samples are classified one-by-one via the LLM classifier. Token data is extracted from output.jsonl.")
    L.append("")

    L.append("## Requirements")
    L.append("")
    L.append("1. Per-sample classification with major/minor categories and concrete examples.")
    L.append("2. Token usage analysis: prompt/completion distributions, per-status comparison.")
    L.append("3. Per-instance synthesis across samples.")
    L.append("4. Only `root_cause.md` is written; no other file is modified.")
    L.append("")

    # ── Overall stats ──
    L.append("## Overall quantity and quality")
    L.append("")
    L.append(f"- Major severity: **{sev.get('major', 0)}** | Minor: **{sev.get('minor', 0)}**")
    L.append(f"- Average quality score: **{avg_q:.2f} / 5**")
    L.append(f"- Average confidence: **{avg_c:.2f} / 5**")
    L.append("")
    L.append("### Validation outcome distribution")
    L.append("")
    L.append("| Status | Count | Share |")
    L.append("|---|---:|---:|")
    display_status = status
    display_total = total
    if final_results:
        display_status = dict(Counter(r.get("final_status", "unknown") for r in final_results))
        display_total = len(final_results)
    for st, cnt in sorted(display_status.items(), key=lambda kv: (-kv[1], kv[0])):
        L.append(f"| `{st}` | {cnt} | {round(cnt/display_total*100, 1) if display_total else 0}% |")
    L.append("")

    # ── Token analysis ──
    L.append("## Token and trajectory analysis")
    L.append("")
    L.extend(_render_token_section(all_prompt, all_completion, token_stats, final_results))

    # ── Root causes ──
    L.append("## Root causes by category")
    L.append("")
    for sec in agg["major_sections"]:
        L.append(f"### {sec['major_category']}")
        L.append("")
        L.append(f"- **Quantity:** {sec['count']} cases ({sec['share']}%)")
        L.append(f"- **Quality:** {sec['avg_quality']:.2f} / 5 | "
                 f"**Confidence:** {sec['avg_confidence']:.2f} / 5")
        sev_str = ", ".join(f"{k}={v}" for k, v in sorted(sec["severity_breakdown"].items()))
        L.append(f"- **Severity:** {sev_str}")
        L.append("")
        if sec["minor_counts"]:
            L.append("| Minor category | Count |")
            L.append("|---|---:|")
            for minor, cnt in sec["minor_counts"]:
                L.append(f"| `{minor}` | {cnt} |")
            L.append("")
        ex = sec["example"]
        L.append(f"**Example:** `{ex.instance_id}` sample `{ex.sample_id}` — "
                 f"{ex.reason_summary}")
        if ex.example_snippet:
            L.append(f"  Snippet: `{ex.example_snippet}`")
        L.append("")

    # ── Per-instance ──
    L.append("## Per-instance synthesis")
    L.append("")
    for sec in agg["instance_sections"]:
        iid, tot = sec["instance_id"], sec["total"]
        frags = [f"{cnt}/{tot} `{maj}`" for maj, cnt
                 in Counter(sec["major_counts"]).most_common(3)]
        L.append(f"### {iid}")
        L.append(f"- Samples: **{tot}** | Dominant: `{sec['dominant_major']}` "
                 f"({sec['dominant_count']}/{tot})")
        ts = token_stats.get(iid)
        if ts and ts.num_calls > 0:
            L.append(f"- Tokens: prompt={ts.total_prompt_tokens:,}, "
                     f"completion={ts.total_completion_tokens:,}, calls={ts.num_calls}")
        L.append(f"- Breakdown: {'; '.join(frags)}")
        # Include agent trajectory summary if available
        trace_text = trace_map.get(iid, "")
        if trace_text:
            L.append("")
            L.append("**Agent trajectory:**")
            L.append("```")
            # Limit to ~40 lines for readability
            trace_lines = trace_text.split("\n")
            if len(trace_lines) > 40:
                trace_lines = trace_lines[:38] + [f"... ({len(trace_lines) - 38} more lines)"]
            L.append("\n".join(trace_lines))
            L.append("```")
        L.append("")

    # ── Detailed ──
    L.append("## Detailed classifications (top 50)")
    L.append("")
    detailed = sorted(classifications,
                      key=lambda c: (-c.quality_score, -c.confidence,
                                     c.major_category, c.instance_id, c.sample_id))[:50]
    for c in detailed:
        L.append(f"### {c.instance_id} sample {c.sample_id}")
        L.append(f"- **{c.major_category}** / `{c.minor_category}` | "
                 f"quality={c.quality_score} confidence={c.confidence}")
        L.append(f"- {c.reason_summary}")
        if c.example_snippet:
            L.append(f"- `{c.example_snippet}`")
        L.append("")

    # ── Run context ──
    if final_results:
        non_p = [r for r in final_results if r.get("final_status") != "plausible"]
        L.append("## Run-level context")
        L.append(f"- Total: {len(final_results)} | Plausible: {len(final_results)-len(non_p)} | "
                 f"Non-plausible: {len(non_p)}")
        L.append("")

    L.append("---")
    L.append(f"*Generated by analyze_root_cause_claude.py using `{args.model}`*")
    L.append("")
    return "\n".join(L)


# ═══════════════════════════════════════════════════════════════════════
#  File safety
# ═══════════════════════════════════════════════════════════════════════

def snapshot(run_dir: Path) -> Dict[str, Tuple[int, int]]:
    snap = {}
    for p in sorted(run_dir.rglob("*")):
        if p.is_file():
            st = p.stat()
            snap[str(p.relative_to(run_dir))] = (st.st_mtime_ns, st.st_size)
    return snap


def check_safety(before: Dict, after: Dict):
    changed = [k for k in after if k not in before or before[k] != after[k]]
    removed = [k for k in before if k not in after]
    illegal = [p for p in changed if p != "root_cause.md"] + removed
    if illegal:
        raise RuntimeError(f"Illegal modifications: {illegal}")


# ═══════════════════════════════════════════════════════════════════════
#  Main
# ═══════════════════════════════════════════════════════════════════════

def main() -> int:
    ap = argparse.ArgumentParser(
        description="Root-cause analysis for LLM-generated Defects4J patches",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Model routing (auto-detected):
  sonnet / opus / haiku / claude-*   → Anthropic  (ANTHROPIC_API_KEY)
  gpt-* / o1-* / o3-* / o4-*        → OpenAI     (OPENAI_API_KEY)
  anything else                      → OpenAI-compat (OPENAI_API_KEY + --base-url)

Examples:
  %(prog)s d4j_results/run --model sonnet
  %(prog)s d4j_results/run --model gpt-4o
  %(prog)s d4j_results/run --model Qwen/Qwen3.5-397B-A17B-FP8 --base-url http://localhost:8000/v1
""")
    ap.add_argument("run_dir")
    ap.add_argument("--model", required=True)
    ap.add_argument("--api-key", default=None)
    ap.add_argument("--base-url", default=None)
    ap.add_argument("--temperature", type=float, default=0.0)
    ap.add_argument("--include-plausible", action="store_true")
    ap.add_argument("--max-cases", type=int, default=0, help="0 = all")
    ap.add_argument("--workers", type=int, default=1, help="Number of concurrent classification threads")
    args = ap.parse_args()

    run_dir = Path(args.run_dir).resolve()
    if not run_dir.is_dir():
        eprint(f"ERROR: {run_dir} not a directory", file=sys.stderr)
        return 2

    eprint(f"Collecting cases from {run_dir} ...", file=sys.stderr)
    before = snapshot(run_dir)
    cases = collect_cases(run_dir, args.include_plausible)
    if not cases:
        eprint("No cases found.", file=sys.stderr)
        return 1
    eprint(f"Found {len(cases)} cases.", file=sys.stderr)
    if args.max_cases > 0:
        cases = cases[:args.max_cases]
        eprint(f"Limited to {len(cases)}.", file=sys.stderr)

    eprint("Collecting token stats ...", file=sys.stderr)
    token_stats, all_prompt, all_completion = collect_token_stats(run_dir)
    eprint(f"Token data: {len(token_stats)} instances, "
          f"{len(all_prompt)} prompt calls, {len(all_completion)} completion calls.",
          file=sys.stderr)

    eprint(f"Initializing classifier --model {args.model} ...", file=sys.stderr)
    try:
        classifier = LLMClassifier(
            model=args.model, api_key=args.api_key,
            base_url=args.base_url, temperature=args.temperature,
            token_stats=token_stats,
        )
    except ValueError as e:
        eprint(f"ERROR: {e}", file=sys.stderr)
        return 2

    classifications = classify_all(cases, classifier, workers=args.workers)
    meta = load_run_metadata(run_dir)
    agg = aggregate(classifications)
    md = render_markdown(run_dir, classifications, agg, meta,
                         token_stats, all_prompt, all_completion, args,
                         cases=cases)

    out_path = run_dir / "root_cause.md"
    out_path.write_text(md, encoding="utf-8")
    eprint(f"Wrote {out_path} ({len(md)} bytes)", file=sys.stderr)

    after = snapshot(run_dir)
    check_safety(before, after)
    print(str(out_path))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

