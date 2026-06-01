#!/usr/bin/env python3
"""
Tests for run_d4j.py: resume logic, folder naming, args saving.
Tests for analyze_root_cause_claude_multi.py: sweagent layout compatibility.

All tests use mocked filesystem and mocked d4j_client to run without Docker.
"""

import json
import os
import sys
import tempfile
import shutil
import unittest
from pathlib import Path
from unittest.mock import patch, MagicMock
from datetime import datetime

# ── Ensure the parent directory is on sys.path ──
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)


# ═══════════════════════════════════════════════════════════════════
#  Test: build_run_dir_name
# ═══════════════════════════════════════════════════════════════════

class TestBuildRunDirName(unittest.TestCase):
    """Test the run directory name builder encodes hyperparameters correctly."""

    def _import(self):
        from run_d4j import build_run_dir_name
        return build_run_dir_name

    def test_basic_direct_mode(self):
        fn = self._import()
        name = fn(model="claude-sonnet-4-20250514", max_cycles=30,
                  use_direct=True, bug_file="")
        self.assertEqual(name, "claude-sonnet-4-20250514_c30_direct_default")

    def test_sweagent_mode(self):
        fn = self._import()
        name = fn(model="claude-sonnet-4-20250514", max_cycles=50,
                  use_direct=False, bug_file="")
        self.assertEqual(name, "claude-sonnet-4-20250514_c50_sweagent_default")

    def test_bug_file_stem_extracted(self):
        fn = self._import()
        name = fn(model="gpt-4o", max_cycles=30,
                  use_direct=True, bug_file="bugs_114.txt")
        self.assertEqual(name, "gpt-4o_c30_direct_bugs_114")

    def test_bug_file_with_path(self):
        fn = self._import()
        name = fn(model="gpt-4o", max_cycles=20,
                  use_direct=True, bug_file="/data/configs/bugs.txt")
        self.assertEqual(name, "gpt-4o_c20_direct_bugs")

    def test_model_slash_replaced(self):
        fn = self._import()
        name = fn(model="Qwen/Qwen3.5-397B", max_cycles=40,
                  use_direct=True, bug_file="bugs_full.txt")
        self.assertEqual(name, "Qwen_Qwen3.5-397B_c40_direct_bugs_full")

    def test_model_colon_replaced(self):
        fn = self._import()
        name = fn(model="model:latest", max_cycles=10,
                  use_direct=False, bug_file="")
        self.assertEqual(name, "model_latest_c10_sweagent_default")

    def test_different_cycles_produce_different_dirs(self):
        fn = self._import()
        n1 = fn("claude-sonnet-4-20250514", 30, True, "bugs.txt")
        n2 = fn("claude-sonnet-4-20250514", 50, True, "bugs.txt")
        self.assertNotEqual(n1, n2)
        self.assertIn("c30", n1)
        self.assertIn("c50", n2)

    def test_different_bug_files_produce_different_dirs(self):
        fn = self._import()
        n1 = fn("gpt-4o", 30, True, "bugs.txt")
        n2 = fn("gpt-4o", 30, True, "bugs_114.txt")
        self.assertNotEqual(n1, n2)


# ═══════════════════════════════════════════════════════════════════
#  Test: _load_existing_result (resume logic)
# ═══════════════════════════════════════════════════════════════════

