# SPEC — SWE-Agent · Defects4J

Authoritative fairness contract for this pipeline. Any run whose `args.json` deviates from the values below is **non-comparable** and must not feed a thesis cell. See `rq_execution_plan.md` for which RQ cells this pipeline owns.

## Fixed fairness parameters

| Key | Value | Rationale |
|---|---|---|
| `model` | `Qwen/Qwen3.5-397B-A17B-FP8` | Model parity across all 4 agents |
| `endpoint` | OpenAI-compat (`OPENAI_BASE_URL`) | Must match D4C sister exactly |
| `max_cycles` | `{10, 20, 30, 50, 80}` | Compute axis; 100% = c80 |
| `fl_mode` | `oracle` (default) / `llm` (Tier-B) | Defects4J buggy-line metadata |
| `validator` | Defects4J Docker webapp `:8090` | Port parity |
| `denominator` | **113** | D4J has 113 usable bugs (never 114) |
| `decoding` | greedy (temp=0) | Randomness parity |
| `seed_policy` | N/A greedy; if temp>0 → fix seed per bug-index, ≥3 seeds, report median | — |

## Canonical run directory

```
d4j_results/Qwen_Qwen3.5-397B-A17B-FP8_c{N}_sweagent_bugs_114/
```

`bugs_114` is a historical path-name; the effective denominator remains 113 (one bug is excluded — see `bugs.txt` vs. D4J metadata).

## Per-bug artefact schema (required)

```
per_bug/<Project>@<BugId>/
  result.json            # required keys: trigger_pass (bool|null), final_status, patch_applied, compile_pass, regression_pass
  patch.diff             # non-empty iff a patch was generated
  logs/
    test_before.log      # checked for "RESULT: PASS" when trigger_pass==null (effective fix rate)
    test_after.log
  config.yaml            # per-instance SWE-Agent config (isolation — no cross-bug contamination)
```

## Cross-pipeline TSV outputs (feed ensemble aggregator)

All emitted under `cross_pipeline/` at benchmark root:

| File | Rows | Columns |
|---|---|---|
| `swe_d4j.trigger.tsv` | 113 | bug_id, trigger_pass (bool, effective) |
| `swe_d4j.flabel.tsv` | 9 | f_label, count, pct |
| `swe_d4j.valpipe.tsv` | 5 | stage, pass_count, pct |
| `swe_d4j.dxf.tsv` | ≤ 27 | d_stratum, f_label, count |

## spec-check contract

`make spec-check RUN=<run_dir>` must fail (exit ≠ 0) if any of:

- `args.json:model` ≠ `Qwen/Qwen3.5-397B-A17B-FP8`
- `args.json:max_cycles` ∉ {10,20,30,50,80}
- `args.json:fl_mode` ∉ {oracle, llm}
- `per_bug/*/result.json` count ≠ 113 (± 1 tolerance for in-flight)
- `args.json:endpoint_port` ≠ 8090

## Do-not-regress

- Per-instance `--config-file` (prevents cross-bug prompt contamination).
- `git diff -- <selective pathspec>` submit filter.
- CRLF→LF normalisation before patch hashing.
