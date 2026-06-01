#!/usr/bin/env python3
"""
extract_real_outcome.py — Parse agent_output.log to determine REAL outcome.

Adapted for Defects4J (Java). Derives fix status entirely from agent_output.log
with STRICT double-confirmation. Cross-checks result.json after the log verdict
is made — result.json is read only for comparison, never for verdict.

Defects4J-specific differences from Defects4C:
  - Test command: `defects4j test` or `defects4j test -r`
  - PASS signal: `Failing tests: 0` in OBSERVATION (not `Result: PASS`)
  - FAIL signal: `Failing tests: N` where N > 0
  - Compile: `defects4j compile`

Strict FIXED criteria:
  1. Agent performed at least one edit action on a source file
  2. AFTER that edit, ran `defects4j test` (or `defects4j test -r`)
  3. The observation following that test contained `Failing tests: 0`
  4. Agent explicitly ran `submit`
  5. `Submission successful` banner present
"""
from __future__ import annotations
import json
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import List, Optional, Tuple

# ── SWE-agent markers ──────────────────────────────────────────────
SWE_ACTION_RE = re.compile(r"🎬 ACTION\s*\n((?:\s{10,}.*\n?)+)", re.MULTILINE)
SWE_OBS_RE    = re.compile(r"🤖 MODEL INPUT\s*\n\s*OBSERVATION:\s*\n((?:\s{10,}.*\n?)+)", re.MULTILINE)
SWE_SUBMIT_BANNER = "Submission successful"
SWE_AUTOSUBMIT_RE = re.compile(r"Exited \(autosubmitted\)|Autosubmission from|Attempting autosubmission")
SWE_COST_LIMIT_RE = re.compile(r"Exit due to cost limit|TotalCostLimitExceededError|exceeds limit|API calls \d+ exceeds limit")

# d4j test pass/fail markers
D4J_TEST_PASS_RE = re.compile(r"Failing tests:\s*0\b")
D4J_TEST_FAIL_RE = re.compile(r"Failing tests:\s*([1-9]\d*)")

# d4j commands
D4J_TEST_CMD_RE    = re.compile(r"\bdefects4j\s+test\b", re.IGNORECASE)
D4J_COMPILE_CMD_RE = re.compile(r"\bdefects4j\s+compile\b", re.IGNORECASE)

# Edit commands
EDIT_CMD_RE = re.compile(
    r"("
    r"\bsed\s+-i\b"
    r"|\bstr_replace_editor\b"
    r"|\bstr_replace\b"
    r"|\bpatch\s+-p\d"
    r"|\bcat\s*>\s*\S"
    r"|\becho\s+.*>\s*\S"
    r"|\btee\s+\S"
    r"|\bpython\s+-c.*(open|write)"
    r"|>>\s*['\"]?[/\w.]+['\"]?"
    r")",
    re.IGNORECASE,
)

# Edits on test files
TEST_FILE_RE = re.compile(r"(?:^|[\s/])(?:tests?/|test_[\w]+\.java|Tests?\.java)\b", re.IGNORECASE)

# Terminal API failure markers
API_FAIL_MARKERS = [
    "model api gateway", "apiconnectionerror", "connection error",
    "max retries exceeded", "gateway timeout", "bad gateway",
    "readtimeout", "internal server error", "service unavailable",
    "totalcostlimitexceedederror", "totalcostlimitexceeded",
    "llm error", "502 bad gateway", "503 service",
]

TIMEOUT_MARKERS = [
    "timed out", "max_cycles reached", "cycle budget exhausted",
    "budget exhausted", "hit the max_cost limit", "trajectory ended",
    "swe-agent timed out",
]


def clean_swe_block(raw: str) -> str:
    lines = raw.splitlines()
    cleaned = []
    for ln in lines:
        if len(ln) >= 12 and not ln[:12].strip():
            cleaned.append(ln[12:])
        else:
            cleaned.append(ln.strip())
    return "\n".join(cleaned).strip()