class TestLoadExistingResult(unittest.TestCase):
    """Test the resume checkpoint loader."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _import(self):
        from run_d4j import _load_existing_result
        return _load_existing_result

    def _write_result(self, data):
        path = os.path.join(self.tmpdir, "result.json")
        with open(path, "w") as f:
            json.dump(data, f)

    def test_no_file_returns_none(self):
        fn = self._import()
        self.assertIsNone(fn(self.tmpdir))

    def test_terminal_plausible_returns_data(self):
        fn = self._import()
        data = {"final_status": "plausible", "instance_id": "Chart_1"}
        self._write_result(data)
        result = fn(self.tmpdir)
        self.assertIsNotNone(result)
        self.assertEqual(result["final_status"], "plausible")

    def test_terminal_no_patch_returns_data(self):
        fn = self._import()
        data = {"final_status": "no_patch", "instance_id": "Chart_1"}
        self._write_result(data)
        self.assertIsNotNone(fn(self.tmpdir))

    def test_terminal_compile_fail_returns_data(self):
        fn = self._import()
        data = {"final_status": "compile_fail", "instance_id": "Chart_1"}
        self._write_result(data)
        self.assertIsNotNone(fn(self.tmpdir))

    def test_terminal_trigger_fail_returns_data(self):
        fn = self._import()
        data = {"final_status": "trigger_fail", "instance_id": "Chart_1"}
        self._write_result(data)
        self.assertIsNotNone(fn(self.tmpdir))

    def test_terminal_regression_fail_returns_data(self):
        fn = self._import()
        data = {"final_status": "regression_fail", "instance_id": "Chart_1"}
        self._write_result(data)
        self.assertIsNotNone(fn(self.tmpdir))

    def test_terminal_agent_failed_returns_data(self):
        fn = self._import()
        data = {"final_status": "agent_failed", "instance_id": "Chart_1"}
        self._write_result(data)
        self.assertIsNotNone(fn(self.tmpdir))

    def test_terminal_agent_timeout_returns_data(self):
        fn = self._import()
        data = {"final_status": "agent_timeout", "instance_id": "Chart_1"}
        self._write_result(data)
        self.assertIsNotNone(fn(self.tmpdir))

    def test_non_terminal_pending_returns_none(self):
        fn = self._import()
        data = {"final_status": "pending", "instance_id": "Chart_1"}
        self._write_result(data)
        self.assertIsNone(fn(self.tmpdir))

    def test_non_terminal_agent_started_returns_none(self):
        fn = self._import()
        data = {"final_status": "agent_started", "instance_id": "Chart_1"}
        self._write_result(data)
        self.assertIsNone(fn(self.tmpdir))

    def test_non_terminal_patch_produced_returns_none(self):
        fn = self._import()
        data = {"final_status": "patch_produced", "instance_id": "Chart_1"}
        self._write_result(data)
        self.assertIsNone(fn(self.tmpdir))

    def test_corrupt_json_returns_none(self):
        fn = self._import()
        path = os.path.join(self.tmpdir, "result.json")
        with open(path, "w") as f:
            f.write("not valid json {{{")
        self.assertIsNone(fn(self.tmpdir))

    def test_empty_file_returns_none(self):
        fn = self._import()
        path = os.path.join(self.tmpdir, "result.json")
        with open(path, "w") as f:
            f.write("")
        self.assertIsNone(fn(self.tmpdir))

    def test_missing_final_status_returns_none(self):
        fn = self._import()
        data = {"instance_id": "Chart_1"}
        self._write_result(data)
        self.assertIsNone(fn(self.tmpdir))


# ═══════════════════════════════════════════════════════════════════
#  Test: _save_run_args
# ═══════════════════════════════════════════════════════════════════

class TestSaveRunArgs(unittest.TestCase):
    """Test run args persistence for reproducibility."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_roundtrip(self):
        from run_d4j import _save_run_args
        args = {
            "model": "claude-sonnet-4-20250514",
            "max_cycles": 30,
            "use_direct": True,
            "bug_list": "bugs_114.txt",
        }
        _save_run_args(self.tmpdir, args)
        path = os.path.join(self.tmpdir, "args.json")
        self.assertTrue(os.path.exists(path))
        with open(path) as f:
            loaded = json.load(f)
        self.assertEqual(loaded["model"], "claude-sonnet-4-20250514")
        self.assertEqual(loaded["max_cycles"], 30)
        self.assertTrue(loaded["use_direct"])
        self.assertEqual(loaded["bug_list"], "bugs_114.txt")

    def test_overwrite_existing(self):
        from run_d4j import _save_run_args
        _save_run_args(self.tmpdir, {"v": 1})
        _save_run_args(self.tmpdir, {"v": 2})
        with open(os.path.join(self.tmpdir, "args.json")) as f:
            loaded = json.load(f)
        self.assertEqual(loaded["v"], 2)


# ═══════════════════════════════════════════════════════════════════
#  Test: _warmup_scope (parallel-safe warmup dirs)
# ═══════════════════════════════════════════════════════════════════

class TestWarmupScope(unittest.TestCase):
    """Test warmup scope generates unique, parallel-safe directory names."""

    def _import(self):
        from run_d4j import _warmup_scope
        return _warmup_scope

    def test_bug_list_file(self):
        fn = self._import()
        self.assertEqual(fn(bug_list_file="bugs_114.txt"), "warmup_bugs_114")

    def test_bug_list_with_path(self):
        fn = self._import()
        self.assertEqual(fn(bug_list_file="/data/configs/bugs.txt"), "warmup_bugs")

    def test_single_bug_spec(self):
        fn = self._import()
        self.assertEqual(fn(bugs_spec="Chart:1"), "warmup_Chart_1")

    def test_multi_bug_spec(self):
        fn = self._import()
        self.assertEqual(fn(bugs_spec="Chart:1,Lang:5"), "warmup_Chart_1_Lang_5")

    def test_empty_defaults(self):
        fn = self._import()
        self.assertEqual(fn(), "warmup_default")

    def test_different_bug_files_produce_different_scopes(self):
        fn = self._import()
        s1 = fn(bug_list_file="bugs.txt")
        s2 = fn(bug_list_file="bugs_114.txt")
        self.assertNotEqual(s1, s2)

    def test_different_bug_specs_produce_different_scopes(self):
        fn = self._import()
        s1 = fn(bugs_spec="Chart:1")
        s2 = fn(bugs_spec="Chart:10")
        self.assertNotEqual(s1, s2)

    def test_long_spec_gets_hashed(self):
        fn = self._import()
        long_spec = ",".join(f"Project{i}:{i}" for i in range(50))
        scope = fn(bugs_spec=long_spec)
        self.assertTrue(scope.startswith("warmup_mixed_"))
        self.assertLess(len(scope), 100)


