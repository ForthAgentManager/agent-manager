"""Unit tests for dispatch.agents_scan (X8 / C1)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import urllib.error

from dispatch import DEFAULT_LANES_PATH, HUB_ROOT, SCHEMAS_DIR
from dispatch.agents_scan import (
    BROWSE_TIMEOUT_S,
    discover_executable,
    generate_configs,
    probe_ollama,
    scan_agents,
    validate_executable,
    validate_loopback_ollama_url,
)
from dispatch.registry import validate_registry
from dispatch.schema import load_schema, validate_against_schema


def _touch_file(path: Path, content: bytes = b"") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


class AgentsScanTests(unittest.TestCase):
    def test_search_order_and_shim_rejection(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            appdata = root / "AppData" / "Roaming"
            localappdata = root / "AppData" / "Local"
            userprofile = root / "User"
            path_dir_1 = root / "path1"
            path_dir_2 = root / "path2"
            extra_dir = root / "tools_drive"

            # Put shims in PATH dir 1 and config; put real .exe in PATH dir 2
            shim_cfg = _touch_file(root / "cfg" / "claude.cmd")
            shim_path1 = _touch_file(path_dir_1 / "claude.bat")
            shim_ps1 = _touch_file(path_dir_1 / "claude.ps1")
            real_path2 = _touch_file(path_dir_2 / "claude.exe")

            env = {
                "APPDATA": str(appdata),
                "LOCALAPPDATA": str(localappdata),
                "USERPROFILE": str(userprofile),
                "PATH": os.pathsep.join([str(path_dir_1), str(path_dir_2)]),
            }

            # 1) Config shim rejected, PATH .bat/.ps1 shims rejected, falls through to path2/claude.exe
            res = discover_executable(
                "claude",
                config_executables={"claude": str(shim_cfg)},
                env=env,
            )
            self.assertEqual(res.path, str(real_path2))
            self.assertEqual(res.source, "path")
            self.assertIn(str(shim_cfg), res.rejected_shims)
            self.assertIn(str(shim_path1), res.rejected_shims)
            self.assertIn(str(shim_ps1), res.rejected_shims)

            # 2) Known install folder (npm) beats PATH
            npm_claude = _touch_file(
                appdata / "npm" / "node_modules" / "@anthropic-ai" / "claude-code" / "bin" / "claude.exe"
            )
            res_npm = discover_executable("claude", env=env)
            self.assertEqual(res_npm.path, str(npm_claude))
            self.assertEqual(res_npm.source, "npm")

            # 3) Extra search folder ("Add folder to search") beats known install folders
            extra_claude = _touch_file(extra_dir / "bin" / "claude.exe")
            res_extra = discover_executable("claude", extra_dirs=[extra_dir], env=env)
            self.assertEqual(res_extra.path, str(extra_claude))
            self.assertEqual(res_extra.source, "search_dir")

            # 4) Saved config .exe beats everything
            cfg_claude = _touch_file(root / "pinned" / "claude.exe")
            res_cfg = discover_executable(
                "claude",
                config_executables={"claude": str(cfg_claude)},
                extra_dirs=[extra_dir],
                env=env,
            )
            self.assertEqual(res_cfg.path, str(cfg_claude))
            self.assertEqual(res_cfg.source, "config")

            # 5) WinGet package folder beats PATH when npm is absent
            winget_codex = _touch_file(
                localappdata
                / "Microsoft"
                / "WinGet"
                / "Packages"
                / "OpenAI.Codex_123"
                / "bin"
                / "codex.exe"
            )
            _touch_file(path_dir_1 / "codex.cmd")
            res_winget = discover_executable("codex", env=env)
            self.assertEqual(res_winget.path, str(winget_codex))
            self.assertEqual(res_winget.source, "winget")

            # 6) Only shims present -> not found, shims recorded
            _touch_file(path_dir_1 / "vibe.cmd")
            _touch_file(path_dir_2 / "vibe.ps1")
            res_shim_only = discover_executable("vibe", env=env)
            self.assertIsNone(res_shim_only.path)
            self.assertEqual(len(res_shim_only.rejected_shims), 2)

    def test_scan_records_version_signin_and_usable_as_without_leaking_pii(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            localappdata = root / "Local"
            userprofile = root / "User"
            claude_exe = _touch_file(userprofile / ".local" / "bin" / "claude.exe")
            codex_exe = _touch_file(localappdata / "Programs" / "OpenAI" / "Codex" / "bin" / "codex.exe")
            agy_exe = _touch_file(localappdata / "agy" / "bin" / "agy.exe")

            env = {
                "COMPUTERNAME": "TESTBOX",
                "APPDATA": str(root / "Roaming"),
                "LOCALAPPDATA": str(localappdata),
                "USERPROFILE": str(userprofile),
                "PATH": "",
            }

            fake_email = "secret" + "@" + "example.invalid"

            def mock_runner(cmd, _timeout):
                exe = Path(cmd[0]).name.lower()
                args = list(cmd[1:])
                if exe == "claude.exe" and args == ["--version"]:
                    return 0, "2.1.167 (Claude Code)\n", ""
                if exe == "claude.exe" and args == ["auth", "status"]:
                    return 0, json.dumps({"loggedIn": True, "email": fake_email, "orgId": "org_123"}), ""
                if exe == "codex.exe" and args == ["--version"]:
                    return 0, "codex-cli 0.162.1\n", ""
                if exe == "codex.exe" and args == ["login", "status"]:
                    return 0, "Logged in using ChatGPT\n", ""
                if exe == "agy.exe" and args == ["--version"]:
                    return 0, "1.5.9\n", ""
                return 1, "", "unexpected"

            def mock_http_absent(_url, _timeout):
                raise urllib.error.URLError("connection refused")

            scan = scan_agents(
                hub_config={"lanes": {}, "executables": {}},
                lanes_path=None,
                env=env,
                runner=mock_runner,
                http_get_json=mock_http_absent,
                hub_root=root / "hub",
            )

            serialized = json.dumps(scan)
            self.assertNotIn(fake_email, serialized)
            self.assertNotIn("org_123", serialized)

            self.assertEqual(scan["agents"]["claude"]["path"], str(claude_exe))
            self.assertEqual(scan["agents"]["claude"]["version"], "2.1.167")
            self.assertEqual(scan["agents"]["claude"]["signed_in"], "signed_in")
            self.assertEqual(scan["agents"]["claude"]["usable_as"], "both")

            self.assertEqual(scan["agents"]["codex"]["path"], str(codex_exe))
            self.assertEqual(scan["agents"]["codex"]["version"], "0.162.1")
            self.assertEqual(scan["agents"]["codex"]["signed_in"], "signed_in")
            self.assertEqual(scan["agents"]["codex"]["usable_as"], "both")

            self.assertEqual(scan["agents"]["agy"]["path"], str(agy_exe))
            self.assertEqual(scan["agents"]["agy"]["version"], "1.5.9")
            self.assertEqual(scan["agents"]["agy"]["signed_in"], "unknown")
            self.assertEqual(scan["agents"]["agy"]["usable_as"], "worker_lane")

            self.assertFalse(scan["agents"]["vibe"]["installed"])
            self.assertIsNone(scan["agents"]["vibe"]["path"])

    def test_ollama_running_and_absent_plus_loopback_guard(self):
        # Loopback enforcement
        self.assertEqual(validate_loopback_ollama_url("http://127.0.0.1:11434/"), "http://127.0.0.1:11434")
        self.assertEqual(validate_loopback_ollama_url("http://localhost:11434"), "http://localhost:11434")
        with self.assertRaises(ValueError):
            validate_loopback_ollama_url("http://203.0.113.10:11434")
        with self.assertRaises(ValueError):
            validate_loopback_ollama_url("https://127.0.0.1:11434")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            localappdata = root / "Local"
            env_empty = {
                "APPDATA": str(root / "Roaming"),
                "LOCALAPPDATA": str(localappdata),
                "USERPROFILE": str(root / "User"),
                "PATH": "",
            }

            # 1) Ollama completely absent (no exe, HTTP connection refused)
            def http_refused(_url, _timeout):
                raise urllib.error.URLError("WinError 10061 connection refused")

            absent = probe_ollama(
                env=env_empty,
                runner=lambda _c, _t: (1, "", "not found"),
                http_get_json=http_refused,
            )
            self.assertFalse(absent["installed"])
            self.assertFalse(absent["running"])
            self.assertIsNone(absent["path"])
            self.assertIsNone(absent["client_version"])
            self.assertIsNone(absent["server_version"])
            self.assertEqual(absent["tags"], [])

            # 2) Ollama installed and running on loopback with tags
            ollama_exe = _touch_file(localappdata / "Programs" / "Ollama" / "ollama.exe")
            http_calls: list[str] = []

            def http_ok(url, _timeout):
                http_calls.append(url)
                if url.endswith("/api/version"):
                    return {"version": "0.40.16"}
                if url.endswith("/api/tags"):
                    return {
                        "models": [
                            {
                                "name": "forth-coder:14b",
                                "size": 8988110272,
                                "details": {
                                    "family": "qwen2",
                                    "parameter_size": "14.8B",
                                    "quantization_level": "Q4_K_M",
                                },
                            },
                            {
                                "name": "qwen3-coder:30b-a3b-q4_K_M",
                                "size": 18556688736,
                                "details": {
                                    "families": ["qwen3moe"],
                                    "parameter_size": "30.5B",
                                    "quantization_level": "Q4_K_M",
                                },
                            },
                        ]
                    }
                raise AssertionError(f"Unexpected URL: {url}")

            running = probe_ollama(
                env=env_empty,
                runner=lambda cmd, _t: (0, "ollama version is 0.40.16\n", ""),
                http_get_json=http_ok,
                has_localscout=True,
            )
            self.assertTrue(running["installed"])
            self.assertTrue(running["running"])
            self.assertEqual(running["path"], str(ollama_exe))
            self.assertEqual(running["client_version"], "0.40.16")
            self.assertEqual(running["server_version"], "0.40.16")
            self.assertEqual(len(running["tags"]), 2)
            self.assertEqual(
                running["tags"][0],
                {
                    "name": "forth-coder:14b",
                    "size": 8988110272,
                    "family": "qwen2",
                    "quantisation": "Q4_K_M",
                    "parameter_size": "14.8B",
                    "usable_as": "both",
                },
            )
            self.assertEqual(running["tags"][1]["family"], "qwen3moe")
            self.assertEqual(
                http_calls,
                ["http://127.0.0.1:11434/api/version", "http://127.0.0.1:11434/api/tags"],
            )

    def test_browse_validation_accepts_expected_and_refuses_wrong_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            claude_exe = _touch_file(root / "claude.exe")
            wrong_exe = _touch_file(root / "notepad.exe")
            agy_exe = _touch_file(root / "agy.exe")
            shim_cmd = _touch_file(root / "claude.cmd")
            text_file = _touch_file(root / "claude.txt")
            missing_exe = root / "missing.exe"

            # Valid claude.exe
            ok_res = validate_executable(
                claude_exe,
                "claude",
                runner=lambda _c, _t: (0, "2.1.167 (Claude Code)\n", ""),
            )
            self.assertTrue(ok_res["ok"])
            self.assertEqual(ok_res["version"], "2.1.167")
            self.assertIsNone(ok_res["reason"])

            # Valid agy.exe (bare semver on --version, product confirmed via --help)
            def agy_runner(cmd, _t):
                if "--version" in cmd:
                    return 0, "1.5.9\n", ""
                if "--help" in cmd:
                    return 0, "Usage of agy.exe:\n", ""
                return 1, "", ""

            ok_agy = validate_executable(agy_exe, "agy", runner=agy_runner)
            self.assertTrue(ok_agy["ok"])
            self.assertEqual(ok_agy["version"], "1.5.9")

            # Refused: wrong file whose --version names another product
            bad_product = validate_executable(
                wrong_exe,
                "codex",
                runner=lambda _c, _t: (0, "2.1.167 (Claude Code)\n", ""),
            )
            self.assertFalse(bad_product["ok"])
            self.assertIn("does not name expected product", bad_product["reason"])

            # Refused: .cmd shim
            bad_shim = validate_executable(
                shim_cmd,
                "claude",
                runner=lambda _c, _t: self.fail("Should not execute shim"),
            )
            self.assertFalse(bad_shim["ok"])
            self.assertIn("shim", bad_shim["reason"].lower())

            # Refused: non-.exe file
            bad_ext = validate_executable(
                text_file,
                "claude",
                runner=lambda _c, _t: self.fail("Should not execute non-.exe"),
            )
            self.assertFalse(bad_ext["ok"])
            self.assertIn(".exe", bad_ext["reason"])

            # Refused: missing file
            bad_missing = validate_executable(missing_exe, "claude")
            self.assertFalse(bad_missing["ok"])
            self.assertIn("does not exist", bad_missing["reason"])

            # Refused: timeout (>120s allowance)
            def timeout_runner(_c, timeout_s):
                raise subprocess.TimeoutExpired(cmd="slow.exe", timeout=timeout_s)

            bad_timeout = validate_executable(claude_exe, "claude", timeout_s=BROWSE_TIMEOUT_S, runner=timeout_runner)
            self.assertFalse(bad_timeout["ok"])
            self.assertIn("120s", bad_timeout["reason"])

            # Verify Browse validation writes nothing into the directory
            self.assertEqual(
                sorted(p.name for p in root.iterdir()),
                ["agy.exe", "claude.cmd", "claude.exe", "claude.txt", "notepad.exe"],
            )

    def test_generate_marks_missing_program_not_on_host_and_passes_registry_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out_dir = root / "coordinator"
            localappdata = root / "Local"
            userprofile = root / "User"

            # Only codex and agy exist; claude, vibe, ollama, and localscout are missing
            codex_exe = _touch_file(localappdata / "Programs" / "OpenAI" / "Codex" / "bin" / "codex.exe")
            agy_exe = _touch_file(localappdata / "agy" / "bin" / "agy.exe")

            env = {
                "COMPUTERNAME": "FRIENDPC",
                "APPDATA": str(root / "Roaming"),
                "LOCALAPPDATA": str(localappdata),
                "USERPROFILE": str(userprofile),
                "PATH": "",
            }

            def mock_runner(cmd, _timeout):
                exe = Path(cmd[0]).name.lower()
                if exe == "codex.exe" and "--version" in cmd:
                    return 0, "codex-cli 0.162.1\n", ""
                if exe == "codex.exe" and "login" in cmd:
                    return 0, "Logged in using ChatGPT\n", ""
                if exe == "agy.exe" and "--version" in cmd:
                    return 0, "1.5.9\n", ""
                return 1, "", ""

            base_hub_cfg = json.loads((HUB_ROOT / "config.json").read_text(encoding="utf-8"))
            base_hub_cfg["executables"] = {}

            result = generate_configs(
                out_dir,
                hub_config=base_hub_cfg,
                lanes_path=DEFAULT_LANES_PATH,
                env=env,
                runner=mock_runner,
                http_get_json=lambda _u, _t: (_ for _ in ()).throw(urllib.error.URLError("absent")),
                hub_root=out_dir,
                state_root=root / "state",
            )

            host_cfg = result["host_config"]
            self.assertEqual(host_cfg["name"], "friendpc")
            self.assertEqual(host_cfg["computer_names"], ["FRIENDPC"])
            self.assertEqual(host_cfg["launchers"], ["hub"])
            self.assertIsNone(host_cfg["localscout_root"])
            self.assertIsNone(host_cfg["vibe_root"])

            host_schema = load_schema("host.v1.json", schemas_dir=SCHEMAS_DIR)
            self.assertEqual(validate_against_schema(host_cfg, host_schema), [])

            self.assertEqual(
                result["executables"],
                {
                    "codex": str(codex_exe),
                    "agy": str(agy_exe),
                },
            )

            lanes = result["lanes"]
            # Missing claude -> sonnet marked not_on_host
            self.assertFalse(lanes["sonnet"]["available_on_host"])
            self.assertEqual(lanes["sonnet"]["status"], "not_on_host")
            self.assertIn("claude", lanes["sonnet"]["reason"])

            # Missing vibe -> mistral.* marked not_on_host
            for m_lane in ("mistral.extract", "mistral.analyze", "mistral.review"):
                self.assertFalse(lanes[m_lane]["available_on_host"])
                self.assertEqual(lanes[m_lane]["status"], "not_on_host")

            # Missing localscout -> local.* marked not_on_host
            for l_lane in ("local.compress", "local.plan", "local.review", "local.forth"):
                self.assertFalse(lanes[l_lane]["available_on_host"])
                self.assertEqual(lanes[l_lane]["status"], "not_on_host")

            # Present codex and agy -> available
            for ok_lane in ("luna", "terra-medium", "terra", "terra-xhigh", "hydrogen-high"):
                self.assertTrue(lanes[ok_lane]["available_on_host"])
                self.assertEqual(lanes[ok_lane]["status"], "available")

            # Generated files validate under dispatch.registry.validate_registry when lanes match host
            portable_lanes = json.loads(DEFAULT_LANES_PATH.read_text(encoding="utf-8"))
            for lspec in portable_lanes["lanes"].values():
                if isinstance(lspec, dict) and "hosts" in lspec:
                    lspec["hosts"] = ["friendpc"]
            portable_lanes_path = root / "lanes.json"
            portable_lanes_path.write_text(json.dumps(portable_lanes, indent=2), encoding="utf-8")

            reg_res = validate_registry(
                lanes_path=portable_lanes_path,
                hub_config_path=out_dir / "config.json",
                hosts_dir=out_dir / "hosts",
            )
            self.assertTrue(reg_res.ok, msg=[e.format() for e in reg_res.errors])

    def test_cli_validate_and_non_loopback_rejection(self):
        with tempfile.TemporaryDirectory() as tmp:
            shim = _touch_file(Path(tmp) / "codex.cmd")
            proc = subprocess.run(
                [sys.executable, "-B", "-m", "dispatch.agents_scan", "validate", str(shim), "codex"],
                cwd=HUB_ROOT,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 1)
            payload = json.loads(proc.stdout)
            self.assertFalse(payload["ok"])
            self.assertIn("shim", payload["reason"].lower())

        bad_url_proc = subprocess.run(
            [
                sys.executable,
                "-B",
                "-m",
                "dispatch.agents_scan",
                "scan",
                "--ollama-url",
                "http://203.0.113.50:11434",
            ],
            cwd=HUB_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(bad_url_proc.returncode, 2)
        err_payload = json.loads(bad_url_proc.stdout)
        self.assertFalse(err_payload["ok"])
        self.assertIn("loopback", err_payload["error"].lower())


if __name__ == "__main__":
    unittest.main()
