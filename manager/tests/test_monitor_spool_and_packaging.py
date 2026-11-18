"""Tests for SubagentMonitor spool adapter (X7), packaging/audit, selftest, and uninstall (C6)."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

HUB_ROOT = Path(__file__).resolve().parents[1]
if str(HUB_ROOT) not in sys.path:
    sys.path.insert(0, str(HUB_ROOT))

from dispatch.engine import submit_packet
from dispatch.monitor_spool import (
    ADAPTER_ID,
    HOST_APPLICATION,
    build_sam_event,
    emit_monitor_spool_event,
    map_agent_family,
    resolve_monitor_spool_dir,
)
from dispatch.packaging import (
    MAX_COORDINATOR_ZIP_BYTES,
    PYTHON_RUNTIME_SPEC,
    PackageAuditError,
    audit_package_tree,
    build_package,
    run_selftest,
    run_uninstall,
)
from dispatch.pools import format_utc_iso, load_pools, save_pools, utc_now

SAM_SCHEMA_PATH_ENV_VAR = "SUBAGENT_MONITOR_SCHEMA_PATH"


def _load_sam_schema_module():
    raw = os.environ.get(SAM_SCHEMA_PATH_ENV_VAR)
    if not raw:
        return None
    sam_schema_path = Path(raw)
    if not sam_schema_path.is_file():
        return None
    spec = importlib.util.spec_from_file_location("sam_schema_under_test", sam_schema_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _codex_complete_script(text: str = "Done.\nSTATUS: COMPLETE") -> str:
    return (
        "import json, sys; "
        "sys.stdin.read(); "
        "print(json.dumps({'type':'thread.started','thread_id':'th-sam','model':'gpt-6.1-terra'})); "
        f"print(json.dumps({{'type':'item.completed','item':{{'type':'agent_message','text':{text!r}}}}})); "
        "print(json.dumps({'type':'turn.completed','usage':{'input_tokens':50,'output_tokens':10}}))"
    )


def _setup_mock_dispatch_env(root: Path) -> dict[str, Path]:
    repo = root / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    (repo / "src").mkdir(exist_ok=True)
    (repo / "src" / "app.py").write_text("VALUE = 1\n", encoding="utf-8")

    state_dir = root / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    hub_jobs = root / "hub_jobs"
    hub_jobs.mkdir(parents=True, exist_ok=True)
    checks_dir = root / "checks"
    checks_dir.mkdir(parents=True, exist_ok=True)
    hosts_dir = root / "hosts"
    hosts_dir.mkdir(parents=True, exist_ok=True)

    for hname, cname in (("hostb", "TEST-HOSTB"), ("hosta", "TEST-HOSTA")):
        (hosts_dir / f"{hname}.json").write_text(
            json.dumps(
                {
                    "schema": "dispatch.host.v1",
                    "name": hname,
                    "computer_names": [cname],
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

    lanes_data = json.loads((HUB_ROOT / "lanes.json").read_text(encoding="utf-8"))
    lanes_path = root / "lanes.json"
    lanes_path.write_text(json.dumps(lanes_data, indent=2), encoding="utf-8")
    hub_cfg = json.loads((HUB_ROOT / "config.json").read_text(encoding="utf-8"))
    hub_cfg["jobs_root"] = str(hub_jobs)
    hub_cfg_path = root / "config.json"
    hub_cfg_path.write_text(json.dumps(hub_cfg, indent=2), encoding="utf-8")

    pools_state = load_pools(state_dir / "pools.json", lanes_data)
    now_s = format_utc_iso(utc_now())
    for p in list(pools_state.keys()):
        pools_state[p].update({"state": "ok", "source": "test", "seen": now_s})
    save_pools(state_dir / "pools.json", pools_state)

    brief = root / "brief.md"
    brief.write_text("Analyze src/app.py safely.\n", encoding="utf-8")

    return {
        "repo": repo,
        "state_dir": state_dir,
        "ledger": state_dir / "ledger.jsonl",
        "hub_jobs": hub_jobs,
        "checks_dir": checks_dir,
        "hosts_dir": hosts_dir,
        "lanes_path": lanes_path,
        "hub_cfg_path": hub_cfg_path,
        "brief": brief,
    }


def _copy_minimal_repo(dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    shutil.copy2(HUB_ROOT / "worker_hub.py", dest / "worker_hub.py")
    shutil.copy2(HUB_ROOT / "lanes.json", dest / "lanes.json")
    shutil.copytree(
        HUB_ROOT / "dispatch",
        dest / "dispatch",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
    )
    if (HUB_ROOT / "bench").is_dir():
        shutil.copytree(
            HUB_ROOT / "bench",
            dest / "bench",
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
        )


class MonitorSpoolTests(unittest.TestCase):
    def setUp(self) -> None:
        self._saved_guard_env = {
            k: os.environ.pop(k)
            for k in ("WORKER_HUB_JOB", "DISPATCH_PACKET", "DISPATCH_SAM_SPOOL_DIR", "SAM_HOME")
            if k in os.environ
        }

    def tearDown(self) -> None:
        for k, v in self._saved_guard_env.items():
            os.environ[k] = v

    def test_resolve_spool_dir_precedence_and_absence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            explicit = root / "explicit_spool"
            env_spool = root / "env_spool"
            sam_home = root / "sam_home"
            empty_local = root / "empty_local"
            empty_local.mkdir()

            self.assertEqual(
                resolve_monitor_spool_dir(
                    explicit,
                    env={"DISPATCH_SAM_SPOOL_DIR": str(env_spool), "SAM_HOME": str(sam_home)},
                ),
                explicit,
            )
            self.assertEqual(
                resolve_monitor_spool_dir(
                    env={"DISPATCH_SAM_SPOOL_DIR": str(env_spool), "SAM_HOME": str(sam_home)},
                ),
                env_spool,
            )
            self.assertEqual(
                resolve_monitor_spool_dir(env={"SAM_HOME": str(sam_home)}),
                sam_home / "spool",
            )
            self.assertIsNone(
                resolve_monitor_spool_dir(
                    env={"LOCALAPPDATA": str(empty_local)},
                    sam_repo_dir=root / "nonexistent_sam_repo",
                )
            )
            self.assertEqual(
                resolve_monitor_spool_dir(
                    force=True,
                    env={"LOCALAPPDATA": str(empty_local)},
                    sam_repo_dir=root / "nonexistent_sam_repo",
                ),
                empty_local / "SubagentMonitor" / "spool",
            )
            live_spool = empty_local / "SubagentMonitor" / "spool"
            live_spool.mkdir(parents=True)
            self.assertEqual(
                resolve_monitor_spool_dir(
                    env={"LOCALAPPDATA": str(empty_local)},
                    sam_repo_dir=root / "nonexistent_sam_repo",
                ),
                live_spool,
            )

    def test_family_mapping_and_all_lifecycles_validate_against_sam_schema(self) -> None:
        self.assertEqual(map_agent_family(pool="anthropic", lane="sonnet"), "claude")
        self.assertEqual(map_agent_family(lane="opus"), "claude")
        self.assertEqual(map_agent_family(lane="planner.opus"), "claude")
        self.assertEqual(map_agent_family(pool="google", lane="hydrogen-high"), "gemini")
        self.assertEqual(map_agent_family(lane="agy-pro"), "gemini")
        self.assertEqual(map_agent_family(pool="chatgpt", lane="terra-medium"), "gpt")
        self.assertEqual(map_agent_family(pool="mistral", lane="mistral.analyze"), "gpt")
        self.assertEqual(map_agent_family(pool="local", lane="local.forth"), "gpt")

        sam_schema = _load_sam_schema_module()
        fake_sk_token = "s" + "k-abcdefghijklmnop12345"
        fake_bearer_token = "secret_token" + "_123456789012345"
        fake_ghp_token = "ghp_" + "AbCdEfGhIjKlMnOpQrStUvWxYz0123"
        fake_aiza_token = "AIza" + "SyDummyGoogleApiKeyValue12345678901"
        with tempfile.TemporaryDirectory() as tmp:
            spool = Path(tmp) / "spool"
            cases = [
                ("launched", dict(lane="sonnet", pool="anthropic", outcome=None, error_code=None, error_summary=None)),
                ("finished", dict(lane="hydrogen-high", pool="google", outcome="pass", error_code=None, error_summary=None)),
                ("finished", dict(lane="terra-medium", pool="chatgpt", outcome="fail", error_code="checks_failed", error_summary=f"failed {fake_sk_token}")),
                ("handed_back", dict(lane="terra", pool="chatgpt", outcome="unverified", error_code="scope_violation", error_summary=f"Bearer {fake_bearer_token}")),
                ("crashed", dict(lane="mistral.analyze", pool="mistral", outcome=None, error_code="RuntimeError", error_summary=fake_aiza_token)),
            ]
            emitted_paths: list[Path] = []
            for idx, (lifecycle, meta) in enumerate(cases):
                out = emit_monitor_spool_event(
                    lifecycle,
                    spool_dir=spool,
                    packet_id=f"pkt-{idx}",
                    attempt_id=f"pkt-{idx}.1",
                    hub_job=f"job-{idx}",
                    title=f"Run {fake_ghp_token} task {idx}",
                    mode="analyze",
                    shape=6,
                    requested_model="gpt-6.1-terra",
                    actual_model="gpt-6.1-terra" if lifecycle == "finished" else None,
                    **meta,
                )
                self.assertIsNotNone(out)
                assert out is not None
                emitted_paths.append(out)

            self.assertEqual(len(list(spool.glob("*.tmp"))), 0)
            json_files = sorted(spool.glob("*.json"))
            self.assertEqual(len(json_files), 5)

            expected = [
                ("launch_started", 20, "running", "claude"),
                ("completed", 90, "completed", "gemini"),
                ("failed", 90, "failed", "gpt"),
                ("cancelled", 90, "cancelled", "gpt"),
                ("failed", 90, "failed", "gpt"),
            ]
            for path, (exp_type, exp_seq, exp_status, exp_fam) in zip(emitted_paths, expected):
                raw = json.loads(path.read_text(encoding="utf-8"))
                self.assertEqual(raw["schema_version"], 1)
                self.assertEqual(raw["adapter_id"], ADAPTER_ID)
                self.assertEqual(raw["host_application"], HOST_APPLICATION)
                self.assertEqual(raw["liveness"], "lifecycle")
                self.assertEqual(raw["event_type"], exp_type)
                self.assertEqual(raw["sequence"], exp_seq)
                self.assertEqual(raw["status"], exp_status)
                self.assertEqual(raw["agent_family"], exp_fam)
                self.assertTrue(raw["occurred_at_utc"].endswith("Z"))
                text_dump = json.dumps(raw)
                self.assertNotIn(fake_sk_token, text_dump)
                self.assertNotIn(fake_aiza_token, text_dump)
                self.assertNotIn(fake_ghp_token, text_dump)
                self.assertNotIn(fake_bearer_token[:20], text_dump)
                self.assertNotIn("prompt", raw)
                if sam_schema is not None:
                    validated, errs = sam_schema.validate_event(raw)
                    self.assertEqual(errs, [], f"Schema validation errors for {path.name}: {errs}")
                    self.assertIsNotNone(validated)

    def test_unwritable_spool_is_non_fatal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            blocker = Path(tmp) / "not_a_dir"
            blocker.write_text("file blocking mkdir", encoding="utf-8")
            result = emit_monitor_spool_event(
                "launched",
                spool_dir=blocker / "spool",
                packet_id="pkt-unwritable",
                attempt_id="pkt-unwritable.1",
                lane="terra-medium",
                pool="chatgpt",
            )
            self.assertIsNone(result)

    def test_engine_emits_spool_events_and_does_not_pollute_live_localappdata(self) -> None:
        sam_schema = _load_sam_schema_module()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = _setup_mock_dispatch_env(root)
            fake_local = root / "localappdata"
            live_spool = fake_local / "SubagentMonitor" / "spool"
            live_spool.mkdir(parents=True)
            explicit_spool = root / "explicit_sam_spool"

            pkt = {
                "schema": "packet.v1",
                "id": "sam-e2e-1",
                "shape": 6,
                "mode": "analyze",
                "title": "SAM spool e2e test",
                "brief_file": str(env["brief"]),
                "workspace": str(env["repo"]),
                "read_scope": ["src/app.py"],
                "checks": [],
                "budget": {"usd": 0, "minutes": 5},
                "origin": {"kind": "test"},
            }
            cmd_fn = lambda _lane, _spec, _pkt: [sys.executable, "-B", "-c", _codex_complete_script()]

            # 1. Isolated TempDirectory run WITHOUT sam_spool_dir must NOT touch live_spool
            with patch.dict(os.environ, {"LOCALAPPDATA": str(fake_local)}):
                rc, res = submit_packet(
                    dict(pkt, id="sam-e2e-isolated"),
                    lanes_path=env["lanes_path"],
                    hub_config_path=env["hub_cfg_path"],
                    hosts_dir=env["hosts_dir"],
                    host_override="hosta",
                    state_dir_override=env["state_dir"],
                    ledger_override=env["ledger"],
                    hub_jobs_dir=env["hub_jobs"],
                    checks_dir=env["checks_dir"],
                    hub_command_override=cmd_fn,
                )
            self.assertEqual(rc, 0, res)
            self.assertEqual(list(live_spool.glob("*.json")), [])

            # 2. With explicit sam_spool_dir, launched + completed are emitted and pass SAM schema
            rc, res = submit_packet(
                pkt,
                lanes_path=env["lanes_path"],
                hub_config_path=env["hub_cfg_path"],
                hosts_dir=env["hosts_dir"],
                host_override="hosta",
                state_dir_override=env["state_dir"],
                ledger_override=env["ledger"],
                hub_jobs_dir=env["hub_jobs"],
                checks_dir=env["checks_dir"],
                hub_command_override=cmd_fn,
                sam_spool_dir=explicit_spool,
            )
            self.assertEqual(rc, 0, res)
            files = sorted(explicit_spool.glob("*.json"))
            self.assertEqual(len(files), 2)
            events = [json.loads(f.read_text(encoding="utf-8")) for f in files]
            self.assertEqual([e["event_type"] for e in events], ["launch_started", "completed"])
            self.assertEqual(events[0]["session_id"], "sam-e2e-1")
            if sam_schema is not None:
                for ev in events:
                    _val, errs = sam_schema.validate_event(ev)
                    self.assertEqual(errs, [])

            # 3. Failing worker (worker_incomplete) emits launch_started + cancelled (handed_back)
            fail_spool = root / "fail_spool"
            fail_cmd = lambda _lane, _spec, _pkt: [
                sys.executable,
                "-B",
                "-c",
                _codex_complete_script("Not finished.\nSTATUS: INCOMPLETE: blocked"),
            ]
            rc_inc, _res_inc = submit_packet(
                dict(pkt, id="sam-e2e-inc"),
                lanes_path=env["lanes_path"],
                hub_config_path=env["hub_cfg_path"],
                hosts_dir=env["hosts_dir"],
                host_override="hosta",
                state_dir_override=env["state_dir"],
                ledger_override=env["ledger"],
                hub_jobs_dir=env["hub_jobs"],
                checks_dir=env["checks_dir"],
                hub_command_override=fail_cmd,
                sam_spool_dir=fail_spool,
            )
            self.assertEqual(rc_inc, 1)
            fail_events = [json.loads(f.read_text(encoding="utf-8")) for f in sorted(fail_spool.glob("*.json"))]
            self.assertEqual([e["event_type"] for e in fail_events], ["launch_started", "cancelled"])
            self.assertEqual(fail_events[1]["error_code"], "worker_incomplete")
            if sam_schema is not None:
                for ev in fail_events:
                    _val, errs = sam_schema.validate_event(ev)
                    self.assertEqual(errs, [])

            # 4. Unwritable sam_spool_dir never breaks submit_packet
            blocker = root / "spool_blocker"
            blocker.write_text("file", encoding="utf-8")
            rc_blk, _res_blk = submit_packet(
                dict(pkt, id="sam-e2e-blk"),
                lanes_path=env["lanes_path"],
                hub_config_path=env["hub_cfg_path"],
                hosts_dir=env["hosts_dir"],
                host_override="hosta",
                state_dir_override=env["state_dir"],
                ledger_override=env["ledger"],
                hub_jobs_dir=env["hub_jobs"],
                checks_dir=env["checks_dir"],
                hub_command_override=cmd_fn,
                sam_spool_dir=blocker / "spool",
            )
            self.assertEqual(rc_blk, 0)


class PackagingSelftestUninstallTests(unittest.TestCase):
    def test_build_package_manifest_and_zip_hygiene(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "dist"
            res = build_package(repo_root=HUB_ROOT, out_dir=out_dir, version="0.1.0", include_bench=True)
            self.assertTrue(res["ok"])

            coord_zip = out_dir / "coordinator-0.1.0.zip"
            bench_zip = out_dir / "bench-0.1.0.zip"
            manifest_path = out_dir / "manifest.v1.json"
            self.assertTrue(coord_zip.is_file())
            self.assertTrue(bench_zip.is_file())
            self.assertTrue(manifest_path.is_file())
            self.assertLess(coord_zip.stat().st_size, MAX_COORDINATOR_ZIP_BYTES)

            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            self.assertEqual(manifest["schema"], "coordinator.manifest.v1")
            self.assertEqual(manifest["version"], "0.1.0")
            self.assertEqual(manifest["python_runtime"], PYTHON_RUNTIME_SPEC)
            self.assertEqual(
                manifest["coordinator"]["sha256"],
                hashlib.sha256(coord_zip.read_bytes()).hexdigest(),
            )
            self.assertEqual(manifest["coordinator"]["size_bytes"], coord_zip.stat().st_size)
            self.assertEqual(
                manifest["bench"]["sha256"],
                hashlib.sha256(bench_zip.read_bytes()).hexdigest(),
            )
            self.assertIn("claude", manifest["agent_clis"])
            self.assertIn("ollama", manifest["agent_clis"])

            with zipfile.ZipFile(coord_zip, "r") as zf:
                names = zf.namelist()
            self.assertIn("worker_hub.py", names)
            self.assertIn("lanes.json", names)
            self.assertIn("forth-coordinator.cmd", names)
            self.assertIn("dispatch/__init__.py", names)
            self.assertIn("dispatch/packaging.py", names)
            self.assertIn("dispatch/monitor_spool.py", names)
            for name in names:
                lower = name.lower()
                self.assertFalse(lower.startswith("hosts/"))
                self.assertFalse(lower.startswith("out/"))
                self.assertNotIn("__pycache__", lower)
                self.assertFalse(lower.endswith(".pyc"))
                self.assertFalse(lower.endswith(".dpapi"))
                self.assertNotIn(os.path.basename(lower), ("config.json", "lanes.user.json", "projects.json", "pools.json", "ledger.jsonl"))

    def test_negative_hygiene_rejects_secrets_forbidden_candidates_and_non_stdlib_imports(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            fixture_repo = tmp_root / "fixture_repo"
            _copy_minimal_repo(fixture_repo)

            # Plant forbidden private files in repo root: build_package must exclude them cleanly
            (fixture_repo / "hosts").mkdir()
            (fixture_repo / "hosts" / "hosta.json").write_text('{"name":"hosta"}', encoding="utf-8")
            (fixture_repo / "config.json").write_text('{"lanes":{}}', encoding="utf-8")
            (fixture_repo / "lanes.user.json").write_text('{"lanes":{}}', encoding="utf-8")
            (fixture_repo / "openai.dpapi").write_bytes(b"dpapi-secret")

            clean_out = tmp_root / "clean_out"
            res = build_package(repo_root=fixture_repo, out_dir=clean_out, version="0.2.0")
            with zipfile.ZipFile(res["coordinator_zip"], "r") as zf:
                names = zf.namelist()
            self.assertFalse(any(n.startswith("hosts/") or n.endswith(".dpapi") or n in ("config.json", "lanes.user.json") for n in names))

            # Direct candidate audit must reject forbidden paths
            bad_audit = audit_package_tree(
                fixture_repo,
                candidate_rel_paths=["lanes.json", "hosts/hosta.json", "openai.dpapi"],
            )
            self.assertFalse(bad_audit["ok"])
            self.assertGreaterEqual(len(bad_audit["errors"]), 2)

            # Plant fake sk-... token inside a packaged dispatch file -> build_package must refuse!
            stray_txt = fixture_repo / "dispatch" / "prompts" / "leak.txt"
            stray_sk_token = "s" + "k-fakeTokenValue1234567890abcdef"
            stray_txt.write_text(f"Bearer {stray_sk_token}\n", encoding="utf-8")
            with self.assertRaises(PackageAuditError):
                build_package(repo_root=fixture_repo, out_dir=tmp_root / "fail_out", version="0.2.0")
            stray_txt.unlink()

            # Plant non-stdlib third-party import -> AST gate must refuse!
            bad_py = fixture_repo / "dispatch" / "bad_dep.py"
            bad_py.write_text("import requests\n", encoding="utf-8")
            with self.assertRaises(PackageAuditError):
                build_package(repo_root=fixture_repo, out_dir=tmp_root / "fail_ast", version="0.2.0")

    def test_selftest_passes_on_repo_and_extracted_standalone_zip(self) -> None:
        repo_res = run_selftest(repo_root=HUB_ROOT, run_agents_scan=False)
        self.assertTrue(repo_res["ok"], repo_res)
        self.assertEqual([c["name"] for c in repo_res["checks"]], ["registry_check", "agents_scan", "dry_run_route"])

        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            dist = tmp_root / "dist"
            build_package(repo_root=HUB_ROOT, out_dir=dist, version="0.1.0")
            extracted = tmp_root / "extracted"
            with zipfile.ZipFile(dist / "coordinator-0.1.0.zip", "r") as zf:
                zf.extractall(extracted)

            # Standalone extracted mode has no config.json or hosts/
            self.assertFalse((extracted / "config.json").exists())
            self.assertFalse((extracted / "hosts").exists())

            st_res = run_selftest(repo_root=extracted, run_agents_scan=False)
            self.assertTrue(st_res["ok"], st_res)
            self.assertTrue(all(c["ok"] for c in st_res["checks"]))

            # Also invoke dispatch selftest in isolated extracted directory via subprocess
            proc_env = dict(os.environ)
            proc_env["PYTHONPATH"] = str(extracted)
            proc = subprocess.run(
                [sys.executable, "-B", "-m", "dispatch", "selftest", "--repo-root", str(extracted), "--no-agents-scan", "--json"],
                cwd=str(extracted),
                env=proc_env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            parsed = json.loads(proc.stdout)
            self.assertTrue(parsed["ok"])

    def test_uninstall_dry_run_apply_and_project_protection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app_dir = root / "app"
            data_dir = root / "data"
            user_proj = root / "projects" / "my-forth-app"

            (app_dir / "coordinator").mkdir(parents=True)
            (app_dir / "python").mkdir(parents=True)
            (app_dir / "manifest.v1.json").write_text("{}", encoding="utf-8")
            (data_dir / "keys").mkdir(parents=True)
            (data_dir / "keys" / "deepseek.dpapi").write_bytes(b"dpapi")
            (data_dir / "lanes.user.json").write_text("{}", encoding="utf-8")
            (data_dir / "ledger.jsonl").write_text("", encoding="utf-8")
            user_proj.mkdir(parents=True)
            (user_proj / "main.fth").write_text(": HELLO ;", encoding="utf-8")

            projects_json = data_dir / "projects.json"
            projects_json.write_text(
                json.dumps({"schema": "dispatch.projects.v1", "projects": [{"name": "app", "path": str(user_proj)}]}),
                encoding="utf-8",
            )

            # Dry-run enumerates targets without deleting
            dry = run_uninstall(app_dir=app_dir, data_dir=data_dir, dry_run=True)
            self.assertTrue(dry["ok"])
            self.assertTrue(dry["dry_run"])
            self.assertEqual(dry["deleted"], [])
            self.assertGreater(len(dry["planned_removals"]), 0)
            self.assertTrue(app_dir.exists())
            self.assertTrue(data_dir.exists())
            self.assertTrue((user_proj / "main.fth").is_file())

            # Refuse if data_dir is inside a registered user project directory
            inside_proj = user_proj / ".dispatch"
            inside_proj.mkdir()
            with self.assertRaises(ValueError):
                run_uninstall(app_dir=app_dir, data_dir=inside_proj, dry_run=False, projects_path=projects_json)
            self.assertTrue(app_dir.exists())
            self.assertTrue((user_proj / "main.fth").is_file())

            # Apply deletes app_dir and data_dir while keeping user_proj completely untouched
            applied = run_uninstall(app_dir=app_dir, data_dir=data_dir, dry_run=False)
            self.assertTrue(applied["ok"])
            self.assertFalse(applied["dry_run"])
            self.assertFalse(app_dir.exists())
            self.assertFalse(data_dir.exists())
            self.assertTrue((user_proj / "main.fth").is_file())

    def test_cli_smoke_package_selftest_uninstall(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dist = root / "dist"
            app_dir = root / "app"
            data_dir = root / "data"
            (app_dir / "coordinator").mkdir(parents=True)
            (data_dir / "state").mkdir(parents=True)

            pkg_proc = subprocess.run(
                [sys.executable, "-B", "-m", "dispatch", "package", "--out-dir", str(dist), "--json"],
                cwd=str(HUB_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(pkg_proc.returncode, 0, pkg_proc.stderr)
            pkg_json = json.loads(pkg_proc.stdout)
            self.assertTrue(pkg_json["ok"])
            self.assertTrue((dist / "coordinator-0.1.0.zip").is_file())

            st_proc = subprocess.run(
                [sys.executable, "-B", "-m", "dispatch", "selftest", "--json"],
                cwd=str(HUB_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(st_proc.returncode, 0, st_proc.stderr)
            st_json = json.loads(st_proc.stdout)
            self.assertTrue(st_json["ok"])
            self.assertEqual(len(st_json["checks"]), 3)

            un_proc = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-m",
                    "dispatch",
                    "uninstall",
                    "--app-dir",
                    str(app_dir),
                    "--data-dir",
                    str(data_dir),
                    "--json",
                ],
                cwd=str(HUB_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(un_proc.returncode, 0, un_proc.stderr)
            un_json = json.loads(un_proc.stdout)
            self.assertTrue(un_json["ok"])
            self.assertTrue(un_json["dry_run"])
            self.assertTrue(app_dir.exists())

            un_apply_proc = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-m",
                    "dispatch",
                    "uninstall",
                    "--app-dir",
                    str(app_dir),
                    "--data-dir",
                    str(data_dir),
                    "--apply",
                    "--json",
                ],
                cwd=str(HUB_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(un_apply_proc.returncode, 0, un_apply_proc.stderr)
            un_apply_json = json.loads(un_apply_proc.stdout)
            self.assertTrue(un_apply_json["ok"])
            self.assertFalse(un_apply_json["dry_run"])
            self.assertFalse(app_dir.exists())
            self.assertFalse(data_dir.exists())


if __name__ == "__main__":
    unittest.main()
