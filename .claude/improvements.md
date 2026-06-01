# SWE-Agent adaptations for Defects4J

**Reference**: Yang et al. 2024 (arXiv:2405.15793)
**Upstream repo**: princeton-nlp/SWE-agent
**This pipeline's fix rate**: 63.2% (72/114 bugs at max_cycles=80)

## Key adaptations

- **Per-instance config generation** (`run_d4j.py::_generate_instance_config`): dynamic YAML with resolved absolute paths, per-instance env-file isolation via `SWE_AGENT_ENV_FILE`, and defects4j PATH injection. Prevents state collision in parallel runs and hardcoded-path failures.
- **Selective patch submission** (`tools_local/submit/bin/submit`): multi-layer filtering — language-aware pathspec (`'*.java' '*.py' '*.go' …`) with conservative exclusions (`:!build/`, `:!.swe_state/`) instead of upstream's `git add -u -- .` that captured class binaries and font caches.
- **Line-ending normalization** (`run_d4j.py::post_startup_commands`): pre-agent commit converts CRLF→LF on Java files before editing, cutting whole-file diffs from ~1994 → ~5 lines when `str_replace_editor` is invoked.
- **Defects4J Docker integration** (`d4j_client.py`): webapp on port 8090; per-project workspace layout (`{project}_{bug_id}_buggy`); `/health` endpoint check. Integrates with `defects4j info` parsing for FL fallback.
- **Java-specific prompt** (`config/d4j_repair_qwen.yaml`): system template emphasises 1–5-line fixes, Java package-to-path test resolution, edit scoping to `source/` or `src/` only.

## Preserved from upstream

- Core ReAct agent loop and ACI tools (`edit_anthropic`, `registry`, `bash`)
- Problem-statement generation with FL entries (buggy-lines file, CSV, JSON, or command)
- Multi-stage validation: compile_pass → trigger_pass → regression_pass

## "Self-contained" variant

All per-instance state (env file, patch, logs) stays inside the instance output dir, enabling parallel execution without shared mutable state.
