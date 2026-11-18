"""Unit and component tests for Phase P4 state, scope, checks, prompts, and adapters."""

from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

HUB_ROOT = Path(__file__).resolve().parents[1]
if str(HUB_ROOT) not in sys.path:
    sys.path.insert(0, str(HUB_ROOT))

from dispatch.adapters.hub import run_hub_adapter
from dispatch.adapters.localscout import query_localscout_selector, run_localscout_forth_define
from dispatch.adapters.vibe import run_vibe_adapter
from dispatch.checks import run_named_checks
from dispatch.ledger import read_events
from dispatch.pools import format_utc_iso, utc_now
from dispatch.prompts import build_worker_prompt
from dispatch.scope import (
    capture_workspace_snapshot,
    check_resolved_models,
    diff_workspace_snapshots,
)
from dispatch.state import (
    LockTimeoutError,
    apply_lane_pauses,
    atomic_write_json,
    clear_lane_pause,
    dispatch_lock,
    ensure_worktree,
    get_boot_time,
    list_worktrees,
    reap_stale_runs,
    release_slot,
    reserve_slot,
    save_lane_pause,
)


def _init_git_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=str(repo_dir), check=True, capture_output=True, text=True)
    subprocess.run(["git", "config", "user.email", "test" + "@" + "example.invalid"], cwd=str(repo_dir), check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(repo_dir), check=True)
    (repo_dir / "src").mkdir(exist_ok=True)
    (repo_dir / "src" / "app.py").write_text("print('v1')\n", encoding="utf-8")
    (repo_dir / "README.md").write_text("# Demo\n", encoding="utf-8")
    (repo_dir / "check.py").write_text("import sys\nprint('ok')\nsys.exit(0)\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=str(repo_dir), check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo_dir), check=True, capture_output=True)


class StateAndLockTests(unittest.TestCase):
    def test_cross_process_lock_timeout_and_reentrant_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            state_dir.mkdir()
            ready_file = state_dir / "held.ready"
            release_file = state_dir / "release.go"
            holder_code = (
                "import pathlib, time, sys\n"
                f"sys.path.insert(0, {str(HUB_ROOT)!r})\n"
                "from dispatch.state import dispatch_lock\n"
                f"sd = pathlib.Path({str(state_dir)!r})\n"
                f"rf = pathlib.Path({str(ready_file)!r})\n"
                f"gf = pathlib.Path({str(release_file)!r})\n"
                "with dispatch_lock(sd, timeout_s=5.0):\n"
                "    rf.write_text('1', encoding='utf-8')\n"
                "    for _ in range(100):\n"
                "        if gf.exists(): break\n"
                "        time.sleep(0.05)\n"
            )
            proc = subprocess.Popen([sys.executable, "-B", "-c", holder_code])
            try:
                for _ in range(100):
                    if ready_file.exists():
                        break
                    import time

                    time.sleep(0.05)
                self.assertTrue(ready_file.exists(), "holder subprocess never acquired lock")
                with self.assertRaises(LockTimeoutError):
                    with dispatch_lock(state_dir, timeout_s=0.3):
                        pass
            finally:
                release_file.write_text("go", encoding="utf-8")
                proc.wait(timeout=10)

            # Same-process re-entrancy works without deadlock
            with dispatch_lock(state_dir, timeout_s=1.0):
                with dispatch_lock(state_dir, timeout_s=1.0):
                    atomic_write_json(state_dir / "ok.json", {"ok": True})
            self.assertEqual(json.loads((state_dir / "ok.json").read_text(encoding="utf-8")), {"ok": True})

    def test_reap_stale_dead_pid_and_boot_time_preserves_worktree(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            _init_git_repo(repo)
            state_dir = root / "state"
            hub_jobs = root / "hub_jobs"
            hub_jobs.mkdir(parents=True)

            wt_path, branch = ensure_worktree(state_dir, repo, "pkt-stale-1")
            (wt_path / "src" / "app.py").write_text("print('partial')\n", encoding="utf-8")

            # Use a subprocess that exits immediately so its PID is guaranteed dead
            dead_proc = subprocess.Popen([sys.executable, "-B", "-c", "pass"])
            dead_pid = dead_proc.pid
            dead_proc.wait(timeout=10)

            reserve_slot(
                state_dir,
                {
                    "attempt_id": "att-dead-1",
                    "packet_id": "pkt-stale-1",
                    "lane": "codex.medium",
                    "pool": "openai",
                    "write_scope": ["src/**"],
                    "pid": dead_pid,
                    "runner_pid": dead_pid,
                    "boot_time": format_utc_iso(utc_now()),
                    "worktree_path": str(wt_path),
                    "branch": branch,
                },
            )
            # Also create a reservation using current PID but an older boot_time (PID-reuse simulation)
            old_boot = format_utc_iso(get_boot_time() - dt.timedelta(days=1))
            reserve_slot(
                state_dir,
                {
                    "attempt_id": "att-reboot-2",
                    "packet_id": "pkt-stale-2",
                    "lane": "gemini.flash",
                    "pool": "google",
                    "write_scope": ["src/**"],
                    "pid": os.getpid(),
                    "runner_pid": os.getpid(),
                    "boot_time": old_boot,
                },
            )
            # Stale hub running job record pointing to dead PID
            stale_hub_dir = hub_jobs / "hub-stale-1"
            stale_hub_dir.mkdir(parents=True)
            atomic_write_json(
                stale_hub_dir / "job.json",
                {"id": "hub-stale-1", "status": "running", "runner_pid": dead_pid, "lane": "codex-medium"},
            )

            reaped = reap_stale_runs(state_dir, hub_jobs_dir=hub_jobs, host_name="hostb")
            reaped_ids = {r["attempt_id"] for r in reaped if r.get("kind") == "reservation"}
            self.assertEqual(reaped_ids, {"att-dead-1", "att-reboot-2"})

            # Slots are freed
            self.assertFalse((state_dir / "running" / "att-dead-1.json").exists())
            self.assertFalse((state_dir / "running" / "att-reboot-2.json").exists())

            # Crashed events with dispatcher_died appended to ledger
            events = read_events(state_dir / "ledger.jsonl")
            crashed = [e for e in events if e.get("event") == "crashed"]
            self.assertEqual(len(crashed), 2)
            self.assertTrue(all(e.get("error_code") == "dispatcher_died" for e in crashed))

            # Handback result.json written and stale worktree preserved + listed
            res1 = json.loads((state_dir / "packets" / "pkt-stale-1" / "result.json").read_text(encoding="utf-8"))
            self.assertEqual(res1["status"], "handed_back")
            self.assertEqual(res1["error_code"], "dispatcher_died")
            self.assertTrue(wt_path.is_dir())
            wts = list_worktrees(state_dir)
            self.assertEqual(len(wts), 1)
            self.assertEqual(wts[0]["packet_id"], "pkt-stale-1")
            self.assertEqual(wts[0]["branch"], "dispatch/pkt-stale-1")

            # Stale hub job reconciled without deleting anything
            hub_rec = json.loads((stale_hub_dir / "job.json").read_text(encoding="utf-8"))
            self.assertEqual(hub_rec["status"], "infrastructure_failure")
            self.assertIn("reaped by dispatcher", hub_rec["error"])

    def test_lane_pauses_overlay_without_mutating_lanes_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            save_lane_pause(state_dir, "terra.medium", "model_mismatch in job j1", job_id="j1")
            lanes_data = {"lanes": {"terra.medium": {"state": "active", "pool": "openai"}}}
            applied = apply_lane_pauses(lanes_data, state_dir)
            self.assertEqual(applied["lanes"]["terra.medium"]["state"], "paused")
            # Original input dict not mutated in place
            self.assertEqual(lanes_data["lanes"]["terra.medium"]["state"], "active")
            self.assertTrue(clear_lane_pause(state_dir, "terra.medium"))
            applied2 = apply_lane_pauses(lanes_data, state_dir)
            self.assertEqual(applied2["lanes"]["terra.medium"]["state"], "active")


class ScopeModelAndChecksTests(unittest.TestCase):
    def test_git_scope_ignores_preexisting_dirty_and_detects_out_of_scope(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            _init_git_repo(repo)
            # Pre-existing unrelated dirty file before dispatch starts
            (repo / "README.md").write_text("# Dirty before dispatch\n", encoding="utf-8")

            before = capture_workspace_snapshot(repo, write_scope=["src/**"])
            self.assertEqual(before["kind"], "git")

            # Worker edits allowed file
            (repo / "src" / "app.py").write_text("print('v1')\nprint('v2')\n", encoding="utf-8")
            (repo / "src" / "new_mod.py").write_text("x = 1\ny = 2\n", encoding="utf-8")
            after_ok = capture_workspace_snapshot(repo, write_scope=["src/**"])
            diff_ok = diff_workspace_snapshots(before, after_ok, repo, write_scope=["src/**"], mode="implement")
            self.assertFalse(diff_ok.scope_violation)
            self.assertFalse(diff_ok.workspace_untouched)
            self.assertEqual(diff_ok.scope_check, "full")
            self.assertEqual(diff_ok.changed_files, ("src/app.py", "src/new_mod.py"))
            self.assertGreaterEqual(diff_ok.diff_lines, 3)
            # Pre-existing README dirty file not blamed on worker
            self.assertNotIn("README.md", diff_ok.changed_files)

            # Worker also modifies an out-of-scope file (and check read-only mode)
            (repo / "outside.txt").write_text("oops\n", encoding="utf-8")
            after_bad = capture_workspace_snapshot(repo, write_scope=["src/**"])
            diff_bad = diff_workspace_snapshots(before, after_bad, repo, write_scope=["src/**"], mode="implement")
            self.assertTrue(diff_bad.scope_violation)
            self.assertEqual(diff_bad.out_of_scope_files, ("outside.txt",))
            # Never auto-reverted!
            self.assertTrue((repo / "outside.txt").is_file())

            diff_ro = diff_workspace_snapshots(before, after_bad, repo, write_scope=[], mode="review")
            self.assertTrue(diff_ro.scope_violation)

    def test_non_git_partial_scope_snapshot_and_named_checks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "plain_ws"
            ws.mkdir()
            (ws / "notes.txt").write_text("hello\n", encoding="utf-8")
            (ws / "my_check.py").write_text("import sys\nprint('ran check')\nsys.exit(0)\n", encoding="utf-8")

            before = capture_workspace_snapshot(ws, write_scope=["notes.txt"])
            self.assertEqual(before["kind"], "stat")
            (ws / "notes.txt").write_text("hello world updated\n", encoding="utf-8")
            after = capture_workspace_snapshot(ws, write_scope=["notes.txt"])
            diff = diff_workspace_snapshots(before, after, ws, write_scope=["notes.txt"], mode="patch")
            self.assertEqual(diff.scope_check, "partial")
            self.assertFalse(diff.scope_violation)
            self.assertEqual(diff.changed_files, ("notes.txt",))

            checks_def = {
                "unit_ok": {"argv": [sys.executable, "-B", "my_check.py"], "cwd": ".", "timeout_s": 10},
                "unit_fail": {"argv": [sys.executable, "-B", "-c", "import sys; print('boom'); sys.exit(2)"]},
            }
            res_ok, passed_ok, script_changed_ok = run_named_checks(
                [{"name": "unit_ok"}],
                checks_def,
                packet_workspace=ws,
                effective_workspace=ws,
                changed_files=("notes.txt",),
            )
            self.assertTrue(passed_ok)
            self.assertFalse(script_changed_ok)
            self.assertEqual(res_ok[0]["exit"], 0)
            self.assertIn("ran check", res_ok[0]["tail"])

            # Passing check whose script was touched triggers check_script_changed
            _res_sc, passed_sc, script_changed_sc = run_named_checks(
                [{"name": "unit_ok"}],
                checks_def,
                packet_workspace=ws,
                effective_workspace=ws,
                changed_files=("my_check.py",),
            )
            self.assertTrue(passed_sc)
            self.assertTrue(script_changed_sc)

            res_fail, passed_fail, _ = run_named_checks(
                [{"name": "unit_fail"}],
                checks_def,
                packet_workspace=ws,
                effective_workspace=ws,
                changed_files=(),
            )
            self.assertFalse(passed_fail)
            self.assertEqual(res_fail[0]["exit"], 2)
            self.assertIn("boom", res_fail[0]["tail"])

    def test_model_check_modes(self) -> None:
        m_ok = check_resolved_models(
            "terra.medium",
            {"expect_model": "gpt-6.1-terra", "model_locked": True},
            ("gpt-6.1-terra",),
        )
        self.assertTrue(m_ok.ok)
        self.assertEqual(m_ok.status, "ok")

        m_bad = check_resolved_models(
            "terra.medium",
            {"expect_model": "gpt-6.1-terra", "model_locked": True},
            ("gpt-4o-mini",),
        )
        self.assertFalse(m_bad.ok)
        self.assertEqual(m_bad.status, "model_mismatch")

        m_unconfirmed_allowed = check_resolved_models(
            "codex.medium",
            {"expect_model": "gpt-5.4", "model_locked": False},
            (),
        )
        self.assertTrue(m_unconfirmed_allowed.ok)
        self.assertEqual(m_unconfirmed_allowed.status, "model_unconfirmed")

        m_unconfirmed_locked = check_resolved_models(
            "terra.medium",
            {"expect_model": "gpt-6.1-terra", "model_locked": True},
            (),
        )
        self.assertTrue(m_unconfirmed_locked.ok)
        self.assertEqual(m_unconfirmed_locked.status, "model_unconfirmed")

        m_locked_extra = check_resolved_models(
            "terra.medium",
            {"expect_model": "gpt-6.1-terra", "model_locked": True},
            ("gpt-6.1-terra", "gpt-4o-mini"),
        )
        self.assertFalse(m_locked_extra.ok)
        self.assertEqual(m_locked_extra.status, "model_mismatch")


class PromptsAndAdaptersTests(unittest.TestCase):
    def test_prompt_templates_enforce_read_only_vs_write_scope(self) -> None:
        pkt_ro = {
            "id": "p-ro",
            "mode": "review",
            "title": "Review diff",
            "workspace": "repo",
            "read_scope": ["src/a.py"],
            "checks": [],
        }
        ro_prompt = build_worker_prompt(pkt_ro, "Inspect edge cases.")
        self.assertIn("Read-Only Review", ro_prompt)
        self.assertIn("read-only assignment. Change no files", ro_prompt)

        pkt_rw = {
            "id": "p-rw",
            "mode": "implement",
            "title": "Add helper",
            "workspace": "repo",
            "write_scope": ["src/**"],
            "checks": [{"name": "tests"}],
        }
        rw_prompt = build_worker_prompt(pkt_rw, "Implement helper.")
        self.assertIn("src/**", rw_prompt)
        self.assertIn("Do not edit files outside Write Scope", rw_prompt)

    def test_hub_localscout_and_vibe_adapters_mocked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "ws"
            ws.mkdir()
            prompt = root / "prompt.txt"
            prompt.write_text("Do work\n", encoding="utf-8")
            hub_jobs = root / "hub_jobs"

            hub_cfg = {
                "jobs_root": str(hub_jobs),
                "lanes": {
                    "claude-sonnet": {
                        "provider": "claude",
                        "model": "claude-sonnet-4-6",
                        "command": ["mock-claude"],
                        "timeout_seconds": 30,
                        "idle_timeout_seconds": 30,
                        "continue_rounds": 0,
                    }
                },
            }
            claude_line = json.dumps(
                {
                    "type": "result",
                    "model": "claude-sonnet-4-6",
                    "usage": {"input_tokens": 120, "cache_read_input_tokens": 30, "output_tokens": 45},
                    "result": "Done.\nSTATUS: COMPLETE",
                }
            )
            mock_cmd = [
                sys.executable,
                "-B",
                "-c",
                f"import sys; sys.stdin.read(); print({claude_line!r})",
            ]
            hub_res = run_hub_adapter(
                {"id": "pkt-hub", "mode": "analyze", "shape": 11},
                attempt_id="att-hub-1",
                lane_id="claude.sonnet",
                lane_spec={"hub_lane": "claude-sonnet", "family": "anthropic"},
                prompt_path=prompt,
                effective_workspace=ws,
                timeout_s=30.0,
                hub_config=hub_cfg,
                hub_jobs_dir=hub_jobs,
                command_override=mock_cmd,
            )
            self.assertEqual(hub_res.status, "completed")
            self.assertEqual(hub_res.worker_status, "complete")
            self.assertEqual(hub_res.tokens_in, 150)
            self.assertEqual(hub_res.tokens_out, 45)
            self.assertEqual(hub_res.resolved_models, ("claude-sonnet-4-6",))
            job_rec = json.loads((hub_jobs / hub_res.hub_job_id / "job.json").read_text(encoding="utf-8"))
            self.assertEqual(job_rec["dispatch_id"], "att-hub-1")
            self.assertEqual(job_rec["dispatch_packet"], "pkt-hub")

            # LocalScout selector + forth-define
            sel = query_localscout_selector(
                "local.forth",
                {"task_class": "forth_define"},
                host_cfg={"name": "hostb", "launchers": ["localscout"]},
                selector_fn=lambda tc, _tok, _spec: {"action": "run_local", "state": "LOADED", "task_class": tc},
            )
            self.assertEqual(sel["action"], "run_local")

            ls_res = run_localscout_forth_define(
                {
                    "id": "pkt-forth",
                    "mode": "forth_define",
                    "title": "Define SQUARE",
                    "forth_name": "SQUARE",
                    "forth_effect": "( n -- n^2 )",
                    "forth_acceptance": ["basic=5 SQUARE . -> 25"],
                },
                lane_id="local.forth",
                lane_spec={"task_class": "forth_define", "self_verifying": True},
                host_cfg={"name": "hostb", "localscout_root": str(root)},
                runner=lambda _cmd, _p, _l, _t: (
                    0,
                    json.dumps({"ok": False, "word_source": ": SQUARE 1+ ;", "validation": {"passed": 0, "total": 1}}),
                    "",
                ),
            )
            self.assertEqual(ls_res.status, "not_accepted")
            self.assertIs(ls_res.accepted, False)

            # Vibe adapter records cost_usd even on limit_reached
            vibe_res = run_vibe_adapter(
                {"id": "pkt-vibe", "mode": "analyze", "budget": {"usd": 0.25}, "read_scope": ["src/app.py"]},
                lane_id="vibe.cheap",
                lane_spec={"per_call_usd_cap": 0.50},
                prompt_text="Inspect",
                effective_workspace=ws,
                host_cfg={"name": "hostb", "vibe_root": str(root)},
                timeout_s=20.0,
                runner=lambda cmd, _p, _l, _t: (
                    1,
                    json.dumps(
                        {
                            "model": "mistral-vibe-test",
                            "prompt_tokens": 500,
                            "completion_tokens": 100,
                            "cost_usd": 0.1234,
                            "error": "Stopped: turn_limit",
                            "cmd": cmd,
                        }
                    ),
                    "Stopped: turn_limit",
                ),
            )
            self.assertEqual(vibe_res.status, "limit_reached")
            self.assertAlmostEqual(vibe_res.usd or 0.0, 0.1234)
            self.assertEqual(vibe_res.tokens_in, 500)
            self.assertEqual(vibe_res.tokens_out, 100)


if __name__ == "__main__":
    unittest.main()
