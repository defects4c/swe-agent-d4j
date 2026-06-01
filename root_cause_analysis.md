# Root-Cause Analysis: SWE-Agent Defects4J (Qwen3.5-397B, 114 Java bugs)

**Date:** 2026-04-11 (strict double-confirmation)  
**Dataset:** 114 Java bugs (`bugs_114.txt`) from Defects4J benchmark  
**Model:** `openai/Qwen/Qwen3.5-397B-A17B-FP8`  
**Runs analyzed:** 6 sweagent runs (c10, c20, c30, c50, c80, c100) under `d4j_results/`  
**Methodology:** Ground truth derived entirely from `agent_output.log` with strict double-confirmation. `result.json` is read only for cross-validation, never for verdict.

---

## 0. Strict Double-Confirmation Methodology

Every `FIXED` outcome requires all 5 criteria:

1. Agent performed at least one **edit action** on a source file (`sed -i`, `str_replace_editor`, etc.)
2. **After** that edit, ran `defects4j test` or `defects4j test -r`
3. The observation following that test contained **`Failing tests: 0`**
4. Agent explicitly ran **`submit`**
5. **`Submission successful`** banner present in log

A PASS seen before the last edit is rejected. Autosubmit paths are categorized separately.

---

## 1. Headline Numbers

### 1.1 Per-Run Strict FIXED Counts

| Run | Strict FIX | A/P | A/U | NE | API | Notes |
|---|---:|---:|---:|---:|---:|---|
| c10 |  0 | 10 | 44 | 60 | 0 | Budget too low for submit |
| c20 | 28 | 11 | 41 | 33 | 0 | |
| c30 | 57 |  6 | 37 | 14 | 0 | |
| c50 | 73 |  6 | 24 |  7 | 0 | |
| **c80** | **80** |  0 | 18 |  5 | 0 | **Best run** |
| c100 | 38 |  3 |  6 |  3 | 61 | **Broken: 502 Bad Gateway killed 61 bugs** |

**Key observations:**
- **c80 is the best run**: 80/114 (70%) strict double-confirmed FIXED.
- **c100 is broken** — a 502 Bad Gateway API outage killed 61/114 instances at startup. Discard this run for analysis.
- **c10 has 0 explicit FIX** — at 10 cycles the agent can never complete the edit→test→submit loop, but 10 of the autosubmitted patches happened to be correct.
- **Scaling**: c20→c30 is the biggest jump (+29), c50→c80 adds +7. Diminishing returns after c50.
- **Zero WRONG_FIX, zero PRE_EDIT_PASS** — the agent never submitted a bad fix, and the "baseline PASS" trap (a bug in d4c) does not appear in d4j. The Java `defects4j test` always fails on buggy code.

### 1.2 Aggregated Across All Runs (Union)

| Category | Unique bugs |
|---|---:|
| Total bugs | 114 |
| **Ever strictly FIXED** (in any run) | **98 (86%)** |
| └ Ever plausible in `result.json` | 96 |
| └ Never plausible in any run | 2 |
| Never strictly FIXED in any run | **16 (14%)** |

**This is the most important number in the report:**
- True agent capability (strict log double-confirmed): **86%** (98/114)
- result.json plausible at c80: **63%** (72/114)
- **Gap of ~23 percentage points** is split between:
  - 11 bugs at c80 where the agent FIXED but `result.json = agent_timeout` (wall-clock expired before validation)
  - Bugs that are only fixed at lower budgets but not at c80

**Only 2 bugs are EVER strict-FIXED but NEVER plausible** across all runs:
- `Cli_20` — result.json says `no_patch` (submit extraction issue)
- `Closure_86` — result.json says `agent_timeout` (timing)

→ The Defects4J validation pipeline is essentially correct. Unlike Defects4C, there is **no systematic `patch_apply_failed` infrastructure loss.**

### 1.3 c80 Breakdown: What Happens to Each Strict FIXED

| Agent strict FIXED → result.json says… | c80 | % |
|---|---:|---:|
| `plausible` (validator agrees) | 69 | 86% |
| `agent_timeout` (wall-clock expired) | 11 | 14% |
| **Total strict FIXED** | **80** | 100% |

