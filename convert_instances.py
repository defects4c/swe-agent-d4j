#!/usr/bin/env python3
"""
convert_instances.py — Convert warmup instances.json to SWE-agent batch format.

SWE-agent expects SimpleBatchInstance format for InstancesFromFile:
  { instance_id, problem_statement, image_name, repo_name, base_commit, extra_fields }

Usage:
    python convert_instances.py warmup_out/instances.json --output swe_agent_instances.json
    sweagent run-batch --instances.type file --instances.path swe_agent_instances.json ...
"""

import argparse
import json
import sys


def convert(input_path: str, output_path: str, image_name: str = "defects4j-service"):
    with open(input_path) as f:
        instances = json.load(f)

    swe_instances = []
    for inst in instances:
        project = inst.get("project_id", "")
        bug_id = inst.get("bug_id", 0)
        repo_path = inst.get("repo_path", f"/workspace/{project.lower()}_{bug_id}_buggy")

        swe_inst = {
            "instance_id": inst.get("instance_id", f"{project}_{bug_id}"),
            "problem_statement": inst.get("problem_statement", ""),
            "image_name": image_name,
            "repo_name": repo_path,
            "base_commit": "HEAD",
            "extra_fields": {
                "project_id": project,
                "bug_id": bug_id,
            }
        }
        swe_instances.append(swe_inst)

    with open(output_path, "w") as f:
        json.dump(swe_instances, f, indent=2)

    print(f"Converted {len(swe_instances)} instances -> {output_path}")


def main():
    ap = argparse.ArgumentParser(description="Convert instances to SWE-agent batch format")
    ap.add_argument("input", help="Input instances.json from warmup")
    ap.add_argument("--output", "-o", default="swe_agent_instances.json")
    ap.add_argument("--image", default="defects4j-service", help="Docker image name")
    args = ap.parse_args()
    convert(args.input, args.output, args.image)


if __name__ == "__main__":
    main()
