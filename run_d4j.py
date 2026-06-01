#!/usr/bin/env python3
"""
run_d4j.py — Main orchestrator: warm-up → SWE-agent run → validate → summarize.

Wraps SWE-agent subprocess calls (like run_qwen.sh) into a Python framework
with resume, batch processing, structured output, and validation via
the defects4j Docker web API.

Usage:
    python run_d4j.py --bugs Chart:22 --d4j-url http://localhost:8090
    python run_d4j.py --bug-list bugs_114.txt --max-cycles 100
    python run_d4j.py --instances warmup_out/instances.json --skip-warmup
"""

import argparse
import base64
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import List, Optional, Tuple

from d4j_client import (
    checkout, compile_project, run_tests, run_relevant_tests,
    health_check, set_url, set_host_workspace, d4j_shell, d4j_exec, d4j_upload,
    CONTAINER_WORKSPACE, container_project_dir, host_project_dir,
)
from warmup import warmup_batch, parse_bug_spec, load_bug_list
from summarize import summarize_results, print_summary

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("swe_agent_d4j")


# ═══════════════════════════════════════════════════════════════════
#  Status enums and result template
# ═══════════════════════════════════════════════════════════════════

class InstanceStatus(str, Enum):
    PENDING = "pending"
    WARMUP_FAILED = "warmup_failed"
    AGENT_STARTED = "agent_started"
    AGENT_COMPLETED = "agent_completed"
    AGENT_FAILED = "agent_failed"
    AGENT_TIMEOUT = "agent_timeout"
    PATCH_PRODUCED = "patch_produced"
    NO_PATCH = "no_patch"
    COMPILE_FAIL = "compile_fail"
    TRIGGER_FAIL = "trigger_fail"
    REGRESSION_FAIL = "regression_fail"
    PLAUSIBLE = "plausible"
    def __str__(self): return self.value

class ErrorCategory(str, Enum):
    NONE = "none"
    WARMUP = "warmup_error"
    AGENT_CRASH = "agent_crash"
    AGENT_TIMEOUT = "agent_timeout"
    NO_PATCH = "no_patch"
    COMPILE_ERROR = "compile_error"
    TEST_FAIL = "test_failure"
    REGRESSION = "regression"
    INFRA = "infrastructure"
    def __str__(self): return self.value


def new_result(project: str, bug_id: int) -> dict:
    return {
        "project_id": project,
        "bug_id": bug_id,
        "instance_id": f"{project}_{bug_id}",
        "warmup_fl_success": False,
        "patch_produced": False,
        "patch_diff": "",
        "compile_pass": None,
        "trigger_pass": None,
        "regression_pass": None,
        "final_status": str(InstanceStatus.PENDING),
        "error_category": str(ErrorCategory.NONE),
        "error_detail": "",
        "agent_cycles": 0,
        "wall_time_s": 0.0,
        "timestamp": "",
    }


# ═══════════════════════════════════════════════════════════════════
#  Run directory naming & resume helpers
# ═══════════════════════════════════════════════════════════════════

def build_run_dir_name(model: str, max_cycles: int, use_direct: bool = False, bug_file: str = "") -> str:
    model_short = model.replace("/", "_").replace(":", "_")
    mode = "direct" if use_direct else "sweagent"
    scope = Path(bug_file).stem if bug_file else "default"
    return f"{model_short}_c{max_cycles}_{mode}_{scope}"


def _load_existing_result(inst_output_dir: str) -> Optional[dict]:
    result_path = os.path.join(inst_output_dir, "result.json")
    if not os.path.exists(result_path):
        return None
    try:
        with open(result_path) as f:
            data = json.load(f)
        terminal = {str(s) for s in [
            InstanceStatus.PLAUSIBLE, InstanceStatus.NO_PATCH,
            InstanceStatus.COMPILE_FAIL, InstanceStatus.TRIGGER_FAIL,
            InstanceStatus.REGRESSION_FAIL, InstanceStatus.AGENT_FAILED,
            InstanceStatus.AGENT_TIMEOUT,
        ]}
        if data.get("final_status", "") in terminal:
            return data
        return None
    except (json.JSONDecodeError, OSError, KeyError):
        return None


def _save_result(inst_output_dir: str, result: dict):
    p = os.path.join(inst_output_dir, "result.json")
    tmp = p + ".tmp"
    with open(tmp, "w") as f:
        json.dump(result, f, indent=2)
    os.replace(tmp, p)


def _save_run_args(output_dir: str, args_dict: dict):
    p = os.path.join(output_dir, "args.json")
    tmp = p + ".tmp"
    with open(tmp, "w") as f:
        json.dump(args_dict, f, indent=2)
    os.replace(tmp, p)


def _warmup_scope(bugs_spec: str = "", bug_list_file: str = "") -> str:
    if bug_list_file:
        return "warmup_" + Path(bug_list_file).stem
    if bugs_spec:
        safe = bugs_spec.replace(":", "_").replace(",", "_").replace(" ", "")
        if len(safe) > 80:
            import hashlib
            safe = "mixed_" + hashlib.md5(bugs_spec.encode()).hexdigest()[:12]
        return "warmup_" + safe
    return "warmup_default"


def _load_cached_instances(warmup_dir: str, expected_bugs: list) -> Optional[list]:
    manifest = os.path.join(warmup_dir, "instances.json")
    if not os.path.exists(manifest):
        return None
    try:
        with open(manifest) as f:
            instances = json.load(f)
        if not instances:
            return None
        cached_ids = {inst["instance_id"] for inst in instances}
        expected_ids = {f"{p}_{b}" for p, b in expected_bugs}
        if expected_ids.issubset(cached_ids):
            return instances
        return None
    except (json.JSONDecodeError, OSError, KeyError):
        return None


# ═══════════════════════════════════════════════════════════════════
#  Setup: one-time local deployment patching
# ═══════════════════════════════════════════════════════════════════

def ensure_local_setup(swe_agent_root: str, script_dir: str):
    """Run setup_local.sh once to patch swerex + tools.py + tool bundles."""
    setup_script = os.path.join(script_dir, "setup_local.sh")
    if not os.path.exists(setup_script):
        logger.warning("setup_local.sh not found — skipping local patching")
        return
    marker = os.path.join(script_dir, ".local_setup_done")
    try:
        import swerex.runtime.local
        already = "dirs_exist_ok=True" in open(swerex.runtime.local.__file__).read()
    except Exception:
        already = False
    if os.path.exists(marker) and already:
        logger.info("Local deployment patches already applied")
        return
    logger.info("Running setup_local.sh ...")
    r = subprocess.run(["bash", setup_script], capture_output=True, text=True, cwd=script_dir)
    if r.returncode == 0:
        Path(marker).touch()
        logger.info("Local patches applied OK")
    else:
        logger.error("setup_local.sh failed:\n%s\n%s", r.stdout[-2000:], r.stderr[-2000:])


