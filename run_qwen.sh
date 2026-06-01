#!/bin/bash
# =============================================================================
# run_qwen.sh — Setup + run SWE-agent for Defects4J repair with local Qwen
# =============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"

# ── Step 1: One-time local deployment patches ────────────────────────────
echo "=== Patching for local deployment ==="
cd "$SCRIPT_DIR"
bash setup_local.sh

# ── Step 2: Run SWE-agent ────────────────────────────────────────────────
echo ""
echo "=== Running SWE-agent ==="
python -m sweagent run \
  --config "$SCRIPT_DIR/config/d4j_repair_qwen.yaml" \
    --agent.model.name openai/Qwen/Qwen3.5-397B-A17B-FP8  \
        --agent.model.api_base=https://api.ai2wj.com/v1/ \
  --problem_statement.type text_file \
  --problem_statement.path "$SCRIPT_DIR/warmup_out/warmup_Chart_22/problem_statements/Chart_22.md" \
  --output_dir /tmp/swe_test \
  --env.repo.type preexisting \
  --env.repo.repo_name home/taicen/wangjian/defects4c_dirs/defects4j_docker_web2/d4j-workspace/chart_22_buggy \
  --env.repo.base_commit HEAD \
  --env.repo.reset False