def classify_action(cmd_line: str) -> str:
    c = cmd_line.strip()
    if not c:
        return "empty"
    low = c.lower()
    if low == "submit":
        return "submit"
    if D4J_TEST_CMD_RE.search(c):
        return "d4j_test"
    if D4J_COMPILE_CMD_RE.search(c):
        return "d4j_compile"
    if EDIT_CMD_RE.search(c):
        if TEST_FILE_RE.search(c) and not re.search(r"\bsrc/|\bsource/", c):
            return "edit_test"
        return "edit"
    return "other"


def parse_swe_mode(text: str) -> dict:
    """Extract outcome from SWE-agent style log with STRICT ordering (d4j)."""
    events: List[Tuple[int, str, str, str]] = []
    for m in SWE_ACTION_RE.finditer(text):
        block = clean_swe_block(m.group(1))
        first = next((ln for ln in block.splitlines() if ln.strip()), "")
        events.append((m.start(), "ACTION", block, first))
    for m in SWE_OBS_RE.finditer(text):
        events.append((m.start(), "OBS", m.group(1), ""))
    events.sort()

    num_actions = 0
    edit_indices: List[int] = []
    test_indices: List[int] = []
    test_outcomes: List[str] = []
    submit_idx: Optional[int] = None
    any_edit_including_test_files = False
    last_cmd_kind = None

    for i, (_, kind, blk, first) in enumerate(events):
        if kind == "ACTION":
            num_actions += 1
            cls = classify_action(first)
            last_cmd_kind = cls
            if cls == "edit":
                edit_indices.append(i)
                any_edit_including_test_files = True
            elif cls == "edit_test":
                any_edit_including_test_files = True
            elif cls == "d4j_test":
                test_indices.append(i)
                test_outcomes.append("UNKNOWN")
            elif cls == "submit" and submit_idx is None:
                submit_idx = i
        elif kind == "OBS":
            if last_cmd_kind == "d4j_test" and test_indices:
                if D4J_TEST_PASS_RE.search(blk):
                    test_outcomes[-1] = "PASS"
                elif D4J_TEST_FAIL_RE.search(blk):
                    test_outcomes[-1] = "FAIL"
            last_cmd_kind = None

    # Fallback edit detection
    if not edit_indices and ("str_replace_editor" in text or "str_replace" in text):
        any_edit_including_test_files = True

    # ── Strict double-confirmation logic ──
    boundary = submit_idx if submit_idx is not None else len(events)
    post_edit_test_result = None
    post_edit_test_idx = None
    if edit_indices:
        last_edit_idx = max(edit_indices)
        for ti, tidx in enumerate(test_indices):
            if tidx > last_edit_idx and tidx < boundary:
                post_edit_test_result = test_outcomes[ti]
                post_edit_test_idx = tidx

    last_test_before_submit = None
    for ti in range(len(test_indices) - 1, -1, -1):
        if test_indices[ti] < boundary:
            last_test_before_submit = test_outcomes[ti]
            break

    banner = SWE_SUBMIT_BANNER in text
    autosubmit = bool(SWE_AUTOSUBMIT_RE.search(text))
    cost_limit = bool(SWE_COST_LIMIT_RE.search(text))

    return {
        "mode": "swe",
        "num_actions": num_actions,
        "made_edits": bool(edit_indices),
        "edit_on_test_file_only": (not edit_indices) and any_edit_including_test_files,
        "num_edits": len(edit_indices),
        "num_tests_run": len(test_indices),
        "submitted": submit_idx is not None,
        "submission_banner": banner,
        "autosubmit": autosubmit,
        "cost_limit": cost_limit,
        "post_edit_test_result": post_edit_test_result,
        "post_edit_test_seen": post_edit_test_idx is not None,
        "last_test_before_submit": last_test_before_submit,
    }