# ═══════════════════════════════════════════════════════════════════
#  SWE-agent subprocess runner
# ═══════════════════════════════════════════════════════════════════

def find_swe_agent_root() -> Optional[str]:
    candidates = [
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "SWE-agent"),
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "swe-agent"),
        os.environ.get("SWE_AGENT_ROOT", ""),
        os.path.expanduser("~/SWE-agent"),
    ]
    for c in candidates:
        if c and os.path.isfile(os.path.join(c, "pyproject.toml")):
            return os.path.abspath(c)
    return None


def _find_defects4j_dir(script_dir: str, local_workspace: str = "") -> str:
    """Find the directory containing the 'defects4j' CLI wrapper script.
    
    The defects4j script is typically at:
      defects4j_docker_web/defects4j  (parent of d4j-workspace)
    So if workspace=/path/to/defects4j_docker_web/d4j-workspace,
    we need dirname(workspace) = /path/to/defects4j_docker_web.
    """
    candidates = []
    if local_workspace:
        ws_abs = os.path.abspath(local_workspace)
        # workspace parent dir (e.g. defects4j_docker_web/ itself)
        candidates.append(os.path.dirname(ws_abs))
        # workspace grandparent + defects4j_docker_web (sibling layout)
        candidates.append(os.path.join(os.path.dirname(os.path.dirname(ws_abs)), "defects4j_docker_web"))
    # Sibling to script dir
    candidates.append(os.path.join(os.path.dirname(script_dir), "defects4j_docker_web"))
    # Env var
    candidates.append(os.environ.get("DEFECTS4J_SCRIPT_DIR", ""))
    
    for c in candidates:
        if c and os.path.isfile(os.path.join(c, "defects4j")):
            return os.path.abspath(c)
    return ""


def _generate_instance_config(
    template_config: str, output_dir: str, script_dir: str, *,
    d4j_url: str = "http://localhost:8090", local_workspace: str = "",
) -> str:
    """Generate a per-instance SWE-agent YAML config with resolved paths.

    Key changes vs template:
    - Tool bundle paths resolved to absolute
    - post_startup_commands adds defects4j to PATH + creates .gitignore
    - SWE_AGENT_ENV_FILE set per-instance (via env, not here)
    """
    import yaml

    with open(template_config) as f:
        config = yaml.safe_load(f)

    tools_local_abs = os.path.join(script_dir, "tools_local")

    # Resolve tool bundle paths
    bundles = config.get("agent", {}).get("tools", {}).get("bundles", [])
    for b in bundles:
        if "path" in b:
            rel = b["path"]
            if rel.startswith("tools_local/"):
                b["path"] = os.path.join(tools_local_abs, rel[len("tools_local/"):])
            elif not os.path.isabs(rel):
                b["path"] = os.path.join(script_dir, rel)

    # Build post_startup_commands
    defects4j_dir = _find_defects4j_dir(script_dir, local_workspace)
    post_cmds = [
        "pwd",
        "rm -f .git/index.lock 2>/dev/null || true",  # Clean stale git locks from prior runs
    ]

    if defects4j_dir:
        post_cmds.append(f"export PATH={defects4j_dir}:$PATH")
    post_cmds.append(f"export DEFECTS4J_URL={d4j_url}")

    if local_workspace:
        ws_abs = os.path.abspath(local_workspace)
        post_cmds.append(f"export D4J_LOCAL_WORKSPACE={ws_abs}")
        post_cmds.append("export D4J_CONTAINER_WORKSPACE=/workspace")

    # CRITICAL: Normalize line endings on ALL .java files BEFORE the agent touches them.
    # str_replace_editor does .expandtabs() and writes with \n, so if the original
    # file has \r\n, git diff shows the entire file as changed (1994 lines removed + added).
    # Fix: convert to LF upfront, then tell git to ignore CR changes.
    normalize_cmd = (
        '# Normalize line endings to prevent whole-file diffs\n'
        'find . -name "*.java" -exec sed -i "s/\\r$//" {} + 2>/dev/null\n'
        'git config core.autocrlf input 2>/dev/null\n'
        '# Stage the normalized files so the baseline is clean\n'
        'git add -u -- "*.java" 2>/dev/null || true\n'
        'git commit -m "normalize line endings" --allow-empty -q 2>/dev/null || true\n'
        'echo "Line endings normalized"'
    )
    post_cmds.append(normalize_cmd)

    # .gitignore to exclude build artifacts — add to .git/info/exclude so it's NOT tracked
    # (avoids .gitignore showing up in the patch)
    gitignore_cmd = (
        'mkdir -p .git/info 2>/dev/null\n'
        'cat >> .git/info/exclude <<\'EXCLUDE_EOF\'\n'
        'build/\n'
        'build-tests/\n'
        '*.class\n'
        '.swe_state/\n'
        'all_tests\n'
        'failing_tests\n'
        '?/\n'
        'EXCLUDE_EOF\n'
        'echo "git exclude updated"'
    )
    post_cmds.append(gitignore_cmd)

    config["env"]["post_startup_commands"] = post_cmds

    # Write per-instance config
    instance_config_path = os.path.join(output_dir, "instance_config.yaml")
    os.makedirs(output_dir, exist_ok=True)
    with open(instance_config_path, "w") as f:
        yaml.dump(config, f, default_flow_style=False, sort_keys=False,
                  allow_unicode=True, width=200)
    logger.info("  Generated instance config: %s", instance_config_path)
    return instance_config_path


