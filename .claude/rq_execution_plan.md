# RQ Execution Plan — SWE-Agent on Defects4J

**Anchor documents (read first):**
- `thesis_dirs/main_thesis/sections/reviews/task_orient_guidance_and_required_expect.tex`
- `thesis_dirs/main_thesis/sections/reviews/rq_tables_skeleton.tex`

## Objective (thesis cells owned)

This pipeline is the **Qwen · SWE-Agent · D4J** column across every RQ table. Target artefact directory: `d4j_results/Qwen_*_c{10,20,30,50,80}_sweagent_bugs_114/`.

Headline: **63.2% (72/113)** at c80, oracle FL — reproduced 2026-04-14.

| Skeleton table | Cells this folder fills |
|---|---|
| `tab:rq1-scaffold`        | "SWE-Agent / D4J" row |
| `tab:rq1-flabel`          | 9-row column for SWE-D4J |
| `tab:rq1-valpipe`         | SWE-D4J column (5 stage rows) |
| `tab:rq1-dxf`             | SWE-D4J sub-table |
| `tab:rq1-hyp`             | "SWE-Agent-D4J/D4C fix vs. files-touched" row (co-owned with D4C sister) |
| `tab:rq2-budget`          | SWE-D4J row: 24.6 / 39.5 / 52.6 / 61.4 / 63.2 (verified) |
| `tab:rq2-fl`              | D4J oracle=63.2; llm=Tier B |
| `tab:rq2-complex`         | SWE-D4J row (Q1–Q4) |
| `tab:rq2-feedback`        | SWE-D4J feedback on/off |
| `tab:rq3-results/barrier` | I2 (diagnostic rehydration) on SWE |
| `tab:rq4-union`           | per-bug `trigger_pass` boolean for the ensemble aggregator |

## Fairness constraints (must hold; any deviation invalidates cross-pipeline comparison)

1. **Model parity** — `Qwen3.5-397B-A17B-FP8` via OpenAI-compat endpoint. Never swap without re-running RA, Agentless, ReAct sisters.
2. **Compute parity** — budget axis is `max_cycles ∈ {10,20,30,50,80}` mapping to 20/40/60/80/100% of SWE peak. 100% is c80 (budget-matched with the D4C sister — do NOT cap at c40 as RA does).
3. **FL parity** — `oracle` buggy-line/method from Defects4J metadata. `llm` mode exists; reserved for Tier B ablation (`tab:rq2-fl`).
4. **Validation parity** — Defects4J Docker webapp :8090, MD5-stamped status files (2026-04-12 discipline).
5. **Dataset parity** — **denominator 113** (never 114 — Defects4J has 113 usable bugs).
6. **Randomness parity** — greedy decoding by default; if temperature is raised, fix seed per bug index and record median over ≥3 seeds.

## Metrics (what to compute, how)

- **Primary**: `result.json → trigger_pass==true` count, divided by 113. Headline = **effective fix rate** (raw + log-rescued `RESULT: PASS` from null rows).
- **F-label** (9-cause classifier): emitted by `analyze_d4j_results.py` and joined per bug. Feed directly into `tab:rq1-flabel`.
- **Stage breakdown** (for `tab:rq1-valpipe`): derive 5 rates from each `result.json`:
  - patch generated (non-empty `patch.diff`)
  - applies to source (`patch_applied==true`)
  - compiles (`compile_pass==true`)
  - trigger OK (`trigger_pass==true`)
  - regression OK (`regression_pass==true`)
- **$D \times F$** (for `tab:rq1-dxf`): join per-bug `final_status` with `bug_properties_d4j.csv` (patch-LOC quartile, files-touched, granularity). Output TSV suffices — LaTeX table is secondary.

## Tier-A tasks (ready now — mechanical aggregation)

```bash
# All cells from existing runs; no LLM calls needed.
cd agent_apr/sweagent_selfcontainedqwen
python analyze_d4j_results.py d4j_results/Qwen_*_c80_sweagent_bugs_114/ --emit-flabel-tsv
python analyze_d4j_results.py d4j_results/Qwen_*_c80_sweagent_bugs_114/ --emit-stage-pipeline
python analyze_d4j_results.py d4j_results/Qwen_*_c80_sweagent_bugs_114/ --join bug_properties_d4j.csv --emit-dxf
# Union aggregator consumes the per-bug JSON directly:
jq -r '.trigger_pass' d4j_results/Qwen_*_c80_sweagent_bugs_114/per_bug/*/result.json > cross_pipeline/swe_d4j.trigger.tsv
```

Expected deliverables (TSV, then render into `rq_tables_skeleton.tex`):
- `cross_pipeline/swe_d4j.flabel.tsv` (9 rows, percent)
- `cross_pipeline/swe_d4j.valpipe.tsv` (5 rows, percent)
- `cross_pipeline/swe_d4j.dxf.tsv` (D-stratum × top-2 F-label)
- `cross_pipeline/swe_d4j.trigger.tsv` (one row per bug, for ensemble union)

## Tier-B tasks (one scripted rerun)

1. **FL ablation** (`tab:rq2-fl` D4J row): rerun `make run FL_MODE=llm BUG_LIST=bugs.txt` at c80 on the same 113 bugs.
2. **Feedback-loop toggle** (`tab:rq2-feedback`): patch the ACI to disable compiler/test diagnostic injection; rerun c80.
3. **Intervention I2** (diagnostic rehydration) for `tab:rq3-results`/`tab:rq3-barrier`: prompt-template-only change — no infra rework.

## Tier-C tasks (optional)

- Model × scaffold (`tab:rq2-modelscaf`) — requires a second inference endpoint.

## Tier-D tasks (blocked)

- None. SWE-D4J is the cleanest pipeline.

## Do-NOT-regress

- Per-instance `--config-file` in `sweagent_selfcontainedqwen/config/` — keeps instance configs disjoint (prevents cross-bug prompt contamination).
- `git diff -- <selective pathspec>` submit filter — otherwise stray workspace files land in the patch.
- CRLF→LF normalisation before patch hashing.
