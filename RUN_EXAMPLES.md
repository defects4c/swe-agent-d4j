# How to Run — sweagent_selfcontainedqwen (Fixed)

## Prerequisites

1. Docker container running defects4j webapp (from `defects4j_docker_web2/`)
2. SWE-agent installed: `pip install sweagent`
3. Python env with: `pip install pyyaml requests openai`

## Quick Test: Chart_1

### Option A: Via run_d4j.py (recommended — handles everything)

```bash
cd /home/taicen/wangjian/defects4c_dirs/agent_apr/sweagent_selfcontainedqwen

# Single bug
python run_d4j.py \
    --bugs Chart:1 \
    --d4j-url http://127.0.0.1:8090 \
    --workspace /home/taicen/wangjian/defects4c_dirs/defects4j_docker_web2/d4j-workspace \
    --model openai/Qwen/Qwen3.5-397B-A17B-FP8 \
    --api-base https://api.ai2wj.com/v1/ \
    --api-key 1 \
    --max-cycles 30 \
    --agent-timeout 600
```

### Option B: Via Makefile

```bash
cd /home/taicen/wangjian/defects4c_dirs/agent_apr/sweagent_selfcontainedqwen

make run-single BUG=Chart:1 MAX_CYCLES=30
```

### Option C: Direct sweagent CLI (what run_d4j.py calls internally)

**Step 1**: Warmup (checkout + generate problem statement)
```bash
python warmup.py \
    --bugs Chart:1 \
    --d4j-url http://127.0.0.1:8090 \
    --workspace /home/taicen/wangjian/defects4c_dirs/defects4j_docker_web2/d4j-workspace \
    --output-dir ./warmup_out/warmup_Chart_1
```

**Step 2**: Generate per-instance config
```bash
python generate_instance_config.py \
    --template config/d4j_repair_qwen.yaml \
    --output /tmp/d4j_config_chart1.yaml \
    --tools-local-dir $(pwd)/tools_local \
    --defects4j-script-dir /home/taicen/wangjian/defects4c_dirs/defects4j_docker_web2 \
    --d4j-url http://127.0.0.1:8090 \
    --workspace /home/taicen/wangjian/defects4c_dirs/defects4j_docker_web2/d4j-workspace
```

**Step 3**: Run SWE-agent
```bash
# Set per-instance env file (important for parallel runs)
export SWE_AGENT_ENV_FILE=/tmp/swe_env_chart1/.swe-agent-env
mkdir -p /tmp/swe_env_chart1

/home/taicen/wangjian/defects4c_dirs/env_defects4j/bin/python \
    -m sweagent run \
    --config /tmp/d4j_config_chart1.yaml \
    --problem_statement.type text_file \
    --problem_statement.path ./warmup_out/warmup_Chart_1/problem_statements/Chart_1.md \
    --output_dir ./d4j_results/Chart_1_test \
    --agent.model.name openai/Qwen/Qwen3.5-397B-A17B-FP8 \
    --agent.model.api_base=https://api.ai2wj.com/v1/ \
    --agent.model.api_key=1 \
    --agent.model.per_instance_call_limit=30 \
    --env.repo.type preexisting \
    --env.repo.repo_name home/taicen/wangjian/defects4c_dirs/defects4j_docker_web2/d4j-workspace/chart_1_buggy \
    --env.repo.base_commit HEAD \
    --env.repo.reset False \
    2>&1 | tee run_chart1.log
```

## Batch Run (multiple bugs, parallel)

```bash
# 4 parallel instances
python run_d4j.py \
    --bug-list bugs_114.txt \
    --d4j-url http://127.0.0.1:8090 \
    --workspace /home/taicen/wangjian/defects4c_dirs/defects4j_docker_web2/d4j-workspace \
    --model openai/Qwen/Qwen3.5-397B-A17B-FP8 \
    --api-base https://api.ai2wj.com/v1/ \
    --api-key 1 \
    --max-cycles 30 \
    --parallel 4

# Or via Makefile
make run-batch BUGFILE=bugs_114.txt PARALLEL=4 MAX_CYCLES=30
```

## Verify the Fix Works

After a run completes, check:

```bash
# 1. Check the patch is source-only
cat d4j_results/.../instances/.../Chart_1/patch.diff
# Should ONLY contain changes to .java files under source/
# Should NOT contain build/, build-tests/, .class, .swe_state/, font files

# 2. Check the result
cat d4j_results/.../instances/.../Chart_1/result.json | python3 -m json.tool
# Look for: "final_status": "plausible"

# 3. Check git diff --stat in the patch
grep "^diff --git" d4j_results/.../instances/.../Chart_1/patch.diff
# Should show only 1-2 files, all .java
```

## What Changed (summary)

| Problem | Fix |
|---------|-----|
| Patch includes build artifacts (.class, fonts, .swe_state) | submit/diff_state now use git pathspec to only capture *.java changes |
| Parallel runs corrupt shared state | Per-instance SWE_AGENT_ENV_FILE under output dir |
| Hardcoded /home/taicen paths | Relative config + per-instance resolution |
| defects4j not on PATH | Auto-discovered from workspace path |

See `CHANGES.md` for full details.