def run_swe_agent(
    problem_statement_path: str,
    host_project_dir_path: str,
    output_dir: str,
    *,
    config_path: str = "",
    model_name: str = "openai/Qwen3.5-397B-A17B-FP8",
    api_base: str = "",
    api_key: str = "1",
    swe_agent_root: str = "",
    d4j_url: str = "http://localhost:8090",
    local_workspace: str = "",
    timeout: int = 1800,
    max_cycles: int = 150,
) -> Tuple[bool, str, str]:
    """Run SWE-agent on a single instance via subprocess (like run_qwen.sh).
    Returns: (success, patch_text, log_output)
    """
    script_dir = os.path.dirname(os.path.abspath(__file__))
    abs_output = os.path.abspath(output_dir)
    abs_ps = os.path.abspath(problem_statement_path)
    os.makedirs(abs_output, exist_ok=True)
    if not config_path:
        config_path = os.path.join(script_dir, "config", "d4j_repair_qwen.yaml")
    abs_config = os.path.abspath(config_path)
    abs_host_dir = os.path.abspath(host_project_dir_path) if host_project_dir_path else ""

    # ── Generate per-instance config with resolved paths ──
    instance_config = _generate_instance_config(
        abs_config, abs_output, script_dir,
        d4j_url=d4j_url, local_workspace=local_workspace,
    )

    cmd = [
        sys.executable, "-m", "sweagent", "run",
        "--config", instance_config,
        "--problem_statement.type", "text_file",
        "--problem_statement.path", abs_ps,
        "--output_dir", abs_output,
    ]
    if model_name:
        cmd.extend(["--agent.model.name", model_name])
    if api_base:
        cmd.append(f"--agent.model.api_base={api_base}")
    if api_key:
        cmd.append(f"--agent.model.api_key={api_key}")
    cmd.append(f"--agent.model.per_instance_call_limit={max_cycles}")

    if abs_host_dir and os.path.isdir(abs_host_dir):
        repo_name = abs_host_dir.lstrip("/")
        cmd.extend([
            "--env.repo.type", "preexisting",
            "--env.repo.repo_name", repo_name,
            "--env.repo.base_commit", "HEAD",
            "--env.repo.reset", "False",
        ])

    env = os.environ.copy()
    # Add both the defects4j CLI wrapper dir AND our tools dir to PATH
    defects4j_dir = _find_defects4j_dir(script_dir, local_workspace)
    tools_dir = os.path.join(script_dir, "tools")
    extra_path = os.pathsep.join(filter(None, [defects4j_dir, tools_dir]))
    env["PATH"] = extra_path + os.pathsep + env.get("PATH", "")
    env["DEFECTS4J_URL"] = d4j_url
    if local_workspace:
        env["D4J_LOCAL_WORKSPACE"] = os.path.abspath(local_workspace)
    env["D4J_CONTAINER_WORKSPACE"] = CONTAINER_WORKSPACE

    # Per-instance SWE_AGENT_LOCAL_ROOT / STATE_DIR / ENV_FILE / PATCH_DIR
    # This makes tools.py install bundles, state.json, .swe-agent-env ALL
    # inside the instance output dir — nothing touches $HOME, fully parallel-safe.
    instance_env_dir = os.path.join(abs_output, ".swe_env")
    os.makedirs(instance_env_dir, exist_ok=True)
    env["SWE_AGENT_LOCAL_ROOT"] = instance_env_dir
    env["SWE_AGENT_ENV_FILE"] = os.path.join(instance_env_dir, ".swe-agent-env")
    env["SWE_AGENT_STATE_DIR"] = instance_env_dir
    env["SWE_AGENT_PATCH_DIR"] = instance_env_dir

    # NOTE: Pre-cleaning $HOME/tools/ is UNSAFE for parallel execution because
    # another instance may be using those tools. The swerex copytree patch
    # (dirs_exist_ok=True) handles overwrites correctly, so no cleanup needed.

    logger.info("  SWE-agent full command:\n    %s", " \\\n      ".join(cmd))
    logger.info("  model=%s max_cycles=%d timeout=%ds", model_name, max_cycles, timeout)

    try:
        # Use Popen for live streaming of SWE-agent steps
        log_lines = []
        log_path = os.path.join(abs_output, "swe_agent_full.log")
        log_file = open(log_path, "w")
        instance_tag = os.path.basename(abs_output)

        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, bufsize=1,  # line-buffered
            env=env, cwd=swe_agent_root or None,
        )

        # Stream output, detect STEP lines for verbose display
        step_re = re.compile(r'STEP\s+(\d+)', re.IGNORECASE)
        action_re = re.compile(r'🎬\s*ACTION|🧠\s*THOUGHT|💭\s*THOUGHT', re.IGNORECASE)
        info_re = re.compile(r'INFO\s+')

        def _stream_output():
            for line in proc.stdout:
                log_lines.append(line)
                log_file.write(line)
                log_file.flush()

                stripped = line.strip()
                if not stripped:
                    continue

                # Show SWE-agent step progress
                step_m = step_re.search(stripped)
                if step_m:
                    logger.info("  [%s] ── STEP %s ──", instance_tag, step_m.group(1))
                    continue

                # Show action lines (what the agent is doing)
                if action_re.search(stripped):
                    # Truncate long action lines
                    display = stripped[:200] + ("..." if len(stripped) > 200 else "")
                    logger.info("  [%s] %s", instance_tag, display)
                    continue

                # Show key status lines
                for keyword in ["Failing tests:", "BUILD", "SUBMISSION",
                                "Patch", "submit", "DONE", "Error"]:
                    if keyword in stripped:
                        logger.info("  [%s] %s", instance_tag, stripped[:200])
                        break

        # Run streaming in a thread so we can enforce timeout
        stream_thread = threading.Thread(target=_stream_output, daemon=True)
        stream_thread.start()

        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            stream_thread.join(timeout=5)
            log_file.close()
            log_output = "".join(log_lines)
            logger.error("  SWE-agent timed out after %ds", timeout)
            return False, "", f"SWE-agent timed out after {timeout}s\n{log_output[-3000:]}"

        stream_thread.join(timeout=10)
        log_file.close()
        log_output = "".join(log_lines)

        logger.info("  SWE-agent rc=%d (%d log lines)", proc.returncode, len(log_lines))
        if proc.returncode != 0:
            logger.error("  log tail:\n%s", log_output[-3000:])
        patch = _extract_patch(log_output, abs_output)
        return (proc.returncode == 0 and bool(patch)), patch, log_output
    except FileNotFoundError:
        return False, "", "SWE-agent not found (pip install sweagent)"
    except Exception as e:
        import traceback
        return False, "", f"SWE-agent error: {e}\n{traceback.format_exc()}"


def _filter_patch_to_source(patch_text: str) -> str:
    """Filter a unified diff to only include source file changes.

    Removes diffs for build artifacts (target/, build/, *.class, *.o),
    test files (src/test/, tests/), and other non-source paths.
    Works for Java, C/C++, and other languages.
    """
    if not patch_text.strip():
        return patch_text

    # Parse into per-file hunks
    import re
    file_diffs = re.split(r'(?=^diff --git )', patch_text, flags=re.MULTILINE)
    kept = []

    # Patterns to exclude
    exclude_patterns = [
        r'/target/', r'/build/', r'/build-tests/',
        r'\.class$', r'\.o$', r'\.obj$', r'\.a$', r'\.so$', r'\.pyc$',
        r'/test/', r'/tests/', r'/src/test/', r'/src/tests/',
        r'/\.swe_state/', r'/\.swe-agent/', r'/\.swe_env/',
        r'/all_tests$', r'/failing_tests$',
    ]
    exclude_re = re.compile('|'.join(exclude_patterns))

    for chunk in file_diffs:
        if not chunk.strip():
            continue
        # Extract the file path from "diff --git a/path b/path"
        m = re.match(r'diff --git a/(.+?) b/(.+)', chunk)
        if m:
            fpath = m.group(1)
            if exclude_re.search('/' + fpath):
                continue
        kept.append(chunk)

    return ''.join(kept).strip()