class TestLoadCachedInstances(unittest.TestCase):
    """Test warmup caching logic."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _import(self):
        from run_d4j import _load_cached_instances
        return _load_cached_instances

    def test_no_manifest_returns_none(self):
        fn = self._import()
        self.assertIsNone(fn(self.tmpdir, [("Chart", 1)]))

    def test_matching_cache(self):
        fn = self._import()
        instances = [
            {"instance_id": "Chart_1", "project_id": "Chart", "bug_id": 1},
            {"instance_id": "Lang_5", "project_id": "Lang", "bug_id": 5},
        ]
        with open(os.path.join(self.tmpdir, "instances.json"), "w") as f:
            json.dump(instances, f)
        result = fn(self.tmpdir, [("Chart", 1), ("Lang", 5)])
        self.assertIsNotNone(result)
        self.assertEqual(len(result), 2)

    def test_partial_cache_returns_none(self):
        fn = self._import()
        instances = [{"instance_id": "Chart_1", "project_id": "Chart", "bug_id": 1}]
        with open(os.path.join(self.tmpdir, "instances.json"), "w") as f:
            json.dump(instances, f)
        # Expecting Chart_1 and Lang_5, but cache only has Chart_1
        result = fn(self.tmpdir, [("Chart", 1), ("Lang", 5)])
        self.assertIsNone(result)

    def test_superset_cache_accepted(self):
        fn = self._import()
        instances = [
            {"instance_id": "Chart_1", "project_id": "Chart", "bug_id": 1},
            {"instance_id": "Lang_5", "project_id": "Lang", "bug_id": 5},
        ]
        with open(os.path.join(self.tmpdir, "instances.json"), "w") as f:
            json.dump(instances, f)
        # Requesting only Chart_1, cache has both — OK
        result = fn(self.tmpdir, [("Chart", 1)])
        self.assertIsNotNone(result)

    def test_empty_manifest_returns_none(self):
        fn = self._import()
        with open(os.path.join(self.tmpdir, "instances.json"), "w") as f:
            json.dump([], f)
        self.assertIsNone(fn(self.tmpdir, [("Chart", 1)]))

    def test_corrupt_json_returns_none(self):
        fn = self._import()
        with open(os.path.join(self.tmpdir, "instances.json"), "w") as f:
            f.write("not json")
        self.assertIsNone(fn(self.tmpdir, [("Chart", 1)]))


# ═══════════════════════════════════════════════════════════════════
#  Test: Resume integration (run_instance with mocked agent)
# ═══════════════════════════════════════════════════════════════════

class TestRunInstanceResume(unittest.TestCase):
    """Test that run_instance skips already-completed instances."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    @patch("run_d4j.checkout")
    @patch("run_d4j.host_project_dir")
    def test_resume_skips_plausible(self, mock_host_dir, mock_checkout):
        """If result.json exists with plausible status, run_instance returns it without calling checkout."""
        from run_d4j import run_instance

        # Create the instance output dir with an existing result
        model_short = "test_model"
        instance_id = "Chart_1"
        inst_dir = os.path.join(self.tmpdir, "instances", model_short, instance_id)
        os.makedirs(inst_dir, exist_ok=True)
        existing = {
            "project_id": "Chart", "bug_id": 1,
            "instance_id": "Chart_1",
            "final_status": "plausible",
            "wall_time_s": 42.0,
            "patch_produced": True,
        }
        with open(os.path.join(inst_dir, "result.json"), "w") as f:
            json.dump(existing, f)

        instance = {
            "project_id": "Chart", "bug_id": 1,
            "instance_id": "Chart_1",
            "problem_statement": "Fix the bug",
        }
        result = run_instance(instance, self.tmpdir, model_name="test_model")

        self.assertEqual(result["final_status"], "plausible")
        # checkout should NOT have been called
        mock_checkout.assert_not_called()

    @patch("run_d4j.checkout")
    @patch("run_d4j.host_project_dir")
    def test_no_resume_for_pending(self, mock_host_dir, mock_checkout):
        """If result.json has 'pending' status, run_instance should NOT skip."""
        from run_d4j import run_instance

        model_short = "test_model"
        instance_id = "Chart_1"
        inst_dir = os.path.join(self.tmpdir, "instances", model_short, instance_id)
        os.makedirs(inst_dir, exist_ok=True)
        existing = {
            "project_id": "Chart", "bug_id": 1,
            "instance_id": "Chart_1",
            "final_status": "pending",
        }
        with open(os.path.join(inst_dir, "result.json"), "w") as f:
            json.dump(existing, f)

        # Mock checkout to fail so we don't go further
        mock_checkout.return_value = (1, "", "test mock failure")
        mock_host_dir.return_value = "/nonexistent"

        instance = {
            "project_id": "Chart", "bug_id": 1,
            "instance_id": "Chart_1",
            "problem_statement": "Fix the bug",
        }
        result = run_instance(instance, self.tmpdir, model_name="test_model")

        # checkout WAS called because pending is not terminal
        mock_checkout.assert_called_once()
        # Result should be agent_failed (checkout failed)
        self.assertEqual(result["final_status"], "agent_failed")


