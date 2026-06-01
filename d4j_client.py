"""
d4j_client.py — HTTP client for defects4j Docker web service.

All defects4j operations run inside the Docker container via webapp.py.
Source files are visible on the HOST through the Docker volume mount:
  Docker /workspace ↔ host WORKSPACE (default: ./d4j-workspace)
"""

import logging
import os
import re
import requests
from typing import Tuple, Optional

logger = logging.getLogger("swe_agent_d4j")

D4J_URL = "http://127.0.0.1:8090"
CONTAINER_WORKSPACE = "/workspace"
HOST_WORKSPACE = "./d4j-workspace"       # set via set_host_workspace()
REQUEST_TIMEOUT = 1800


def set_url(url: str):
    global D4J_URL
    D4J_URL = url.rstrip("/")


def set_container_workspace(ws: str):
    global CONTAINER_WORKSPACE
    CONTAINER_WORKSPACE = ws


def set_host_workspace(ws: str):
    global HOST_WORKSPACE
    HOST_WORKSPACE = os.path.abspath(ws)


# ── Path translation helpers ──

def host_to_container(host_path: str) -> str:
    """Convert a HOST path to the equivalent CONTAINER path."""
    abs_host = os.path.abspath(host_path)
    abs_ws = os.path.abspath(HOST_WORKSPACE)
    if abs_host.startswith(abs_ws):
        return CONTAINER_WORKSPACE + abs_host[len(abs_ws):]
    return host_path

def container_to_host(container_path: str) -> str:
    """Convert a CONTAINER path to the equivalent HOST path."""
    if container_path.startswith(CONTAINER_WORKSPACE):
        return os.path.join(HOST_WORKSPACE, container_path[len(CONTAINER_WORKSPACE):].lstrip("/"))
    return container_path

def host_project_dir(project: str, bug_id: int) -> str:
    """Return the HOST path for a checked-out project."""
    return os.path.abspath(
        os.path.join(HOST_WORKSPACE, f"{project.lower()}_{bug_id}_buggy")
    )

def container_project_dir(project: str, bug_id: int) -> str:
    """Return the CONTAINER path for a checked-out project."""
    return f"{CONTAINER_WORKSPACE}/{project.lower()}_{bug_id}_buggy"


# ── Core HTTP wrappers ──

def health_check() -> bool:
    try:
        resp = requests.get(f"{D4J_URL}/health", timeout=5)
        return resp.status_code == 200
    except Exception:
        return False


def d4j_exec(args: list, cwd: Optional[str] = None) -> Tuple[int, str, str]:
    """Run a defects4j subcommand inside Docker."""
    cwd = cwd or CONTAINER_WORKSPACE
    payload = {"args": args, "cwd": cwd}
    logger.debug("d4j_exec: defects4j %s", " ".join(str(a) for a in args))
    try:
        resp = requests.post(f"{D4J_URL}/api/exec", json=payload, timeout=REQUEST_TIMEOUT)
        data = resp.json()
        return data.get("returncode", 1), data.get("stdout", ""), data.get("stderr", "")
    except Exception as e:
        logger.error("d4j_exec failed: %s", e)
        return 1, "", str(e)


def d4j_shell(cmd: str, cwd: Optional[str] = None) -> Tuple[int, str, str]:
    """Run a shell command inside Docker."""
    cwd = cwd or CONTAINER_WORKSPACE
    payload = {"cmd": cmd, "cwd": cwd}
    logger.debug("d4j_shell: %s", cmd[:200])
    try:
        resp = requests.post(f"{D4J_URL}/api/exec-shell", json=payload, timeout=REQUEST_TIMEOUT)
        data = resp.json()
        return data.get("returncode", 1), data.get("stdout", ""), data.get("stderr", "")
    except Exception as e:
        logger.error("d4j_shell failed: %s", e)
        return 1, "", str(e)


def d4j_upload(local_path: str, container_path: str) -> dict:
    try:
        with open(local_path, "rb") as f:
            resp = requests.post(
                f"{D4J_URL}/api/upload",
                data={"path": container_path}, files={"file": f}, timeout=60)
        return resp.json()
    except Exception as e:
        logger.error("d4j_upload failed: %s", e)
        return {"error": str(e)}


def d4j_download(container_path: str, local_path: str) -> bool:
    try:
        resp = requests.get(
            f"{D4J_URL}/api/download", params={"path": container_path}, timeout=60)
        if resp.status_code == 200:
            with open(local_path, "wb") as f:
                f.write(resp.content)
            return True
        return False
    except Exception as e:
        logger.error("d4j_download failed: %s", e)
        return False


# ── Convenience wrappers ──

