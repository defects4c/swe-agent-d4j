"""
warmup.py — Warm-up pipeline: FL → problem statements → SWE-agent instances.

Steps:
  1. Checkout buggy version via Docker API
  2. Collect bug info and trigger tests
  3. Load/compute fault localization (with fallback to defects4j info)
  4. Generate markdown problem statements (using HOST paths)
  5. Generate SWE-agent batch instance manifest (JSON)

Usage:
    python warmup.py --bugs Chart:1,Lang:1 --data-dir ./data --output-dir ./warmup_out
    python warmup.py --bug-list bugs.txt --fl-csv fl_results.csv --output-dir ./warmup_out
"""

import argparse
import json
import logging
import os
import re
import sys
import time
from pathlib import Path
from typing import List, Optional, Tuple

from d4j_client import (
    checkout, compile_project, get_bug_info, get_trigger_tests,
    health_check, set_url, CONTAINER_WORKSPACE, d4j_shell
)
from fl_loader import (
    FLEntry, load_fl, generate_fl_csv,
    parse_bug_info, format_bug_description
)

logger = logging.getLogger("swe_agent_d4j")


# ═══════════════════════════════════════════════════════════════════
#  Problem statement template
# ═══════════════════════════════════════════════════════════════════

PROBLEM_STATEMENT_TEMPLATE = """\
# Bug Report: {project_id}-{bug_id}

## Project Information
- **Project**: {project_id}
- **Bug ID**: {bug_id}
- **Repository path (host)**: `{host_repo_path}`

## Bug Description
{bug_description}

## Fault Localization
The following location(s) are suspicious and likely contain the bug:

{fl_section}

## Failing Tests
{failing_tests_section}

## Task: Automatic Program Repair

You are an automated program repair agent. Your task is to **fix the bug**, not to perform fault localization — the suspicious locations are already provided above.

### Instructions

1. **Start by reading the suspicious file(s)** listed above, focusing on the indicated line range(s).
2. **Understand the bug** by reading the failing test(s) and the bug description.
3. **Edit the source code** to fix the bug. Make minimal, targeted changes.
4. **Validate your fix** by running:
   - `defects4j compile` — must pass before running tests
   - `defects4j test -r` — run relevant tests (quick check)
   - `defects4j test` — run full test suite (final validation)
5. If compilation or tests fail, read the error output, revise your fix, and try again.
6. When all tests pass, run `submit` to produce the final patch.

### Important Rules
- The `defects4j` command is available in the shell via a Docker web API proxy.
- The project is already checked out at: `{host_repo_path}`
- You are working in the project directory.
- Focus your repair on the suspicious region first.
- Do NOT modify test files.
- Make minimal changes — prefer single-line or few-line fixes.
- If your first fix attempt fails, try a different approach.

### Available Shell Commands
- `cat <file>` — read file contents
- `find . -name '*.java' | head -20` — find files
- `grep -rn 'pattern' <path>` — search code
- `defects4j compile` — compile the project
- `defects4j test` — run full test suite
- `defects4j test -r` — run relevant tests only
- `defects4j test -t <class::method>` — run a specific test
- Standard file editing tools (edit, sed, etc.)
"""

FL_ENTRY_TEMPLATE = """\
### Suspicious Location {rank}
- **File**: `{file}`
- **Class**: `{class_name}`
- **Function**: `{function}`
- **Lines**: {start_line}–{end_line}
- **Confidence**: {score:.2f}
"""


def generate_problem_statement(
    project_id: str,
    bug_id: int,
    fl_entries: List[FLEntry],
    bug_description: str = "",
    trigger_tests: List[str] = None,
    host_repo_path: str = "",
) -> str:
    """Generate a markdown problem statement for SWE-agent.
    All paths are HOST paths (not container paths)."""

    # FL section
    fl_parts = []
    for i, entry in enumerate(fl_entries):
        fl_parts.append(FL_ENTRY_TEMPLATE.format(
            rank=i + 1,
            file=entry.suspicious_file,
            class_name=entry.suspicious_class or "(from file path)",
            function=entry.suspicious_function or "(see file)",
            start_line=entry.start_line,
            end_line=entry.end_line,
            score=entry.score,
        ))
    fl_section = "\n".join(fl_parts) if fl_parts else "No specific locations identified — check modified sources in bug description.\n"

    # Failing tests section
    tests = trigger_tests or []
    if tests:
        failing_tests_section = "The following test(s) fail on the buggy version:\n"
        for t in tests:
            failing_tests_section += f"- `{t}`\n"
    else:
        failing_tests_section = "Run `defects4j test` to see failing tests.\n"

    return PROBLEM_STATEMENT_TEMPLATE.format(
        project_id=project_id,
        bug_id=bug_id,
        host_repo_path=host_repo_path,
        bug_description=bug_description.strip() if bug_description else "See the failing tests below.",
        fl_section=fl_section,
        failing_tests_section=failing_tests_section,
    )


