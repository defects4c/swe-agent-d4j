# Future-task guidance — SWE-Agent on Defects4J

**Cross-reference**: `thesis_dirs/main_thesis/sections/reviews/task_orient_guidance_and_required_expect.tex`
**Current headline**: 63.2% (72/113) at c80, oracle FL, greedy decoding.

## Fairness constraints this pipeline must hold

- Base LLM: `Qwen3.5-397B-A17B-FP8` (no drift across runs).
- Budget axis: `max_cycles` ∈ {10, 20, 30, 50, 80} → 20/40/60/80/100% of peak.
- FL: oracle buggy-method list from Defects4J metadata.
- Validation: D4J webapp on port 8090, MD5-stamped status files.
- Denominator: **113** (never 114).

## Experiments owned by this pipeline

### Tier A
1. **RQ1 Step 4 — D×F contingency**: emit per-bug F-label TSV (`unified_failure_breakdown/per_bug_labels/SWE-D4J.tsv`, already exists) and join with forthcoming `bug_properties_d4j.csv`.
2. **RQ4 D2 — ensemble complementarity**: contribute the `plausible` bug-ID set for the 4-agent union/intersection.

### Tier B
3. **RQ2 F2 — FL-quality ablation**: run c80 with `--fl-mode stack` (stack-trace FL) and `--fl-mode none`; report 3-cell ablation against the oracle c80 headline.
4. **RQ2 F5 — feedback-loop toggle**: add `--no-feedback` to `run_d4j.py` that suppresses compile/test stdout in the next turn; run at c80; report delta.
5. **RQ3 I2 — diagnostic rehydration**: replace raw compiler stderr with line-number + snippet-excerpt template in `config/d4j_repair_qwen.yaml`; run at c80; target the `compile_error` and `tool_call_format` F-label subsets.

### Tier C (defer)
- Second-model comparison (e.g., gpt-4o) — external-validity threat.

## Do-NOT-regress items

- Line-ending CRLF→LF pre-agent commit in `run_d4j.py` (prevents 1994-line diffs).
- Conservative submit pathspec in `tools_local/submit/bin/submit` (prevents class-binary noise).
- Per-instance env-file isolation via `SWE_AGENT_ENV_FILE` (parallel-safety).

## Pending blockers affecting this pipeline

None at the pipeline level. Cross-thesis blocker: SWE-D4C c80 archive (see `agent_apr_d4c/sweagent_selfcontainedqwen_oai/.claude/future_tasks.md`).