# ═══════════════════════════════════════════════════════════════════
#  Test: analyze_root_cause — sweagent layout collectors
# ═══════════════════════════════════════════════════════════════════

class TestAnalyzeCollectSweagentInstances(unittest.TestCase):
    """Test collect_from_sweagent_instances reads the instances/ layout."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.run_dir = Path(self.tmpdir)

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _make_instance(self, model, instance_id, result_data, patch="",
                       trace_records=None, log_text=""):
        inst_dir = self.run_dir / "instances" / model / instance_id
        inst_dir.mkdir(parents=True, exist_ok=True)
        with open(inst_dir / "result.json", "w") as f:
            json.dump(result_data, f)
        if patch:
            (inst_dir / "patch.diff").write_text(patch)
        if trace_records:
            with open(inst_dir / f"{instance_id}_trace.jsonl", "w") as f:
                for rec in trace_records:
                    f.write(json.dumps(rec) + "\n")
        if log_text:
            (inst_dir / "agent_output.log").write_text(log_text)
        return inst_dir

    def test_basic_collection(self):
        from analyze_root_cause_claude_multi import collect_from_sweagent_instances
        self._make_instance("claude_model", "Chart_1", {
            "project_id": "Chart", "bug_id": 1,
            "instance_id": "Chart_1",
            "final_status": "compile_fail",
            "compile_pass": False,
            "patch_produced": True,
        }, patch="diff --git a/foo\n+fix")

        cases = collect_from_sweagent_instances(self.run_dir, True, set())
        self.assertEqual(len(cases), 1)
        self.assertEqual(cases[0].instance_id, "Chart_1")
        self.assertEqual(cases[0].final_status, "compile_fail")
        self.assertIn("diff --git", cases[0].patch_text)

    def test_excludes_plausible_by_default(self):
        from analyze_root_cause_claude_multi import collect_from_sweagent_instances
        self._make_instance("model", "Chart_2", {
            "project_id": "Chart", "bug_id": 2,
            "instance_id": "Chart_2",
            "final_status": "plausible",
            "regression_pass": True,
        })
        cases = collect_from_sweagent_instances(self.run_dir, False, set())
        self.assertEqual(len(cases), 0)

    def test_includes_plausible_when_requested(self):
        from analyze_root_cause_claude_multi import collect_from_sweagent_instances
        self._make_instance("model", "Chart_2", {
            "project_id": "Chart", "bug_id": 2,
            "instance_id": "Chart_2",
            "final_status": "plausible",
            "regression_pass": True,
        })
        cases = collect_from_sweagent_instances(self.run_dir, True, set())
        self.assertEqual(len(cases), 1)

    def test_excludes_already_seen(self):
        from analyze_root_cause_claude_multi import collect_from_sweagent_instances
        self._make_instance("model", "Chart_3", {
            "project_id": "Chart", "bug_id": 3,
            "instance_id": "Chart_3",
            "final_status": "no_patch",
        })
        cases = collect_from_sweagent_instances(self.run_dir, True, {"Chart_3"})
        self.assertEqual(len(cases), 0)

    def test_trace_summary_included_in_log(self):
        from analyze_root_cause_claude_multi import collect_from_sweagent_instances
        trace = [
            {"type": "session_start", "instance_id": "Chart_5"},
            {"type": "cycle", "cycle": 1, "action": "search", "action_ok": True,
             "edit_count": 0},
            {"type": "cycle", "cycle": 2, "action": "edit_file", "action_ok": True,
             "edit_count": 1, "command": "sed -i 's/a/b/' F.java"},
            {"type": "session_end", "instance_id": "Chart_5",
             "total_cycles": 10, "max_cycles": 30,
             "compile_successes": 3, "compile_attempts": 5,
             "test_successes": 1, "test_attempts": 4,
             "edit_count": 6, "revert_count": 2,
             "patch_proposals": 3, "all_pass": False, "patch_produced": True,
             "patch_proposal_details": []},
        ]
        self._make_instance("model", "Chart_5", {
            "project_id": "Chart", "bug_id": 5,
            "instance_id": "Chart_5",
            "final_status": "trigger_fail",
        }, trace_records=trace, log_text="some log output")

        cases = collect_from_sweagent_instances(self.run_dir, True, set())
        self.assertEqual(len(cases), 1)
        # Trace summary is now in a dedicated field
        self.assertIn("10/30 cycles", cases[0].trace_summary)
        self.assertIn("compile=3/5", cases[0].trace_summary)
        self.assertIn("edits=6", cases[0].trace_summary)
        self.assertIn("Action flow:", cases[0].trace_summary)
        self.assertIn("First edit", cases[0].trace_summary)

    def test_multiple_models_multiple_instances(self):
        from analyze_root_cause_claude_multi import collect_from_sweagent_instances
        self._make_instance("model_a", "Chart_1", {
            "project_id": "Chart", "bug_id": 1,
            "instance_id": "Chart_1",
            "final_status": "no_patch",
        })
        self._make_instance("model_b", "Lang_5", {
            "project_id": "Lang", "bug_id": 5,
            "instance_id": "Lang_5",
            "final_status": "compile_fail",
        })
        cases = collect_from_sweagent_instances(self.run_dir, True, set())
        self.assertEqual(len(cases), 2)
        ids = {c.instance_id for c in cases}
        self.assertEqual(ids, {"Chart_1", "Lang_5"})

    def test_no_instances_dir(self):
        from analyze_root_cause_claude_multi import collect_from_sweagent_instances
        cases = collect_from_sweagent_instances(self.run_dir, True, set())
        self.assertEqual(len(cases), 0)


class TestAnalyzeCollectTokenStatsSweagent(unittest.TestCase):
    """Test collect_token_stats reads from sweagent trace.jsonl files."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.run_dir = Path(self.tmpdir)

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_reads_trace_jsonl(self):
        from analyze_root_cause_claude_multi import collect_token_stats
        inst_dir = self.run_dir / "instances" / "model" / "Chart_1"
        inst_dir.mkdir(parents=True)
        trace = [
            {"type": "session_start", "instance_id": "Chart_1"},
            {"type": "cycle", "cycle": 1, "action": "search"},
            {"type": "cycle", "cycle": 2, "action": "edit_file"},
            {"type": "cycle", "cycle": 3, "action": "d4j_compile"},
            {"type": "session_end", "instance_id": "Chart_1",
             "total_cycles": 3, "patch_produced": True},
        ]
        with open(inst_dir / "Chart_1_trace.jsonl", "w") as f:
            for rec in trace:
                f.write(json.dumps(rec) + "\n")

        stats, prompt, completion = collect_token_stats(self.run_dir)
        self.assertIn("Chart_1", stats)
        self.assertTrue(stats["Chart_1"].has_patch_in_raw)
        # 3 cycle records with non-error actions
        self.assertEqual(stats["Chart_1"].num_calls, 3)

    def test_prefers_output_jsonl_over_trace(self):
        """If output.jsonl exists (agentless), those instances are already seen."""
        from analyze_root_cause_claude_multi import collect_token_stats
        # Create output.jsonl at top level
        (self.run_dir / "output.jsonl").write_text(
            json.dumps({"instance_id": "Chart_1", "traj": [], "raw_output": []}) + "\n"
        )
        # Also create trace file for same instance
        inst_dir = self.run_dir / "instances" / "model" / "Chart_1"
        inst_dir.mkdir(parents=True)
        with open(inst_dir / "Chart_1_trace.jsonl", "w") as f:
            f.write(json.dumps({"type": "cycle", "action": "search"}) + "\n")

        stats, _, _ = collect_token_stats(self.run_dir)
        # Should exist from output.jsonl
        self.assertIn("Chart_1", stats)
        # Should have 0 calls (output.jsonl had empty traj)
        self.assertEqual(stats["Chart_1"].num_calls, 0)