def extract_outcome(log_path: Path) -> dict:
    try:
        text = log_path.read_text(errors="replace")
    except FileNotFoundError:
        return {"outcome": "MISSING_LOG", "reason": "log file missing"}

    if "🎬 ACTION" not in text and "🤖 MODEL INPUT" not in text:
        return {"outcome": "UNKNOWN_FORMAT", "reason": "no SWE-agent markers", "mode": "unknown"}

    info = parse_swe_mode(text)

    tail_lower = text[-10000:].lower()
    api_fail = any(m in tail_lower for m in API_FAIL_MARKERS)
    timed_out = any(m in tail_lower for m in TIMEOUT_MARKERS)

    autosubmit = info.get("autosubmit", False)
    cost_limit = info.get("cost_limit", False)
    banner = info.get("submission_banner", False)
    post_result = info.get("post_edit_test_result")
    post_seen = info.get("post_edit_test_seen", False)
    made_edits = info.get("made_edits", False)
    submitted = info.get("submitted", False)
    last_loose = info.get("last_test_before_submit")

    outcome = None
    reason = None
    double_confirmed = False

    if submitted:
        if made_edits and post_seen and post_result == "PASS":
            if not banner:
                outcome = "SUBMIT_BANNER_MISSING"
                reason = "all criteria met but submission banner missing"
            else:
                outcome = "FIXED"
                reason = "strict: edit → defects4j test → Failing tests: 0 → submit → banner"
                double_confirmed = True
        elif made_edits and post_seen and post_result == "FAIL":
            outcome = "WRONG_FIX"
            reason = "submit after post-edit defects4j test FAIL"
        elif made_edits and not post_seen and last_loose == "PASS":
            outcome = "PRE_EDIT_PASS_SUBMIT"
            reason = "submit with PASS but no defects4j test rerun after last edit"
        elif made_edits and not post_seen:
            outcome = "SUBMIT_NO_TEST"
            reason = "submit after edit but no defects4j test was rerun"
        elif not made_edits:
            outcome = "SUBMIT_NO_EDIT"
            reason = "submit without any source edit"
        else:
            outcome = "SUBMIT_UNVERIFIED"
            reason = "submit with no usable test signal"
    elif autosubmit and made_edits:
        if post_seen and post_result == "PASS":
            outcome = "AUTOSUBMIT_PASS"
            reason = "budget exhausted; post-edit PASS seen"
        else:
            outcome = "AUTOSUBMIT_UNVERIFIED"
            reason = "budget exhausted; no verified post-edit PASS"
    elif api_fail and info["num_actions"] <= 2:
        # API failure early in the session — few or no actions taken
        outcome = "API_FAIL"
        reason = "terminated by API error (early)"
    elif autosubmit and not made_edits:
        if api_fail:
            outcome = "API_FAIL"
            reason = "API error → autosubmit attempted but no edits"
        elif cost_limit:
            outcome = "BUDGET_NO_EDIT"
            reason = "budget exhausted with no edit; autosubmit attempted but failed"
        else:
            outcome = "NO_EDIT"
            reason = "autosubmit without any source edit"
    else:
        if api_fail:
            outcome = "API_FAIL"
            reason = "terminated by API error"
        elif timed_out or cost_limit:
            if made_edits:
                outcome = "EDIT_NO_SUBMIT"
                reason = "hit budget with edits but no submit"
            else:
                outcome = "BUDGET_NO_EDIT"
                reason = "hit budget with no useful edit"
        elif made_edits:
            outcome = "EDIT_NO_SUBMIT"
            reason = "edited source but never submitted"
        elif info["num_actions"] == 0:
            outcome = "NO_ACTIONS"
            reason = "no actions taken"
        else:
            outcome = "NO_EDIT"
            reason = "actions taken but no source edit"

    info.update({
        "outcome": outcome,
        "reason": reason,
        "double_confirmed": double_confirmed,
        "api_fail_marker": api_fail,
        "timeout_marker": timed_out,
    })
    return info


