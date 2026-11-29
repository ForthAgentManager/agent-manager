"""End-to-end Phase P4 tests with mocked providers covering all P4 gate scenarios and exit codes."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import datetime as dt
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest

HUB_ROOT = Path(__file__).resolve().parents[1]
if str(HUB_ROOT) not in sys.path:
    sys.path.insert(0, str(HUB_ROOT))

import worker_hub
from dispatch.engine import drain_queue, get_status, note_packet, resubmit_packet, submit_packet
from dispatch.ledger import generate_report, import_all_sources, load_folded_attempts, read_events
from dispatch.pools import evaluate_all_pools, format_utc_iso, load_pools, save_pools, utc_now
from dispatch.state import apply_lane_pauses, dispatch_lock, list_worktrees


def _init_git_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=str(repo_dir), check=True, capture_output=True, text=True)
    subprocess.run(["git", "config", "user.email", "test" + "@" + "example.invalid"], cwd=str(repo_dir), check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(repo_dir), check=True)
    (repo_dir / "src").mkdir(exist_ok=True)
    (repo_dir / "src" / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    (repo_dir / "README.md").write_text("# Demo\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=str(repo_dir), check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo_dir), check=True, capture_output=True)


def _py_cmd(code: str) -> list[str]:
    return [sys.executable, "-B", "-c", code]


def _codex_complete_script(payload: dict | None = None, file_write: tuple[str, str] | None = None) -> str:
    text_msg = json.dumps(payload) + "\nSTATUS: COMPLETE" if payload is not None else "All done.\nSTATUS: COMPLETE"
    return (
        "import json, pathlib, sys; "
        "sys.stdin.read(); "
        + (
            f"p = pathlib.Path({file_write[0]!r}); p.parent.mkdir(parents=True, exist_ok=True); "
            f"p.write_text({file_write[1]!r}, encoding='utf-8'); "
            if file_write
            else ""
        )
        + "print(json.dumps({'type':'thread.started','thread_id':'th-1','model':'gpt-6.1-terra'})); "
        + f"print(json.dumps({{'type':'item.completed','item':{{'type':'agent_message','text':{text_msg!r}}}}})); "
        + "print(json.dumps({'type':'turn.completed','usage':{'input_tokens':100,'output_tokens':25}}))"
    )


class PhaseP4EndToEndTests(unittest.TestCase):
    def setUp(self) -> None:
        self._saved_guard_env = {
            k: os.environ.pop(k)
            for k in ("WORKER_HUB_JOB", "DISPATCH_PACKET")
            if k in os.environ
        }

    def tearDown(self) -> None:
        for k, v in self._saved_guard_env.items():
            os.environ[k] = v

    def _setup_env(self, tmp: str) -> dict[str, Path]:
        root = Path(tmp)
        repo = root / "repo"
        _init_git_repo(repo)
        state_dir = root / "state"
        state_dir.mkdir(parents=True)
        hub_jobs = root / "hub_jobs"
        hub_jobs.mkdir(parents=True)
        checks_dir = root / "checks"
        checks_dir.mkdir(parents=True)
        hosts_dir = root / "hosts"
        hosts_dir.mkdir(parents=True)

        # Workspace check file keyed by folder name
        (checks_dir / f"{repo.name}.json").write_text(
            json.dumps(
                {
                    "ok_check": {"argv": [sys.executable, "-B", "run_check.py"], "cwd": ".", "timeout_s": 15},
                    "fail_check": {
                        "argv": [sys.executable, "-B", "-c", "import sys; print('fail detail'); sys.exit(1)"],
                        "cwd": ".",
                        "timeout_s": 15,
                    },
                }
            ),
            encoding="utf-8",
        )
        (repo / "run_check.py").write_text("import sys\nprint('CHECK PASSED')\nsys.exit(0)\n", encoding="utf-8")
        subprocess.run(["git", "add", "run_check.py"], cwd=str(repo), check=True)
        subprocess.run(["git", "commit", "-m", "add check"], cwd=str(repo), check=True, capture_output=True)

        # Test host configs pointing at temp state_dir (both hostb & hosta required by lanes.json)
        (hosts_dir / "hostb.json").write_text(
            json.dumps(
                {
                    "schema": "dispatch.host.v1",
                    "name": "hostb",
                    "computer_names": ["TEST-HOSTB"],
                    "state_root": str(root),
                    "hub_root": str(HUB_ROOT),
                    "launchers": ["hub", "localscout", "vibe"],
                    "localscout_root": str(root),
                    "vibe_root": str(root),
                    "peer_ledgers": [],
                }
            ),
            encoding="utf-8",
        )
        (hosts_dir / "hosta.json").write_text(
            json.dumps(
                {
                    "schema": "dispatch.host.v1",
                    "name": "hosta",
                    "computer_names": ["TEST-HOSTA"],
                    "state_root": str(root),
                    "hub_root": str(HUB_ROOT),
                    "launchers": ["hub", "localscout", "vibe"],
                    "localscout_root": str(root),
                    "vibe_root": str(root),
                    "peer_ledgers": [],
                }
            ),
            encoding="utf-8",
        )

        # Load real lanes & hub config as baseline so shapes/routes match live registry
        lanes_data = json.loads((HUB_ROOT / "lanes.json").read_text(encoding="utf-8"))
        lanes_path = root / "lanes.json"
        lanes_path.write_text(json.dumps(lanes_data, indent=2), encoding="utf-8")
        hub_cfg = json.loads((HUB_ROOT / "config.json").read_text(encoding="utf-8"))
        hub_cfg["jobs_root"] = str(hub_jobs)
        hub_cfg_path = root / "config.json"
        hub_cfg_path.write_text(json.dumps(hub_cfg, indent=2), encoding="utf-8")

        # Mark pools ok cleanly
        pools_state = load_pools(state_dir / "pools.json", lanes_data)
        now_s = format_utc_iso(utc_now())
        for p in list(pools_state.keys()):
            pools_state[p] = {"state": "ok", "until": None, "source": "probe", "seen": now_s}
        save_pools(state_dir / "pools.json", pools_state)

        return {
            "root": root,
            "repo": repo,
            "state": state_dir,
            "ledger": state_dir / "ledger.jsonl",
            "hub_jobs": hub_jobs,
            "checks": checks_dir,
            "hosts": hosts_dir,
            "lanes": lanes_path,
            "hub_cfg_path": hub_cfg_path,
        }

    def _brief(self, env: dict[str, Path], name: str, text: str = "Implement the change.") -> str:
        p = env["root"] / name
        p.write_text(text, encoding="utf-8")
        return str(p)

    def _base_kwargs(self, env: dict[str, Path], hub_cfg: dict | None = None) -> dict:
        cfg = hub_cfg or json.loads(env["hub_cfg_path"].read_text(encoding="utf-8"))
        return {
            "lanes_path": env["lanes"],
            "hub_config_path": env["hub_cfg_path"],
            "hosts_dir": env["hosts"],
            "host_override": "hostb",
            "state_dir_override": env["state"],
            "ledger_override": env["ledger"],
            "hub_jobs_dir": env["hub_jobs"],
            "checks_dir": env["checks"],
            "hub_config_override": cfg,
            "selector_fn": lambda _tc, _tok, _spec: {"action": "run", "state": "LOADED"},
        }

    def test_clean_submit_checks_pass_and_check_script_changed_and_checks_fail(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = self._setup_env(tmp)
            kw = self._base_kwargs(env)

            pkt1 = {
                "schema": "packet.v1",
                "id": "p4-clean-1",
                "shape": 11,
                "mode": "implement",
                "title": "Clean edit",
                "brief_file": self._brief(env, "b1.md"),
                "workspace": str(env["repo"]),
                "write_scope": ["src/**"],
                "checks": [{"name": "ok_check"}],
                "isolation": "none",
                "auto_review": False,
                "budget": {"usd": 0, "minutes": 5},
                "origin": {"kind": "coordinator"},
            }
            code, res = submit_packet(
                pkt1,
                hub_command_override=lambda _l, _s, _p: _py_cmd(
                    _codex_complete_script(file_write=("src/app.py", "VALUE = 2\n"))
                ),
                **kw,
            )
            self.assertEqual(code, 0, msg=res)
            self.assertEqual(res["status"], "completed")
            self.assertEqual(res["changed_files"], ["src/app.py"])
            self.assertEqual(res["checks"][0]["exit"], 0)
            self.assertFalse(res["check_script_changed"])
            # Linked hub job carries dispatch_id
            job_rec = json.loads((env["hub_jobs"] / res["hub_job"] / "job.json").read_text(encoding="utf-8"))
            self.assertEqual(job_rec["dispatch_id"], res["attempt_id"])

            # Check failing test -> exit 1 (checks_failed)
            pkt_fail = dict(pkt1)
            pkt_fail["id"] = "p4-checks-fail"
            pkt_fail["checks"] = [{"name": "fail_check"}]
            code_f, res_f = submit_packet(
                pkt_fail,
                hub_command_override=lambda _l, _s, _p: _py_cmd(_codex_complete_script()),
                **kw,
            )
            self.assertEqual(code_f, 1, msg=res_f)
            self.assertEqual(res_f["status"], "checks_failed")
            self.assertEqual(res_f["checks"][0]["exit"], 1)

            # Check modifying check script sets check_script_changed=True even when check passes
            pkt_sc = dict(pkt1)
            pkt_sc["id"] = "p4-script-changed"
            pkt_sc["write_scope"] = ["run_check.py"]
            code_sc, res_sc = submit_packet(
                pkt_sc,
                hub_command_override=lambda _l, _s, _p: _py_cmd(
                    _codex_complete_script(file_write=("run_check.py", "import sys\nprint('CHEAT')\nsys.exit(0)\n"))
                ),
                **kw,
            )
            self.assertEqual(code_sc, 0, msg=res_sc)
            self.assertTrue(res_sc["check_script_changed"])

    def test_out_of_scope_edit_exit1_no_autorevert(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = self._setup_env(tmp)
            kw = self._base_kwargs(env)
            pkt = {
                "schema": "packet.v1",
                "id": "p4-scope-bad",
                "shape": 11,
                "mode": "implement",
                "title": "Scope bad",
                "brief_file": self._brief(env, "b_scope.md"),
                "workspace": str(env["repo"]),
                "write_scope": ["src/**"],
                "checks": [],
                "isolation": "none",
                "budget": {"usd": 0, "minutes": 5},
                "origin": {"kind": "coordinator"},
            }
            code, res = submit_packet(
                pkt,
                hub_command_override=lambda _l, _s, _p: _py_cmd(
                    _codex_complete_script(file_write=("README.md", "# Edited outside scope\n"))
                ),
                **kw,
            )
            self.assertEqual(code, 1, msg=res)
            self.assertEqual(res["status"], "scope_violation")
            self.assertEqual(res["out_of_scope_files"], ["README.md"])
            # Must NOT auto-revert!
            self.assertIn("Edited outside scope", (env["repo"] / "README.md").read_text(encoding="utf-8"))

    def test_model_mismatch_pauses_lane_and_next_route_skips_it(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = self._setup_env(tmp)
            kw = self._base_kwargs(env)
            pkt = {
                "schema": "packet.v1",
                "id": "p4-model-mismatch",
                "shape": 11,
                "mode": "implement",
                "title": "Test model lock",
                "brief_file": self._brief(env, "b_mm.md"),
                "workspace": str(env["repo"]),
                "write_scope": ["src/**"],
                "checks": [],
                "isolation": "none",
                "route_override": "terra-medium",
                "budget": {"usd": 0, "minutes": 5},
                "origin": {"kind": "coordinator"},
            }
            # Resolved model is wrong (gpt-4o-mini instead of gpt-6.1-terra)
            wrong_script = (
                "import json, sys; sys.stdin.read(); "
                "print(json.dumps({'type':'thread.started','model':'gpt-4o-mini'})); "
                "print(json.dumps({'type':'item.completed','item':{'type':'agent_message','text':'Done.\\nSTATUS: COMPLETE'}}))"
            )
            code, res = submit_packet(
                pkt,
                hub_command_override=lambda _l, _s, _p: _py_cmd(wrong_script),
                **kw,
            )
            self.assertEqual(code, 1, msg=res)
            self.assertEqual(res["status"], "model_mismatch")
            self.assertTrue(res["lane_paused"])
            # lanes.json itself stays untouched; overlay state_dir/lane_pauses.json pauses terra-medium
            lanes_on_disk = json.loads(env["lanes"].read_text(encoding="utf-8"))
            self.assertEqual(lanes_on_disk["lanes"]["terra-medium"]["state"], "active")
            overlaid = apply_lane_pauses(lanes_on_disk, env["state"])
            self.assertEqual(overlaid["lanes"]["terra-medium"]["state"], "paused")

            # Subsequent packet overriding paused terra-medium hands back with lane rejected as paused
            pkt2 = dict(pkt)
            pkt2["id"] = "p4-model-mismatch-2"
            code2, res2 = submit_packet(pkt2, **kw)
            self.assertEqual(code2, 5, msg=res2)
            self.assertEqual(res2["action"], "handback_to_coordinator")
            self.assertEqual(res2["decision"]["considered"][0]["status"], "rejected")
            self.assertIn("paused:", res2["decision"]["considered"][0]["reason"])

    def test_localscout_self_verifying_not_accepted_escalates_in_same_submit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = self._setup_env(tmp)
            kw = dict(self._base_kwargs(env))
            kw["host_override"] = "hosta"
            pkt = {
                "schema": "packet.v1",
                "id": "p4-forth-esc",
                "shape": 19,
                "mode": "forth_define",
                "title": "Define DOUBLE",
                "brief_file": self._brief(env, "b_forth.md"),
                "workspace": str(env["repo"]),
                "write_scope": ["src/**"],
                "checks": [],
                "isolation": "none",
                "auto_review": False,
                "forth_name": "DOUBLE",
                "forth_effect": "( n -- 2n )",
                "acceptance_cases": ["basic=4 DOUBLE . -> 8"],
                "budget": {"usd": 0, "minutes": 5},
                "origin": {"kind": "coordinator"},
            }
            calls: list[str] = []

            def fake_ls(_cmd, _p, _l, _t):
                calls.append("local.forth")
                return 0, json.dumps({"ok": False, "word_source": ": DOUBLE ;"}), ""

            def fake_hub(hub_lane, _spec, _pkt):
                calls.append(hub_lane)
                return _py_cmd(
                    "import json, sys; sys.stdin.read(); "
                    "print(json.dumps({'type':'thread.started','model':'gpt-6.1-terra'})); "
                    "print(json.dumps({'type':'item.completed','item':{'type':'agent_message','text':'Defined.\\nSTATUS: COMPLETE'}}))"
                )

            code, res = submit_packet(
                pkt,
                localscout_runner=fake_ls,
                hub_command_override=fake_hub,
                **kw,
            )
            self.assertEqual(code, 0, msg=res)
            self.assertEqual(calls[0], "local.forth")
            self.assertIn("terra", calls[1])
            self.assertEqual(res["lane"], "terra")

    def test_mid_job_quota_untouched_escalates_vs_dirty_hands_back(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = self._setup_env(tmp)
            kw = self._base_kwargs(env)

            # Case A: untouched workspace + mid-job quota on first lane (terra, pool=chatgpt) -> marks chatgpt exhausted and escalates cleanly
            pkt_clean_q = {
                "schema": "packet.v1",
                "id": "p4-quota-untouched",
                "shape": 11,
                "mode": "implement",
                "title": "Untouched quota escalation",
                "brief_file": self._brief(env, "b_q1.md"),
                "workspace": str(env["repo"]),
                "write_scope": ["src/**"],
                "checks": [],
                "isolation": "none",
                "auto_review": False,
                "budget": {"usd": 0, "minutes": 5},
                "origin": {"kind": "coordinator"},
            }
            launched: list[str] = []

            def fake_hub_a(hub_lane, _spec, _pkt):
                launched.append(hub_lane)
                if len(launched) == 1:
                    # First rung (terra, codex provider) hits usage limit without touching any file
                    return _py_cmd(
                        "import sys; sys.stdin.read(); "
                        "print('You\\'ve hit your usage limit. Try again in 2 hours.', file=sys.stderr); "
                        "sys.exit(1)"
                    )
                # Fallback rung (hydrogen-high) completes cleanly
                return _py_cmd(
                    "import json, pathlib, sys; sys.stdin.read(); "
                    "pathlib.Path('src/app.py').write_text('VALUE = 9\\n', encoding='utf-8'); "
                    "print(json.dumps({'type':'result','model':'gemini-4-hydrogen-high','result':'Done.\\nSTATUS: COMPLETE'}))"
                )

            code_a, res_a = submit_packet(pkt_clean_q, hub_command_override=fake_hub_a, **kw)
            self.assertEqual(code_a, 0, msg=res_a)
            self.assertGreaterEqual(len(launched), 2)
            # First pool (chatgpt) is now exhausted in pools.json
            eval_pools = evaluate_all_pools(
                json.loads(env["lanes"].read_text(encoding="utf-8")),
                load_pools(env["state"] / "pools.json"),
                ledger_path=env["ledger"],
            )
            self.assertEqual(eval_pools["chatgpt"]["state"], "exhausted")

            # Restore chatgpt pool ok for Case B, where worker dirties workspace THEN hits quota -> exit 5 handback
            lanes_data = json.loads(env["lanes"].read_text(encoding="utf-8"))
            ps = load_pools(env["state"] / "pools.json", lanes_data)
            ps["chatgpt"] = {"state": "ok", "until": None, "seen": format_utc_iso(utc_now()), "source": "probe"}
            save_pools(env["state"] / "pools.json", ps)

            pkt_dirty_q = dict(pkt_clean_q)
            pkt_dirty_q["id"] = "p4-quota-dirty"
            launched_b: list[str] = []

            def fake_hub_b(hub_lane, _spec, _pkt):
                launched_b.append(hub_lane)
                return _py_cmd(
                    "import pathlib, sys; sys.stdin.read(); "
                    "pathlib.Path('src/app.py').write_text('VALUE = 999\\n', encoding='utf-8'); "
                    "print('You\\'ve hit your usage limit. Try again in 2 hours.', file=sys.stderr); "
                    "sys.exit(1)"
                )

            code_b, res_b = submit_packet(pkt_dirty_q, hub_command_override=fake_hub_b, **kw)
            self.assertEqual(code_b, 5, msg=res_b)
            self.assertEqual(res_b["status"], "handed_back")
            self.assertEqual(res_b["changed_files"], ["src/app.py"])
            self.assertEqual(len(launched_b), 1)

    def test_concurrency_serialization_two_submits_max_one_active(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = self._setup_env(tmp)
            kw = self._base_kwargs(env)
            trace_log = env["root"] / "trace.log"

            def timed_cmd(hub_lane, _spec, pkt):
                pid_tag = pkt["id"]
                return _py_cmd(
                    "import pathlib, json, time, sys; sys.stdin.read(); "
                    f"f = pathlib.Path({str(trace_log)!r}); "
                    f"f.open('a', encoding='utf-8').write('{pid_tag}:start\\n'); "
                    "time.sleep(0.4); "
                    f"f.open('a', encoding='utf-8').write('{pid_tag}:end\\n'); "
                    "print(json.dumps({'type':'thread.started','model':'gpt-6.1-terra'})); "
                    "print(json.dumps({'type':'item.completed','item':{'type':'agent_message','text':'Done.\\nSTATUS: COMPLETE'}}))"
                )

            pkt_a = {
                "schema": "packet.v1",
                "id": "p4-conc-a",
                "shape": 11,
                "mode": "implement",
                "title": "Conc A",
                "brief_file": self._brief(env, "b_ca.md"),
                "workspace": str(env["repo"]),
                "write_scope": ["src/**"],
                "checks": [],
                "isolation": "none",
                "auto_review": False,
                "budget": {"usd": 0, "minutes": 5},
                "origin": {"kind": "coordinator"},
            }
            pkt_b = dict(pkt_a)
            pkt_b["id"] = "p4-conc-b"

            with ThreadPoolExecutor(max_workers=2) as pool:
                fa = pool.submit(submit_packet, pkt_a, wait_poll_s=0.1, hub_command_override=timed_cmd, **kw)
                time.sleep(0.08)
                fb = pool.submit(submit_packet, pkt_b, wait_poll_s=0.1, hub_command_override=timed_cmd, **kw)
                ca, ra = fa.result(timeout=30)
                cb, rb = fb.result(timeout=30)

            self.assertEqual((ca, cb), (0, 0), msg=(ra, rb))
            lines = trace_log.read_text(encoding="utf-8").splitlines()
            # Must be serialized: first starts & ends before second starts
            self.assertEqual(len(lines), 4)
            self.assertTrue(lines[0].endswith(":start"))
            self.assertTrue(lines[1].endswith(":end"))
            self.assertEqual(lines[0].split(":")[0], lines[1].split(":")[0])
            self.assertTrue(lines[2].endswith(":start"))
            self.assertTrue(lines[3].endswith(":end"))

            # Also verify budget.minutes wait-budget exhaustion returns exit 5
            pkt_wait_timeout = dict(pkt_a)
            pkt_wait_timeout["id"] = "p4-wait-exp"
            pkt_wait_timeout["budget"] = {"usd": 0, "minutes": 0.005}
            with dispatch_lock(env["state"]):
                from dispatch.state import reserve_slot

                reserve_slot(
                    env["state"],
                    {
                        "attempt_id": "att-live-blocker",
                        "packet_id": "pkt-live-blocker",
                        "lane": "terra",
                        "pool": "chatgpt",
                        "workspace": str(env["repo"]),
                        "write_scope": ["src/**"],
                        "pid": os.getpid(),
                        "runner_pid": os.getpid(),
                        "boot_time": format_utc_iso(utc_now()),
                    },
                )
            cw, rw = submit_packet(
                pkt_wait_timeout, wait_poll_s=0.05, hub_command_override=timed_cmd, **kw
            )
            self.assertEqual(cw, 5, msg=rw)

    def test_worktree_isolation_and_autoreview_over_30_lines(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = self._setup_env(tmp)
            kw = self._base_kwargs(env)
            big_code = "\n".join(f"LINE_{i} = {i}" for i in range(40)) + "\n"
            pkt = {
                "schema": "packet.v1",
                "id": "p4-wt-1",
                "shape": 11,
                "mode": "implement",
                "title": "Worktree change",
                "brief_file": self._brief(env, "b_wt.md"),
                "workspace": str(env["repo"]),
                "write_scope": ["src/**"],
                "checks": [{"name": "ok_check"}],
                "isolation": "worktree",
                "budget": {"usd": 0, "minutes": 5},
                "origin": {"kind": "coordinator"},
            }
            called_modes: list[tuple[str, str]] = []

            def wt_cmd(hub_lane, _spec, cur_pkt):
                called_modes.append((str(cur_pkt["mode"]), hub_lane))
                if cur_pkt["mode"] == "review":
                    verdict = json.dumps({"verdict": "ok", "findings": []})
                    review_text = f"Review complete.\n{verdict}\nSTATUS: COMPLETE"
                    return _py_cmd(
                        "import json, sys; sys.stdin.read(); "
                        "print(json.dumps({'type':'result','model':'claude-opus-5-5','result':" + repr(review_text) + "}))"
                    )
                return _py_cmd(
                    "import pathlib, json, sys; sys.stdin.read(); "
                    f"pathlib.Path('src/app.py').write_text({big_code!r}, encoding='utf-8'); "
                    "print(json.dumps({'type':'thread.started','model':'gpt-6.1-terra'})); "
                    "print(json.dumps({'type':'item.completed','item':{'type':'agent_message','text':'Done.\\nSTATUS: COMPLETE'}}))"
                )

            code, res = submit_packet(pkt, hub_command_override=wt_cmd, **kw)
            self.assertEqual(code, 0, msg=res)
            self.assertEqual(res["outcome"], "unverified")
            self.assertEqual(res["branch"], "dispatch/p4-wt-1")
            wt_path = Path(res["worktree_path"])
            self.assertTrue(wt_path.is_dir())
            self.assertEqual((env["repo"] / "src" / "app.py").read_text(encoding="utf-8"), "VALUE = 1\n")
            self.assertIn("LINE_35", (wt_path / "src" / "app.py").read_text(encoding="utf-8"))
            self.assertEqual(len(list_worktrees(env["state"])), 1)
            self.assertTrue(any(m == "review" for m, _ in called_modes))
            # Standard review tier (opus-high, sol-high): the openai (terra) implementer gets Opus High.
            rev_lanes = [hl for m, hl in called_modes if m == "review"]
            self.assertEqual(rev_lanes, ["opus-high"])
            self.assertEqual(res["auto_review_tier"], "standard")
            self.assertEqual(res["review_verdict"]["verdict"], "ok")

    def _auto_review_lanes(self, *, lines: int, shape: int, pid: str) -> tuple[list[str], list[str], dict]:
        """Run one implement packet that writes `lines` lines; return (implementer lanes, review lanes, result)."""
        with tempfile.TemporaryDirectory() as tmp:
            env = self._setup_env(tmp)
            kw = self._base_kwargs(env)
            code_text = "\n".join(f"LINE_{i} = {i}" for i in range(lines)) + "\n"
            pkt = {
                "schema": "packet.v1", "id": pid, "shape": shape, "mode": "implement", "title": "Change",
                "brief_file": self._brief(env, f"{pid}.md"), "workspace": str(env["repo"]),
                "write_scope": ["src/**"], "checks": [{"name": "ok_check"}], "isolation": "worktree",
                "budget": {"usd": 0, "minutes": 5}, "origin": {"kind": "coordinator"},
            }
            calls: list[tuple[str, str]] = []

            def cmd(hub_lane, _spec, cur_pkt):
                calls.append((str(cur_pkt["mode"]), hub_lane))
                if cur_pkt["mode"] == "review":
                    text = "Reviewed.\n" + json.dumps({"verdict": "ok", "findings": []}) + "\nSTATUS: COMPLETE"
                    return _py_cmd("import json, sys; sys.stdin.read(); "
                                   "print(json.dumps({'type':'result','result':" + repr(text) + "}))")
                return _py_cmd(
                    "import pathlib, json, sys; sys.stdin.read(); "
                    f"pathlib.Path('src/app.py').write_text({code_text!r}, encoding='utf-8'); "
                    "print(json.dumps({'type':'result','result':'Done.\\nSTATUS: COMPLETE'}))"
                )

            code, res = submit_packet(pkt, hub_command_override=cmd, **kw)
            self.assertEqual(code, 0, msg=res)
            return ([hl for m, hl in calls if m != "review"], [hl for m, hl in calls if m == "review"], res)

    def test_auto_review_tiers(self) -> None:
        # Small diff, Sonnet (anthropic) implementer: standard tier skips opus-high (same family) for sol-high.
        impl, review, res = self._auto_review_lanes(lines=40, shape=12, pid="tier-standard")
        self.assertEqual((impl, review, res["auto_review_tier"]), (["sonnet"], ["sol-high"], "standard"))
        # A diff of 400+ changed lines goes to the big tier: Neon first.
        impl, review, res = self._auto_review_lanes(lines=450, shape=11, pid="tier-big-diff")
        self.assertEqual((impl, review, res["auto_review_tier"]), (["terra"], ["neon-high"], "big"))
        # Shape 9 (security, privacy, concurrency) is always big, whatever the diff size.
        impl, review, res = self._auto_review_lanes(lines=40, shape=9, pid="tier-big-shape")
        self.assertEqual((review, res["auto_review_tier"]), (["neon-high"], "big"))

    def test_recursion_guard_inside_hub_resume_round_and_cli(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = self._setup_env(tmp)
            # Script that on first call (WORKER_HUB_JOB set, no resume marker) returns incomplete + thread_id,
            # and on resume round tries to invoke `py -m dispatch submit ...`!
            marker = env["root"] / "round1_done.flag"
            guard_out = env["root"] / "guard_out.json"
            pkt_dummy = env["root"] / "nested_pkt.json"
            pkt_dummy.write_text(
                json.dumps(
                    {
                        "schema": "packet.v1",
                        "id": "nested-pkt",
                        "shape": 1,
                        "mode": "implement",
                        "title": "Nested",
                        "brief_file": self._brief(env, "b_nested.md"),
                        "workspace": str(env["repo"]),
                        "write_scope": ["src/**"],
                        "checks": [],
                        "budget": {"usd": 0, "minutes": 5},
                        "origin": {"kind": "coordinator"},
                    }
                ),
                encoding="utf-8",
            )
            worker_script = (
                "import json, os, pathlib, subprocess, sys\n"
                "sys.stdin.read()\n"
                f"m = pathlib.Path({str(marker)!r})\n"
                "if not m.exists():\n"
                "    m.write_text(os.environ.get('WORKER_HUB_JOB',''), encoding='utf-8')\n"
                "    print(json.dumps({'type':'thread.started','thread_id':'th-res-1'}))\n"
                "    print(json.dumps({'type':'item.completed','item':{'type':'agent_message','text':'Need resume.\\nSTATUS: INCOMPLETE: step 1'}}))\n"
                "else:\n"
                f"    p = subprocess.run([sys.executable, '-B', '-m', 'dispatch', 'submit', {str(pkt_dummy)!r}], cwd={str(HUB_ROOT)!r}, capture_output=True, text=True)\n"
                f"    pathlib.Path({str(guard_out)!r}).write_text(json.dumps({{'code': p.returncode, 'stderr': p.stderr, 'job': os.environ.get('WORKER_HUB_JOB')}}), encoding='utf-8')\n"
                "    print(json.dumps({'type':'item.completed','item':{'type':'agent_message','text':'Done.\\nSTATUS: COMPLETE'}}))\n"
            )
            cfg = {
                "jobs_root": str(env["hub_jobs"]),
                "lanes": {
                    "codex-res": {
                        "provider": "codex",
                        "model": "gpt-5.4",
                        "effort": "medium",
                        "timeout_seconds": 300,
                        "idle_timeout_seconds": 30,
                        "continue_rounds": 1,
                    }
                },
            }
            orig_cfg = worker_hub.config
            orig_cmd = worker_hub.command
            orig_res_cmd = worker_hub.resume_command
            worker_hub.config = lambda: cfg  # type: ignore[assignment]
            worker_hub.command = lambda _l, _c: [sys.executable, "-B", "-c", worker_script]  # type: ignore[assignment]
            worker_hub.resume_command = lambda _s, _c, _t: [sys.executable, "-B", "-c", worker_script]  # type: ignore[assignment]
            try:
                import argparse

                args = argparse.Namespace(
                    workspace=str(env["repo"]),
                    timeout=300.0,
                    lane="codex-res",
                    prompt_file=self._brief(env, "p_res.txt", "do work"),
                    category="test",
                    rounds=1,
                )
                jdir = worker_hub.create_job(args, cfg, dispatch_id="att-res-top", jobs_root=env["hub_jobs"])
                rec = worker_hub.execute(jdir)
            finally:
                worker_hub.config = orig_cfg  # type: ignore[assignment]
                worker_hub.command = orig_cmd  # type: ignore[assignment]
                worker_hub.resume_command = orig_res_cmd  # type: ignore[assignment]

            self.assertEqual(rec["status"], "completed")
            self.assertTrue(guard_out.is_file())
            g = json.loads(guard_out.read_text(encoding="utf-8"))
            self.assertEqual(g["code"], 3)
            self.assertIn("dispatch refused: called from inside worker job", g["stderr"])
            self.assertEqual(g["job"], jdir.name)

    def test_queue_drain_note_dual_ledger_resubmit_and_importers_and_report(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = self._setup_env(tmp)
            kw = self._base_kwargs(env)

            # Set all pools exhausted with future reset so packet queues (exit 4)
            future_until = format_utc_iso(utc_now() + dt.timedelta(hours=1))
            lanes_data = json.loads(env["lanes"].read_text(encoding="utf-8"))
            ps = load_pools(env["state"] / "pools.json", lanes_data)
            now_s = format_utc_iso(utc_now())
            for p in list(ps.keys()):
                ps[p] = {"state": "exhausted", "until": future_until, "source": "manual", "seen": now_s}
            save_pools(env["state"] / "pools.json", ps)

            pkt_q = {
                "schema": "packet.v1",
                "id": "p4-queued-1",
                "shape": 11,
                "mode": "implement",
                "title": "Queued job",
                "brief_file": self._brief(env, "b_q.md"),
                "workspace": str(env["repo"]),
                "write_scope": ["src/**"],
                "checks": [],
                "isolation": "none",
                "auto_review": False,
                "budget": {"usd": 0, "minutes": 5},
                "origin": {"kind": "coordinator"},
            }
            cq, rq = submit_packet(pkt_q, **kw)
            self.assertEqual(cq, 4)
            self.assertEqual(rq["status"], "queued")
            self.assertTrue((env["state"] / "queue" / "p4-queued-1.json").is_file())

            # Drain while wake_at is still in future -> skipped
            dr1 = drain_queue(**kw)
            self.assertEqual(len(dr1["skipped"]), 1)
            self.assertEqual(len(dr1["drained"]), 0)

            # Advance queue wake_at into the past and restore pools ok -> drain runs it cleanly
            q_file = env["state"] / "queue" / "p4-queued-1.json"
            q_data = json.loads(q_file.read_text(encoding="utf-8"))
            q_data["wake_at"] = format_utc_iso(utc_now() - dt.timedelta(minutes=1))
            q_file.write_text(json.dumps(q_data), encoding="utf-8")
            ps2 = load_pools(env["state"] / "pools.json", lanes_data)
            now_s2 = format_utc_iso(utc_now())
            for p in list(ps2.keys()):
                ps2[p] = {"state": "ok", "until": None, "seen": now_s2, "source": "probe"}
            save_pools(env["state"] / "pools.json", ps2)

            dr2 = drain_queue(
                hub_command_override=lambda _l, _s, _p: _py_cmd(
                    "import json, sys; sys.stdin.read(); "
                    "print(json.dumps({'type':'thread.started','model':'gpt-6.1-terra'})); "
                    "print(json.dumps({'type':'item.completed','item':{'type':'agent_message','text':'Drained cleanly.\\nSTATUS: COMPLETE'}}))"
                ),
                **kw,
            )
            self.assertEqual(len(dr2["drained"]), 1)
            self.assertEqual(dr2["drained"][0]["exit_code"], 0)

            # Dual-ledger note updates dispatcher ledger, result.json, AND hub job.json
            status_before = get_status(
                "p4-queued-1",
                lanes_path=env["lanes"],
                hub_config_path=env["hub_cfg_path"],
                hosts_dir=env["hosts"],
                host_override="hostb",
                state_dir_override=env["state"],
                ledger_override=env["ledger"],
                hub_jobs_dir=env["hub_jobs"],
            )
            hub_job_id = status_before["result"]["hub_job"]
            note_res = note_packet(
                "p4-queued-1",
                outcome="pass",
                verification="Verified unit output cleanly.",
                notes="Looks great",
                lanes_path=env["lanes"],
                hub_config_path=env["hub_cfg_path"],
                hosts_dir=env["hosts"],
                host_override="hostb",
                state_dir_override=env["state"],
                ledger_override=env["ledger"],
                hub_jobs_dir=env["hub_jobs"],
            )
            self.assertEqual(note_res["hub_job_updated"], hub_job_id)
            hub_rec = json.loads((env["hub_jobs"] / hub_job_id / "job.json").read_text(encoding="utf-8"))
            self.assertEqual(hub_rec["reviews"][-1]["outcome"], "pass")
            status_after = get_status(
                "p4-queued-1",
                lanes_path=env["lanes"],
                hub_config_path=env["hub_cfg_path"],
                hosts_dir=env["hosts"],
                host_override="hostb",
                state_dir_override=env["state"],
                ledger_override=env["ledger"],
                hub_jobs_dir=env["hub_jobs"],
            )
            self.assertEqual(status_after["result"]["outcome"], "pass")

            # Resubmit skips failed first lane (terra) and runs next rung (hydrogen-high)
            pkt_resub = dict(pkt_q)
            pkt_resub["id"] = "p4-resub-1"
            c_fail, _r_fail = submit_packet(
                pkt_resub,
                hub_command_override=lambda _l, _s, _p: _py_cmd(
                    "import json, sys; sys.stdin.read(); "
                    "print(json.dumps({'type':'thread.started','model':'gpt-6.1-terra'})); "
                    "print(json.dumps({'type':'item.completed','item':{'type':'agent_message','text':'Stuck.\\nSTATUS: INCOMPLETE: need stronger lane'}}))"
                ),
                **kw,
            )
            self.assertEqual(c_fail, 1)
            note_packet(
                "p4-resub-1",
                outcome="reasoning_failure",
                verification="Verified terra incomplete on p4-resub-1.",
                lanes_path=env["lanes"],
                hub_config_path=env["hub_cfg_path"],
                hosts_dir=env["hosts"],
                host_override="hostb",
                state_dir_override=env["state"],
                ledger_override=env["ledger"],
                hub_jobs_dir=env["hub_jobs"],
            )
            resub_lanes: list[str] = []
            c_rs, r_rs = resubmit_packet(
                "p4-resub-1",
                wait=True,
                hub_command_override=lambda hl, _s, _p: (
                    resub_lanes.append(hl)
                    or _py_cmd(
                        "import pathlib, json, sys; sys.stdin.read(); "
                        "pathlib.Path('src/app.py').write_text('VALUE = 7\\n', encoding='utf-8'); "
                        "print(json.dumps({'type':'result','model':'gemini-4-hydrogen-high','result':'Done.\\nSTATUS: COMPLETE'}))"
                    )
                ),
                **kw,
            )
            self.assertEqual(c_rs, 0, msg=r_rs)
            self.assertNotIn("terra", resub_lanes)
            self.assertEqual(resub_lanes, ["hydrogen-high"])

            # Importers: terra_audit, agy_worker, vibe_worker, localscout_daily + idempotency + peer report
            imp_dir = env["root"] / "imports"
            imp_dir.mkdir()
            (imp_dir / "terra_audit.jsonl").write_text(
                "\n".join(
                    [
                        json.dumps({"type": "call", "call_id": "t1", "ts": "2026-11-10T10:00:00Z", "tool": "terra_implement", "model": "gpt-6.1-terra", "status": "ok", "duration_ms": 5000}),
                        json.dumps({"type": "note", "call_id": "t1", "ts": "2026-11-10T10:05:00Z", "outcome": "clean"}),
                        json.dumps({"type": "call", "call_id": "t2", "ts": "2026-11-10T11:00:00Z", "tool": "terra_analyze", "model": "gpt-6.1-terra", "status": "ok", "duration_ms": 7000}),
                        json.dumps({"type": "note", "call_id": "t2", "ts": "2026-11-10T11:05:00Z", "outcome": "reasoning"}),
                        json.dumps({"type": "call", "call_id": "t3", "ts": "2026-11-10T12:00:00Z", "tool": "terra_implement", "model": "gpt-6.1-terra", "status": "ok", "duration_ms": 3000}),
                        json.dumps({"type": "note", "call_id": "t3", "ts": "2026-11-10T12:05:00Z", "outcome": "scope"}),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            (imp_dir / "agy_ledger.jsonl").write_text(
                json.dumps({"job": "a1", "date": "2026-11-10", "mode": "audit", "lane": "flash", "status": "complete"}) + "\n",
                encoding="utf-8",
            )
            (imp_dir / "vibe_ledger.jsonl").write_text(
                json.dumps({"job_id": "v1", "timestamp_utc": "2026-11-10T09:00:00Z", "mode": "analyze", "model": "devstral-2", "cost_usd": 0.05, "status": "ok"}) + "\n",
                encoding="utf-8",
            )
            (imp_dir / "ls_calls.jsonl").write_text(
                json.dumps({"utc": "2026-11-10T08:00:00Z", "task_class": "compress", "model": "qwen2.5", "ok": True, "wall_s": 0.12}) + "\n",
                encoding="utf-8",
            )

            counts1 = import_all_sources(
                env["ledger"],
                host_name="hostb",
                lanes_data=lanes_data,
                state_dir=env["state"],
                hub_jobs_dir=env["hub_jobs"],
                terra_audit_path=imp_dir / "terra_audit.jsonl",
                agy_ledger_path=imp_dir / "agy_ledger.jsonl",
                vibe_ledger_path=imp_dir / "vibe_ledger.jsonl",
                localscout_calls_path=imp_dir / "ls_calls.jsonl",
            )
            self.assertEqual(counts1["terra_audit"]["imported"], 6)
            self.assertEqual(counts1["agy_worker"]["imported"], 1)
            self.assertEqual(counts1["vibe_worker"]["imported"], 1)
            self.assertEqual(counts1["localscout_daily"]["imported"], 1)
            # Second import is strictly idempotent
            counts2 = import_all_sources(
                env["ledger"],
                host_name="hostb",
                lanes_data=lanes_data,
                state_dir=env["state"],
                hub_jobs_dir=env["hub_jobs"],
                terra_audit_path=imp_dir / "terra_audit.jsonl",
                agy_ledger_path=imp_dir / "agy_ledger.jsonl",
                vibe_ledger_path=imp_dir / "vibe_ledger.jsonl",
                localscout_calls_path=imp_dir / "ls_calls.jsonl",
            )
            self.assertEqual(sum(v["imported"] for v in counts2.values()), 0)

            folded = load_folded_attempts(env["ledger"])
            terra_outcomes = {a["attempt_id"]: a.get("outcome") for a in folded if str(a.get("attempt_id", "")).startswith("terra:")}
            self.assertEqual(terra_outcomes["terra:t1"], "pass")
            self.assertEqual(terra_outcomes["terra:t2"], "reasoning_failure")
            self.assertEqual(terra_outcomes["terra:t3"], "scope_failure")

            # Report merges reachable peer ledger and cleanly marks unreachable peer ledger
            peer_ok = env["root"] / "peer_hosta.jsonl"
            peer_ok.write_text(
                json.dumps(
                    {
                        "schema": "ledger.v1",
                        "time": "2026-11-11T10:00:00Z",
                        "host": "hosta",
                        "packet_id": "peer-pkt-1",
                        "attempt_id": "peer-att-1",
                        "event": "finished",
                        "lane": "vibe.cheap",
                        "pool": "mistral_api",
                        "status": "completed",
                        "usd": 0.02,
                        "outcome": "pass",
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            report = generate_report(
                env["ledger"],
                peer_ledgers=[str(peer_ok), str(env["root"] / "missing_peer.jsonl")],
            )
            self.assertIn("hosta", report["hosts"])
            self.assertTrue(report["peer_ledgers"][0]["reachable"])
            self.assertFalse(report["peer_ledgers"][1]["reachable"])

    def test_cli_detached_submit_status_and_exit_codes_2_3_6(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = self._setup_env(tmp)
            # Detached CLI `submit` (no --wait) against an invalid packet -> detached child exits 2 and writes result.json
            bad_pkt = env["root"] / "bad_pkt.json"
            bad_pkt.write_text(
                json.dumps(
                    {
                        "schema": "packet.v1",
                        "id": "p4-cli-bad",
                        "brief_file": self._brief(env, "b_cli_bad.md"),
                    }
                ),
                encoding="utf-8",
            )

            p_det = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-m",
                    "dispatch",
                    "submit",
                    str(bad_pkt),
                    "--host",
                    "hostb",
                    "--hosts-dir",
                    str(env["hosts"]),
                    "--state-dir",
                    str(env["state"]),
                    "--ledger",
                    str(env["ledger"]),
                    "--hub-jobs-dir",
                    str(env["hub_jobs"]),
                    "--checks-dir",
                    str(env["checks"]),
                    "--json",
                ],
                cwd=str(HUB_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(p_det.returncode, 0, msg=p_det.stderr)
            det_info = json.loads(p_det.stdout)
            self.assertEqual(det_info["packet_id"], "p4-cli-bad")

            # Wait briefly for detached child to finish writing result.json
            res_file = env["state"] / "packets" / "p4-cli-bad" / "result.json"
            for _ in range(100):
                if res_file.is_file() and json.loads(res_file.read_text(encoding="utf-8")).get("status") == "rejected":
                    break
                time.sleep(0.05)
            p_st = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-m",
                    "dispatch",
                    "status",
                    "p4-cli-bad",
                    "--host",
                    "hostb",
                    "--hosts-dir",
                    str(env["hosts"]),
                    "--state-dir",
                    str(env["state"]),
                    "--ledger",
                    str(env["ledger"]),
                    "--hub-jobs-dir",
                    str(env["hub_jobs"]),
                    "--json",
                ],
                cwd=str(HUB_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(p_st.returncode, 0, msg=p_st.stderr)
            st_data = json.loads(p_st.stdout)
            self.assertEqual(st_data["result"]["status"], "rejected")

            # Direct CLI submit --wait on bad packet returns exit 2
            p_rej = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-m",
                    "dispatch",
                    "submit",
                    str(bad_pkt),
                    "--host",
                    "hostb",
                    "--hosts-dir",
                    str(env["hosts"]),
                    "--state-dir",
                    str(env["state"]),
                    "--ledger",
                    str(env["ledger"]),
                    "--wait",
                ],
                cwd=str(HUB_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(p_rej.returncode, 2, msg=p_rej.stderr)

            # Exit 3 under WORKER_HUB_JOB and DISPATCH_PACKET
            env_rec = os.environ.copy()
            env_rec["WORKER_HUB_JOB"] = "job-xyz"
            p_rec = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-m",
                    "dispatch",
                    "submit",
                    str(bad_pkt),
                    "--state-dir",
                    str(env["state"]),
                ],
                cwd=str(HUB_ROOT),
                env=env_rec,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(p_rec.returncode, 3)
            self.assertIn("dispatch refused: called from inside worker job job-xyz", p_rec.stderr)

            # Exit 6 on missing packet path
            p_err6 = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-m",
                    "dispatch",
                    "submit",
                    str(env["root"] / "does_not_exist.json"),
                    "--state-dir",
                    str(env["state"]),
                ],
                cwd=str(HUB_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(p_err6.returncode, 6)

    def test_launch_append_event_failure_releases_reserved_slot(self) -> None:
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            env = self._setup_env(tmp)
            kw = self._base_kwargs(env)
            pkt = {
                "schema": "packet.v1",
                "id": "p4-slot-leak-check",
                "shape": 11,
                "mode": "implement",
                "title": "Rollback slot on ledger failure",
                "brief_file": self._brief(env, "b_slot.md"),
                "workspace": str(env["repo"]),
                "write_scope": ["src/**"],
                "checks": [],
                "isolation": "none",
                "auto_review": False,
                "budget": {"usd": 0, "minutes": 5},
                "origin": {"kind": "coordinator"},
            }
            with mock.patch("dispatch.engine.append_event", side_effect=RuntimeError("boom ledger")):
                with self.assertRaisesRegex(RuntimeError, "boom ledger"):
                    submit_packet(pkt, **kw)
            running_files = list((env["state"] / "running").glob("*.json")) if (env["state"] / "running").is_dir() else []
            self.assertEqual(running_files, [])


if __name__ == "__main__":
    unittest.main()