def _extract_patch(log_output: str, output_dir: str) -> str:
    """Extract patch from SWE-agent output (multiple methods).

    All extracted patches are filtered to source files only.
    """
    patch = ""

    # Method 1: submission markers in log output (most reliable)
    m = re.search(r"<<SWE_AGENT_SUBMISSION>>(.*?)<<SWE_AGENT_SUBMISSION>>", log_output, re.DOTALL)
    if m and m.group(1).strip():
        patch = m.group(1).strip()
        filtered = _filter_patch_to_source(patch)
        if filtered:
            return filtered
        # If filtering removed everything, keep original (might be non-standard layout)
        if patch:
            return patch

    # Method 2: model.patch file in instance dir (per-instance state)
    for search_dir in [output_dir, os.path.join(output_dir, ".swe_env")]:
        mp = os.path.join(search_dir, "model.patch")
        if os.path.exists(mp):
            t = Path(mp).read_text().strip()
            if t:
                return _filter_patch_to_source(t) or t

    # Method 3: model.patch anywhere under output dir
    for p in Path(output_dir).rglob("model.patch"):
        t = p.read_text().strip()
        if t:
            return _filter_patch_to_source(t) or t

    # Method 4: trajectory file
    for p in Path(output_dir).rglob("*.traj"):
        try:
            traj = json.loads(p.read_text())
            if isinstance(traj, dict) and traj.get("info", {}).get("submission"):
                sub = traj["info"]["submission"]
                return _filter_patch_to_source(sub) or sub
        except Exception:
            pass

    # Method 5: ~/.swe-agent/model.patch (legacy)
    mp = os.path.join(os.path.expanduser("~"), ".swe-agent", "model.patch")
    if os.path.exists(mp):
        t = Path(mp).read_text().strip()
        if t:
            return _filter_patch_to_source(t) or t

    return ""


# ═══════════════════════════════════════════════════════════════════
#  Direct ReAct agent loop (no SWE-agent, uses d4j_shell API)
# ═══════════════════════════════════════════════════════════════════