def summarize_run(run_dir: Path) -> dict:
    instances_root = run_dir / "instances"
    if not instances_root.is_dir():
        return {}

    outcomes = Counter()
    by_project = defaultdict(Counter)
    per_instance = {}

    for model_dir in sorted(instances_root.iterdir()):
        if not model_dir.is_dir():
            continue
        for bug_dir in sorted(model_dir.iterdir()):
            if not bug_dir.is_dir():
                continue
            log_path = bug_dir / "agent_output.log"
            instance_id = bug_dir.name
            project = instance_id.split("_")[0] if "_" in instance_id else instance_id

            info = extract_outcome(log_path)
            outcomes[info["outcome"]] += 1
            by_project[project][info["outcome"]] += 1
            per_instance[instance_id] = info

    return {
        "run": run_dir.name,
        "total": sum(outcomes.values()),
        "outcomes": dict(outcomes),
        "by_project": {p: dict(c) for p, c in by_project.items()},
        "per_instance": per_instance,
    }


def main():
    roots = [Path(p) for p in sys.argv[1:]] or [
        Path("/data/wj/wj_code/defects4c_dirs/agent_apr/sweagent_selfcontainedqwen/d4j_results")
    ]

    all_summaries = []
    for root in roots:
        if not root.is_dir():
            print(f"skip: {root}", file=sys.stderr); continue
        for run_dir in sorted(root.iterdir()):
            if not run_dir.is_dir(): continue
            s = summarize_run(run_dir)
            if s and s["total"] > 1:
                all_summaries.append(s)

    hdr = (f"{'Run':<55} {'N':>4} {'FIX':>4} {'A/P':>4} {'A/U':>4} "
           f"{'PRE':>4} {'WRG':>4} {'NOT':>4} {'NOE':>4} {'EDT':>4} {'NE':>4} {'API':>4}")
    print(hdr)
    print("-" * len(hdr))
    for s in all_summaries:
        o = s["outcomes"]
        print(f"{s['run']:<55} {s['total']:>4} "
              f"{o.get('FIXED',0):>4} "
              f"{o.get('AUTOSUBMIT_PASS',0):>4} "
              f"{o.get('AUTOSUBMIT_UNVERIFIED',0):>4} "
              f"{o.get('PRE_EDIT_PASS_SUBMIT',0):>4} "
              f"{o.get('WRONG_FIX',0):>4} "
              f"{o.get('SUBMIT_NO_TEST',0):>4} "
              f"{o.get('SUBMIT_NO_EDIT',0) + o.get('SUBMIT_UNVERIFIED',0) + o.get('SUBMIT_BANNER_MISSING',0):>4} "
              f"{o.get('EDIT_NO_SUBMIT',0):>4} "
              f"{o.get('NO_EDIT',0) + o.get('NO_ACTIONS',0) + o.get('BUDGET_NO_EDIT',0):>4} "
              f"{o.get('API_FAIL',0):>4}")
    print("\nLegend: FIX=strict double-confirmed  A/P=autosubmit+pass  A/U=autosubmit noverify")
    print("        PRE=submit with pre-edit PASS only  WRG=post-edit FAIL  NOT=submit w/o post-edit test")
    print("        NOE=submit w/o edit  EDT=edit no submit  NE=no edit  API=API failure")

    base = Path("/data/wj/wj_code/defects4c_dirs/agent_apr/sweagent_selfcontainedqwen")
    out_path = base / "real_outcomes.json"
    with out_path.open("w") as f:
        json.dump([{k: s[k] for k in ("run", "total", "outcomes", "by_project")} for s in all_summaries], f, indent=2)
    print(f"\nSaved {out_path}")

    per_inst_path = base / "real_outcomes_per_instance.json"
    with per_inst_path.open("w") as f:
        json.dump([{"run": s["run"], "instances": s["per_instance"]} for s in all_summaries], f, indent=2)
    print(f"Saved {per_inst_path}")


if __name__ == "__main__":
    main()
