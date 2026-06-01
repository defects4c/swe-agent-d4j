# SWE-Agent for Defects4J — Thesis Row Producer

## Mission

Produce the **SWE-Agent D4J** fix-rate number consumed by the PhD thesis tables
`tab:discuss-overview`, `tab:discuss-fail`, `tab:discuss-scaling` in
`/data/wangjian/wj_code/defects4c_dirs/thesis_dirs/main_thesis/sections/ase_defects4c/agent_result_single_rq_no_integer.tex`.

**Target headline number: 63.2% fix rate (72/114 bugs) at `max_cycles=80`.**
*(Note: some thesis rows compute against 113 bugs — verify denominator per row.)*

Scaling-table points — **mapping verified 2026-04-14 against actual run counts**:

| Budget | `max_cycles` | Run dir                        | Actual       | Thesis |
|--------|--------------|--------------------------------|--------------|--------|
| 20%    | c10          | `..._c10_sweagent_bugs_114`    | 28/114=24.6% | 23.7%  |
| 40%    | c20          | `..._c20_sweagent_bugs_114`    | 45/114=39.5% | 39.5%  |
| 60%    | c30          | `..._c30_sweagent_bugs_114`    | 60/114=52.6% | 51.8%  |
| 80%    | c50          | `..._c50_sweagent_bugs_114`    | 70/114=61.4% | 61.4%  |
| 100%   | **c80**      | `..._c80_sweagent_bugs_114`    | 72/114=63.2% | 63.2%  |

Tolerance: ±1 bug between actual and thesis-reported values. Likely explanation:
one bug was reclassified between runs (MD5-status rule change 2026-04-12).

Granularity breakdown (from `tab:discuss-overview`): Func=42.4, Hunk=69.4, Line=75.0.
Failure phases (from `tab:discuss-fail`): NoPat=6.1, WF=11.4, TO=19.3.

## Required Reading (absolute paths)

1. This folder's `README.md` — pipeline architecture
2. Tree-root index: `/data/wangjian/wj_code/defects4c_dirs/.claude/CLAUDE.md`
3. Defects4J Docker webapp: port 8090 (NOT 8095 which is Defects4C)
4. Thesis table file (to check your number propagates): `/data/wangjian/wj_code/defects4c_dirs/thesis_dirs/main_thesis/sections/ase_defects4c/agent_result_single_rq_no_integer.tex`

## Pipeline

```
run_d4j.py                # orchestrator: warmup → SWE-Agent loop → validate
  warmup.py               # checkout, fault localisation, problem statement
  SWE-Agent (external)    # ReAct loop with ACI tools
  d4j_client.py           # HTTP client for Defects4J webapp on :8090
```

Entry: `make run-batch BUG_LIST=bugs_114.txt MAX_CYCLES=80` (or see `README.md`).

## Constraints

- **Webapp port 8090** (Defects4J). If you see `http://127.0.0.1:8090/health` unreachable, the Defects4J Docker is down.
- **Bug ID format**: `Project:BugId` (e.g., `Chart:10`, `Closure:1`), NOT the `project___repo:sha` C/C++ format.
- Uses Java's **package-to-path convention** for test resolution (a test class `org.jfree.chart.TestX` maps to `org/jfree/chart/TestX.java`). This is WHY D4J pipelines outperform D4C for RepairAgent-style fault localisation.

## Result Layout

```
d4j_results/openai_Qwen_Qwen3.5-397B-A17B-FP8_c80_sweagent_bugs_114/
  args.json
  <model>_final_results.json
  <model>_summary.json
  instances/<Project>_<BugId>/
    result.json
    patch.diff
    problem_statement.md
    agent_output.log
```

## Finish Flags (self-assessment checklist)

- [ ] Run dir exists: `d4j_results/openai_Qwen_*_c80_sweagent_bugs_114/`
- [ ] 113 `instances/*/result.json` files present
- [ ] Aggregated `trigger_pass=true` count ≈ 72 → **fix rate 63.2%**
- [ ] No `final_status=infra_error`

Quick verify:
```bash
find d4j_results/*c80_sweagent_bugs_114 -name result.json \
  -exec jq -r '.trigger_pass' {} + | sort | uniq -c
```

## Fixes Already Applied

- Parallel workers share no mutable state; each bug gets its own `checkout_<bugid>` dir.
- File-based locking via `fcntl.flock` prevents two workers on the same bug.

## Open Experiments

- [ ] Extend scaling to 120% (`--max-cycles=96`) — would fill `tab:discuss-scaling` 120% row. Not yet run.

## Sister Pipelines

- D4C SWE-Agent: `/data/wangjian/wj_code/defects4c_dirs/agent_apr_d4c/sweagent_selfcontainedqwen_oai/` (target 55.3%)
- D4J Agentless: `/data/wangjian/wj_code/defects4c_dirs/agent_apr/agentless_selfcontainedv2/` (target 46.9%)
- D4J RepairAgent: `/data/wangjian/wj_code/defects4c_dirs/agent_apr/repairagent_selfcontainedqwen/` (target 57.5%)
