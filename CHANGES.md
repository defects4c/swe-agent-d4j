# CHANGES — sweagent_selfcontainedqwen fixes

## Problems Fixed

### 1. Patch includes too many files (build artifacts, .class, font caches, .swe_state)

**Root cause**: The `submit` and `diff_state` tools use `git add -u -- .` then
`git diff --cached --binary -- .`, capturing ALL tracked/modified files. When
`defects4j compile`/`test` run via the Docker web API, build outputs appear in
the host repo directory as new files:
- `build/` and `build-tests/` (compiled .class files)
- `?/.java/fonts/` (JDK font cache files)
- `.swe_state/` (SWE-agent state directory)
- `all_tests`, `failing_tests` (defects4j output files)

**Fix (multi-layer)**:
- `tools_local/submit/bin/submit` — Changed git pathspec from `-- .` to
  `-- '*.java' '.gitignore' ':!build/' ':!build-tests/' ':!.swe_state/' ...`
  so only Java source changes are captured.
- `tools_local/diff_state/bin/_state_diff_state` — Same pathspec exclusions.
- `post_startup_commands` in config — Creates `.gitignore` in the repo to
  exclude build artifacts from git tracking.

### 2. tools_local fails in local environment / parallel state collisions

**Root cause**: `registry.py` hardcodes `/home/taicen/.swe-agent/.swe-agent-env`
as the env file path. On other machines this path doesn't exist; when running
parallel instances, all share the same file causing state corruption.

**Fix**:
- `tools_local/registry/lib/registry.py` — Changed env_file resolution to a
  priority chain: `SWE_AGENT_ENV_FILE` env var → `ROOT/.swe_state/.swe-agent-env`
  (per-instance) → `$HOME/.swe-agent/.swe-agent-env` (fallback). Parent dirs
  are auto-created.
- `run_d4j.py` — Sets `SWE_AGENT_ENV_FILE` to a per-instance path under the
  output directory, preventing parallel collisions.

### 3. Config YAML uses hardcoded absolute paths

**Root cause**: `d4j_repair_qwen.yaml` references
`/home/taicen/wangjian/defects4c_dirs/.../tools_local/...` and similar absolute
paths for tool bundles and `post_startup_commands`.

**Fix**:
- `config/d4j_repair_qwen.yaml` — Now uses relative paths (`tools_local/registry`).
- `run_d4j.py` — New `_generate_instance_config()` function generates a
  per-instance YAML config with resolved absolute paths, correct
  `post_startup_commands`, and the `.gitignore` setup.
- `generate_instance_config.py` — Standalone script for the same purpose
  (can be used outside of `run_d4j.py`).

### 4. Problem statement too specific / too generic

**Root cause**: The manually-created `Chart_1.md` includes hardcoded line numbers
(`sed -n '396,410p'`, `sed -n '1790,1825p'`) which are fragile and don't
generalize. The generic `warmup.py` template is fine but needed examples.

**Fix**: Created two versions in `examples/problem_statements/`:
- `Chart_1_specific.md` — Concrete, with method name and hypothesis, but NO
  hardcoded line numbers (uses grep/sed to find them).
- `Chart_1_generic.md` — Generated-style template matching what `warmup.py`
  would produce, listing files and methods without line numbers.

### 5. defects4j PATH not set for SWE-agent subprocess

**Root cause**: The `defects4j` CLI wrapper script must be on PATH for the
agent's bash commands to work. The old config hardcoded the path; the new config
uses `post_startup_commands` to add it dynamically.

**Fix**:
- `run_d4j.py` — New `_find_defects4j_dir()` auto-discovers the defects4j
  script directory relative to the workspace path.
- `_generate_instance_config()` — Adds the discovered path to
  `post_startup_commands` (`export PATH=...`).

## Files Modified

| File | Change |
|------|--------|
| `config/d4j_repair_qwen.yaml` | Relative tool paths, simplified |
| `run_d4j.py` | Per-instance config generation, env isolation, defects4j PATH, line ending normalization, .git/info/exclude |
| `tools_local/submit/bin/submit` | Git pathspec: only `*.java`, exclude build/test artifacts |
| `tools_local/diff_state/bin/_state_diff_state` | Same pathspec exclusions |
| `tools_local/registry/lib/registry.py` | Per-instance env file path |
| `tools/submit/bin/submit` | Synced from tools_local |
| `tools/diff_state/bin/_state_diff_state` | Synced from tools_local |
| `tools/registry/lib/registry.py` | Synced from tools_local |
| `Makefile` | Env vars exported (DEFECTS4J_URL, D4J_LOCAL_WORKSPACE, DEFECTS4J_SCRIPT_DIR) |

### 6. Whole-file diffs from CRLF→LF line ending conversion

**Root cause**: JFreeChart `.java` files have `\r\n` line endings. The `str_replace_editor`
writes back with `\n`. Git sees every line as changed → 1994-line diff for a 1-line fix.
Patch is 152KB, fails to apply on fresh checkout.

**Fix**:
- `post_startup_commands` normalizes line endings (`sed -i 's/\r$//'`) and commits the
  normalization BEFORE the agent touches anything. Now the agent's edit produces a minimal diff.

### 7. `.gitignore` pollutes the patch

**Root cause**: Adding `.gitignore` to the repo makes it show up in `git diff --cached`.

**Fix**: Use `.git/info/exclude` instead (git's per-repo untracked exclude mechanism).
Also removed `.gitignore` from the submit pathspec.

### 8. defects4j script not found (wrong path discovery)

**Root cause**: `_find_defects4j_dir` looked for `dirname(workspace)/defects4j_docker_web2/defects4j`,
but workspace IS inside `defects4j_docker_web2/`. So `dirname(workspace)` already IS the
defects4j dir.

**Fix**: Changed to check `dirname(workspace)` directly for the `defects4j` script.

## Files Added

| File | Purpose |
|------|---------|
| `generate_instance_config.py` | Standalone config generator |
| `examples/problem_statements/Chart_1_specific.md` | Specific problem statement |
| `examples/problem_statements/Chart_1_generic.md` | Generic problem statement |
| `CHANGES.md` | This file |