def run_d4j_agent_direct(
    problem_statement: str,
    project: str,
    bug_id: int,
    output_dir: str,
    *,
    model_name: str = "openai/gpt-oss-120b",
    max_cycles: int = 30,
    api_key: str = "",
    api_base: str = "",
    host_project_dir_path: str = "",
    local_workspace: str = "",
) -> Tuple[bool, str, str]:
    """Direct ReAct agent loop: ALL commands run inside Docker via d4j_shell."""
    os.makedirs(output_dir, exist_ok=True)
    cdir = container_project_dir(project, bug_id)
    if not api_key:
        api_key = os.environ.get("OPENAI_API_KEY", os.environ.get("ANTHROPIC_API_KEY", ""))
    if not api_base:
        api_base = os.environ.get("OPENAI_BASE_URL", "")

    model_lc = model_name.lower()
    use_anthropic = "claude" in model_lc and not api_base

    logger.info("  Direct agent: model=%s provider=%s cdir=%s",
                model_name, "anthropic" if use_anthropic else "openai", cdir)

    def execute_cmd(cmd: str) -> str:
        cmd_stripped = cmd.strip()
        log_lines.append(f"CMD: {cmd_stripped}")
        full_cmd = f"cd {cdir} && {cmd_stripped}"
        rc, stdout, stderr = d4j_shell(full_cmd)
        output = stdout + ("\n" + stderr if stderr else "")
        log_lines.append(f"RC: {rc}")
        log_lines.append(f"OUT: {output[:2000]}")
        return output[:8000] if output.strip() else "(no output)"

    system_msg = (
        "You are an APR (Automated Program Repair) agent fixing Java bugs from Defects4J.\n"
        "You run shell commands in the project directory inside a Docker container.\n"
        "Each turn, output EXACTLY one shell command inside a ```bash block.\n"
        "Do NOT write explanations or prose — ONLY the command in a bash block.\n\n"
        "AVAILABLE COMMANDS:\n"
        "  grep -n 'pattern' <file>       — search for pattern with line numbers\n"
        "  sed -n 'START,ENDp' <file>     — view specific lines of a file\n"
        "  sed -i 's/old/new/' <file>     — edit a file in place\n"
        "  find . -name '*.java'          — find files\n"
        "  defects4j compile              — compile the project\n"
        "  defects4j test -r              — run relevant tests only\n"
        "  defects4j test                 — run full test suite\n"
        "  git diff                       — show your changes\n"
        "  git checkout -- <file>         — revert a file\n\n"
        "CRITICAL RULES:\n"
        "- NEVER read an entire file with 'cat'. Files can be 2000+ lines.\n"
        "- ALWAYS use 'grep -n' first to find the relevant method/line number.\n"
        "- Then use 'sed -n STARTp,ENDp file' to view just that section.\n"
        "- Do NOT scroll through a file 20 lines at a time. Use grep.\n\n"
        "WORKFLOW:\n"
        "1. Use grep to find the buggy method: grep -n 'methodName' <file>\n"
        "2. View the method: sed -n 'START,ENDp' <file>\n"
        "3. Read the failing test to understand expected vs actual.\n"
        "4. Make a minimal fix using sed -i.\n"
        "5. defects4j compile — must pass.\n"
        "6. defects4j test -r — check trigger tests.\n"
        "7. defects4j test — full suite.\n"
        "8. If tests fail, revert: git checkout -- <file> and try again.\n"
        "9. When 'Failing tests: 0' appears, output DONE.\n\n"
        "Most bugs are 1-3 line fixes. Think carefully before editing."
    )
    messages = [
        {"role": "user", "content": problem_statement + "\n\nBegin by using grep to find the buggy method in the suspicious file."},
    ]
    log_lines = []
    patch_text = ""
    all_pass = False
    consecutive_compile_fails = 0
    trace_path = os.path.join(output_dir, f"{project}_{bug_id}_trace.jsonl")

    def write_trace(record):
        try:
            with open(trace_path, "a") as tf:
                tf.write(json.dumps(record) + "\n")
        except Exception:
            pass

    write_trace({"type": "session_start", "instance_id": f"{project}_{bug_id}",
                 "model": model_name, "max_cycles": max_cycles,
                 "timestamp": datetime.now().isoformat()})

    for cycle in range(max_cycles):
        logger.info("  [direct] Cycle %d/%d", cycle + 1, max_cycles)
        try:
            if use_anthropic:
                import anthropic
                client = anthropic.Anthropic(api_key=api_key)
                resp = client.messages.create(
                    model=model_name, max_tokens=4096,
                    system=system_msg, messages=messages,
                )
                assistant_text = resp.content[0].text
            else:
                from openai import APIStatusError, OpenAI
                effective_base = api_base or "https://api.openai.com/v1"
                client = OpenAI(api_key=api_key, base_url=effective_base, max_retries=0)
                last_5xx = None
                assistant_text = ""
                for attempt in range(1, 4):
                    try:
                        resp = client.chat.completions.create(
                            model=model_name,
                            messages=[{"role": "system", "content": system_msg}] + messages,
                            max_tokens=4096, temperature=0.0,
                            **({} if "gpt" in model_name.lower() or "claude" in model_name.lower() else {"extra_body": {"chat_template_kwargs": {"enable_thinking": False}}}),
                        )
                        assistant_text = resp.choices[0].message.content or ""
                        last_5xx = None
                        break
                    except APIStatusError as e:
                        sc = getattr(e, "status_code", None)
                        if sc and 500 <= sc < 600:
                            last_5xx = e
                            logger.warning("  LLM 5xx attempt %d/3: %s", attempt, sc)
                            if attempt < 3:
                                time.sleep(min(2 ** (attempt - 1), 4))
                                continue
                        raise
                if last_5xx is not None:
                    raise last_5xx
        except Exception as e:
            logger.error("  LLM call failed (cycle %d): %s", cycle + 1, e)
            log_lines.append(f"LLM ERROR (cycle {cycle + 1}): {e}")
            err_str = str(e).lower()
            if any(w in err_str for w in ("connection", "timeout", "rate")) and cycle < max_cycles - 1:
                time.sleep(min(2 ** (cycle % 3 + 1), 30))
                continue
            break

        log_lines.append(f"ASSISTANT: {assistant_text[:1500]}")
        messages.append({"role": "assistant", "content": assistant_text})

        # Check DONE/submit signal
        stripped = assistant_text.strip().strip('`').strip()
        is_done = (
            stripped in ("DONE", "submit")
            or re.search(r'```\s*(DONE|submit)\s*```', assistant_text)
        )
        if not is_done:
            cmd_pre = re.search(r"```(?:bash|sh)?\n(.*?)```", assistant_text, re.DOTALL)
            if cmd_pre and cmd_pre.group(1).strip().lower() in ("done", "submit"):
                is_done = True

        if is_done:
            diff_out = execute_cmd("git diff")
            if diff_out.strip() and diff_out.strip() != "(no output)":
                patch_text = diff_out
                all_pass = True
                logger.info("  [direct] Agent DONE — patch %d bytes", len(patch_text))
                write_trace({"type": "done", "cycle": cycle + 1, "patch_size": len(patch_text)})
                break
            else:
                messages.append({"role": "user", "content":
                    "No changes detected (git diff is empty). Make a fix with sed -i first."})
                continue

        # Extract command from ```bash block
        cmd_match = re.search(r"```(?:bash|sh)?\n(.*?)```", assistant_text, re.DOTALL)
        if cmd_match:
            cmd = cmd_match.group(1).strip()
        else:
            lines = [l.strip() for l in assistant_text.strip().split("\n")
                     if l.strip() and not l.strip().startswith("#")]
            cmd = lines[-1] if lines else ""

        if cmd.lower() in ("submit", "done"):
            diff_out = execute_cmd("git diff")
            if diff_out.strip() and diff_out.strip() != "(no output)":
                patch_text = diff_out
                all_pass = True
                break
            messages.append({"role": "user", "content": "No changes. Make a fix first."})
            continue

        # Detect prose (not a command)
        is_prose = False
        if cmd:
            prose_words = ["let's", "lets", "now", "next", "we", "i'll", "the", "this"]
            if cmd[0:1].isupper() and " " in cmd[:20]:
                if any(w in cmd.lower().split()[:4] for w in prose_words):
                    is_prose = True

        if not cmd or len(cmd) > 2000 or is_prose:
            messages.append({"role": "user", "content":
                "ERROR: Output EXACTLY one shell command inside a ```bash block."})
            continue

        logger.info("  [direct] CMD: %s", cmd[:120])
        output = execute_cmd(cmd)
        logger.info("  [direct] OUT: %s%s", output[:150].replace('\n', '\\n'),
                     "..." if len(output) > 150 else "")

        # Track compile failures
        if "defects4j compile" in cmd.lower():
            if "FAIL" in output or "BUILD FAILED" in output:
                consecutive_compile_fails += 1
            else:
                consecutive_compile_fails = 0

        # Auto-revert after 3 consecutive compile failures
        if consecutive_compile_fails >= 3:
            logger.warning("  [direct] 3 compile failures — auto-reverting")
            execute_cmd("git checkout -- .")
            messages.append({"role": "user", "content":
                f"Output:\n{output}\n\n⚠ AUTO-REVERT: 3 consecutive compile failures. "
                "All files reverted. Try a different, smaller fix."})
            consecutive_compile_fails = 0
            continue

        messages.append({"role": "user", "content": f"Output:\n{output}"})
        if "Failing tests: 0" in output and "defects4j test" in cmd:
            all_pass = True

        write_trace({"type": "cycle", "cycle": cycle + 1, "cmd": cmd[:300],
                      "output_preview": output[:300], "timestamp": datetime.now().isoformat()})

    if all_pass and not patch_text:
        diff_out = execute_cmd("git diff")
        patch_text = diff_out if diff_out.strip() != "(no output)" else ""

    write_trace({"type": "session_end", "all_pass": all_pass,
                 "patch_produced": bool(patch_text), "cycles": min(cycle + 1, max_cycles),
                 "timestamp": datetime.now().isoformat()})

    log_path = os.path.join(output_dir, f"{project}_{bug_id}_agent.log")
    with open(log_path, "w") as f:
        f.write("\n".join(log_lines))
    return all_pass, patch_text, "\n".join(log_lines[-50:])


# ═══════════════════════════════════════════════════════════════════
#  Patch validation (via Docker web API)
# ═══════════════════════════════════════════════════════════════════