class TestAnalyzeLoadRunMetadata(unittest.TestCase):
    """Test load_run_metadata reads from both layouts."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.run_dir = Path(self.tmpdir)

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_reads_args_json(self):
        from analyze_root_cause_claude_multi import load_run_metadata
        args = {"model": "test", "max_cycles": 30}
        (self.run_dir / "args.json").write_text(json.dumps(args))
        meta = load_run_metadata(self.run_dir)
        self.assertEqual(meta["args"]["model"], "test")

    def test_synthesizes_from_instance_results(self):
        from analyze_root_cause_claude_multi import load_run_metadata
        # No final_results file, but has instance result.json files
        inst_dir = self.run_dir / "instances" / "model" / "Chart_1"
        inst_dir.mkdir(parents=True)
        result = {"instance_id": "Chart_1", "final_status": "plausible"}
        (inst_dir / "result.json").write_text(json.dumps(result))
        meta = load_run_metadata(self.run_dir)
        self.assertEqual(len(meta["final_results"]), 1)
        self.assertEqual(meta["final_results"][0]["instance_id"], "Chart_1")

    def test_prefers_final_results_file(self):
        from analyze_root_cause_claude_multi import load_run_metadata
        # Has both a final_results file and instance results
        final = [
            {"instance_id": "Chart_1", "final_status": "plausible"},
            {"instance_id": "Chart_2", "final_status": "no_patch"},
        ]
        (self.run_dir / "model_final_results.json").write_text(json.dumps(final))
        inst_dir = self.run_dir / "instances" / "model" / "Chart_1"
        inst_dir.mkdir(parents=True)
        (inst_dir / "result.json").write_text(
            json.dumps({"instance_id": "Chart_1", "final_status": "plausible"}))
        meta = load_run_metadata(self.run_dir)
        # Should use the final_results file (has 2 entries)
        self.assertEqual(len(meta["final_results"]), 2)


# ═══════════════════════════════════════════════════════════════════
#  Test: collect_cases integrates all collectors
# ═══════════════════════════════════════════════════════════════════

class TestAnalyzeCollectCasesIntegration(unittest.TestCase):
    """Test that collect_cases finds cases from sweagent instances layout."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.run_dir = Path(self.tmpdir)

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_finds_sweagent_instances(self):
        from analyze_root_cause_claude_multi import collect_cases
        inst_dir = self.run_dir / "instances" / "model" / "Chart_1"
        inst_dir.mkdir(parents=True)
        (inst_dir / "result.json").write_text(json.dumps({
            "project_id": "Chart", "bug_id": 1,
            "instance_id": "Chart_1",
            "final_status": "compile_fail",
            "compile_pass": False,
        }))
        cases = collect_cases(self.run_dir, True)
        self.assertEqual(len(cases), 1)
        self.assertEqual(cases[0].instance_id, "Chart_1")

    def test_no_duplicates_between_per_bug_and_instances(self):
        """If same instance_id exists in both per_bug/ and instances/, only one is collected."""
        from analyze_root_cause_claude_multi import collect_cases

        # per_bug layout
        per_bug_dir = self.run_dir / "per_bug" / "Chart_1"
        per_bug_dir.mkdir(parents=True)
        (per_bug_dir / "result.json").write_text(json.dumps({
            "project_id": "Chart", "bug_id": 1,
            "instance_id": "Chart_1",
            "final_status": "no_patch",
            "patch_produced": False,
        }))

        # instances layout (same instance)
        inst_dir = self.run_dir / "instances" / "model" / "Chart_1"
        inst_dir.mkdir(parents=True)
        (inst_dir / "result.json").write_text(json.dumps({
            "project_id": "Chart", "bug_id": 1,
            "instance_id": "Chart_1",
            "final_status": "no_patch",
        }))

        cases = collect_cases(self.run_dir, True)
        # Should only have 1 case, not 2
        self.assertEqual(len(cases), 1)


