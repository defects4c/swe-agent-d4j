# SWE-agent for Defects4J APR

Integrates [SWE-agent](https://github.com/SWE-agent/SWE-agent) with the [Defects4J](https://github.com/rjust/defects4j) benchmark for Automated Program Repair (APR).

## Architecture

```
┌─────────────────────────────────────────────────────────────────┐
│                        Pipeline                                  │
│                                                                  │
│  ┌──────────┐    ┌──────────────┐    ┌──────────┐              │
│  │ Warm-up  │───→│  SWE-agent   │───→│ Validate │───→ Summary  │
│  │ FL+PS    │    │  Agent Loop  │    │ Compile  │              │
│  └──────────┘    └──────┬───────┘    │ Test     │              │
│                         │            └──────────┘              │
│                    ┌────▼────┐                                  │
│                    │  LLM    │   (Claude / GPT / etc.)         │
│                    └─────────┘                                  │
│                                                                  │
│  ────────── Docker volume mount ──────────                      │
│                                                                  │
│  ┌──────────────────────────────────────────────────────────┐  │
│  │  Defects4J Docker Container (webapp.py on :8080)          │  │
│  │  ┌──────────┐ ┌──────────┐ ┌──────────────────────────┐  │  │
│  │  │ checkout │ │ compile  │ │ test (trigger+regression)│  │  │
│  │  └──────────┘ └──────────┘ └──────────────────────────┘  │  │
│  └──────────────────────────────────────────────────────────┘  │
└─────────────────────────────────────────────────────────────────┘
```

## Quick Start

### Prerequisites

1. **Defects4J Docker service** running:
   ```bash
   cd defects4j_docker_web/
   cp .env.example .env  # edit UID/GID
   docker compose up -d --build
   # Verify: curl http://localhost:8080/health
   ```

2. **Python 3.10+** with:
   ```bash
   pip install -r requirements.txt
   ```

3. **API key** for your LLM:
   ```bash
   export ANTHROPIC_API_KEY=sk-...
   # or
   export OPENAI_API_KEY=sk-...
   ```

4. **(Optional) SWE-agent** for full SWE-agent integration:
   ```bash
   pip install sweagent
   # or clone: git clone https://github.com/SWE-agent/SWE-agent.git
   ```

### Run a Single Bug

```bash
python run_d4j.py --bugs Chart:1 \
    --d4j-url http://localhost:8080 \
    --workspace ./d4j-workspace \
    --data-dir ./data \
    --model claude-sonnet-4-20250514
```

### Run a Batch (10 bugs)

```bash
python run_d4j.py --bug-list data/sample_bugs.txt \
    --max-instances 10 \
    --output-dir ./results_batch10
```

### Run Warm-up Only

```bash
python warmup.py --bugs Chart:1,Lang:1,Math:2 \
    --data-dir ./data \
    --output-dir ./warmup_out \
    --generate-fl-csv
```

### Summarize Results

```bash
python summarize.py ./results_batch10 --format markdown --output report.md
```

## Pipeline Steps

### Step 1: Warm-up (warmup.py)

1. **Load fault localization** from:
   - Defects4J buggy-lines files (RepairAgent format)
   - CSV: `project,bug_id,file,function,start_line,end_line,score`
   - JSON array of FL entries
   - External command

2. **Checkout** buggy version via Docker API

3. **Collect** bug info and trigger tests

4. **Generate** markdown problem statement with:
   - Project/bug identification
   - Suspicious file + line range from FL
   - Failing test names
   - APR instructions for the agent
   - Available shell commands

5. **Output** instance manifest (JSON) for the agent

### Step 2: Agent Run (run_d4j.py)

Two modes:

- **SWE-agent mode** (`--swe-agent-root`): Calls SWE-agent CLI with `TextProblemStatement`
- **Direct mode** (default fallback): Lightweight agent loop using LLM + D4J web API

The agent:
1. Reads suspicious code
2. Understands the bug from tests/description
3. Edits source files
4. Runs `defects4j compile` → `defects4j test -r` → `defects4j test`
5. Iterates until tests pass or budget exhausted
6. Submits patch

### Step 3: Validation (run_d4j.py → validate_patch)

For each produced patch:
1. Re-checkout clean buggy version
2. Apply patch via `git apply`
3. `defects4j compile` → compile_pass
4. `defects4j test -r` → trigger_pass
5. `defects4j test` → regression_pass (0 failures = plausible)

### Step 4: Summarize (summarize.py)

Per-instance:
- project/bug id, FL success, patch produced, compile/trigger/regression pass, final status, error category

Aggregate:
- total, success counts, plausible rate, error breakdown, timing stats

## File Structure

```
swe_agent_d4j/
├── run_d4j.py              # Main orchestrator
├── warmup.py               # Warm-up pipeline
├── d4j_client.py           # HTTP client for Defects4J Docker
├── fl_loader.py            # Fault localization loader
├── summarize.py            # Result summarization
├── requirements.txt
├── config/
│   └── d4j_repair.yaml     # SWE-agent config for Java APR
├── data/
│   ├── sample_bugs.txt     # Sample bug list
│   └── sample_fl.csv       # Sample FL data
└── README.md
```

## Output Structure

```
d4j_results/
├── all_results.json          # Intermediate results (updated after each instance)
├── final_results.json        # Final results
├── summary.json              # Aggregate summary
└── instances/
    └── Chart_1/
        ├── problem_statement.md
        ├── patch.diff
        ├── result.json
        └── agent_output.log
```

## FL Metadata Format

```json
[
  {
    "project_id": "Chart",
    "bug_id": 1,
    "suspicious_file": "source/org/jfree/chart/.../AbstractCategoryItemRenderer.java",
    "suspicious_function": "getLegendItems",
    "start_line": 1797,
    "end_line": 1800,
    "rank": 1,
    "score": 1.0,
    "trigger_tests": ["org.jfree.chart...::test2947660"],
    "repo_path": "/workspace/chart_1_buggy"
  }
]
```

## Result JSON Format

```json
{
  "project_id": "Chart",
  "bug_id": 1,
  "instance_id": "Chart_1",
  "warmup_fl_success": true,
  "patch_produced": true,
  "patch_diff": "--- a/file.java\n+++ b/file.java\n...",
  "compile_pass": true,
  "trigger_pass": true,
  "regression_pass": true,
  "final_status": "plausible",
  "error_category": "none",
  "error_detail": "",
  "agent_cycles": 12,
  "wall_time_s": 180.5,
  "timestamp": "2025-01-15T10:30:00"
}
```

## Configuration

### Environment Variables

| Variable | Default | Description |
|----------|---------|-------------|
| `D4J_URL` | `http://127.0.0.1:8080` | Defects4J webapp URL |
| `D4J_LOCAL_WORKSPACE` | `./d4j-workspace` | Host workspace path |
| `ANTHROPIC_API_KEY` | — | Anthropic API key |
| `OPENAI_API_KEY` | — | OpenAI API key |
| `MODEL` | `claude-sonnet-4-20250514` | LLM model name |
| `SWE_AGENT_ROOT` | — | Path to SWE-agent repo |

### SWE-agent Config (config/d4j_repair.yaml)

The config uses:
- `tools/edit_anthropic` for file editing
- `tools/submit` for patch extraction
- `tools/registry` for file navigation
- `enable_bash_tool: true` for shell commands (defects4j, grep, etc.)

## Risks & Limitations

1. **FL quality**: Results depend heavily on fault localization accuracy
2. **Docker dependency**: Requires the Defects4J Docker service running
3. **Cost**: Each bug costs ~$0.10-3.00 in API calls depending on model and cycles
4. **Timeout**: Complex bugs may exceed the agent timeout
5. **Patch format**: Some patches may not apply cleanly via `git apply`
6. **Not SOTA**: This is a baseline — no advanced repair strategies, reranking, or retrieval
7. **Java only**: Defects4J is Java-specific; the pipeline assumes Java projects
