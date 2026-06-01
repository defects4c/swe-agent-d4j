.PHONY: help smoke warmup run-single run-batch run-direct run-batch-direct summarize analyze clean



#export OPENAI_API_KEY="11"
#export OPENAI_MODEL="Qwen/Qwen3.5-397B-A17B-FP8" 
#export OPENAI_BASE_URL="https://api.ai2wj.com/v1/" 
#export DEFECTS4C_URL=http://127.0.0.1:8090
#export D4C_LOCAL_WORKSPACE=/data/wangjian/wj_code/defects4c_dirs/defects4j_docker_web/d4j-workspace
#export SWE_AGENT_ROOT="/data/wangjian/wj_code/defects4c_dirs/agent_apr/swe-agent_official"
#export PATH=$PATH:/data/wangjian/wj_code/defects4c_dirs/defects4j_docker_web



# ── Shared infra settings ──
D4J_URL    ?= http://127.0.0.1:8090
WORKSPACE  ?= /data/wangjian/wj_code/defects4c_dirs/defects4j_docker_web/d4j-workspace
DATA_DIR   ?= ./data
# Directory containing the 'defects4j' CLI wrapper script.
# Auto-discovered from WORKSPACE parent if the default layout is used.
# Set explicitly if your layout differs.
DEFECTS4J_SCRIPT_DIR ?=

# ── Per-experiment settings ──
MODEL         ?= openai/Qwen/Qwen3.5-397B-A17B-FP8
MAX_CYCLES    ?= 30
AGENT_TIMEOUT ?= 3000
MAX           ?= 3000
PARALLEL      ?= 1

# ── Output base dirs ──
OUTPUT_DIR ?= ./d4j_results
WARMUP_DIR ?= ./warmup_out

help:
	@echo "SWE-agent + Defects4J APR Pipeline"
	@echo ""
	@echo "Targets:"
	@echo "  run-single        — SWE-agent on one bug"
	@echo "  run-direct        — Direct ReAct agent on one bug (no SWE-agent)"
	@echo "  run-batch         — SWE-agent on a bug list"
	@echo "  run-batch-direct  — Direct ReAct on a bug list"
	@echo "  warmup            — Warm-up only (FL + problem statements)"
	@echo "  summarize         — Summarize results"
	@echo "  clean             — Remove output dirs"
	@echo ""
	@echo "Examples:"
	@echo "  make run-single BUG=Chart:1 MODEL=openai/gpt-oss-120b"
	@echo "  make run-direct BUG=Chart:1 MODEL=openai/gpt-oss-120b MAX_CYCLES=50"
	@echo "  make run-batch BUGFILE=bugs_114.txt PARALLEL=4"
	@echo "  make run-batch-direct BUGFILE=bugs_114.txt PARALLEL=8 MAX_CYCLES=50"
	@echo ""
	@echo "Parallel xargs example (different bugs × different cycles):"
	@echo "  sort -u bugs_114.txt | xargs -I {} -P 8 bash -c '"
	@echo '    for c in 10 20 30 50; do'
	@echo '      make run-direct BUG="$$1" MODEL=openai/gpt-oss-120b MAX_CYCLES=$$c'
	@echo "    done' _ {}"

smoke:
	python3 smoke_test.py --d4j-url $(D4J_URL) --bug $(BUG) --data-dir $(DATA_DIR) --workspace $(WORKSPACE)

warmup:
	python3 warmup.py --bugs $(BUGS) --d4j-url $(D4J_URL) --workspace $(WORKSPACE) --data-dir $(DATA_DIR) --output-dir $(WARMUP_DIR)

# ── SWE-agent mode ──
run-single:
	DEFECTS4J_URL=$(D4J_URL) D4J_LOCAL_WORKSPACE=$(WORKSPACE) D4J_CONTAINER_WORKSPACE=/workspace DEFECTS4J_SCRIPT_DIR=$(DEFECTS4J_SCRIPT_DIR) \
	python3 run_d4j.py \
		--bugs $(BUG) \
		--d4j-url $(D4J_URL) --workspace $(WORKSPACE) \
		--data-dir $(DATA_DIR) --model $(MODEL) \
		--agent-timeout $(AGENT_TIMEOUT) \
		--max-cycles $(MAX_CYCLES) \
		--output-dir $(OUTPUT_DIR) \
		--warmup-dir $(WARMUP_DIR) \
		$(if $(API_KEY),--api-key $(API_KEY),) \
		$(if $(API_BASE),--api-base $(API_BASE),)

