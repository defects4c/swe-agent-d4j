#!/usr/bin/env python3
"""
patch_tools_py.py — Patch SWE-agent tools.py for local (non-root) deployment.

Replaces all hardcoded /root/ paths with _LOCAL_ROOT, which reads from
the SWE_AGENT_LOCAL_ROOT environment variable (falling back to $HOME).

This allows run_d4j.py to set SWE_AGENT_LOCAL_ROOT per-instance so that
tools, state.json, and .swe-agent-env all land inside the instance output
directory — no shared $HOME state, fully parallel-safe.
"""
import re
import sys
import shutil
from pathlib import Path


def patch(filepath: str) -> None:
    p = Path(filepath)
    code = p.read_text()

    # Check if already patched
    if "SWE_AGENT_LOCAL_ROOT" in code:
        print(f"  {filepath}: already patched with env-var version, skipping.")
        return

    # Check if patched with old static version — upgrade it
    if "_LOCAL_ROOT" in code and "SWE_AGENT_LOCAL_ROOT" not in code:
        print(f"  {filepath}: upgrading old static _LOCAL_ROOT to env-var version...")
        # Replace the old static definition with the new dynamic one
        code = code.replace(
            "import pathlib\n_LOCAL_ROOT = str(pathlib.Path.home())\n",
            "import os as _os\nimport pathlib as _pathlib\n"
            "_LOCAL_ROOT = _os.environ.get('SWE_AGENT_LOCAL_ROOT', str(_pathlib.Path.home()))\n",
        )
        p.write_text(code)
        print(f"  Upgraded: {filepath}")
        return

    # Backup
    backup = str(p) + ".bak"
    shutil.copy2(p, backup)
    print(f"  Backup: {backup}")

    # 1. Add _LOCAL_ROOT after the last "from sweagent..." import line
    #    Uses SWE_AGENT_LOCAL_ROOT env var so run_d4j.py can set it per-instance.
    #    Falls back to $HOME for backward compatibility.
    local_root_code = (
        "\n\nimport os as _os\nimport pathlib as _pathlib\n"
        "_LOCAL_ROOT = _os.environ.get('SWE_AGENT_LOCAL_ROOT', str(_pathlib.Path.home()))\n"
    )
    import_marker = "from sweagent.utils.log import get_logger"
    if import_marker in code:
        code = code.replace(
            import_marker,
            import_marker + local_root_code,
        )
    else:
        # Fallback: insert near top
        code = local_root_code.lstrip() + '\n' + code

    # 2. Replace exact patterns (order matters — do specific ones first)

    # env.write_file("/root/.swe-agent-env", ...)
    code = code.replace(
        '"/root/.swe-agent-env"',
        'f"{_LOCAL_ROOT}/.swe-agent-env"',
    )

    # env.write_file("/root/state.json", "{}")
    # env.read_file("/root/state.json")
    code = code.replace(
        '"/root/state.json"',
        'f"{_LOCAL_ROOT}/state.json"',
    )

    # f"/root/tools/{bundle.path.name}" → f"{_LOCAL_ROOT}/tools/{bundle.path.name}"
    code = code.replace(
        'f"/root/tools/',
        'f"{_LOCAL_ROOT}/tools/',
    )

    # Shell commands inside f-strings that still have literal /root/tools/
    # e.g. f"export PATH=/root/tools/{bundle..." → f"export PATH={_LOCAL_ROOT}/tools/{bundle..."
    # e.g. f"chmod +x /root/tools/{bundle..." → f"chmod +x {_LOCAL_ROOT}/tools/{bundle..."
    # e.g. f"cd /root/tools/{bundle..." → f"cd {_LOCAL_ROOT}/tools/{bundle..."
    # These are the remaining /root/ inside f"..." strings after the above replacement
    # Pattern: within an f-string, /root/tools/ needs to become {_LOCAL_ROOT}/tools/
    code = code.replace('/root/tools/', '{_LOCAL_ROOT}/tools/')

    # Verify no /root/ paths remain
    remaining = [
        (i + 1, line.rstrip())
        for i, line in enumerate(code.split('\n'))
        if '/root/' in line and '_LOCAL_ROOT' not in line and '#' not in line.split('/root/')[0]
    ]
    if remaining:
        print(f"  WARNING: {len(remaining)} /root/ reference(s) may still remain:")
        for lineno, line in remaining[:5]:
            print(f"    L{lineno}: {line}")

    p.write_text(code)
    print(f"  Patched: {filepath}")

    # Show result
    print("  Key replacements:")
    for lineno, line in enumerate(code.split('\n'), 1):
        if '_LOCAL_ROOT' in line and '/root' not in line:
            print(f"    L{lineno}: {line.strip()}")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print(f"Usage: {sys.argv[0]} /path/to/sweagent/tools/tools.py")
        sys.exit(1)
    patch(sys.argv[1])