def checkout(project: str, bug_id: int, work_dir: Optional[str] = None) -> Tuple[int, str, str]:
    """Checkout a buggy version via Docker API. Cleans up stale dirs first."""
    if work_dir is None:
        work_dir = container_project_dir(project, bug_id)

    # Clean up stale checkout dir inside the container via Docker shell API.
    # Try multiple cleanup approaches in case of permission issues.
    cleanup_rc, cleanup_out, cleanup_err = d4j_shell(
        f"rm -rf {work_dir} 2>&1 || "
        f"(chmod -R 777 {work_dir} 2>/dev/null && rm -rf {work_dir} 2>&1) || "
        f"true"
    )
    # Verify cleanup worked
    verify_rc, verify_out, _ = d4j_shell(f"test -d {work_dir} && echo EXISTS || echo CLEAN")
    if "EXISTS" in (verify_out or ""):
        logger.warning("  checkout: stale dir %s still exists after cleanup (cleanup_rc=%d, out=%s)",
                       work_dir, cleanup_rc, (cleanup_out or "")[:100] + (cleanup_err or "")[:100])
        # Last resort: try removing contents instead of dir itself
        d4j_shell(f"rm -rf {work_dir}/* {work_dir}/.* 2>/dev/null; rmdir {work_dir} 2>/dev/null; true")
        # Nuclear option: use docker exec as root to clean cross-user ownership files
        verify_rc2, verify_out2, _ = d4j_shell(f"test -d {work_dir} && echo EXISTS || echo CLEAN")
        if "EXISTS" in (verify_out2 or ""):
            import subprocess as _sp
            try:
                _sp.run(["docker", "exec", "-u", "root", "defects4j1",
                         "rm", "-rf", work_dir],
                        timeout=30, capture_output=True)
                logger.info("  checkout: cleaned stale dir via docker exec root")
            except Exception as e:
                logger.warning("  checkout: docker exec root cleanup failed: %s", e)

    rc, stdout, stderr = d4j_exec(["checkout", "-p", project, "-v", f"{bug_id}b", "-w", work_dir])
    if rc != 0:
        logger.error("  checkout FAILED rc=%d", rc)
        logger.error("  stdout: %s", (stdout or "")[:500])
        logger.error("  stderr: %s", (stderr or "")[:800])
        # Check if it's a stale directory problem
        if "already exists" in (stderr or "") or "FAIL" in (stderr or ""):
            logger.error("  HINT: the target dir may still exist. Check Docker container logs.")
            logger.error("  Try manually: curl -X POST %s/api/exec-shell -H 'Content-Type: application/json' -d '{\"cmd\": \"ls -la %s\"}'",
                         D4J_URL, work_dir)
    else:
        # Verify checkout produced files
        ls_rc, ls_out, _ = d4j_shell(f"find {work_dir} -name '*.java' | head -5")
        java_preview = (ls_out or "").strip()
        if java_preview:
            logger.info("  checkout OK: %s", java_preview.split('\n')[0])
        else:
            logger.warning("  checkout returned rc=0 but no .java files found in %s", work_dir)
    return rc, stdout, stderr


def compile_project(project: str, bug_id: int) -> Tuple[bool, str]:
    """Compile. Returns (success, output)."""
    cdir = container_project_dir(project, bug_id)
    rc, stdout, stderr = d4j_shell(f"cd {cdir} && defects4j compile")
    combined = stdout + stderr
    ok = rc == 0 and "BUILD FAILED" not in combined
    return ok, combined


def run_tests(project: str, bug_id: int) -> Tuple[bool, str, int]:
    """Run full test suite. Returns (success, output, num_failures)."""
    cdir = container_project_dir(project, bug_id)
    rc, stdout, stderr = d4j_shell(f"cd {cdir} && defects4j test")
    combined = stdout + stderr
    if "BUILD FAILED" in combined:
        return False, combined, -1
    m = re.search(r"Failing tests:\s*(\d+)", stdout)
    num_fail = int(m.group(1)) if m else -1
    return num_fail == 0, combined, num_fail


def run_relevant_tests(project: str, bug_id: int) -> Tuple[bool, str, int]:
    """Run only relevant tests. Returns (success, output, num_failures)."""
    cdir = container_project_dir(project, bug_id)
    rc, stdout, stderr = d4j_shell(f"cd {cdir} && defects4j test -r")
    combined = stdout + stderr
    if "BUILD FAILED" in combined:
        return False, combined, -1
    m = re.search(r"Failing tests:\s*(\d+)", stdout)
    num_fail = int(m.group(1)) if m else -1
    return num_fail == 0, combined, num_fail


def get_bug_info(project: str, bug_id: int) -> str:
    """Get defects4j info for a bug. Returns raw text."""
    rc, stdout, stderr = d4j_exec(["info", "-p", project, "-b", str(bug_id)])
    return stdout if rc == 0 else f"Error: {stderr}"


def get_trigger_tests(project: str, bug_id: int) -> list:
    """Get the list of trigger tests for a bug.
    First tries `defects4j export -p tests.trigger`, falls back to parsing info."""
    cdir = container_project_dir(project, bug_id)

    # Method 1: export trigger tests
    rc, stdout, stderr = d4j_shell(
        f"cd {cdir} && defects4j export -p tests.trigger"
    )
    if rc == 0 and stdout.strip():
        return [t.strip() for t in stdout.strip().splitlines() if t.strip()]

    # Method 2: parse from failing_tests file
    rc2, stdout2, stderr2 = d4j_shell(f"cat {cdir}/failing_tests 2>/dev/null || true")
    if stdout2.strip():
        tests = []
        for line in stdout2.splitlines():
            line = line.strip()
            if line.startswith("--- "):
                tests.append(line[4:].strip())
        if tests:
            return tests

    return []
