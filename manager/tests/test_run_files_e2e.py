"""Run-file pieces that only meet in a real run: runner packets, RUNNER, start flags, lanes."""
import argparse
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import worker_hub
from dispatch import DEFAULT_HUB_CONFIG_PATH, DEFAULT_LANES_PATH, HUB_ROOT, am_run
from dispatch import cli as dispatch_cli
from dispatch.am_runner import IMPLEMENT_SHAPE, DispatchRunner
from dispatch.plan_runfile import plan_spec_and_runfile
from dispatch.projects import add_project, add_project_check
from dispatch.registry import validate_registry
from dispatch.roles import resolve_role
from dispatch.route import dry_run_route
from dispatch.run_control import approve_run, start_run
from dispatch.runfile import check_run_file

TEMPLATES = HUB_ROOT.parent / "templates"
FIXED = "raise SystemExit(am_run.main(__file__))\n"


def _git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


def _no_worker_env():
    return mock.patch.dict(os.environ, {k: v for k, v in os.environ.items()
                                        if k not in ("WORKER_HUB_JOB", "DISPATCH_PACKET")}, clear=True)


class RunFileProject(unittest.TestCase):
    """A registered git project with a 'unit' check, a fresh host profile and state dir."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        _git(self.repo, "init", "-q")
        _git(self.repo, "config", "user.name", "Test")
        _git(self.repo, "config", "user.email", "test" + "@" + "example.invalid")
        (self.repo / "initial").write_text("initial", encoding="utf-8")
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-q", "-m", "initial")
        self.state = self.root / "state" / ".dispatch"
        self.checks = self.root / "checks"
        self.hosts = self.root / "hosts"
        self.hosts.mkdir()
        host = json.loads((TEMPLATES / "host.example.json").read_text(encoding="utf-8"))
        # USAGE says to copy the example and edit its name: a renamed copy must still validate.
        host.update(name="mypc", computer_names=["MYPC"], state_root=str(self.root / "state"), launchers=["hub"])
        (self.hosts / "mypc.json").write_text(json.dumps(host), encoding="utf-8")
        add_project(self.state, self.repo)
        with _no_worker_env():
            add_project_check(self.state, self.repo, "unit", argv=[sys.executable, "-V"], checks_dir=self.checks)
        self.lanes = json.loads(DEFAULT_LANES_PATH.read_text(encoding="utf-8"))
        self.path = self.root / "demo.run.py"

    def write_run(self, **data):
        data.setdefault("PROJECT", str(self.repo))
        data.setdefault("STEPS", [{"id": "one", "text": "Change", "scope": ["src"], "checks": ["unit"], "evidence": []}])
        self.path.write_text("".join(f"{k} = {v!r}\n" for k, v in data.items()) + FIXED, encoding="utf-8")


class RunnerPacketTests(RunFileProject):
    def packet(self, route):
        captured = []

        def submit(packet, **kwargs):
            captured.append((packet, kwargs))
            return 0, {"status": "completed", "lane": "terra"}

        runner = DispatchRunner(run_name="demo", workspace=self.repo, state_dir=self.state,
                                checks_dir=self.checks, submit_fn=submit, route=route,
                                engine_kwargs={"host_override": "mypc", "hosts_dir": self.hosts})
        runner.start("brief", step={"id": "one", "scope": ["src"]})
        return captured[0]

    def decide(self, packet):
        return dry_run_route(packet, host_override="mypc", hosts_dir=self.hosts, state_dir_override=self.state,
                             hub_jobs_dir=self.root / "jobs", checks_dir=self.checks)

    def test_runner_lane_is_pinned_and_routes(self):
        packet, kwargs = self.packet("terra")
        self.assertEqual(packet["route_override"], ["terra"])
        self.assertNotIn("shape", packet)
        self.assertEqual((kwargs["host_override"], kwargs["hosts_dir"]), ("mypc", self.hosts))
        decision = self.decide(packet)
        self.assertEqual((decision.action, decision.chosen), ("launch", "terra"), decision.to_dict())

    def test_without_runner_the_packet_carries_the_implementation_shape(self):
        packet, _ = self.packet(None)
        self.assertEqual(packet["shape"], IMPLEMENT_SHAPE)
        self.assertNotIn("route_override", packet)
        decision = self.decide(packet)
        self.assertEqual(decision.action, "launch", decision.to_dict())
        self.assertNotIn("missing_shape", json.dumps(decision.to_dict()))


class RunnerFieldTests(RunFileProject):
    def test_runner_lane_checked_against_the_registry(self):
        self.write_run(RUNNER="terra")
        self.assertTrue(check_run_file(self.path, state_dir=self.state, checks_dir=self.checks, lanes=self.lanes)["ok"])
        self.assertEqual(am_run.load_run_file(self.path)["RUNNER"], "terra")
        self.write_run(RUNNER=["terra", "sonnet"])
        self.assertTrue(check_run_file(self.path, state_dir=self.state, checks_dir=self.checks, lanes=self.lanes)["ok"])
        self.write_run(RUNNER="no-such-lane")
        result = check_run_file(self.path, state_dir=self.state, checks_dir=self.checks, lanes=self.lanes)
        self.assertEqual([r["code"] for r in result["reasons"]], ["unknown_lane"])
        # Without a registry only the shape of RUNNER is checked.
        self.assertTrue(check_run_file(self.path, state_dir=self.state, checks_dir=self.checks)["ok"])
        for bad in ([], "", ["terra", 3]):
            self.write_run(RUNNER=bad)
            codes = [r["code"] for r in check_run_file(self.path, state_dir=self.state, checks_dir=self.checks)["reasons"]]
            self.assertEqual(codes, ["format"], bad)

    def test_main_builds_the_runner_with_route_and_config(self):
        self.write_run(RUNNER="terra")
        seen = {}

        def fake_run(path, runner, **kwargs):
            seen.update(route=runner.route, engine=runner.engine_kwargs, checks=kwargs["checks"])
            return 0

        with _no_worker_env(), mock.patch.object(am_run, "run", fake_run):
            code = am_run.main(self.path, state_dir=self.state, checks_dir=self.checks,
                               engine_kwargs={"host_override": "mypc"})
        self.assertEqual(code, 0)
        self.assertEqual(seen["route"], ["terra"])
        self.assertEqual(seen["engine"], {"host_override": "mypc"})
        self.assertIn("unit", seen["checks"])

    def test_cli_flags_map_to_engine_kwargs(self):
        args = argparse.Namespace(host="mypc", lanes=str(self.root / "lanes.json"), hub_config=None,
                                  hosts_dir=str(self.hosts), user_lanes=None)
        self.assertEqual(am_run.engine_kwargs_from_args(args),
                         {"host_override": "mypc", "lanes_path": self.root / "lanes.json", "hosts_dir": self.hosts})


class StartRunTests(RunFileProject):
    def test_start_passes_absolute_paths_and_runtime_flags(self):
        self.write_run(RUNNER="terra")
        launched = []
        cwd = os.getcwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, cwd)
        rel_state = Path("state") / ".dispatch"
        rel_checks = Path("checks")
        self.assertTrue(approve_run(self.path, state_dir=rel_state, checks_dir=rel_checks, lanes=self.lanes)["ok"])
        result = start_run(self.path, state_dir=rel_state, checks_dir=rel_checks, lanes=self.lanes,
                           runtime={"--host": "mypc", "--lanes": DEFAULT_LANES_PATH, "--user-lanes": None},
                           launcher=lambda cmd, cwd, log: launched.append((cmd, cwd)) or 4242,
                           alive_fn=lambda pid: False)
        self.assertTrue(result["ok"], result)
        cmd, run_cwd = launched[0]
        self.assertEqual(run_cwd, str(HUB_ROOT))
        flags = dict(zip(cmd[5::2], cmd[6::2]))
        self.assertEqual(flags["--state-dir"], str(self.state.resolve()))
        self.assertEqual(flags["--checks-dir"], str(self.checks.resolve()))
        self.assertEqual((flags["--host"], flags["--lanes"]), ("mypc", str(DEFAULT_LANES_PATH)))
        self.assertNotIn("--user-lanes", cmd)
        _git(self.repo, "worktree", "remove", "--force", result["worktree"])

    def test_unknown_runtime_flag_is_refused(self):
        self.write_run()
        approve_run(self.path, state_dir=self.state, checks_dir=self.checks)
        with self.assertRaises(ValueError):
            start_run(self.path, state_dir=self.state, checks_dir=self.checks, runtime={"--shell": "x"},
                      launcher=lambda *a: 1, alive_fn=lambda pid: False,
                      worktree_fn=lambda s, p, n: (self.root / "wt", "b"))

    def test_start_refuses_a_runner_lane_missing_from_the_registry(self):
        self.write_run(RUNNER="terra")
        approve_run(self.path, state_dir=self.state, checks_dir=self.checks)
        lanes = {"lanes": {"sonnet": {}}}
        result = start_run(self.path, state_dir=self.state, checks_dir=self.checks, lanes=lanes,
                           launcher=lambda *a: self.fail("launched"), alive_fn=lambda pid: False)
        self.assertEqual(result["reasons"][0]["code"], "check_failed")
        self.assertEqual(result["check_reasons"][0]["code"], "unknown_lane")


class DesignCallTests(RunFileProject):
    def test_failed_design_call_is_reported_not_raised(self):
        def call(role, prompt, stage):
            raise RuntimeError("codex planner failed (exit 1): model not available")

        result = plan_spec_and_runfile("Make a change", name="demo", out_dir=self.root / "out",
                                       project_path=self.repo, state_dir=self.state, checks_dir=self.checks,
                                       call_fn=call, role_decision={"lane": "planner.sol", "no_thinking_model_available": False},
                                       ledger_path=self.state / "ledger.jsonl")
        self.assertEqual((result["ok"], result["stage"]), (False, "design_call"))
        self.assertIn("model not available", result["error"])
        ledger = [json.loads(line) for line in (self.state / "ledger.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual((ledger[-1]["kind"], ledger[-1]["status"]), ("planner", "infrastructure_failure"))

    def test_prompt_example_reply_yields_a_passing_run_file(self):
        prompt = (HUB_ROOT / "dispatch" / "prompts" / "design_runfile.md").read_text(encoding="utf-8")
        example = json.loads(prompt.split("## Short example reply", 1)[1].strip())
        for step in example["runfile"]["STEPS"]:
            # Evidence must be paths the runner can find with git ls-files, inside the step's scope.
            for item in step["evidence"]:
                self.assertNotIn(" ", item)
                self.assertTrue(any(item.startswith(prefix) for prefix in step["scope"]), item)
        result = plan_spec_and_runfile("Add a parser", name="demo", out_dir=self.root / "out",
                                       project_path=self.repo, state_dir=self.state, checks_dir=self.checks,
                                       call_fn=lambda *a: example, role_decision={"lane": "opus"},
                                       registry=self.lanes)
        self.assertTrue(result["ok"], result)


class PlanPromptFileTests(RunFileProject):
    def argv(self, *extra):
        return ["plan", "--runfile", "--host", "mypc", "--hosts-dir", str(self.hosts), "--state-dir", str(self.state),
                "--checks-dir", str(self.checks), "--workspace", str(self.repo), "--name", "demo",
                "--out-dir", str(self.root / "out"), "--json", *extra]

    def test_prompt_file_feeds_the_design_call_and_runner_reaches_the_run_file(self):
        spec = self.root / "spec.md"
        spec.write_text("# Spec\nAdd src with tests.\n", encoding="utf-8")
        reply = {"spec_markdown": "# Spec", "checks_user_must_add": [], "runfile": {
            "RUNNER": "terra",
            "STEPS": [{"id": "one", "text": "Add src", "scope": ["src"], "checks": ["unit"], "evidence": []}]}}
        seen = []

        def fake(role, prompt_text, **kwargs):
            seen.append((role["lane"], prompt_text))
            return json.dumps(reply), "completed", None, None, 1, 1

        out = io.StringIO()
        with _no_worker_env(), mock.patch("dispatch.planner._invoke_real_planner", side_effect=fake), redirect_stdout(out):
            code = dispatch_cli.main(self.argv("--prompt-file", str(spec)))
        self.assertEqual(code, 0, out.getvalue())
        self.assertEqual(seen[0][0], "neon-high")
        self.assertTrue(seen[0][1].rstrip().endswith("Add src with tests."))
        result = json.loads(out.getvalue())
        self.assertEqual(am_run.load_run_file(result["runfile_path"])["RUNNER"], "terra")

    def test_prompt_and_prompt_file_together_are_refused(self):
        spec = self.root / "spec.md"
        spec.write_text("x", encoding="utf-8")
        with redirect_stderr(io.StringIO()):
            self.assertEqual(dispatch_cli.main(self.argv("--prompt", "y", "--prompt-file", str(spec))), 2)


class SolPlannerCommandTests(unittest.TestCase):
    def test_sol_design_call_is_read_only_and_records_tokens(self):
        from dispatch import planner

        events = [{"type": "thread.started", "thread_id": "t"},
                  {"type": "item.completed", "item": {"type": "agent_message", "text": "{\"ok\": 1}"}},
                  {"type": "turn.completed", "usage": {"input_tokens": 1200, "output_tokens": 340}}]
        seen = {}

        def fake_run(cmd, **kwargs):
            seen.update(cmd=cmd, kwargs=kwargs)
            return subprocess.CompletedProcess(cmd, 0, "\n".join(json.dumps(e) for e in events), "")

        role = {"lane": "planner.sol", "kind": "cli_planner", "family": "openai", "model": "gpt-6.1-sol"}
        with mock.patch.object(planner, "_resolve_cli_exe", lambda provider, cfg: ["codex.exe"]), \
                mock.patch.object(planner.subprocess, "run", fake_run):
            text, status, _code, _usd, tin, tout = planner._invoke_real_planner(
                role, "design this", workspace=None, registry={}, hub_config={}, keys_dir=None, timeout_s=5)
        cmd = seen["cmd"]
        self.assertEqual((text, status, tin, tout), ('{"ok": 1}', "completed", 1200, 340))
        self.assertEqual(cmd[cmd.index("--model") + 1], "gpt-6.1-sol")
        self.assertEqual(cmd[cmd.index("--sandbox") + 1], "read-only")
        self.assertIn("model_reasoning_effort=high", cmd)
        self.assertEqual(seen["kwargs"]["encoding"], "utf-8")


class LaneConfigTests(unittest.TestCase):
    def test_templates_match_the_shipped_defaults(self):
        for template, shipped in (("lanes.example.json", DEFAULT_LANES_PATH),
                                  ("config.example.json", DEFAULT_HUB_CONFIG_PATH)):
            self.assertEqual(json.loads((TEMPLATES / template).read_text(encoding="utf-8")),
                             json.loads(shipped.read_text(encoding="utf-8")), template)

    def test_renamed_host_copy_validates_with_the_template_lanes(self):
        with tempfile.TemporaryDirectory() as tmp:
            hosts = Path(tmp)
            host = json.loads((TEMPLATES / "host.example.json").read_text(encoding="utf-8"))
            host.update(name="mypc", computer_names=["MYPC"])
            (hosts / "mypc.json").write_text(json.dumps(host), encoding="utf-8")
            result = validate_registry(TEMPLATES / "lanes.example.json", TEMPLATES / "config.example.json", hosts)
            self.assertEqual([e.code for e in result.errors], [])

    def test_neon_design_lane_command_and_lock(self):
        cfg = json.loads(DEFAULT_HUB_CONFIG_PATH.read_text(encoding="utf-8"))
        with mock.patch.object(worker_hub, "executable", lambda provider, cfg: ["agy.exe"]):
            cmd = worker_hub.command("neon-high", cfg)
            self.assertEqual(cmd[cmd.index("--model") + 1], "gemini-4-neon-high")
            self.assertEqual(cmd[-1], "--print")
            cfg["lanes"]["neon-high"]["model"] = "gemini-4-hydrogen-high"
            with self.assertRaisesRegex(ValueError, "neon-high"):
                worker_hub.command("neon-high", cfg)

    def test_design_role_prefers_neon_then_opus(self):
        lanes = json.loads(DEFAULT_LANES_PATH.read_text(encoding="utf-8"))
        host = {"name": "mypc", "launchers": ["hub"]}
        self.assertEqual(resolve_role("design", lanes, {}, host)["lane"], "neon-high")
        pools = {"google": {"state": "exhausted", "effective_max_concurrency": 0},
                 "anthropic": {"state": "ok", "effective_max_concurrency": 1}}
        decision = resolve_role("design", lanes, pools, host)
        self.assertEqual((decision["lane"], decision["model"]), ("planner.opus", "opus"))


class ReviewTierTests(unittest.TestCase):
    def test_defaults_and_config_override(self):
        from dispatch.review_tiers import auto_review_config, review_tier

        shipped = auto_review_config(json.loads(DEFAULT_LANES_PATH.read_text(encoding="utf-8")))
        self.assertEqual(shipped["min_diff_lines"], 30)
        self.assertEqual(review_tier(shipped, diff_lines=399, shape=11), ("standard", ["opus-high", "sol-high", "coordinator"]))
        self.assertEqual(review_tier(shipped, diff_lines=400, shape=11), ("big", ["neon-high", "opus-xhigh", "coordinator"]))
        self.assertEqual(review_tier(shipped, diff_lines=5, shape=9)[0], "big")
        custom = auto_review_config({"auto_review": {"big": {"min_diff_lines": 50, "lanes": ["opus-xhigh"]}}})
        self.assertEqual(review_tier(custom, diff_lines=60, shape=None), ("big", ["opus-xhigh"]))
        self.assertEqual(custom["standard"]["lanes"][0], "opus-high")

    def test_registry_refuses_unknown_tier_lanes(self):
        lanes = json.loads(DEFAULT_LANES_PATH.read_text(encoding="utf-8"))
        lanes["auto_review"]["standard"]["lanes"] = ["opus-high", "no-such-lane"]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "lanes.json"
            path.write_text(json.dumps(lanes), encoding="utf-8")
            result = validate_registry(path, DEFAULT_HUB_CONFIG_PATH, HUB_ROOT / "hosts")
        self.assertEqual([e.code for e in result.errors], ["unknown_auto_review_lane"])


class RateLimitPoolTests(unittest.TestCase):
    def test_codex_windows_update_the_chatgpt_pool(self):
        from dispatch.pools import record_rate_limits

        import datetime as dt

        lanes = json.loads(DEFAULT_LANES_PATH.read_text(encoding="utf-8"))
        now = dt.datetime(2026, 11, 28, 20, 0, tzinfo=dt.timezone.utc)
        pools = {}
        seen = record_rate_limits(pools, lanes, "chatgpt", {
            "primary_used_percent": 16.0, "primary_window_minutes": 300, "primary_resets_at": "2026-11-28T23:55:20Z",
            "secondary_used_percent": 26.0, "secondary_window_minutes": 10080}, job_id="j1", now=now)
        self.assertEqual((seen["state"], pools["chatgpt"]["pct_5h"], pools["chatgpt"]["pct_week"]), ("ok", 16.0, 26.0))
        self.assertEqual(pools["chatgpt"]["source"], "cli_rate_limits")
        full = record_rate_limits(pools, lanes, "chatgpt", {
            "primary_used_percent": 100, "primary_window_minutes": 300, "primary_resets_at": "2026-11-28T23:55:20Z"}, now=now)
        self.assertEqual((full["state"], pools["chatgpt"]["until"]), ("exhausted", "2026-11-28T23:55:20Z"))
        self.assertIsNone(record_rate_limits(pools, lanes, "chatgpt", {}))
        self.assertIsNone(record_rate_limits(pools, lanes, "mistral", {"primary_used_percent": 5}))


class HubConfigTests(unittest.TestCase):
    def test_continue_rounds_uses_the_config_it_was_given(self):
        with tempfile.TemporaryDirectory() as tmp:
            job_dir = Path(tmp)
            (job_dir / "stdout.jsonl").write_text("", encoding="utf-8")
            record = {"lane": "terra", "status": "completed", "timeout": 600}
            cfg = {"lanes": {"terra": {"provider": "codex", "model": "m", "effort": "high", "continue_rounds": 1}}}
            with mock.patch.object(worker_hub, "config", side_effect=AssertionError("read config.json")):
                worker_hub.continue_rounds(job_dir, record, job_dir / "job.json", 0.0, cfg)
            self.assertEqual(record["continuations"][0]["skipped"], "no thread id")

    def test_prompt_argument_jobs_get_no_stdin_pipe(self):
        with tempfile.TemporaryDirectory() as tmp:
            job_dir = Path(tmp)
            (job_dir / "prompt.txt").write_text("design this", encoding="utf-8")
            record = {"id": "j", "lane": "neon-high", "workspace": tmp, "timeout": 30,
                      "command": [sys.executable, "-c", "import sys; print(sys.argv[-1])", "--print"]}
            (job_dir / "job.json").write_text(json.dumps(record), encoding="utf-8")
            seen = {}
            real = subprocess.Popen

            def popen(cmd, **kwargs):
                seen["stdin"] = kwargs.get("stdin")
                return real(cmd, **kwargs)

            with mock.patch.object(worker_hub.subprocess, "Popen", popen):
                result = worker_hub.execute(job_dir, {"lanes": {}})
            self.assertEqual(seen["stdin"], subprocess.DEVNULL)
            self.assertEqual(result["status"], "completed")
            self.assertIn("design this", (job_dir / "stdout.jsonl").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
