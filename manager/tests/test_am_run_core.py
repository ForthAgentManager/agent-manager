import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from dispatch import am_run


class ScriptedRunner:
    lane = "test"
    model = "mock"

    def __init__(self, actions):
        self.actions = iter(actions)
        self.prompts = []
        self.sessions = []

    def start(self, prompt):
        self.prompts.append(prompt)
        next(self.actions)()
        return "same-session", ""

    def resume(self, session_id, message):
        self.sessions.append(session_id)
        self.prompts.append(message)
        next(self.actions)()
        return ""


class RunTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.git("init")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test" + "@" + "example.invalid")
        self.git("config", "core.autocrlf", "false")
        (self.repo / "initial").write_text("initial", encoding="utf-8")
        self.git("add", ".")
        self.git("commit", "-m", "initial")
        self.path = self.root / "sample.run.py"
        self.script = self.root / "check.py"
        self.script.write_text("print('1 passed')\n", encoding="utf-8")
        self.checks = {"suite": {"argv": [sys.executable, str(self.script)]}}

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.repo, check=True, capture_output=True, text=True).stdout

    def step(self, sid="one", **kwargs):
        step = {"id": sid, "text": "Make a change", "scope": ["allowed"], "checks": ["suite"], "evidence": []}
        step.update(kwargs)
        return step

    def write_run(self, steps, **kwargs):
        data = {"PROJECT": str(self.repo), "BRANCH": "test", "CONTEXT_FILES": [], "LIMITS": [], "STEPS": steps, "NUDGES": 1, "CHECKS": self.checks}
        data.update(kwargs)
        self.path.write_text("\n".join(f"{key} = {value!r}" for key, value in data.items()) + "\nraise SystemExit(am_run.main(__file__))\n", encoding="utf-8")

    def commit(self, name="allowed", text="change"):
        (self.repo / name).write_text(text, encoding="utf-8")
        self.git("add", name)
        self.git("commit", "-m", "change")

    def records(self):
        return [json.loads(line) for line in (self.root / "sample.run.jsonl").read_text(encoding="utf-8").splitlines()]

    def test_clean_run_and_logging(self):
        self.write_run([self.step(evidence=["allowed"])])
        runner = ScriptedRunner([self.commit])
        self.assertEqual(am_run.run(self.path, runner), 0)
        record = self.records()[0]
        self.assertEqual(record["status"], "finished")
        self.assertTrue(record["ok"])
        self.assertEqual(record["nudges"], 0)
        self.assertEqual(len(record["commits"]), 1)
        self.assertEqual((record["lane"], record["model"], record["problem"]), ("test", "mock", None))
        self.assertIn("finished", (self.root / "sample.run.log").read_text(encoding="utf-8"))
        self.assertIn(am_run.NORTON_RULE, runner.prompts[0])

    def test_nudge_same_session_and_norton(self):
        self.write_run([self.step()])
        def dirty():
            (self.repo / "initial").write_text("dirty", encoding="utf-8")
        def fix():
            self.git("checkout", "--", "initial")
            self.commit()
        runner = ScriptedRunner([dirty, fix])
        self.assertEqual(am_run.run(self.path, runner), 0)
        self.assertEqual(self.records()[0]["nudges"], 1)
        self.assertEqual(runner.sessions, ["same-session"])
        self.assertIn("uncommitted tracked changes", runner.prompts[1])
        self.assertTrue(all(am_run.NORTON_RULE in prompt for prompt in runner.prompts))

    def test_gave_up_continues_and_dependency_skips(self):
        self.write_run([self.step(), self.step("dependent", after=["one"]), self.step("next")])
        runner = ScriptedRunner([lambda: None, lambda: None, self.commit])
        self.assertEqual(am_run.run(self.path, runner), 0)
        self.assertEqual([r["status"] for r in self.records()], ["gave_up", "skipped", "finished"])

    def test_failed_build_halts(self):
        self.script.write_text("raise SystemExit(1)\n", encoding="utf-8")
        self.write_run([self.step(), self.step("next")], BUILD_CHECK="suite")
        runner = ScriptedRunner([self.commit, lambda: None])
        self.assertEqual(am_run.run(self.path, runner), 1)
        self.assertEqual(self.records()[0]["status"], "halted")
        self.assertEqual(len(self.records()), 1)

    def test_quota_on_resume_does_not_count_nudge(self):
        self.write_run([self.step()])
        def quota():
            raise am_run.QuotaExceeded("quota")
        self.assertEqual(am_run.run(self.path, ScriptedRunner([lambda: None, quota])), 2)
        self.assertEqual((self.records()[0]["status"], self.records()[0]["nudges"]), ("quota", 0))

    def test_quota_on_start(self):
        self.write_run([self.step()])
        def quota():
            raise am_run.QuotaExceeded("quota")
        self.assertEqual(am_run.run(self.path, ScriptedRunner([quota])), 2)
        self.assertEqual(self.records()[0]["nudges"], 0)

    def test_restart_and_unknown_step(self):
        self.write_run([self.step(), self.step("two")])
        self.assertEqual(am_run.run(self.path, ScriptedRunner([self.commit]), first_step="two"), 0)
        self.assertEqual([r["step"] for r in self.records()], ["two"])
        self.assertEqual(am_run.run(self.path, ScriptedRunner([]), first_step="missing"), 5)

    def test_out_of_scope_and_missing_evidence(self):
        self.write_run([self.step(evidence=["missing"])])
        runner = ScriptedRunner([lambda: self.commit("outside"), lambda: None])
        self.assertEqual(am_run.run(self.path, runner), 0)
        record = self.records()[0]
        self.assertEqual(record["status"], "gave_up")
        self.assertIn("out-of-scope", record["problem"])
        self.assertIn("missing tracked evidence", record["problem"])

    def test_new_tests_count_rises(self):
        self.write_run([self.step(new_tests=True)], SUITE_CHECK="suite")
        def action():
            self.commit()
            self.script.write_text("print('2 passed')\n", encoding="utf-8")
        self.assertEqual(am_run.run(self.path, ScriptedRunner([action])), 0)
        self.assertEqual(self.records()[0]["status"], "finished")

    def test_new_tests_count_unchanged_fails(self):
        self.write_run([self.step(new_tests=True)], SUITE_CHECK="suite")
        self.assertEqual(am_run.run(self.path, ScriptedRunner([self.commit, lambda: None])), 0)
        self.assertIn("count did not rise", self.records()[0]["problem"])

    def test_suite_failure_halts(self):
        self.script.write_text("raise SystemExit(1)\n", encoding="utf-8")
        self.write_run([self.step(), self.step("next")], SUITE_CHECK="suite")
        self.assertEqual(am_run.run(self.path, ScriptedRunner([self.commit, lambda: None])), 1)
        self.assertEqual(self.records()[0]["status"], "halted")

    def test_suite_left_red_halts_even_without_new_tests(self):
        fail = self.root / "fail.py"
        fail.write_text("raise SystemExit(1)\n", encoding="utf-8")
        self.checks["red"] = {"argv": [sys.executable, str(fail)]}
        self.write_run([self.step(), self.step("next")], SUITE_CHECK="red", CHECKS=self.checks)
        self.assertEqual(am_run.run(self.path, ScriptedRunner([self.commit, lambda: None])), 1)
        self.assertEqual([r["status"] for r in self.records()], ["halted"])

    def test_load_does_not_execute(self):
        marker = self.root / "marker"
        self.write_run([])
        with self.path.open("a", encoding="utf-8") as stream:
            stream.write(f"open({str(marker)!r}, 'w').write('bad')\n")
        self.assertEqual(am_run.load_run_file(self.path)["STEPS"], [])
        self.assertFalse(marker.exists())
        self.path.write_text("PROJECT = str('bad')\nSTEPS = []\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "literal"):
            am_run.load_run_file(self.path)
        self.path.write_text("PROJECT = 'x'\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "STEPS"):
            am_run.load_run_file(self.path)

    def test_main_without_runner(self):
        self.assertEqual(am_run.main(self.path), 5)


if __name__ == "__main__":
    unittest.main()