# ═══════════════════════════════════════════════════════════════════
#  Test: infer_status_from_result
# ═══════════════════════════════════════════════════════════════════

class TestInferStatusFromResult(unittest.TestCase):

    def test_plausible(self):
        from analyze_root_cause_claude_multi import infer_status_from_result
        r = {"final_status": "plausible"}
        self.assertEqual(infer_status_from_result(r), "plausible")

    def test_no_patch(self):
        from analyze_root_cause_claude_multi import infer_status_from_result
        r = {"final_status": "", "patch_produced": False}
        self.assertEqual(infer_status_from_result(r), "no_patch")

    def test_compile_fail(self):
        from analyze_root_cause_claude_multi import infer_status_from_result
        r = {"final_status": "", "compile_pass": False}
        self.assertEqual(infer_status_from_result(r), "compile_fail")

    def test_trigger_fail(self):
        from analyze_root_cause_claude_multi import infer_status_from_result
        r = {"final_status": "", "trigger_pass": False}
        self.assertEqual(infer_status_from_result(r), "trigger_fail")

    def test_regression_fail(self):
        from analyze_root_cause_claude_multi import infer_status_from_result
        r = {"final_status": "", "trigger_pass": True, "regression_pass": False}
        self.assertEqual(infer_status_from_result(r), "trigger_pass_regression_fail")

    def test_error_category(self):
        from analyze_root_cause_claude_multi import infer_status_from_result
        r = {"final_status": "", "error_category": "agent_crash"}
        self.assertEqual(infer_status_from_result(r), "error")


# ═══════════════════════════════════════════════════════════════════
#  Test: new_result structure
# ═══════════════════════════════════════════════════════════════════

class TestNewResult(unittest.TestCase):

    def test_structure(self):
        from run_d4j import new_result
        r = new_result("Chart", 1)
        self.assertEqual(r["project_id"], "Chart")
        self.assertEqual(r["bug_id"], 1)
        self.assertEqual(r["instance_id"], "Chart_1")
        self.assertEqual(r["final_status"], "pending")
        self.assertFalse(r["patch_produced"])
        self.assertIsNone(r["compile_pass"])