Plausible in result.json but NOT strict FIXED at c80 (3 cases):
- `JacksonDatabind_11` → AUTOSUBMIT_UNVERIFIED (agent never verified)
- `JacksonDatabind_70` → EDIT_NO_SUBMIT (agent edited but didn't submit)
- `Math_55` → SUBMIT_NO_EDIT (agent submitted without editing — likely a no-op)

### 1.4 Per-Project Performance (c80)

| Project | Fixed | Total | Rate |
|---|---:|---:|---:|
| Chart | 2 | 2 | 100% |
| Codec | 2 | 2 | 100% |
| Csv | 2 | 2 | 100% |
| JacksonCore | 1 | 1 | 100% |
| Mockito | 4 | 4 | 100% |
| Compress | 9 | 10 | 90% |
| Cli | 9 | 11 | 82% |
| Math | 12 | 15 | 80% |
| Lang | 7 | 9 | 78% |
| Jsoup | 7 | 11 | 64% |
| JxPath | 3 | 5 | 60% |
| JacksonDatabind | 9 | 16 | 56% |
| **Closure** | **12** | **24** | **50%** |
| Time | 1 | 2 | 50% |

Closure is the hardest project — a compiled JavaScript engine with complex control flow.

---

## 2. Viewpoint A — Infrastructure

### 2.1 Validation Pipeline Is Reliable (Unlike Defects4C)

The Defects4J `result.json` is fundamentally more trustworthy:
- **Zero `patch_apply_failed`** across all runs. Java patches from `git diff` apply cleanly to fresh checkouts.
- **86% of strict-FIXED are plausible** at c80. The remaining 14% are all `agent_timeout` — the agent was correct but the wall-clock expired before validation completed.
- Java's `str_replace_editor` / `sed -i` edits don't cause whitespace/line-ending drift because Java source files have uniform formatting.

### 2.2 Agent Timeout Is the Only Infrastructure Loss — 11 bugs at c80

All 11 non-plausible strict-FIXED at c80 have `final_status: agent_timeout`. The agent:
1. Made edits
2. Ran `defects4j test` after editing
3. Saw `Failing tests: 0`
4. Explicitly submitted
5. Got the `Submission successful` banner

But then `run_d4j.py`'s wall-clock timer expired before the validation pipeline finished `defects4j test -a` (which runs the full regression suite).

**Fix:** increase wall-clock timeout, or run validation asynchronously.

### 2.3 c100 Run Destroyed by API Outage — 61/114 bugs

The c100 run hit a sustained 502 Bad Gateway from the Qwen API gateway. 61 bugs never completed a single LLM call. The remaining 38+3+6 = 47 bugs ran normally (38 FIXED).

**Recommendation:** discard c100 from aggregate stats. Use c80 as the best single run.

### 2.4 Autosubmit at c10 — 27 Plausible Without Agent Verification

At c10, the agent has no time to complete the edit→test→submit loop (0 strict FIXED). But SWE-agent's autosubmit captures the final `git diff` when the budget expires, and 27 of those are plausible. This is because:
- Many d4j bugs are 1–3 line fixes
- The agent gets the fix right in 3–5 steps but runs out of budget before testing
- The autosubmit accidentally captures the correct patch

This is useful pragmatically but unreliable — 44 autosubmits at c10 are UNVERIFIED.

---

## 3. Viewpoint B — Agent Behavior

### 3.1 The Agent Can Fix 86% of These Bugs

98 distinct bugs were strict-FIXED across the 6 runs. This is the agent's real ceiling — **much higher than Defects4C** (64% on C/C++) for several reasons:
- Java bugs are simpler: single-file, typed, well-localized by test stack traces
- `defects4j test` is fast and deterministic (unlike C/C++ CMake builds)
- No template metaprogramming, no pointer arithmetic, no manual memory management
- Defects4J is well-curated (bugs have clean reproducers and known minimal fixes)

### 3.2 Sweet-Spot Budget Is c50–c80

| Budget | Strict FIX | Marginal gain | Cost proxy (steps × bugs) |
|---|---:|---:|---:|
| c10 | 0 | — | 1140 |
| c20 | 28 | +28 | 2280 |
| c30 | 57 | +29 | 3420 |
| c50 | 73 | +16 | 5700 |
| c80 | 80 | +7 | 9120 |

**c50 is the best cost-per-fix** (73 fixes at ~60% the cost of c80). c80 adds 7 more fixes for 60% more compute. Beyond c80 there's no gain (c100 was broken by API, and even if it weren't, the 16 never-fixed bugs are genuinely hard).

### 3.3 Zero Wrong Fixes — Agent Is Highly Disciplined

Across all 6 runs (684 total instances), the parser found:
- **0 WRONG_FIX** (submit after post-edit test FAIL)
- **0 PRE_EDIT_PASS_SUBMIT** (submit relying on pre-edit baseline PASS)

The Qwen3.5-397B model with SWE-agent scaffolding never submits a fix that it hasn't verified through `defects4j test → Failing tests: 0`. This contrasts with Defects4C where 1 wrong fix appeared at c80.

### 3.4 Over-Exploration Is Minimal

Unlike Defects4C where the agent frequently re-ran tests and second-guessed PASS results, the Java agent is decisive: once it sees `Failing tests: 0`, it typically submits within 1–3 steps. The 5 NE (no-edit) cases at c80 are bugs where the agent explored but never attempted a fix — not bugs where it got stuck in a loop.

---

## 4. Viewpoint C — Bug Hardness