# ═══════════════════════════════════════════════════════════════════
#  Instance manifest generation
# ═══════════════════════════════════════════════════════════════════

def generate_text_instance(
    project_id: str,
    bug_id: int,
    problem_statement_text: str,
    host_repo_path: str,
) -> dict:
    """Generate a minimal instance dict for our custom runner."""
    return {
        "instance_id": f"{project_id}_{bug_id}",
        "project_id": project_id,
        "bug_id": bug_id,
        "problem_statement": problem_statement_text,
        "repo_path": host_repo_path,
    }


# ═══════════════════════════════════════════════════════════════════
#  Warm-up pipeline
# ═══════════════════════════════════════════════════════════════════

def warmup_single(
    project: str,
    bug_id: int,
    *,
    data_dir: str = "",
    fl_csv: str = "",
    fl_json: str = "",
    fl_command: str = "",
    output_dir: str = "./warmup_out",
    local_workspace: str = "./d4j-workspace",
    skip_checkout: bool = False,
) -> dict:
    """Run warm-up for a single bug. Returns status dict."""
    status = {
        "project_id": project,
        "bug_id": bug_id,
        "fl_success": False,
        "checkout_success": False,
        "info_collected": False,
        "problem_statement_generated": False,
        "error": "",
    }

    logger.info("=" * 60)
    logger.info("WARMUP: %s-%d", project, bug_id)
    logger.info("=" * 60)

    # ── HOST path for this bug's checkout ──
    host_project_dir = os.path.abspath(
        os.path.join(local_workspace, f"{project.lower()}_{bug_id}_buggy")
    )
    container_dir = f"{CONTAINER_WORKSPACE}/{project.lower()}_{bug_id}_buggy"

    # ── Step 1: Checkout ──
    if not skip_checkout:
        logger.info("  Step 1: Checking out %s-%db ...", project, bug_id)
        try:
            rc, stdout, stderr = checkout(project, bug_id)
            if rc == 0:
                status["checkout_success"] = True
                logger.info("  Checkout: OK")
            else:
                logger.error("  Checkout FAILED (rc=%d)", rc)
                logger.error("  stdout: %s", (stdout or "")[:300])
                logger.error("  stderr: %s", (stderr or "")[:300])
                logger.error("  Hint: if 'File exists' or 'already exists', try:")
                logger.error("    rm -rf %s", host_project_dir)
                status["error"] = f"Checkout failed (rc={rc}): {(stderr or '')[:200]}"
                return status
        except Exception as e:
            import traceback
            logger.error("  Checkout exception: %s", e)
            logger.error("  %s", traceback.format_exc())
            status["error"] = f"Checkout: {e}"
            return status
    else:
        status["checkout_success"] = True
        logger.info("  Step 1: Skipping checkout (--skip-checkout)")

    # Verify host dir exists and has files
    if not os.path.isdir(host_project_dir):
        logger.error("  Project dir %s NOT visible on host!", host_project_dir)
        logger.error("  Check that --workspace (%s) matches Docker volume mount", local_workspace)
        logger.error("  Docker /workspace should map to: %s", os.path.abspath(local_workspace))
        status["error"] = f"Host dir missing: {host_project_dir}"
        return status

    # Count java files as sanity check
    java_count = sum(1 for _ in Path(host_project_dir).rglob("*.java"))
    if java_count == 0:
        logger.warning("  Host dir exists but has %d .java files!", java_count)
        logger.warning("  Contents: %s", os.listdir(host_project_dir)[:15])
        logger.warning("  This may indicate checkout wrote to a different path")
    else:
        logger.info("  Host dir verified: %d .java files", java_count)

    # ── Step 2: Collect bug info ──
    logger.info("  Step 2: Collecting bug info ...")
    raw_info = ""
    trigger_tests = []
    parsed_info = {}
    bug_description = ""
    try:
        raw_info = get_bug_info(project, bug_id)
        logger.info("  Raw info: %d chars", len(raw_info))

        # Parse into structured fields
        parsed_info = parse_bug_info(raw_info)
        bug_description = format_bug_description(parsed_info)
        logger.info("  Modified sources: %s", parsed_info.get("modified_sources", []))

        trigger_tests = get_trigger_tests(project, bug_id)
        if not trigger_tests and parsed_info.get("root_cause_tests"):
            trigger_tests = [tc["test"] for tc in parsed_info["root_cause_tests"]]
        logger.info("  Trigger tests: %s", trigger_tests)
        status["info_collected"] = True
    except Exception as e:
        logger.warning("  Info collection failed (non-fatal): %s", e)
        bug_description = "(info unavailable)"

    # ── Step 3: Load FL (with fallback to defects4j info) ──
    logger.info("  Step 3: Loading fault localization ...")
    try:
        fl_entries = load_fl(
            project, bug_id,
            data_dir=data_dir,
            csv_path=fl_csv,
            json_path=fl_json,
            fl_command=fl_command,
            info_text=raw_info,                # NEW: pass raw info for fallback
            host_project_dir=host_project_dir,  # NEW: pass host path for file resolution
        )
        if fl_entries:
            status["fl_success"] = True
            logger.info("  FL: %d suspicious location(s)", len(fl_entries))
            for e in fl_entries:
                logger.info("    %s (lines %d-%d, score=%.2f)", e.suspicious_file, e.start_line, e.end_line, e.score)
        else:
            logger.warning("  FL: No locations found from any source")
    except Exception as e:
        logger.error("  FL loading failed: %s", e)
        status["error"] = f"FL: {e}"
        fl_entries = []

    # Update FL entries with trigger tests and HOST repo path
    for entry in fl_entries:
        entry.trigger_tests = trigger_tests
        entry.repo_path = host_project_dir

    # ── Step 4: Generate problem statement (using HOST paths) ──
    logger.info("  Step 4: Generating problem statement ...")
    try:
        ps_text = generate_problem_statement(
            project_id=project,
            bug_id=bug_id,
            fl_entries=fl_entries,
            bug_description=bug_description,
            trigger_tests=trigger_tests,
            host_repo_path=host_project_dir,   # HOST path, not container
        )

        # Save problem statement
        ps_dir = os.path.join(output_dir, "problem_statements")
        os.makedirs(ps_dir, exist_ok=True)
        ps_path = os.path.join(ps_dir, f"{project}_{bug_id}.md")
        with open(ps_path, "w") as f:
            f.write(ps_text)
        logger.info("  Problem statement: %s (%d chars)", ps_path, len(ps_text))
        status["problem_statement_generated"] = True

        # Save FL metadata
        fl_dir = os.path.join(output_dir, "fl_metadata")
        os.makedirs(fl_dir, exist_ok=True)
        fl_path = os.path.join(fl_dir, f"{project}_{bug_id}_fl.json")
        with open(fl_path, "w") as f:
            json.dump([e.to_dict() for e in fl_entries], f, indent=2)

    except Exception as e:
        logger.error("  Problem statement generation failed: %s", e)
        status["error"] = f"ProblemStatement: {e}"

    return status


