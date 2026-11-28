"""Tests for X5 host status snapshot (`dispatch status --json`) and `dispatch projects` registry (Phase C3)."""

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

from dispatch import DEFAULT_HUB_CONFIG_PATH, DEFAULT_LANES_PATH
from dispatch.engine import get_status, note_packet, submit_packet
from dispatch.ledger import append_event
from dispatch.pools import format_utc_iso, load_pools, save_pools
from dispatch.projects import (
    add_project,
    add_project_check,
    list_projects_status,
    load_projects_registry,
    remove_project,
    set_projects_enforced,
)
from dispatch.state import get_boot_time, reserve_slot, save_lane_pause
from dispatch.user_lanes import USER_LANES_SCHEMA


def _init_git_repo(repo_dir: Path, *, branch: str = "main") -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", branch], cwd=str(repo_dir), check=True, capture_output=True, text=True)
    subprocess.run(["git", "config", "user.email", "test" + "@" + "example.invalid"], cwd=str(repo_dir), check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(repo_dir), check=True)
    (repo_dir / "src").mkdir(exist_ok=True)
    (repo_dir / "src" / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=str(repo_dir), check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo_dir), check=True, capture_output=True)


def _write_test_hosts(hosts_dir: Path, state_root: Path) -> None:
    hosts_dir.mkdir(parents=True, exist_ok=True)
    for host_name, cname, launchers in (
        ("hostb", "TEST-HOSTB", ["hub", "localscout", "vibe"]),
        ("hosta", "TEST-HOSTA", ["hub", "localscout", "vibe"]),
    ):
        (hosts_dir / f"{host_name}.json").write_text(
            json.dumps(
                {
                    "schema": "dispatch.host.v1",
                    "name": host_name,
                    "computer_names": [cname],
                    "state_root": str(state_root),
                    "hub_root": str(HUB_ROOT),
                    "launchers": launchers,
                    "localscout_root": str(state_root),
                    "vibe_root": str(state_root),
                    "peer_ledgers": [],
                }
            ),
            encoding="utf-8",
        )