# ═══════════════════════════════════════════════════════════════════
#  Test: run_batch resume behavior
# ═══════════════════════════════════════════════════════════════════

class TestRunBatchResume(unittest.TestCase):
    """Test that run_batch correctly resumes and collects already-done results."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    @patch("run_d4j.checkout")
    @patch("run_d4j.host_project_dir")
    def test_batch_collects_resumed_results(self, mock_host, mock_checkout):
        from run_d4j import run_batch

        # Pre-create a completed result for instance 1
        model_short = "test_model"
        inst_dir = os.path.join(self.tmpdir, "instances", model_short, "Chart_1")
        os.makedirs(inst_dir, exist_ok=True)
        done_result = {
            "project_id": "Chart", "bug_id": 1,
            "instance_id": "Chart_1",
            "final_status": "plausible",
            "wall_time_s": 100.0,
            "patch_produced": True,
        }
        with open(os.path.join(inst_dir, "result.json"), "w") as f:
            json.dump(done_result, f)

        # Instance 2 will fail at checkout
        mock_checkout.return_value = (1, "", "checkout failed")
        mock_host.return_value = "/nonexistent"

        instances = [
            {"project_id": "Chart", "bug_id": 1, "instance_id": "Chart_1",
             "problem_statement": "fix it"},
            {"project_id": "Chart", "bug_id": 2, "instance_id": "Chart_2",
             "problem_statement": "fix it too"},
        ]

        results = run_batch(instances, self.tmpdir, model_name="test_model",
                          max_instances=0)

        self.assertEqual(len(results), 2)
        # First should be resumed
        self.assertEqual(results[0]["final_status"], "plausible")
        # Second should have been attempted (checkout fails → agent_failed)
        self.assertEqual(results[1]["final_status"], "agent_failed")
        # checkout was called only for instance 2
        self.assertEqual(mock_checkout.call_count, 1)


# ═══════════════════════════════════════════════════════════════════
#  Test: Markdown rendering includes run config
# ═══════════════════════════════════════════════════════════════════

class TestRenderMarkdownConfig(unittest.TestCase):
    """Test that the rendered report includes run hyperparameters."""

    def test_config_in_header(self):
        from analyze_root_cause_claude_multi import (
            render_markdown, Classification, aggregate
        )
        # Minimal test data
        cls = [Classification(
            instance_id="Chart_1", sample_id=0,
            project_id="Chart", bug_id="1",
            status="compile_fail", major_category="Compile-time breakage introduced by patch",
            minor_category="syntax error",
            reason_summary="Missing semicolon",
            confidence=4, quality_score=4,
        )]
        agg = aggregate(cls)
        meta = {
            "summary": {},
            "final_results": [{"instance_id": "Chart_1", "final_status": "compile_fail"}],
            "args": {
                "model": "claude-sonnet-4-20250514",
                "max_cycles": 30,
                "use_direct": True,
                "bug_list": "bugs_114.txt",
            },
        }

        class FakeArgs:
            model = "sonnet"
            include_plausible = False

        md = render_markdown(
            Path("/fake/run"),
            cls, agg, meta,
            token_stats={}, all_prompt=[], all_completion=[],
            args=FakeArgs(),
        )

        self.assertIn("Run config", md)
        self.assertIn("claude-sonnet-4-20250514", md)
        self.assertIn("max_cycles=30", md)
        self.assertIn("mode=direct", md)
        self.assertIn("bugs_114.txt", md)


# ═══════════════════════════════════════════════════════════════════
#  Test: summarize_trace
# ═══════════════════════════════════════════════════════════════════

class TestSummarizeTrace(unittest.TestCase):
    """Test the trajectory summarizer."""

    def test_basic_trace(self):
        from analyze_root_cause_claude_multi import summarize_trace
        records = [
            {"type": "session_start", "instance_id": "Chart_1", "max_cycles": 30},
            {"type": "cycle", "cycle": 1, "action": "search", "action_ok": True,
             "edit_count": 0, "output_preview": "found results"},
            {"type": "cycle", "cycle": 2, "action": "view_file", "action_ok": True,
             "edit_count": 0, "output_preview": "source code"},
            {"type": "cycle", "cycle": 3, "action": "edit_file", "action_ok": True,
             "edit_count": 1, "command": "sed -i 's/old/new/' Foo.java"},
            {"type": "cycle", "cycle": 4, "action": "d4j_compile", "action_ok": True,
             "output_preview": "OK"},
            {"type": "cycle", "cycle": 5, "action": "d4j_test_relevant", "action_ok": True,
             "output_preview": "Failing tests: 0\\nOK"},
            {"type": "session_end", "instance_id": "Chart_1",
             "total_cycles": 5, "max_cycles": 30,
             "compile_successes": 1, "compile_attempts": 1,
             "test_successes": 1, "test_attempts": 1,
             "edit_count": 1, "revert_count": 0,
             "patch_proposals": 1, "all_pass": True, "patch_produced": True,
             "patch_proposal_details": [
                 {"cycle": 3, "command": "sed -i 's/old/new/'", "diff_stat": "1 file changed"}
             ]},
        ]
        summary = summarize_trace(records)
        self.assertIn("5/30 cycles", summary)
        self.assertIn("compile=1/1", summary)
        self.assertIn("ALL TESTS PASSED", summary)
        self.assertIn("Action flow:", summary)
        self.assertIn("search", summary)
        self.assertIn("First edit", summary)

    def test_empty_records(self):
        from analyze_root_cause_claude_multi import summarize_trace
        self.assertEqual(summarize_trace([]), "")

    def test_stuck_detection(self):
        from analyze_root_cause_claude_multi import summarize_trace
        records = [
            {"type": "session_start", "instance_id": "X_1"},
            {"type": "cycle", "cycle": 1, "action": "search", "action_ok": True,
             "stuck_intervention": True},
            {"type": "session_end", "instance_id": "X_1",
             "total_cycles": 1, "max_cycles": 30,
             "compile_successes": 0, "compile_attempts": 0,
             "test_successes": 0, "test_attempts": 0,
             "edit_count": 0, "revert_count": 0,
             "patch_proposals": 0, "all_pass": False, "patch_produced": False},
        ]
        summary = summarize_trace(records)
        self.assertIn("STUCK intervention", summary)

    def test_compile_fail_reported(self):
        from analyze_root_cause_claude_multi import summarize_trace
        records = [
            {"type": "session_start", "instance_id": "X_1"},
            {"type": "cycle", "cycle": 1, "action": "d4j_compile", "action_ok": False,
             "output_preview": "BUILD FAILED: missing symbol"},
            {"type": "session_end", "instance_id": "X_1",
             "total_cycles": 1, "max_cycles": 30,
             "compile_successes": 0, "compile_attempts": 1,
             "test_successes": 0, "test_attempts": 0,
             "edit_count": 0, "revert_count": 0,
             "patch_proposals": 0, "all_pass": False, "patch_produced": False},
        ]
        summary = summarize_trace(records)
        self.assertIn("Compile FAIL", summary)

    def test_action_compression(self):
        from analyze_root_cause_claude_multi import summarize_trace
        records = [
            {"type": "session_start", "instance_id": "X_1"},
            {"type": "cycle", "cycle": 1, "action": "search"},
            {"type": "cycle", "cycle": 2, "action": "search"},
            {"type": "cycle", "cycle": 3, "action": "search"},
            {"type": "cycle", "cycle": 4, "action": "edit_file",
             "edit_count": 1, "command": "sed -i 's/a/b/' F.java"},
            {"type": "session_end", "instance_id": "X_1",
             "total_cycles": 4, "max_cycles": 30,
             "compile_successes": 0, "compile_attempts": 0,
             "test_successes": 0, "test_attempts": 0,
             "edit_count": 1, "revert_count": 0,
             "patch_proposals": 0, "all_pass": False, "patch_produced": False},
        ]
        summary = summarize_trace(records)
        self.assertIn("searchx3", summary)


# ═══════════════════════════════════════════════════════════════════
#  Test: trace_summary field in Case and rendering
# ═══════════════════════════════════════════════════════════════════

class TestTraceSummaryInMarkdown(unittest.TestCase):
    """Test that trace summaries appear in the rendered report."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.run_dir = Path(self.tmpdir)

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_trace_rendered_in_per_instance(self):
        from analyze_root_cause_claude_multi import (
            render_markdown, Classification, Case, aggregate
        )
        cls = [Classification(
            instance_id="Chart_1", sample_id=0,
            project_id="Chart", bug_id="1",
            status="no_patch", major_category="No patch generated",
            minor_category="analysis paralysis",
            reason_summary="Model looped without editing",
            confidence=5, quality_score=2,
        )]
        cases = [Case(
            instance_id="Chart_1", sample_id=0,
            project_id="Chart", bug_id="1",
            final_status="no_patch",
            trace_summary="Trajectory: 100/100 cycles used\nStats: compile=7/7, test=0/21\nAction flow: searchx3 → view_filex2 → edit_file → d4j_compile",
        )]
        agg = aggregate(cls)
        meta = {"summary": {}, "final_results": [], "args": {}}

        class FakeArgs:
            model = "test"
            include_plausible = False

        md = render_markdown(
            self.run_dir, cls, agg, meta,
            token_stats={}, all_prompt=[], all_completion=[],
            args=FakeArgs(), cases=cases,
        )
        self.assertIn("Agent trajectory", md)
        self.assertIn("100/100 cycles", md)
        self.assertIn("compile=7/7", md)
        self.assertIn("searchx3", md)


if __name__ == "__main__":
    unittest.main()
