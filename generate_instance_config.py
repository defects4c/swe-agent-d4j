#!/usr/bin/env python3
"""
generate_instance_config.py — Generate a per-instance SWE-agent YAML config.

Resolves tool bundle paths, defects4j script path, and sets up .gitignore
in post_startup_commands to prevent build artifacts from polluting the patch.

Usage:
    python generate_instance_config.py \
        --template config/d4j_repair_qwen.yaml \
        --output /tmp/instance_config.yaml \
        --tools-local-dir /path/to/tools_local \
        --defects4j-script-dir /path/to/defects4j_docker_web2 \
        --d4j-url http://127.0.0.1:8090 \
        --workspace /path/to/d4j-workspace
"""

import argparse
import os
import re
import sys
import yaml


def resolve_config(template_path: str, output_path: str, *,
                   tools_local_dir: str,
                   defects4j_script_dir: str,
                   d4j_url: str = "http://127.0.0.1:8090",
                   workspace: str = ""):
    """Read template YAML, resolve paths, write per-instance config."""
    with open(template_path) as f:
        config = yaml.safe_load(f)

    tools_local_abs = os.path.abspath(tools_local_dir)
    d4j_script_abs = os.path.abspath(defects4j_script_dir)

    # Fix tool bundle paths
    bundles = config.get("agent", {}).get("tools", {}).get("bundles", [])
    for b in bundles:
        if "path" in b:
            rel = b["path"]
            if rel.startswith("tools_local/"):
                b["path"] = os.path.join(tools_local_abs, rel[len("tools_local/"):])

    # Fix env variables — add SWE_AGENT_ENV_FILE pointing to per-instance tmp
    env_vars = config.get("agent", {}).get("tools", {}).get("env_variables", {})
    # We DON'T set a global SWE_AGENT_ENV_FILE here — it's set per-instance
    # via the env dict in run_swe_agent()

    # Fix post_startup_commands
    post_cmds = config.get("env", {}).get("post_startup_commands", [])
    new_cmds = ["pwd"]

    # Add defects4j to PATH
    new_cmds.append(f"export PATH={d4j_script_abs}:$PATH")

    # Set DEFECTS4J_URL for the defects4j shell script
    new_cmds.append(f"export DEFECTS4J_URL={d4j_url}")

    # Set D4J_LOCAL_WORKSPACE if provided
    if workspace:
        ws_abs = os.path.abspath(workspace)
        new_cmds.append(f"export D4J_LOCAL_WORKSPACE={ws_abs}")
        new_cmds.append(f"export D4J_CONTAINER_WORKSPACE=/workspace")

    # Create .gitignore to exclude build artifacts from the patch
    gitignore_cmd = r"""
# --- Create .gitignore to exclude build artifacts from patch ---
if [ ! -f .gitignore ] || ! grep -q '^build/' .gitignore 2>/dev/null; then
  cat >> .gitignore <<'GITIGNORE_EOF'
build/
build-tests/
*.class
.swe_state/
all_tests
failing_tests
?/
GITIGNORE_EOF
  git add .gitignore 2>/dev/null || true
  echo ".gitignore updated to exclude build artifacts"
fi
""".strip()
    new_cmds.append(gitignore_cmd)

    config["env"]["post_startup_commands"] = new_cmds

    os.makedirs(os.path.dirname(output_path) or ".", exist_ok=True)
    with open(output_path, "w") as f:
        yaml.dump(config, f, default_flow_style=False, sort_keys=False,
                  allow_unicode=True, width=200)
    return output_path


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--template", required=True)
    ap.add_argument("--output", required=True)
    ap.add_argument("--tools-local-dir", required=True)
    ap.add_argument("--defects4j-script-dir", required=True)
    ap.add_argument("--d4j-url", default="http://127.0.0.1:8090")
    ap.add_argument("--workspace", default="")
    args = ap.parse_args()
    out = resolve_config(
        args.template, args.output,
        tools_local_dir=args.tools_local_dir,
        defects4j_script_dir=args.defects4j_script_dir,
        d4j_url=args.d4j_url,
        workspace=args.workspace,
    )
    print(f"Generated: {out}")


if __name__ == "__main__":
    main()
