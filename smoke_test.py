#!/usr/bin/env python3
"""
smoke_test.py — Verify the pipeline works end-to-end without LLM calls.

Checks:
  1. D4J webapp reachable
  2. Checkout works + host dir exists + has source files
  3. Compile works
  4. Test runs (expects failures on buggy version)
  5. Bug info parsing works
  6. FL loading (with fallback to defects4j info) works
  7. Problem statement generation works
  8. defects4j wrapper script works

Usage:
    python smoke_test.py --d4j-url http://localhost:8080 --bug Chart:1
    python smoke_test.py --bug JacksonDatabind:9 --workspace /path/to/d4j-workspace
"""

import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from d4j_client import (
    health_check, set_url, set_host_workspace, checkout, compile_project,
    run_tests, run_relevant_tests, get_bug_info, get_trigger_tests,
    d4j_shell, host_project_dir, HOST_WORKSPACE,
)
from fl_loader import load_fl, FLEntry, parse_bug_info, format_bug_description
from warmup import generate_problem_statement


def check(label, ok, detail=""):
    sym = "✓" if ok else "✗"
    print(f"  {sym} {label}" + (f"  ({detail})" if detail else ""))
    return ok


def check_verbose(label, ok, detail="", error_detail=""):
    """Like check() but also prints error details on failure."""
    sym = "✓" if ok else "✗"
    print(f"  {sym} {label}" + (f"  ({detail})" if detail else ""))
    if not ok and error_detail:
        for line in str(error_detail)[:1000].splitlines():
            print(f"    ↳ {line}")
    return ok