def validate_patch(project: str, bug_id: int, patch_text: str) -> dict:
    result = {"patch_applied": False, "compile_pass": None,
              "trigger_pass": None, "regression_pass": None,
              "num_failures": -1, "output": ""}
    if not patch_text.strip():
        result["output"] = "Empty patch"
        return result

    cdir = container_project_dir(project, bug_id)
    d4j_shell(f"cd {cdir} && git checkout -- . 2>/dev/null; git clean -fd 2>/dev/null; true")

    logger.info("  [VALIDATE] Re-checking out %s-%d ...", project, bug_id)
    rc, _, stderr = checkout(project, bug_id)
    if rc != 0:
        result["output"] = f"Checkout failed: {(stderr or '')[:300]}"
        return result

    patch_norm = patch_text.replace('\r\n', '\n').replace('\r', '\n')
    # CRITICAL: normalize line endings in the fresh checkout BEFORE applying patch
    # The patch was generated against LF-normalized sources; the fresh checkout may have CRLF
    d4j_shell(f"cd {cdir} && find . -name '*.java' -exec sed -i 's/\\r$//' {{}} + 2>/dev/null; true")

    # Apply patch
    applied = False
    try:
        with tempfile.NamedTemporaryFile(mode='wb', suffix='.diff', delete=False) as tmp:
            tmp.write(patch_norm.encode('utf-8'))
            tmp_path = tmp.name
        d4j_upload(tmp_path, "/tmp/d4j_patch.diff")
        os.unlink(tmp_path)
        d4j_shell("sed -i 's/\\r$//' /tmp/d4j_patch.diff 2>/dev/null; true")
        for flags in ["--ignore-whitespace --ignore-cr-at-eol",
                       "--ignore-whitespace",
                       "--ignore-whitespace --3way",
                       "", "--3way"]:
            rc, _, _ = d4j_shell(f"cd {cdir} && git apply {flags} /tmp/d4j_patch.diff")
            if rc == 0:
                applied = True
                break
    except Exception:
        pass

    if not applied:
        patch_b64 = base64.b64encode(patch_norm.encode('utf-8')).decode()
        d4j_shell(f"cd {cdir} && printf '%s' '{patch_b64}' | base64 -d > /tmp/d4j_patch.diff")
        d4j_shell("sed -i 's/\\r$//' /tmp/d4j_patch.diff 2>/dev/null; true")
        for flags in ["--ignore-whitespace", "", "--ignore-whitespace --3way"]:
            rc, _, _ = d4j_shell(f"cd {cdir} && git apply {flags} /tmp/d4j_patch.diff")
            if rc == 0:
                applied = True
                break
        if not applied:
            rc, _, _ = d4j_shell(f"cd {cdir} && patch -p1 --fuzz=3 < /tmp/d4j_patch.diff")
            applied = rc == 0

    if not applied:
        result["output"] = "Patch apply failed"
        d4j_shell(f"cd {cdir} && git checkout -- . 2>/dev/null; true")
        return result
    result["patch_applied"] = True

    ok, output = compile_project(project, bug_id)
    result["compile_pass"] = ok
    if not ok:
        result["output"] = f"Compile failed: {output[:300]}"
        d4j_shell(f"cd {cdir} && git checkout -- . 2>/dev/null; true")
        return result

    ok, _, nfail = run_relevant_tests(project, bug_id)
    result["trigger_pass"] = ok

    ok, output, nfail = run_tests(project, bug_id)
    result["regression_pass"] = ok
    result["num_failures"] = nfail
    result["output"] = output[:500]
    if ok:
        logger.info("  [VALIDATE] ★ All tests pass!")

    d4j_shell(f"cd {cdir} && git checkout -- . 2>/dev/null; true")
    return result


# ═══════════════════════════════════════════════════════════════════
#  Instance runner
# ═══════════════════════════════════════════════════════════════════

