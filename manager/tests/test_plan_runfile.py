"""Tests for separate spec and run-file planning."""
import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from dispatch.am_run import load_run_file
from dispatch.plan_runfile import plan_spec_and_runfile
from dispatch.projects import add_project, add_project_check
from dispatch.runfile import check_run_file

ROOT = Path(__file__).resolve().parents[1]
ROLE = {"lane": "opus", "model": "opus", "no_thinking_model_available": False}
FIXED = "raise SystemExit(am_run.main(__file__))\n"


class PlanRunFileTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "init", str(self.repo)], check=True, capture_output=True)
        self.state = self.root / "state"
        self.checks = self.root / "checks"
        self.out = self.root / "out"
        add_project(self.state, self.repo)
        saved = {key: os.environ.pop(key) for key in ("WORKER_HUB_JOB", "DISPATCH_PACKET") if key in os.environ}
        try:
            for name in ("unit", "suite"):
                add_project_check(self.state, self.repo, name, argv=[sys.executable, "-V"], checks_dir=self.checks)
        finally:
            os.environ.update(saved)
        self.reply = {"spec_markdown": "# Spec\n", "runfile": {
            "PROJECT": "wrong project", "BRANCH": "feature", "CONTEXT_FILES": [], "LIMITS": [],
            "STEPS": [{"id": "one", "text": "Implement", "scope": ["src"], "checks": ["unit"], "evidence": []}]},
            "checks_user_must_add": []}
        patcher = mock.patch("dispatch.engine.submit_packet", side_effect=AssertionError("worker launched"))
        patcher.start()
        self.addCleanup(patcher.stop)

    def plan(self, replies):
        pending = iter(replies)
        prompts = []
        def call(role, prompt, stage):
            prompts.append(prompt)
            return next(pending)
        result = plan_spec_and_runfile("Make a change", name="example", out_dir=self.out,
                                       project_path=self.repo, state_dir=self.state, checks_dir=self.checks,
                                       call_fn=call, role_decision=ROLE)
        return result, prompts

    def test_good_reply_and_dropped_checks(self):
        reply = copy.deepcopy(self.reply)
        reply["runfile"]["CHECKS"] = {"bad": "command"}
        result, prompts = self.plan([reply])
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["attempts"], 1)
        path = Path(result["runfile_path"])
        self.assertTrue(Path(result["spec_path"]).is_file())
        self.assertTrue(path.is_file())
        self.assertTrue(check_run_file(path, state_dir=self.state, checks_dir=self.checks)["ok"])
        data = load_run_file(path)
        self.assertEqual(data["PROJECT"], str(self.repo.resolve()))
        self.assertNotIn("CHECKS", data)
        self.assertTrue(path.read_text(encoding="utf-8").endswith(FIXED))
        self.assertIn("## Check names", prompts[0])

    def test_repair_unknown_check(self):
        bad = copy.deepcopy(self.reply)
        bad["runfile"]["STEPS"][0]["checks"] = ["unknown"]
        result, prompts = self.plan([bad, self.reply])
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["attempts"], 2)
        self.assertIn("unknown_check: Unknown check: unknown", prompts[1])

    def test_twice_bad_removes_runfile(self):
        bad = copy.deepcopy(self.reply)
        bad["runfile"]["STEPS"][0]["checks"] = ["unknown"]
        result, _ = self.plan([bad, bad])
        self.assertFalse(result["ok"])
        self.assertEqual(result["stage"], "runfile_check")
        self.assertEqual(result["attempts"], 2)
        self.assertFalse((self.out / "example.run.py").exists())

    def test_missing_checks_writes_only_spec(self):
        reply = copy.deepcopy(self.reply)
        reply["checks_user_must_add"] = ["integration"]
        result, _ = self.plan([reply])
        self.assertFalse(result["ok"])
        self.assertEqual(result["stage"], "checks")
        self.assertEqual(result["checks_user_must_add"], ["integration"])
        self.assertTrue((self.out / "example.md").is_file())
        self.assertFalse((self.out / "example.run.py").exists())

    def test_non_json_then_good(self):
        result, prompts = self.plan(["not JSON", self.reply])
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["attempts"], 2)
        self.assertIn("reply_format:", prompts[1])

    def test_design_prompt(self):
        text = (ROOT / "dispatch" / "prompts" / "design_runfile.md").read_text(encoding="utf-8")
        for phrase in ("Write the spec first", "passing tree", "what done leaves behind",
                       "Use only the check names given", "runners must leave alone", "Return the spec and run-file data"):
            self.assertIn(phrase, text)

    def test_cli_missing_name(self):
        proc = subprocess.run([sys.executable, "-B", "-m", "dispatch", "plan", "--runfile",
                               "--prompt", "task", "--workspace", str(self.repo)],
                              cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 2, proc.stderr)


if __name__ == "__main__":
    unittest.main()