run-batch:
	DEFECTS4J_URL=$(D4J_URL) D4J_LOCAL_WORKSPACE=$(WORKSPACE) D4J_CONTAINER_WORKSPACE=/workspace DEFECTS4J_SCRIPT_DIR=$(DEFECTS4J_SCRIPT_DIR) \
	python3 run_d4j.py \
		--bug-list $(BUGFILE) \
		--max-instances $(MAX) \
		--d4j-url $(D4J_URL) --workspace $(WORKSPACE) \
		--data-dir $(DATA_DIR) --model $(MODEL) \
		--agent-timeout $(AGENT_TIMEOUT) \
		--max-cycles $(MAX_CYCLES) \
		--parallel $(PARALLEL) \
		--output-dir $(OUTPUT_DIR) \
		--warmup-dir $(WARMUP_DIR) \
		$(if $(API_KEY),--api-key $(API_KEY),) \
		$(if $(API_BASE),--api-base $(API_BASE),)

# ── Direct ReAct mode (--no-swe-agent) ──
run-direct:
	DEFECTS4J_URL=$(D4J_URL) D4J_LOCAL_WORKSPACE=$(WORKSPACE) D4J_CONTAINER_WORKSPACE=/workspace DEFECTS4J_SCRIPT_DIR=$(DEFECTS4J_SCRIPT_DIR) \
	python3 run_d4j.py \
		--bugs $(BUG) \
		--no-swe-agent \
		--d4j-url $(D4J_URL) --workspace $(WORKSPACE) \
		--data-dir $(DATA_DIR) --model $(MODEL) \
		--agent-timeout $(AGENT_TIMEOUT) \
		--max-cycles $(MAX_CYCLES) \
		--output-dir $(OUTPUT_DIR) \
		--warmup-dir $(WARMUP_DIR) \
		$(if $(API_KEY),--api-key $(API_KEY),) \
		$(if $(API_BASE),--api-base $(API_BASE),)

run-batch-direct:
	DEFECTS4J_URL=$(D4J_URL) D4J_LOCAL_WORKSPACE=$(WORKSPACE) D4J_CONTAINER_WORKSPACE=/workspace DEFECTS4J_SCRIPT_DIR=$(DEFECTS4J_SCRIPT_DIR) \
	python3 run_d4j.py \
		--bug-list $(BUGFILE) \
		--no-swe-agent \
		--max-instances $(MAX) \
		--d4j-url $(D4J_URL) --workspace $(WORKSPACE) \
		--data-dir $(DATA_DIR) --model $(MODEL) \
		--agent-timeout $(AGENT_TIMEOUT) \
		--max-cycles $(MAX_CYCLES) \
		--parallel $(PARALLEL) \
		--output-dir $(OUTPUT_DIR) \
		--warmup-dir $(WARMUP_DIR) \
		$(if $(API_KEY),--api-key $(API_KEY),) \
		$(if $(API_BASE),--api-base $(API_BASE),)

summarize:
	python3 summarize.py $(OUTPUT_DIR) --format text

# ── Root-cause analysis ──
ANALYSIS_MODEL ?= sonnet
analyze:
	python3 analyze_root_cause_claude_multi.py $(RUN_DIR) --model $(ANALYSIS_MODEL)

clean:
	rm -rf $(OUTPUT_DIR) $(WARMUP_DIR)

# ---- spec contract enforcement (added 2026-04) ----
TOOLS_DIR ?= /data/wangjian/wj_code/defects4c_dirs/tools

.PHONY: spec-check emit-tsv
spec-check:
	@test -n "$(RUN)" || { echo "usage: make spec-check RUN=<run_dir> [STRICT=1]"; exit 2; }
	python3 $(TOOLS_DIR)/spec_check.py --run $(RUN) --pipeline swe_d4j $(if $(STRICT),--strict,)

emit-tsv:
	@test -n "$(RUN)" || { echo "usage: make emit-tsv RUN=<run_dir>"; exit 2; }
	python3 $(TOOLS_DIR)/emit_cross_pipeline.py --run $(RUN) --pipeline swe_d4j