def warmup_batch(
    bugs: List[Tuple[str, int]],
    *,
    data_dir: str = "",
    fl_csv: str = "",
    fl_json: str = "",
    fl_command: str = "",
    output_dir: str = "./warmup_out",
    local_workspace: str = "./d4j-workspace",
    skip_checkout: bool = False,
) -> List[dict]:
    """Run warm-up for a batch of bugs. Returns list of status dicts."""
    os.makedirs(output_dir, exist_ok=True)
    results = []
    instances = []

    for project, bug_id in bugs:
        status = warmup_single(
            project, bug_id,
            data_dir=data_dir,
            fl_csv=fl_csv,
            fl_json=fl_json,
            fl_command=fl_command,
            output_dir=output_dir,
            local_workspace=local_workspace,
            skip_checkout=skip_checkout,
        )
        results.append(status)

        # Build instance entry
        if status["problem_statement_generated"]:
            ps_path = os.path.join(output_dir, "problem_statements", f"{project}_{bug_id}.md")
            host_project_dir = os.path.abspath(
                os.path.join(local_workspace, f"{project.lower()}_{bug_id}_buggy")
            )
            inst = generate_text_instance(
                project, bug_id,
                problem_statement_text=Path(ps_path).read_text(),
                host_repo_path=host_project_dir,
            )
            instances.append(inst)

    # Save instance manifest
    manifest_path = os.path.join(output_dir, "instances.json")
    with open(manifest_path, "w") as f:
        json.dump(instances, f, indent=2)
    logger.info("Instance manifest: %s (%d instances)", manifest_path, len(instances))

    # Save warmup summary
    summary_path = os.path.join(output_dir, "warmup_summary.json")
    with open(summary_path, "w") as f:
        json.dump(results, f, indent=2)

    # Print summary
    total = len(results)
    fl_ok = sum(1 for r in results if r["fl_success"])
    co_ok = sum(1 for r in results if r["checkout_success"])
    ps_ok = sum(1 for r in results if r["problem_statement_generated"])
    print(f"\n{'=' * 50}")
    print(f"WARMUP SUMMARY")
    print(f"{'=' * 50}")
    print(f"  Total bugs:     {total}")
    print(f"  FL success:     {fl_ok}/{total}")
    print(f"  Checkout OK:    {co_ok}/{total}")
    print(f"  PS generated:   {ps_ok}/{total}")
    print(f"  Manifest:       {manifest_path}")
    print(f"{'=' * 50}\n")

    return results