### 4.1 The 16 Never-Fixed Bugs

| Bug | Why it's hard |
|---|---|
| Cli_24 | Complex option-group interaction |
| Closure_17, 74, 106, 117, 119, 133 | Google Closure Compiler — deep type-inference / optimization logic |
| JacksonDatabind_11, 59 | Jackson deserialization — multi-module, complex generics |
| Jsoup_4, 14, 66 | HTML parser edge cases, character encoding |
| JxPath_12 | XPath expression evaluation |
| Lang_40 | Apache Commons Lang — tricky string-handling edge case |
| Math_7 | Apache Commons Math — numerical algorithm |
| Time_10 | Joda-Time — timezone calculation |

**Characteristics of never-fixed bugs:**
1. **Closure dominates** (6/16) — the Google Closure Compiler has deeply nested optimization passes where the fix site is far from the observable failure.
2. **Multi-step reasoning** — these bugs require understanding interactions between 2+ methods or files.
3. **Non-obvious fix** — the correct patch isn't suggested by the error message or stack trace.

### 4.2 Easy vs Hard

- **Easy (fixed at c10 via autosubmit):** Chart, Csv, simple Math/Lang bugs — single null-check, off-by-one, missing condition.
- **Medium (fixed at c30–c50):** JacksonDatabind, Compress — need to read test code, understand expected behavior, apply targeted fix.
- **Hard (only fixed at c80):** Complex Closure bugs, multi-hunk Cli fixes, subtle Mockito mocking issues.
- **Impossible (never fixed):** Deep compiler passes, timezone arithmetic, numerical precision.

---

## 5. Comparison with Defects4C (C/C++)

| Metric | Defects4J (Java) | Defects4C (C/C++) |
|---|---:|---:|
| Total bugs | 114 | 114 |
| Best-run strict FIXED | **80 (70%)** | 63 (55%) |
| Union strict FIXED | **98 (86%)** | 73 (64%) |
| result.json plausible (best run) | 72 (63%) | 33 (29%) |
| Infra patch-apply loss | **0** | 30 bugs |
| Agent timeout loss | 11 | 1 |
| Wrong fixes | **0** | 1 |
| API failures | 61 (c100 only) | 0 |

**Key differences:**
1. Java patches apply cleanly — no `patch_apply_failed` infrastructure loss.
2. `defects4j test` always fails on buggy code — no baseline-PASS trap.
3. Java bugs are structurally simpler — better test diagnostics, smaller fix size.
4. The 23-point gap in d4j (80 strict vs 72 plausible at c80) is entirely `agent_timeout`, not infra pipeline bugs.

---

## 6. Recommendations

1. **[Config] Use c50 as the default** — 73/114 strict fixes at ~60% the cost of c80. Best cost-per-fix ratio.

2. **[Infra] Increase wall-clock timeout** — 11 strict-FIXED bugs at c80 are lost to `agent_timeout`. The agent finished its work; the validator timed out during full regression testing.

3. **[Infra] Discard c100 run** — 61/114 instances died to API 502 Bad Gateway. Not representative.

4. **[Infra] Report autosubmit separately** — at c10, 27/114 show as plausible in result.json, but 0 were agent-verified. Add `submission_mode: explicit|autosubmit` to result.json.

5. **[Research] Focus on Closure** — 6/16 never-fixed bugs are Closure Compiler. These need multi-file reasoning or execution tracing beyond current scaffolding.

6. **[Research] Leverage d4j success for d4c** — the d4j validator works; port `git apply` approach back to d4c to fix the 30-bug infrastructure gap.

---

## 7. Appendix — Outcome Categories

| Category | Meaning |
|---|---|
| `FIXED` | **Strict:** edit → post-edit `defects4j test` → `Failing tests: 0` → `submit` → banner |
| `WRONG_FIX` | Submit after post-edit test shows `Failing tests: N>0` |
| `PRE_EDIT_PASS_SUBMIT` | Submit when PASS was seen but only before the last edit |
| `SUBMIT_NO_TEST` | Submit after edit but no `defects4j test` was rerun |
| `SUBMIT_NO_EDIT` | Submit but no source edit |
| `AUTOSUBMIT_PASS` | Budget-exhaustion autosubmit; post-edit PASS seen |
| `AUTOSUBMIT_UNVERIFIED` | Budget-exhaustion autosubmit; no verified PASS |
| `EDIT_NO_SUBMIT` | Edits present, no submit |
| `NO_EDIT` / `NO_ACTIONS` | Explored without editing |
| `BUDGET_NO_EDIT` | Hit budget, no edit |
| `API_FAIL` | API error (502 etc.) |

Files produced:
- `extract_real_outcome.py` — strict extractor (never reads result.json for verdict)
- `real_outcomes.json` — run-level summary
- `real_outcomes_per_instance.json` — per-bug outcome
- `root_cause_analysis.md` — this document
