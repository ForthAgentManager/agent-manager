"""Tests for safe run-file validation."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from dispatch.projects import add_project, add_project_check
from dispatch.runfile import check_run_file

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "runfiles"
FIXED = "raise SystemExit(am_run.main(__file__))\n"


class RunFileCheckTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.state = self.root / "state"
        self.checks = self.root / "checks"
        self.repo = self.root / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "init", str(self.repo)], check=True, capture_output=True)
        add_project(self.state, self.repo)
        self.add_check(self.repo)

    def add_check(self, project):
        saved = {key: os.environ.pop(key) for key in ("WORKER_HUB_JOB", "DISPATCH_PACKET") if key in os.environ}
        try:
            add_project_check(self.state, project, "unit", argv=[sys.executable, "-V"], checks_dir=self.checks)
        finally:
            os.environ.update(saved)

    def write(self, source, project=None):
        path = self.root / "case.run.py"
        path.write_text(source.replace('"__PROJECT__"', repr(str(project or self.repo))), encoding="utf-8")
        return path

    def fixture(self, name, project=None):
        return self.write((FIXTURES / (name + ".run.py")).read_text(encoding="utf-8"), project)

    def check(self, path):
        return check_run_file(path, state_dir=self.state, checks_dir=self.checks)

    def cli(self, path):
        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "utf-8"
        return subprocess.run([sys.executable, "-B", "-m", "dispatch", "run", "check", str(path), "--json", "--state-dir", str(self.state), "--checks-dir", str(self.checks)], cwd=ROOT, env=env, capture_output=True, text=True)

    def test_good_api_and_cli(self):
        path = self.fixture("good")
        result = self.check(path)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["steps"], 1)
        proc = self.cli(path)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout), result)

    def test_bad_fixtures(self):
        plain = self.root / "plain"
        plain.mkdir()
        add_project(self.state, plain)
        self.add_check(plain)
        unlisted = self.root / "unlisted"
        unlisted.mkdir()
        subprocess.run(["git", "init", str(unlisted)], check=True, capture_output=True)
        for code in ("code", "unknown_check", "overlap", "no_check", "project_unlisted", "not_git"):
            with self.subTest(code=code):
                project = unlisted if code == "project_unlisted" else plain if code == "not_git" else self.repo
                path = self.fixture("bad_" + code, project)
                result = self.check(path)
                self.assertEqual({r["code"] for r in result["reasons"]}, {code}, result)
                proc = self.cli(path)
                self.assertEqual(proc.returncode, 3, proc.stderr)
                self.assertEqual(json.loads(proc.stdout), result)

    def test_multiple_reasons_and_side_effect(self):
        marker = self.root / "marker"
        source = ("PROJECT = \"__PROJECT__\"\n"
                  "CHECKS = {}\n"
                  "STEPS = [{'id': 'a', 'text': '', 'scope': [], 'checks': [], 'evidence': []}]\n"
                  + f"open({str(marker)!r}, 'w').write('bad')\n" + FIXED)
        result = self.check(self.write(source))
        self.assertTrue({"code", "checks_in_runfile", "no_check"} <= {r["code"] for r in result["reasons"]})
        self.assertFalse(marker.exists())

    def test_overlap_boundaries_and_dependencies(self):
        template = ("PROJECT = \"__PROJECT__\"\nSTEPS = [\n"
                    "{'id':'a','text':'','scope':['dispatch/a'],'checks':['unit'],'evidence':[],'parallel':True},\n"
                    "{'id':'b','text':'','scope':[%r],'checks':['unit'],'evidence':[],'parallel':True,'after':%r}]\n" + FIXED)
        for scope, after in (("dispatch/ab", []), ("dispatch/a/sub", ["a"])):
            result = self.check(self.write(template % (scope, after)))
            self.assertTrue(result["ok"], result)

    def test_syntax_and_format(self):
        self.assertIn("syntax", {r["code"] for r in self.check(self.write("STEPS = [\n"))["reasons"]})
        source = "PROJECT = \"__PROJECT__\"\nSTEPS = [{'id': 'a', 'after': ['later']}]\n" + FIXED
        self.assertIn("format", {r["code"] for r in self.check(self.write(source))["reasons"]})


if __name__ == "__main__":
    unittest.main()