# ═══════════════════════════════════════════════════════════════════
#  Bug spec parsing
# ═══════════════════════════════════════════════════════════════════

def parse_bug_spec(spec: str) -> List[Tuple[str, int]]:
    """Parse bug specifications like 'Chart:1,Lang:1,Math:2'."""
    bugs = []
    for item in spec.split(","):
        item = item.strip()
        if ":" in item:
            project, bid = item.split(":", 1)
            bugs.append((project.strip(), int(bid.strip())))
        elif "-" in item:
            parts = item.rsplit("-", 1)
            bugs.append((parts[0].strip(), int(parts[1].strip())))
    return bugs


def load_bug_list(path: str) -> List[Tuple[str, int]]:
    """Load bugs from a file (one per line: Project:BugId or Project BugId)."""
    bugs = []
    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if ":" in line:
                project, bid = line.split(":", 1)
            elif "\t" in line:
                project, bid = line.split("\t", 1)
            elif " " in line:
                project, bid = line.split(None, 1)
            else:
                continue
            bugs.append((project.strip(), int(bid.strip())))
    return bugs


# ═══════════════════════════════════════════════════════════════════
#  CLI
# ═══════════════════════════════════════════════════════════════════

def main():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    ap = argparse.ArgumentParser(description="Defects4J warm-up pipeline")
    ap.add_argument("--bugs", default="", help="Comma-separated: Chart:1,Lang:1")
    ap.add_argument("--bug-list", default="", help="File with one bug per line")
    ap.add_argument("--data-dir", default="./data", help="RepairAgent data dir (buggy-lines/)")
    ap.add_argument("--fl-csv", default="", help="Pre-computed FL CSV")
    ap.add_argument("--fl-json", default="", help="Pre-computed FL JSON")
    ap.add_argument("--fl-command", default="", help="External FL command")
    ap.add_argument("--output-dir", default="./warmup_out", help="Output directory")
    ap.add_argument("--d4j-url", default="http://127.0.0.1:8090", help="Defects4J webapp URL")
    ap.add_argument("--workspace", default="./d4j-workspace", help="HOST workspace dir (Docker volume mount)")
    ap.add_argument("--skip-checkout", action="store_true")
    ap.add_argument("--generate-fl-csv", action="store_true")
    args = ap.parse_args()

    set_url(args.d4j_url)

    bugs = []
    if args.bugs:
        bugs = parse_bug_spec(args.bugs)
    elif args.bug_list:
        bugs = load_bug_list(args.bug_list)
    else:
        print("ERROR: Specify --bugs or --bug-list")
        sys.exit(1)

    if not bugs:
        print("ERROR: No bugs specified")
        sys.exit(1)

    print(f"Bugs to process: {len(bugs)}")
    for p, b in bugs:
        print(f"  {p}:{b}")

    if not args.skip_checkout:
        if not health_check():
            print(f"ERROR: Cannot reach defects4j webapp at {args.d4j_url}")
            print("  Start with: docker compose up -d")
            sys.exit(1)
        print("Defects4J webapp: OK")

    if args.generate_fl_csv and args.data_dir:
        fl_csv_path = os.path.join(args.output_dir, "fl_all.csv")
        os.makedirs(args.output_dir, exist_ok=True)
        bug_dicts = [{"project": p, "bug_id": b} for p, b in bugs]
        generate_fl_csv(bug_dicts, args.data_dir, fl_csv_path)

    results = warmup_batch(
        bugs,
        data_dir=args.data_dir,
        fl_csv=args.fl_csv,
        fl_json=args.fl_json,
        fl_command=args.fl_command,
        output_dir=args.output_dir,
        local_workspace=args.workspace,
        skip_checkout=args.skip_checkout,
    )


if __name__ == "__main__":
    main()