def run_instance(instance: dict, output_dir: str, **kwargs) -> dict:
    project = instance["project_id"]
    bug_id = instance["bug_id"]
    instance_id = instance["instance_id"]

    result = new_result(project, bug_id)
    result["warmup_fl_success"] = True
    result["timestamp"] = datetime.now().isoformat()

    model_short = kwargs.get("model_name", "unknown").replace("/", "_").replace(":", "_")
    inst_dir = os.path.join(output_dir, "instances", model_short, instance_id)
    os.makedirs(inst_dir, exist_ok=True)

    # Resume
    existing = _load_existing_result(inst_dir)
    if existing is not None:
        logger.info("RESUME SKIP: %s → %s", instance_id, existing.get("final_status"))
        return existing

    t0 = time.time()
    logger.info("INSTANCE START: %s", instance_id)

    # Checkout
    rc, _, stderr = checkout(project, bug_id)
    if rc != 0:
        result["final_status"] = str(InstanceStatus.AGENT_FAILED)
        result["error_category"] = str(ErrorCategory.INFRA)
        result["error_detail"] = f"Checkout failed: {(stderr or '')[:200]}"
        result["wall_time_s"] = time.time() - t0
        _save_result(inst_dir, result)
        return result

    host_dir = host_project_dir(project, bug_id)

    # If the workspace dir is not writable (e.g., owned by Docker/another user),
    # copy it to a local writable dir so git operations don't fail with index.lock errors.
    if os.path.isdir(host_dir) and not os.access(host_dir, os.W_OK):
        local_copy = os.path.join(inst_dir, f"{project.lower()}_{bug_id}_buggy")
        logger.info("  Workspace %s not writable, copying to %s", host_dir, local_copy)
        import shutil
        import stat
        if os.path.exists(local_copy):
            shutil.rmtree(local_copy)
        shutil.copytree(host_dir, local_copy)
        # Fix permissions: copytree preserves the original (read-only) perms.
        # Make all dirs u+rwx and files u+rw so git can create index.lock, etc.
        for root, dirs, files in os.walk(local_copy):
            for d in dirs:
                dp = os.path.join(root, d)
                os.chmod(dp, os.stat(dp).st_mode | stat.S_IRWXU)
            for fn in files:
                fp = os.path.join(root, fn)
                os.chmod(fp, os.stat(fp).st_mode | stat.S_IRUSR | stat.S_IWUSR)
        host_dir = local_copy

    ps_path = os.path.join(inst_dir, "problem_statement.md")
    with open(ps_path, "w") as f:
        f.write(instance["problem_statement"])

    # Run agent
    result["final_status"] = str(InstanceStatus.AGENT_STARTED)
    use_swe_agent = kwargs.get("use_swe_agent", True)

    if use_swe_agent:
        success, patch_text, log_output = run_swe_agent(
            problem_statement_path=ps_path,
            host_project_dir_path=host_dir,
            output_dir=inst_dir,
            config_path=kwargs.get("config_path", ""),
            model_name=kwargs.get("model_name", ""),
            api_base=kwargs.get("api_base", ""),
            api_key=kwargs.get("api_key", "1"),
            swe_agent_root=kwargs.get("swe_agent_root", ""),
            d4j_url=kwargs.get("d4j_url", "http://localhost:8090"),
            local_workspace=kwargs.get("local_workspace", ""),
            timeout=kwargs.get("agent_timeout", 1800),
            max_cycles=kwargs.get("max_cycles", 150),
        )
    else:
        success, patch_text, log_output = run_d4j_agent_direct(
            problem_statement=instance["problem_statement"],
            project=project, bug_id=bug_id,
            output_dir=inst_dir,
            model_name=kwargs.get("model_name", ""),
            max_cycles=kwargs.get("max_cycles", 30),
            api_key=kwargs.get("api_key", ""),
            api_base=kwargs.get("api_base", ""),
            host_project_dir_path=host_dir,
            local_workspace=kwargs.get("local_workspace", ""),
        )

    with open(os.path.join(inst_dir, "agent_output.log"), "w") as f:
        f.write(log_output or "")

    if "timed out" in (log_output or "").lower():
        result["final_status"] = str(InstanceStatus.AGENT_TIMEOUT)
        result["error_category"] = str(ErrorCategory.AGENT_TIMEOUT)
        result["wall_time_s"] = time.time() - t0
        _save_result(inst_dir, result)
        return result

    if not patch_text:
        result["final_status"] = str(InstanceStatus.NO_PATCH)
        result["error_category"] = str(ErrorCategory.NO_PATCH)
        result["wall_time_s"] = time.time() - t0
        _save_result(inst_dir, result)
        return result

    result["patch_produced"] = True
    result["patch_diff"] = patch_text
    result["final_status"] = str(InstanceStatus.PATCH_PRODUCED)
    with open(os.path.join(inst_dir, "patch.diff"), "w") as f:
        f.write(patch_text)
    logger.info("  Patch: %d bytes", len(patch_text))

    # Validate
    logger.info("  Validating ...")
    val = validate_patch(project, bug_id, patch_text)
    result["compile_pass"] = val["compile_pass"]
    result["trigger_pass"] = val["trigger_pass"]
    result["regression_pass"] = val["regression_pass"]
    result["validation_output"] = val.get("output", "")[:500]
    result["patch_applied"] = val.get("patch_applied", False)

    if not val.get("patch_applied"):
        result["final_status"] = str(InstanceStatus.AGENT_COMPLETED if not success else InstanceStatus.PATCH_PRODUCED)
        result["error_category"] = str(ErrorCategory.INFRA)
        result["error_detail"] = "Patch apply failed during validation"
    elif val["compile_pass"] is False:
        result["final_status"] = str(InstanceStatus.COMPILE_FAIL)
        result["error_category"] = str(ErrorCategory.COMPILE_ERROR)
    elif val["trigger_pass"] is False:
        result["final_status"] = str(InstanceStatus.TRIGGER_FAIL)
        result["error_category"] = str(ErrorCategory.TEST_FAIL)
    elif val["regression_pass"] is False:
        result["final_status"] = str(InstanceStatus.REGRESSION_FAIL)
        result["error_category"] = str(ErrorCategory.REGRESSION)
    elif val["regression_pass"] is True:
        result["final_status"] = str(InstanceStatus.PLAUSIBLE)
        result["error_category"] = str(ErrorCategory.NONE)
        logger.info("  ★ PLAUSIBLE PATCH!")
    else:
        result["final_status"] = str(InstanceStatus.AGENT_COMPLETED)

    result["wall_time_s"] = time.time() - t0
    _save_result(inst_dir, result)
    logger.info("  Status: %s (%.1fs)", result["final_status"], result["wall_time_s"])
    return result


# ═══════════════════════════════════════════════════════════════════
#  Batch runner
# ═══════════════════════════════════════════════════════════════════

# ═══════════════════════════════════════════════════════════════════
#  Batch runner (serial or parallel)
# ═══════════════════════════════════════════════════════════════════

# Lock for thread-safe incremental result saving
_results_lock = threading.Lock()


def run_batch(instances, output_dir, **kwargs) -> List[dict]:
    max_inst = kwargs.pop("max_instances", 0)
    parallel = kwargs.pop("parallel", 1)
    model_name = kwargs.get("model_name", "unknown")
    model_short = model_name.replace("/", "_").replace(":", "_")
    if max_inst > 0:
        instances = instances[:max_inst]
    os.makedirs(output_dir, exist_ok=True)

    total = len(instances)
    logger.info("=" * 70)
    logger.info("BATCH: %d instances, model=%s, max_cycles=%s, parallel=%d",
                total, model_name, kwargs.get("max_cycles", "?"), parallel)
    logger.info("=" * 70)

    results_file = os.path.join(output_dir, f"{model_short}_all_results.json")
    all_results = [None] * total  # pre-allocate to preserve order

    def _run_one(idx_inst):
        idx, inst = idx_inst
        iid = inst["instance_id"]
        logger.info("\n[%d/%d] %s (parallel=%d)", idx + 1, total, iid, parallel)
        try:
            r = run_instance(inst, output_dir, **kwargs)
        except Exception as e:
            logger.error("Instance %s crashed: %s", iid, e, exc_info=True)
            r = new_result(inst["project_id"], inst["bug_id"])
            r["final_status"] = str(InstanceStatus.AGENT_FAILED)
            r["error_category"] = str(ErrorCategory.AGENT_CRASH)
            r["error_detail"] = str(e)

        all_results[idx] = r

        # Thread-safe incremental save (only completed results)
        with _results_lock:
            completed = [x for x in all_results if x is not None]
            with open(results_file, "w") as f:
                json.dump(completed, f, indent=2)
            done = len(completed)
            plausible = sum(1 for x in completed if x.get("final_status") == "plausible")
            patches = sum(1 for x in completed if x.get("patch_produced"))
            logger.info("  ── Progress: %d/%d done, %d patches, %d plausible ──",
                        done, total, patches, plausible)
        return r

    if parallel <= 1:
        # Serial execution
        for idx, inst in enumerate(instances):
            _run_one((idx, inst))
    else:
        # Parallel execution: different bug IDs run concurrently.
        # Validation backend is serial per bug, but parallel across bugs,
        # which is fine since each instance has its own bug checkout.
        logger.info("Starting ThreadPoolExecutor with %d workers ...", parallel)
        with ThreadPoolExecutor(max_workers=parallel) as pool:
            futures = {
                pool.submit(_run_one, (idx, inst)): idx
                for idx, inst in enumerate(instances)
            }
            for future in as_completed(futures):
                idx = futures[future]
                try:
                    future.result()
                except Exception as e:
                    logger.error("Worker %d failed: %s", idx, e, exc_info=True)

    return [x for x in all_results if x is not None]


