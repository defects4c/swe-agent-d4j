#!/usr/bin/env bash
# =============================================================================
# setup_local.sh
#
# One-shot setup for running SWE-agent with deployment.type: local
# as a non-root user.
#
# What it patches:
#   1. swerex local.py  — adds dirs_exist_ok=True to shutil.copytree
#   2. SWE-agent tools.py — /root/ → _LOCAL_ROOT (reads SWE_AGENT_LOCAL_ROOT env)
#  2b. SWE-agent agents.py — marker-based submission extraction
#   3. Tool bundles — installs per-instance scripts (env-var based, no hardcoded paths)
#
# At runtime, run_d4j.py sets SWE_AGENT_LOCAL_ROOT per-instance so that
# tools, state.json, model.patch, .swe-agent-env ALL land inside
# d4j_results/.../BugId/.swe_env/ — nothing touches $HOME.
#
# Usage:
#   cd /path/to/sweagent_selfcontainedqwen
#   bash setup_local.sh
# =============================================================================
set -euo pipefail

# ── Paths (edit these if yours differ) ──
SWE_AGENT_ROOT="/data/wangjian/wj_code/defects4c_dirs/agent_apr/swe-agent_official"
SWEREX_LOCAL_PY="$(python3 -c 'import swerex.runtime.local; print(swerex.runtime.local.__file__)')"
SWE_TOOLS_PY="${SWE_AGENT_ROOT}/sweagent/tools/tools.py"
SWE_AGENTS_PY="${SWE_AGENT_ROOT}/sweagent/agent/agents.py"
CONFIG_DIR="$(pwd)"
# ────────────────────────────────────────

echo "=== setup_local.sh ==="
echo "SWE-agent root : $SWE_AGENT_ROOT"
echo "swerex local.py: $SWEREX_LOCAL_PY"
echo "tools.py       : $SWE_TOOLS_PY"
echo "agents.py      : $SWE_AGENTS_PY"
echo

# ── 1. Patch swerex: copytree dirs_exist_ok ─────────────────────────────
echo "--- [1] Patching swerex local.py ---"
if grep -q 'dirs_exist_ok=True' "$SWEREX_LOCAL_PY"; then
    echo "  Already patched. Skipping."
else
    sed -i 's|shutil\.copytree(request\.source_path, request\.target_path)|shutil.copytree(request.source_path, request.target_path, dirs_exist_ok=True)|g' "$SWEREX_LOCAL_PY"
    if grep -q 'dirs_exist_ok=True' "$SWEREX_LOCAL_PY"; then
        echo "  Patched OK."
    else
        echo "  WARNING: sed did not match. Patch manually:" >&2
    fi
fi

# ── 2. Patch SWE-agent tools.py: /root/ → _LOCAL_ROOT (env-var) ─────────
echo "--- [2] Patching SWE-agent tools.py ---"
python3 "${CONFIG_DIR}/patch_tools_py.py" "$SWE_TOOLS_PY"

# ── 2b. Patch SWE-agent agents.py ───────────────────────────────────────
echo "--- [2b] Patching SWE-agent agents.py ---"
AGENTS_PY_PATCHED="${CONFIG_DIR}/agents.py"
if [ -f "$AGENTS_PY_PATCHED" ]; then
    if grep -q '_extract_submission_from_markers' "$SWE_AGENTS_PY" 2>/dev/null; then
        echo "  agents.py already patched. Skipping."
    else
        cp "$SWE_AGENTS_PY" "${SWE_AGENTS_PY}.bak"
        cp "$AGENTS_PY_PATCHED" "$SWE_AGENTS_PY"
        echo "  Installed patched agents.py (backup: ${SWE_AGENTS_PY}.bak)"
    fi
else
    echo "  No patched agents.py found — skipping."
fi

# ── 3. Copy + install tool bundles ───────────────────────────────────────
echo "--- [3] Setting up tool bundles ---"
DEST="${CONFIG_DIR}/tools_local"
mkdir -p "$DEST"

# Copy fresh bundles from SWE-agent source
for bundle in registry edit_anthropic submit diff_state; do
    src="$SWE_AGENT_ROOT/tools/$bundle"
    if [ ! -d "$src" ]; then
        echo "  WARN: $src not found, skipping"
        continue
    fi
    rm -rf "$DEST/$bundle"
    cp -r "$src" "$DEST/$bundle"
    echo "  Copied: $bundle"
done

# Install per-instance scripts (these use env vars, no hardcoded paths)
echo "  Installing per-instance scripts..."

MISSING=0
for pair in \
    "_state_anthropic:$DEST/edit_anthropic/bin/_state_anthropic" \
    "_state_diff_state:$DEST/diff_state/bin/_state_diff_state" \
    "registry.py:$DEST/registry/lib/registry.py" \
    "submit:$DEST/submit/bin/submit"; do

    src_name="${pair%%:*}"
    dst_path="${pair#*:}"
    src_path="${CONFIG_DIR}/${src_name}"

    if [ -f "$src_path" ]; then
        cp "$src_path" "$dst_path"
        chmod +x "$dst_path"
        echo "    ✓ $src_name"
    else
        echo "    ✗ MISSING: $src_name" >&2
        MISSING=1
    fi
done

if [ "$MISSING" -eq 1 ]; then
    echo
    echo "  ERROR: Some required files are missing from $CONFIG_DIR." >&2
    echo "  Required: _state_anthropic, _state_diff_state, registry.py, submit" >&2
    echo "  These are needed for per-instance state isolation (parallel-safe)." >&2
    exit 1
fi

echo
echo "=== Setup complete ==="
echo
echo "At runtime, run_d4j.py sets SWE_AGENT_LOCAL_ROOT per-instance."
echo "All state (tools/, state.json, model.patch) goes to:"
echo "  d4j_results/.../BugId/.swe_env/"
echo "Nothing touches \$HOME. Parallel execution is safe."