def main():
    ap = argparse.ArgumentParser(description="Smoke test the D4J APR pipeline")
    ap.add_argument("--d4j-url", default=os.environ.get("D4J_URL", "http://127.0.0.1:8090"))
    ap.add_argument("--bug", default="Chart:1", help="Bug to test: Project:BugId")
    ap.add_argument("--data-dir", default="./data")
    ap.add_argument("--workspace", default=os.environ.get(
        "D4J_LOCAL_WORKSPACE", "./d4j-workspace"),
        help="HOST workspace dir (Docker volume mount target)")
    args = ap.parse_args()

    set_url(args.d4j_url)
    set_host_workspace(args.workspace)
    abs_workspace = os.path.abspath(args.workspace)

    project, bug_id = args.bug.split(":")
    bug_id = int(bug_id)

    print(f"\n{'=' * 60}")
    print(f"  SMOKE TEST: {project}-{bug_id}")
    print(f"  D4J webapp:  {args.d4j_url}")
    print(f"  workspace:   {abs_workspace}")
    print(f"{'=' * 60}\n")

    all_ok = True

    # ── 1. Health check ──
    ok = health_check()
    all_ok &= check("D4J webapp health", ok, args.d4j_url)
    if not ok:
        print("\n  FATAL: Cannot reach webapp. Is Docker running?")
        print(f"    Try: curl {args.d4j_url}/health")
        sys.exit(1)

    # ── 2. Checkout ──
    print()
    rc, stdout, stderr = checkout(project, bug_id)
    checkout_ok = rc == 0
    all_ok &= check_verbose(
        "Checkout", checkout_ok, f"rc={rc}",
        error_detail=f"stdout: {(stdout or '')[:500]}\nstderr: {(stderr or '')[:800]}" if not checkout_ok else ""
    )

    # On checkout failure, fetch Docker diagnostics
    if not checkout_ok:
        print("\n  --- Docker Diagnostics ---")
        try:
            import requests as _req
            diag_resp = _req.get(f"{args.d4j_url}/api/diag", timeout=5)
            if diag_resp.status_code == 200:
                diag = diag_resp.json()
                print(f"  User: {diag.get('user', '?')}")
                print(f"  Disk: {diag.get('disk', '?')}")
                ws_perms = diag.get('workspace_perms', '')
                for line in ws_perms.splitlines()[:10]:
                    print(f"  {line}")
            else:
                print(f"  (diag endpoint returned {diag_resp.status_code})")
        except Exception as e:
            print(f"  (could not fetch diagnostics: {e})")
        print("  ---\n")

    # Verify host dir exists
    hdir = host_project_dir(project, bug_id)
    host_exists = os.path.isdir(hdir)
    all_ok &= check_verbose(
        "Host dir exists", host_exists, hdir,
        error_detail=(
            f"Expected dir: {hdir}\n"
            f"Workspace: {abs_workspace}\n"
            f"Check --workspace matches Docker volume mount (D4J_LOCAL_WORKSPACE env var)\n"
            f"Docker maps /workspace → host workspace dir"
        ) if not host_exists else ""
    )

    # Count source files
    if host_exists:
        java_files = list(Path(hdir).rglob("*.java"))
        has_sources = len(java_files) > 0
        all_ok &= check_verbose(
            "Source files present", has_sources,
            f"{len(java_files)} .java files",
            error_detail=(
                f"Directory exists but is EMPTY — checkout likely failed.\n"
                f"Host dir contents: {os.listdir(hdir)[:10]}\n"
                f"Try: rm -rf {hdir} && re-run"
            ) if not has_sources else ""
        )
        if not has_sources:
            print(f"\n  FATAL: No source files. Cannot continue.")
            print(f"  Fix: rm -rf {hdir}")
            print(f"  Then re-run this smoke test.")
            sys.exit(1)
    else:
        print(f"\n  FATAL: Host dir {hdir} not found!")
        print(f"  Check that --workspace ({args.workspace}) matches Docker volume mount")
        print(f"  Your Docker compose should have: D4J_LOCAL_WORKSPACE={abs_workspace}")
        sys.exit(1)

    # ── 3. Compile ──
    ok, output = compile_project(project, bug_id)
    all_ok &= check_verbose(
        "Compile", ok, f"{len(output)} chars",
        error_detail=output[:400] if not ok else ""
    )

    # ── 4. Tests ──
    ok, output, nfail = run_relevant_tests(project, bug_id)
    check_verbose(
        "Relevant tests", nfail > 0 or nfail == -1,
        f"failures={nfail} (expected >0 on buggy)",
        error_detail=output[:300] if nfail == 0 else ""
    )

    ok, output, nfail = run_tests(project, bug_id)
    check_verbose(
        "Full tests", nfail > 0 or nfail == -1,
        f"failures={nfail} (expected >0 on buggy)",
        error_detail=output[:300] if nfail == 0 else ""
    )

    # ── 5. Bug info ──
    print()
    raw_info = get_bug_info(project, bug_id)
    all_ok &= check_verbose(
        "Bug info retrieved", len(raw_info) > 10, f"{len(raw_info)} chars",
        error_detail=f"Got: {raw_info[:200]}" if len(raw_info) <= 10 else ""
    )

    parsed = parse_bug_info(raw_info)
    mod_sources = parsed.get("modified_sources", [])
    all_ok &= check("Parsed modified sources", len(mod_sources) > 0, str(mod_sources))

    rc_tests = parsed.get("root_cause_tests", [])
    check("Parsed root cause tests", len(rc_tests) > 0, str([t["test"] for t in rc_tests]))

    bug_desc = format_bug_description(parsed)
    check("Formatted bug description", len(bug_desc) > 20, f"{len(bug_desc)} chars")
    print(f"\n  --- Bug Description Preview ---")
    for line in bug_desc.splitlines()[:8]:
        print(f"  | {line}")
    print(f"  ---\n")

    # ── 6. Trigger tests ──
    triggers = get_trigger_tests(project, bug_id)
    all_ok &= check_verbose(
        "Trigger tests", len(triggers) > 0, f"{len(triggers)} tests",
        error_detail="No trigger tests found via export. Will rely on defects4j test." if not triggers else ""
    )

    # ── 7. FL loading ──
    print()
    fl_entries = load_fl(
        project, bug_id,
        data_dir=args.data_dir,
        info_text=raw_info,
        host_project_dir=hdir,
    )
    all_ok &= check("FL loading (with fallback)", len(fl_entries) > 0, f"{len(fl_entries)} entries")

    if fl_entries:
        for e in fl_entries:
            print(f"    FL: {e.suspicious_file} (L{e.start_line}-{e.end_line}, class={e.suspicious_class})")
            # Verify file exists on host — try direct path and src/main/java/ prefix
            fpath = os.path.join(hdir, e.suspicious_file)
            fpath_src = os.path.join(hdir, "src", "main", "java", e.suspicious_file)
            exists = os.path.isfile(fpath) or os.path.isfile(fpath_src)
            actual_path = fpath if os.path.isfile(fpath) else fpath_src if os.path.isfile(fpath_src) else fpath
            all_ok &= check_verbose(
                "  File exists on host", exists, actual_path,
                error_detail=(
                    f"Tried: {fpath}\n"
                    f"Also tried: {fpath_src}\n"
                    f"Use: find {hdir} -name '{os.path.basename(e.suspicious_file)}' to locate it"
                ) if not exists else ""
            )

    # ── 8. Problem statement ──
    print()
    ps = generate_problem_statement(
        project_id=project,
        bug_id=bug_id,
        fl_entries=fl_entries,
        bug_description=bug_desc,
        trigger_tests=triggers,
        host_repo_path=hdir,
    )
    all_ok &= check("Problem statement", len(ps) > 100, f"{len(ps)} chars")
    uses_host_path = hdir in ps
    uses_container_path = "/workspace/" in ps and hdir not in ps
    all_ok &= check("PS uses HOST path", uses_host_path and not uses_container_path)

    print(f"\n  --- PS Preview (first 15 lines) ---")
    for line in ps.splitlines()[:15]:
        print(f"  | {line}")
    print(f"  ---\n")

    # ── 9. defects4j wrapper ──
    print()
    wrapper = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tools", "defects4j")
    check("defects4j wrapper exists", os.path.isfile(wrapper), wrapper)
    check("defects4j wrapper executable", os.access(wrapper, os.X_OK))

    # Quick functional test: run defects4j info via API
    try:
        from d4j_client import d4j_exec
        rc, stdout, stderr = d4j_exec(["info", "-p", project, "-b", str(bug_id)])
        wrapper_ok = rc == 0 and len(stdout) > 10
        check_verbose(
            "defects4j API functional", wrapper_ok,
            f"rc={rc}, {len(stdout)} chars output",
            error_detail=f"stdout: {stdout[:100]}\nstderr: {stderr[:200]}" if not wrapper_ok else ""
        )
    except Exception as e:
        check_verbose("defects4j API functional", False, "", error_detail=str(e))

    # ── Summary ──
    print(f"\n{'=' * 60}")
    if all_ok:
        print(f"  ALL CHECKS PASSED ✓")
    else:
        print(f"  SOME CHECKS FAILED ✗")
        print(f"  Review the ↳ lines above for error details")
    print(f"{'=' * 60}\n")

    sys.exit(0 if all_ok else 1)


if __name__ == "__main__":
    main()