# ═══════════════════════════════════════════════════════════════════
#  Main CLI
# ═══════════════════════════════════════════════════════════════════

def main():
    ap = argparse.ArgumentParser(description="SWE-agent + Defects4J APR Pipeline")
    ap.add_argument("--bugs", default="")
    ap.add_argument("--bug-list", default="")
    ap.add_argument("--instances", default="", help="Pre-built instances JSON")
    ap.add_argument("--max-instances", type=int, default=0)
    ap.add_argument("--d4j-url", default=os.environ.get("DEFECTS4J_URL", "http://127.0.0.1:8090"))
    ap.add_argument("--workspace", default=os.environ.get("D4J_LOCAL_WORKSPACE", "./d4j-workspace"))
    ap.add_argument("--data-dir", default="./data")
    ap.add_argument("--fl-csv", default="")
    ap.add_argument("--fl-json", default="")
    ap.add_argument("--model", default=os.environ.get("MODEL", "openai/Qwen3.5-397B-A17B-FP8"))
    ap.add_argument("--api-key", default=os.environ.get("OPENAI_API_KEY", "1"))
    ap.add_argument("--api-base", default=os.environ.get("OPENAI_BASE_URL", ""))
    ap.add_argument("--config", default="config/d4j_repair_qwen.yaml")
    ap.add_argument("--swe-agent-root", default="")
    ap.add_argument("--max-cycles", type=int, default=150,
                     help="Max SWE-agent steps (maps to per_instance_call_limit)")
    ap.add_argument("--agent-timeout", type=int, default=1800,
                     help="Subprocess timeout per instance (seconds)")
    ap.add_argument("--parallel", "-j", type=int, default=1,
                     help="Number of parallel instances (different bug IDs run concurrently)")
    ap.add_argument("--no-swe-agent", action="store_true",
                     help="Use direct ReAct agent loop instead of SWE-agent subprocess")
    ap.add_argument("--skip-warmup", action="store_true")
    ap.add_argument("--warmup-dir", default="./warmup_out")
    ap.add_argument("--output-dir", default="./d4j_results")
    args = ap.parse_args()

    set_url(args.d4j_url)
    set_host_workspace(args.workspace)

    if not health_check():
        print(f"ERROR: Cannot reach defects4j webapp at {args.d4j_url}")
        sys.exit(1)
    print(f"✓ Defects4J webapp OK at {args.d4j_url}")

    swe_root = args.swe_agent_root or find_swe_agent_root()
    use_swe_agent = not args.no_swe_agent
    if use_swe_agent:
        if swe_root:
            print(f"✓ SWE-agent at {swe_root}")
        else:
            print("ERROR: SWE-agent not found. Set --swe-agent-root or use --no-swe-agent.")
            sys.exit(1)
        ensure_local_setup(swe_root, os.path.dirname(os.path.abspath(__file__)))
    else:
        print("⚡ Direct ReAct agent mode (--no-swe-agent)")
        swe_root = ""

    # Load instances
    instances = []
    if args.instances:
        args.skip_warmup = True
    if args.skip_warmup and args.instances:
        with open(args.instances) as f:
            instances = json.load(f)
        print(f"Loaded {len(instances)} instances from {args.instances}")
    else:
        bugs = []
        if args.bugs:
            bugs = parse_bug_spec(args.bugs)
        elif args.bug_list:
            bugs = load_bug_list(args.bug_list)
        else:
            print("ERROR: Specify --bugs, --bug-list, or --instances")
            sys.exit(1)

        if args.warmup_dir == "./warmup_out":
            scope = _warmup_scope(args.bugs, args.bug_list)
            eff_warmup = os.path.join("./warmup_out", scope)
        else:
            eff_warmup = args.warmup_dir

        cached = _load_cached_instances(eff_warmup, bugs)
        if cached:
            instances = cached
            print(f"✓ Warmup cached: {len(instances)} instances from {eff_warmup}")
        else:
            print(f"\nWarmup {len(bugs)} bugs → {eff_warmup} ...")
            warmup_batch(bugs, data_dir=args.data_dir, fl_csv=args.fl_csv,
                         fl_json=args.fl_json, output_dir=eff_warmup,
                         local_workspace=args.workspace)
            with open(os.path.join(eff_warmup, "instances.json")) as f:
                instances = json.load(f)

    if not instances:
        print("ERROR: No instances")
        sys.exit(1)

    use_direct = not use_swe_agent
    run_name = build_run_dir_name(args.model, args.max_cycles,
                                   use_direct=use_direct, bug_file=args.bug_list)
    if args.output_dir == "./d4j_results":
        eff_output = os.path.join(args.output_dir, run_name)
    else:
        eff_output = args.output_dir
    os.makedirs(eff_output, exist_ok=True)

    _save_run_args(eff_output, {
        "model": args.model, "max_cycles": args.max_cycles,
        "agent_timeout": args.agent_timeout, "parallel": args.parallel,
        "use_direct": use_direct, "bug_list": args.bug_list,
        "bugs": args.bugs, "max_instances": args.max_instances,
        "d4j_url": args.d4j_url, "workspace": args.workspace,
        "config": args.config, "run_dir_name": run_name,
        "timestamp": datetime.now().isoformat(),
    })

    mode_str = "direct" if use_direct else "sweagent"
    print(f"\nOutput: {eff_output}")
    print(f"Running {len(instances)} instances (mode={mode_str}, max_cycles={args.max_cycles}, parallel={args.parallel}) ...\n")

    results = run_batch(
        instances, eff_output,
        config_path=args.config, model_name=args.model,
        swe_agent_root=swe_root, local_workspace=args.workspace,
        d4j_url=args.d4j_url, agent_timeout=args.agent_timeout,
        max_instances=args.max_instances,
        api_key=args.api_key, api_base=args.api_base,
        max_cycles=args.max_cycles,
        parallel=args.parallel,
        use_swe_agent=use_swe_agent,
    )

    print_summary(results)
    ms = args.model.replace("/", "_").replace(":", "_")
    final = os.path.join(eff_output, f"{ms}_final_results.json")
    with open(final, "w") as f:
        json.dump(results, f, indent=2)
    print(f"\nResults: {final}")
    summary = summarize_results(results)
    sp = os.path.join(eff_output, f"{ms}_summary.json")
    with open(sp, "w") as f:
        json.dump(summary, f, indent=2)
    print(f"Summary: {sp}")


if __name__ == "__main__":
    main()