def _run_cli(*args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", "-m", "dispatch", *args],
        cwd=str(HUB_ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


class ProjectsRegistryTests(unittest.TestCase):
    def setUp(self) -> None:
        self._saved_guard_env = {
            k: os.environ.pop(k)
            for k in ("WORKER_HUB_JOB", "DISPATCH_PACKET")
            if k in os.environ
        }

    def tearDown(self) -> None:
        for k, v in self._saved_guard_env.items():
            os.environ[k] = v

    def test_project_registry_git_vs_non_git_cli_and_enforcement(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / ".dispatch"
            state_dir.mkdir(parents=True)
            checks_dir = root / "checks"
            checks_dir.mkdir(parents=True)
            hosts_dir = root / "hosts"
            _write_test_hosts(hosts_dir, root)
            hub_jobs = root / "hub_jobs"
            hub_jobs.mkdir(parents=True)

            git_repo = root / "alpha-git"
            _init_git_repo(git_repo, branch="main")
            non_git = root / "beta-folder"
            non_git.mkdir(parents=True)
            (non_git / "notes.txt").write_text("plain folder\n", encoding="utf-8")
            unregistered_ws = root / "gamma-unregistered"
            unregistered_ws.mkdir(parents=True)

            # Register via CLI: add, add-check, list --json
            r_add_git = _run_cli(
                "projects",
                "add",
                str(git_repo),
                "--host",
                "hostb",
                "--hosts-dir",
                str(hosts_dir),
                "--state-dir",
                str(state_dir),
                "--json",
            )
            self.assertEqual(r_add_git.returncode, 0, msg=r_add_git.stderr)
            git_entry = json.loads(r_add_git.stdout)["project"]
            self.assertEqual(git_entry["name"], "alpha-git")
            self.assertEqual(Path(git_entry["path"]), git_repo.resolve())

            r_add_nongit = _run_cli(
                "projects",
                "add",
                str(non_git),
                "--name",
                "notes-proj",
                "--host",
                "hostb",
                "--hosts-dir",
                str(hosts_dir),
                "--state-dir",
                str(state_dir),
                "--json",
            )
            self.assertEqual(r_add_nongit.returncode, 0, msg=r_add_nongit.stderr)

            r_chk = _run_cli(
                "projects",
                "add-check",
                "alpha-git",
                "unit",
                "--cmd",
                f'"{sys.executable}" -B -c "print(\'ok\')"',
                "--cwd",
                ".",
                "--timeout-s",
                "30",
                "--checks-dir",
                str(checks_dir),
                "--state-dir",
                str(state_dir),
                "--json",
            )
            self.assertEqual(r_chk.returncode, 0, msg=r_chk.stderr)
            chk_out = json.loads(r_chk.stdout)
            self.assertTrue(chk_out["check"]["user_defined"])
            self.assertEqual(chk_out["check"]["timeout_s"], 30)

            # Workers cannot auto-create checks via CLI or API
            worker_env = os.environ.copy()
            worker_env["WORKER_HUB_JOB"] = "job-worker-1"
            r_worker_chk = _run_cli(
                "projects",
                "add-check",
                "alpha-git",
                "evil",
                "--cmd",
                "echo nope",
                "--checks-dir",
                str(checks_dir),
                "--state-dir",
                str(state_dir),
                env=worker_env,
            )
            self.assertEqual(r_worker_chk.returncode, 3)

            # Clean git repo + ledger activity
            ledger_path = state_dir / "ledger.jsonl"
            append_event(
                ledger_path,
                {
                    "time": "2026-11-14T11:30:00Z",
                    "host": "hostb",
                    "packet_id": "pkt-hist",
                    "attempt_id": "pkt-hist.1",
                    "event": "finished",
                    "lane": "terra",
                    "pool": "chatgpt",
                    "workspace": str(git_repo),
                    "status": "completed",
                    "outcome": "pass",
                },
                state_dir=state_dir,
            )

            r_list_clean = _run_cli(
                "projects",
                "list",
                "--host",
                "hostb",
                "--hosts-dir",
                str(hosts_dir),
                "--state-dir",
                str(state_dir),
                "--ledger",
                str(ledger_path),
                "--checks-dir",
                str(checks_dir),
                "--hub-jobs-dir",
                str(hub_jobs),
                "--json",
            )
            self.assertEqual(r_list_clean.returncode, 0, msg=r_list_clean.stderr)
            listed = json.loads(r_list_clean.stdout)
            self.assertFalse(listed["enforce_registered"])
            by_name = {p["name"]: p for p in listed["projects"]}

            self.assertTrue(by_name["alpha-git"]["exists"])
            self.assertTrue(by_name["alpha-git"]["is_git"])
            self.assertEqual(by_name["alpha-git"]["branch"], "main")
            self.assertTrue(by_name["alpha-git"]["clean"])
            self.assertTrue(by_name["alpha-git"]["has_checks"])
            self.assertIn("unit", by_name["alpha-git"]["checks"])
            self.assertEqual(by_name["alpha-git"]["last_activity"], "2026-11-14T11:30:00Z")

            self.assertTrue(by_name["notes-proj"]["exists"])
            self.assertFalse(by_name["notes-proj"]["is_git"])
            self.assertIsNone(by_name["notes-proj"]["branch"])
            self.assertIsNone(by_name["notes-proj"]["clean"])
            self.assertFalse(by_name["notes-proj"]["has_checks"])
            self.assertEqual(by_name["notes-proj"]["checks"], {})
            self.assertIsNone(by_name["notes-proj"]["last_activity"])

            # Dirty the git repo and verify clean becomes False
            (git_repo / "src" / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
            dirty_statuses = {
                p["name"]: p
                for p in list_projects_status(state_dir, checks_dir=checks_dir)
            }
            self.assertTrue(dirty_statuses["alpha-git"]["is_git"])
            self.assertFalse(dirty_statuses["alpha-git"]["clean"])

            # Enforcement off vs on in submit_packet
            brief_path = root / "brief.md"
            brief_path.write_text("Analyze folder.\n", encoding="utf-8")
            unreg_pkt = {
                "schema": "packet.v1",
                "id": "pkt-unreg",
                "shape": 1,
                "mode": "analyze",
                "title": "Deterministic check",
                "brief_file": str(brief_path),
                "workspace": str(unregistered_ws),
                "checks": [],
                "isolation": "none",
                "budget": {"usd": 0, "minutes": 5},
                "origin": {"kind": "coordinator"},
            }
            # Enforcement off (default): reaches deterministic router (shape 1 -> reject "no model...")
            code_off, res_off = submit_packet(
                unreg_pkt,
                lanes_path=DEFAULT_LANES_PATH,
                hub_config_path=DEFAULT_HUB_CONFIG_PATH,
                hosts_dir=hosts_dir,
                host_override="hostb",
                state_dir_override=state_dir,
                ledger_override=ledger_path,
                hub_jobs_dir=hub_jobs,
                checks_dir=checks_dir,
            )
            self.assertEqual(code_off, 2)
            self.assertNotIn("unregistered_project", "; ".join(res_off["reasons"]))

            # Turn enforcement ON via CLI
            r_enf_on = _run_cli(
                "projects",
                "enforce",
                "--on",
                "--state-dir",
                str(state_dir),
                "--json",
            )
            self.assertEqual(r_enf_on.returncode, 0, msg=r_enf_on.stderr)
            self.assertTrue(json.loads(r_enf_on.stdout)["enforce_registered"])

            code_on, res_on = submit_packet(
                dict(unreg_pkt, id="pkt-unreg-blocked"),
                lanes_path=DEFAULT_LANES_PATH,
                hub_config_path=DEFAULT_HUB_CONFIG_PATH,
                hosts_dir=hosts_dir,
                host_override="hostb",
                state_dir_override=state_dir,
                ledger_override=ledger_path,
                hub_jobs_dir=hub_jobs,
                checks_dir=checks_dir,
            )
            self.assertEqual(code_on, 2)
            self.assertEqual(res_on["status"], "rejected")
            self.assertTrue(any("unregistered_project" in r for r in res_on["reasons"]))

            # Registered workspace passes project gate when enforcement is on
            reg_pkt = dict(unreg_pkt, id="pkt-reg-ok", workspace=str(git_repo))
            code_reg, res_reg = submit_packet(
                reg_pkt,
                lanes_path=DEFAULT_LANES_PATH,
                hub_config_path=DEFAULT_HUB_CONFIG_PATH,
                hosts_dir=hosts_dir,
                host_override="hostb",
                state_dir_override=state_dir,
                ledger_override=ledger_path,
                hub_jobs_dir=hub_jobs,
                checks_dir=checks_dir,
            )
            self.assertEqual(code_reg, 2)  # shape 1 deterministic reject, NOT unregistered_project
            self.assertFalse(any("unregistered_project" in r for r in res_reg["reasons"]))

            # Turn enforcement OFF again & remove via CLI
            r_enf_off = _run_cli(
                "projects",
                "enforce",
                "--off",
                "--state-dir",
                str(state_dir),
                "--json",
            )
            self.assertEqual(r_enf_off.returncode, 0)
            self.assertFalse(load_projects_registry(state_dir)["enforce_registered"])

            r_rem = _run_cli(
                "projects",
                "remove",
                str(non_git),
                "--state-dir",
                str(state_dir),
                "--json",
            )
            self.assertEqual(r_rem.returncode, 0, msg=r_rem.stderr)
            self.assertEqual(json.loads(r_rem.stdout)["removed"]["name"], "notes-proj")
            remaining = list_projects_status(state_dir, checks_dir=checks_dir)
            self.assertEqual([p["name"] for p in remaining], ["alpha-git"])


class FullC3StatusSnapshotTests(unittest.TestCase):
    def setUp(self) -> None:
        self._saved_guard_env = {
            k: os.environ.pop(k)
            for k in ("WORKER_HUB_JOB", "DISPATCH_PACKET")
            if k in os.environ
        }

    def tearDown(self) -> None:
        for k, v in self._saved_guard_env.items():
            os.environ[k] = v

    def test_full_c3_gate_snapshot_and_cli(self) -> None:
        fixed_now = dt.datetime(2026, 11, 14, 17, 0, 0, tzinfo=dt.timezone.utc)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / ".dispatch"
            state_dir.mkdir(parents=True)
            checks_dir = root / "checks"
            checks_dir.mkdir(parents=True)
            hosts_dir = root / "hosts"
            _write_test_hosts(hosts_dir, root)
            hub_jobs = root / "hub_jobs"
            hub_jobs.mkdir(parents=True)
            ledger_path = state_dir / "ledger.jsonl"

            # Projects: one git repo with checks, one non-git folder without checks
            git_ws = root / "forth-demo"
            _init_git_repo(git_ws, branch="feature/c3")
            nongit_ws = root / "scratch-docs"
            nongit_ws.mkdir(parents=True)

            add_project(state_dir, git_ws, name="forth-demo", now=fixed_now)
            add_project(state_dir, nongit_ws, name="scratch-docs", now=fixed_now)
            add_project_check(
                state_dir,
                "forth-demo",
                "smoke",
                argv=[sys.executable, "-B", "-c", "print('smoke ok')"],
                cwd=".",
                timeout_s=20,
                checks_dir=checks_dir,
            )

            # User lanes overlay adding local ollama_chat + online openai_compat dollar pool
            user_lanes_path = root / "lanes.user.json"
            user_lanes_path.write_text(
                json.dumps(
                    {
                        "schema": USER_LANES_SCHEMA,
                        "pools": {
                            "ollama_local": {"kind": "hardware", "max_concurrency": 1},
                            "deepseek_api": {"kind": "dollars", "daily_budget_usd": 4.0, "max_concurrency": 2},
                        },
                        "lanes": {
                            "local.deepseek": {
                                "pool": "ollama_local",
                                "state": "experimental",
                                "allowed_when_experimental": [],
                                "launcher": "ollama_chat",
                                "family": "deepseek",
                                "modes": ["analyze", "review", "plan"],
                                "model": "deepseek-r1:14b",
                            },
                            "online.deepseek": {
                                "pool": "deepseek_api",
                                "state": "experimental",
                                "allowed_when_experimental": [],
                                "launcher": "openai_compat",
                                "family": "deepseek",
                                "modes": ["analyze", "review"],
                                "model": "deepseek-flash",
                                "per_call_usd_cap": 0.10,
                            },
                        },
                        "provider_meta": {
                            "local.deepseek": {
                                "base_url": "http://127.0.0.1:11434",
                                "model_id": "deepseek-r1:14b",
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )

            # Seed pools:
            # - google: exhausted with reset_at (until) 2h in the future, seen 45s ago
            # - anthropic: stale (seen 2h ago > 90m stale_after_min)
            # - chatgpt: ok, seen 12m ago with pct_5h=25, pct_week=10
            # - deepseek_api: dollar pool with $1.00 spent today (25% used)
            pools_path = state_dir / "pools.json"
            reset_iso = format_utc_iso(fixed_now + dt.timedelta(hours=2))
            save_pools(
                pools_path,
                {
                    "google": {
                        "state": "exhausted",
                        "until": reset_iso,
                        "source": "quota_error",
                        "seen": format_utc_iso(fixed_now - dt.timedelta(seconds=45)),
                        "note": "RESOURCE_EXHAUSTED (code 429)",
                    },
                    "anthropic": {
                        "state": "ok",
                        "pct_5h": 40,
                        "pct_week": 20,
                        "source": "manual_set",
                        "seen": format_utc_iso(fixed_now - dt.timedelta(hours=2)),
                    },
                    "chatgpt": {
                        "state": "ok",
                        "pct_5h": 25,
                        "pct_week": 10,
                        "source": "codex_rollout",
                        "seen": format_utc_iso(fixed_now - dt.timedelta(minutes=12)),
                    },
                },
            )

            # Seed model_mismatch pause on hydrogen-high
            save_lane_pause(
                state_dir,
                "hydrogen-high",
                "model_mismatch in job job-bad-1: locked lane 'hydrogen-high' requires 'gemini-4-hydrogen-high'; got ['gemini-2.5-flash']",
                job_id="job-bad-1",
                now=fixed_now - dt.timedelta(minutes=15),
            )

            # Seed queued packet
            queue_dir = state_dir / "queue"
            queue_dir.mkdir(parents=True)
            (queue_dir / "pkt-queued-1.json").write_text(
                json.dumps(
                    {
                        "packet_id": "pkt-queued-1",
                        "wake_at": reset_iso,
                        "queued_at": format_utc_iso(fixed_now - dt.timedelta(minutes=5)),
                        "reasons": [f"pool_exhausted: google (until {reset_iso})"],
                        "packet": {
                            "schema": "packet.v1",
                            "id": "pkt-queued-1",
                            "shape": 6,
                            "mode": "analyze",
                            "title": "Queued google analysis",
                            "workspace": str(git_ws),
                            "route_override": ["hydrogen-high"],
                        },
                    }
                ),
                encoding="utf-8",
            )

            # Seed ledger events:
            # 1) Unverified completed + checked + reviewed attempt (for review_inbox)
            # 2) Handed back attempt (for handbacks)
            # 3) Mismatched model attempt on hydrogen-high + good attempt on terra + dollar spend on deepseek_api
            events = [
                {
                    "time": format_utc_iso(fixed_now - dt.timedelta(minutes=20)),
                    "host": "hostb",
                    "packet_id": "pkt-review-1",
                    "attempt_id": "pkt-review-1.1",
                    "event": "routed",
                    "shape": 11,
                    "mode": "implement",
                    "lane": "terra",
                    "pool": "chatgpt",
                    "workspace": str(git_ws),
                    "status": "routed",
                    "outcome": "unverified",
                },
                {
                    "time": format_utc_iso(fixed_now - dt.timedelta(minutes=18)),
                    "host": "hostb",
                    "packet_id": "pkt-review-1",
                    "attempt_id": "pkt-review-1.1",
                    "event": "finished",
                    "lane": "terra",
                    "pool": "chatgpt",
                    "resolved_models": ["gpt-6.1-terra"],
                    "changed_files": ["src/app.py"],
                    "status": "completed",
                    "seconds": 12.4,
                },
                {
                    "time": format_utc_iso(fixed_now - dt.timedelta(minutes=17)),
                    "host": "hostb",
                    "packet_id": "pkt-review-1",
                    "attempt_id": "pkt-review-1.1",
                    "event": "checked",
                    "checks": [{"name": "smoke", "exit": 0, "seconds": 0.25, "tail": "smoke ok"}],
                    "status": "checks_passed",
                },
                {
                    "time": format_utc_iso(fixed_now - dt.timedelta(minutes=16)),
                    "host": "hostb",
                    "packet_id": "pkt-review-1",
                    "attempt_id": "pkt-review-1.1",
                    "event": "reviewed",
                    "review_verdict": {"verdict": "ok", "findings": []},
                },
                {
                    "time": format_utc_iso(fixed_now - dt.timedelta(minutes=15)),
                    "host": "hostb",
                    "packet_id": "pkt-hb-1",
                    "attempt_id": "pkt-hb-1.1",
                    "event": "routed",
                    "shape": 11,
                    "mode": "implement",
                    "lane": "hydrogen-high",
                    "pool": "google",
                    "workspace": str(git_ws),
                    "status": "routed",
                    "outcome": "unverified",
                },
                {
                    "time": format_utc_iso(fixed_now - dt.timedelta(minutes=14)),
                    "host": "hostb",
                    "packet_id": "pkt-hb-1",
                    "attempt_id": "pkt-hb-1.1",
                    "event": "handed_back",
                    "status": "model_mismatch",
                    "error_code": "model_mismatch",
                    "resolved_models": ["gemini-2.5-flash"],
                    "outcome": "unverified",
                    "outcome_note": "model_mismatch in job job-bad-1: got gemini-2.5-flash",
                },
                {
                    "time": format_utc_iso(fixed_now - dt.timedelta(minutes=10)),
                    "host": "hostb",
                    "packet_id": "pkt-ds-1",
                    "attempt_id": "pkt-ds-1.1",
                    "event": "finished",
                    "lane": "online.deepseek",
                    "pool": "deepseek_api",
                    "resolved_models": ["deepseek-flash"],
                    "workspace": str(nongit_ws),
                    "status": "completed",
                    "usd": 1.0,
                    "outcome": "pass",
                },
            ]
            for ev in events:
                append_event(ledger_path, ev, state_dir=state_dir)

            # Spawn two real live subprocesses so load_running_jobs sees two active PIDs
            procs: list[subprocess.Popen[str]] = []
            try:
                for idx in range(2):
                    procs.append(
                        subprocess.Popen(
                            [sys.executable, "-B", "-c", "import time; time.sleep(30)"],
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                        )
                    )

                boot_iso = format_utc_iso(get_boot_time())
                reserve_slot(
                    state_dir,
                    {
                        "attempt_id": "pkt-run-1.1",
                        "packet_id": "pkt-run-1",
                        "lane": "terra",
                        "model": "gpt-6.1-terra",
                        "pool": "chatgpt",
                        "workspace": str(git_ws),
                        "runner_pid": procs[0].pid,
                        "boot_time": boot_iso,
                        "started_at": format_utc_iso(fixed_now - dt.timedelta(seconds=90)),
                    },
                )
                reserve_slot(
                    state_dir,
                    {
                        "attempt_id": "pkt-run-2.1",
                        "packet_id": "pkt-run-2",
                        "lane": "sonnet",
                        "model": "sonnet",
                        "pool": "anthropic",
                        "workspace": str(nongit_ws),
                        "runner_pid": procs[1].pid,
                        "boot_time": boot_iso,
                        "started_at": format_utc_iso(fixed_now - dt.timedelta(seconds=30)),
                    },
                )

                # 1) Direct Python API get_status()
                snap = get_status(
                    lanes_path=DEFAULT_LANES_PATH,
                    hub_config_path=DEFAULT_HUB_CONFIG_PATH,
                    hosts_dir=hosts_dir,
                    host_override="hostb",
                    state_dir_override=state_dir,
                    ledger_override=ledger_path,
                    user_lanes_path=user_lanes_path,
                    hub_jobs_dir=hub_jobs,
                    checks_dir=checks_dir,
                    now_fn=lambda: fixed_now,
                )

                # Backwards-compatible keys + generated_at
                for key in (
                    "generated_at",
                    "host",
                    "state_dir",
                    "pools",
                    "lanes",
                    "running",
                    "queue",
                    "handbacks",
                    "review_inbox",
                    "projects",
                    "worktrees",
                    "packets",
                    "reaped",
                ):
                    self.assertIn(key, snap)
                self.assertEqual(snap["generated_at"], format_utc_iso(fixed_now))
                self.assertEqual(snap["host"], "hostb")

                # Running jobs (2 active)
                self.assertEqual(len(snap["running"]), 2)
                running_by_att = {r["attempt_id"]: r for r in snap["running"]}
                self.assertEqual(running_by_att["pkt-run-1.1"]["elapsed_seconds"], 90.0)
                self.assertEqual(running_by_att["pkt-run-2.1"]["elapsed_seconds"], 30.0)
                self.assertFalse(running_by_att["pkt-run-1.1"]["direct_hub"])

                # Queue (1 queued with metadata)
                self.assertEqual(len(snap["queue"]), 1)
                self.assertEqual(snap["queue"][0]["packet_id"], "pkt-queued-1")
                self.assertEqual(snap["queue"][0]["wake_at"], reset_iso)
                self.assertEqual(snap["queue"][0]["title"], "Queued google analysis")
                self.assertEqual(snap["queue"][0]["mode"], "analyze")
                self.assertEqual(snap["queue"][0]["shape"], 6)
                self.assertEqual(snap["queue"][0]["route_override"], ["hydrogen-high"])
                self.assertTrue(snap["queue"][0]["reasons"])

                # Pools (exhausted with reset_at, stale anthropic, chatgpt pct, user deepseek_api dollars)
                pools = snap["pools"]
                self.assertEqual(pools["google"]["state"], "exhausted")
                self.assertEqual(pools["google"]["reset_at"], reset_iso)
                self.assertEqual(pools["google"]["age_seconds"], 45.0)
                self.assertEqual(pools["google"]["age_label"], "45s ago")
                self.assertFalse(pools["google"]["stale"])

                self.assertEqual(pools["anthropic"]["state"], "unknown")
                self.assertTrue(pools["anthropic"]["stale"])
                self.assertEqual(pools["anthropic"]["age_label"], "2h ago")

                self.assertEqual(pools["chatgpt"]["state"], "ok")
                self.assertEqual(pools["chatgpt"]["age_label"], "12m ago")
                self.assertEqual(pools["chatgpt"]["used_pct"], 25.0)
                self.assertEqual(pools["chatgpt"]["remaining_pct"], 75.0)

                self.assertEqual(pools["local"]["age_label"], "never")
                self.assertIsNone(pools["local"]["age_seconds"])

                self.assertIn("deepseek_api", pools)
                self.assertEqual(pools["deepseek_api"]["daily_spent_usd"], 1.0)
                self.assertEqual(pools["deepseek_api"]["remaining_usd"], 3.0)
                self.assertEqual(pools["deepseek_api"]["used_pct"], 25.0)
                self.assertEqual(pools["deepseek_api"]["remaining_pct"], 75.0)

                # Lanes (model_locked, expected_model, online_or_local, state_display, mismatch warning, local_detail)
                lanes = snap["lanes"]
                self.assertTrue(lanes["hydrogen-high"]["model_locked"])
                self.assertEqual(lanes["hydrogen-high"]["expected_model"], "gemini-4-hydrogen-high")
                self.assertEqual(lanes["hydrogen-high"]["online_or_local"], "online")
                self.assertEqual(lanes["hydrogen-high"]["state"], "paused")
                self.assertEqual(lanes["hydrogen-high"]["state_symbol"], "⏸")
                self.assertEqual(lanes["hydrogen-high"]["state_display"], "⏸ paused")
                self.assertEqual(lanes["hydrogen-high"]["last_reported_model"], "gemini-2.5-flash")
                self.assertIn("model_mismatch", lanes["hydrogen-high"]["model_mismatch_warning"])
                self.assertIsNone(lanes["hydrogen-high"]["local_detail"])

                self.assertEqual(lanes["terra"]["state_display"], "● active")
                self.assertEqual(lanes["terra"]["last_reported_model"], "gpt-6.1-terra")
                self.assertIsNone(lanes["terra"]["model_mismatch_warning"])

                self.assertEqual(lanes["local.forth"]["online_or_local"], "local")
                self.assertFalse(lanes["local.forth"]["model_locked"])
                # Lanes are not pinned to a host; hostb lists the localscout launcher.
                self.assertTrue(lanes["local.forth"]["host_available"])
                self.assertIn("localscout", lanes["local.forth"]["local_detail"])

                self.assertEqual(lanes["local.deepseek"]["state_display"], "⚗ experimental")
                self.assertEqual(lanes["local.deepseek"]["online_or_local"], "local")
                self.assertIn("ollama deepseek-r1:14b", lanes["local.deepseek"]["local_detail"])

                # Handbacks (1 unresolved model_mismatch)
                self.assertEqual(len(snap["handbacks"]), 1)
                self.assertEqual(snap["handbacks"][0]["packet_id"], "pkt-hb-1")
                self.assertEqual(snap["handbacks"][0]["status"], "model_mismatch")

                # Review inbox (1 unverified completed+checked+reviewed)
                self.assertEqual(len(snap["review_inbox"]), 1)
                rev_item = snap["review_inbox"][0]
                self.assertEqual(rev_item["packet_id"], "pkt-review-1")
                self.assertEqual(rev_item["attempt_id"], "pkt-review-1.1")
                self.assertEqual(rev_item["changed_files"], ["src/app.py"])
                self.assertEqual(len(rev_item["checks"]), 1)
                self.assertEqual(rev_item["checks"][0]["name"], "smoke")
                self.assertEqual(rev_item["review_verdict"], {"verdict": "ok", "findings": []})

                # Projects (git with checks + 1 running, non-git without checks + 1 running)
                proj_by_name = {p["name"]: p for p in snap["projects"]}
                self.assertTrue(proj_by_name["forth-demo"]["is_git"])
                self.assertEqual(proj_by_name["forth-demo"]["branch"], "feature/c3")
                self.assertTrue(proj_by_name["forth-demo"]["has_checks"])
                self.assertEqual(proj_by_name["forth-demo"]["running_jobs"]["count"], 1)
                self.assertEqual(proj_by_name["forth-demo"]["running_jobs"]["ids"], ["pkt-run-1.1"])

                self.assertFalse(proj_by_name["scratch-docs"]["is_git"])
                self.assertIsNone(proj_by_name["scratch-docs"]["branch"])
                self.assertIsNone(proj_by_name["scratch-docs"]["clean"])
                self.assertFalse(proj_by_name["scratch-docs"]["has_checks"])
                self.assertEqual(proj_by_name["scratch-docs"]["running_jobs"]["count"], 1)
                self.assertEqual(proj_by_name["scratch-docs"]["running_jobs"]["ids"], ["pkt-run-2.1"])

                # 2) CLI `dispatch status --json` and human output
                fixed_now_iso = format_utc_iso(fixed_now)
                cli_json = _run_cli(
                    "status",
                    "--json",
                    "--host",
                    "hostb",
                    "--hosts-dir",
                    str(hosts_dir),
                    "--state-dir",
                    str(state_dir),
                    "--ledger",
                    str(ledger_path),
                    "--user-lanes",
                    str(user_lanes_path),
                    "--hub-jobs-dir",
                    str(hub_jobs),
                    "--checks-dir",
                    str(checks_dir),
                    "--now",
                    fixed_now_iso,
                )
                self.assertEqual(cli_json.returncode, 0, msg=cli_json.stderr)
                cli_data = json.loads(cli_json.stdout)
                self.assertEqual(cli_data["generated_at"], fixed_now_iso)
                self.assertEqual(len(cli_data["running"]), 2)
                self.assertEqual(len(cli_data["queue"]), 1)
                self.assertEqual(len(cli_data["handbacks"]), 1)
                self.assertEqual(len(cli_data["review_inbox"]), 1)
                self.assertEqual(cli_data["pools"]["google"]["state"], "exhausted")

                cli_text = _run_cli(
                    "status",
                    "--host",
                    "hostb",
                    "--hosts-dir",
                    str(hosts_dir),
                    "--state-dir",
                    str(state_dir),
                    "--ledger",
                    str(ledger_path),
                    "--user-lanes",
                    str(user_lanes_path),
                    "--hub-jobs-dir",
                    str(hub_jobs),
                    "--checks-dir",
                    str(checks_dir),
                    "--now",
                    fixed_now_iso,
                )
                self.assertEqual(cli_text.returncode, 0, msg=cli_text.stderr)
                self.assertIn("Pools:", cli_text.stdout)
                self.assertIn("Lanes:", cli_text.stdout)
                self.assertIn("review_inbox pkt-review-1", cli_text.stdout)
                self.assertIn("handback pkt-hb-1", cli_text.stdout)
                self.assertIn("project forth-demo", cli_text.stdout)

                # 3) Noting pkt-review-1 removes it from review_inbox
                note_packet(
                    "pkt-review-1",
                    outcome="pass",
                    verification="smoke check passed and review verdict ok",
                    lanes_path=DEFAULT_LANES_PATH,
                    hub_config_path=DEFAULT_HUB_CONFIG_PATH,
                    hosts_dir=hosts_dir,
                    host_override="hostb",
                    state_dir_override=state_dir,
                    ledger_override=ledger_path,
                    user_lanes_path=user_lanes_path,
                    hub_jobs_dir=hub_jobs,
                    now_fn=lambda: fixed_now + dt.timedelta(minutes=1),
                )
                after_note = get_status(
                    lanes_path=DEFAULT_LANES_PATH,
                    hub_config_path=DEFAULT_HUB_CONFIG_PATH,
                    hosts_dir=hosts_dir,
                    host_override="hostb",
                    state_dir_override=state_dir,
                    ledger_override=ledger_path,
                    user_lanes_path=user_lanes_path,
                    hub_jobs_dir=hub_jobs,
                    checks_dir=checks_dir,
                    now_fn=lambda: fixed_now + dt.timedelta(minutes=1),
                )
                self.assertEqual(after_note["review_inbox"], [])
            finally:
                for proc in procs:
                    if proc.poll() is None:
                        proc.terminate()
                        try:
                            proc.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            proc.kill()
                            proc.wait(timeout=5)


if __name__ == "__main__":
    unittest.main()
