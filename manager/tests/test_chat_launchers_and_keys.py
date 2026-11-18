"""Tests for DPAPI keystore, chat launchers (ollama_chat, openai_compat), and dollar budget enforcement (X2)."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest

HUB_ROOT = Path(__file__).resolve().parents[1]
if str(HUB_ROOT) not in sys.path:
    sys.path.insert(0, str(HUB_ROOT))

from dispatch import DEFAULT_HUB_CONFIG_PATH, DEFAULT_LANES_PATH
from dispatch.adapters.ollama_chat import is_loopback_host, run_ollama_chat_adapter
from dispatch.adapters.openai_compat import run_openai_compat_adapter
from dispatch.engine import get_status, submit_packet
from dispatch.keys import (
    KEYS_DIR_ENV_VAR,
    KeyStoreError,
    delete_key,
    get_key,
    list_configured_providers,
    redact_secrets,
    resolve_keys_dir,
    set_key,
)
from dispatch.ledger import read_events
from dispatch.pools import check_dollar_budget, check_mistral_budget, compute_daily_spend_usd
from dispatch.user_lanes import USER_LANES_SCHEMA


class _RecorderServer:
    """Ephemeral loopback HTTP server recording requests and returning programmable responses."""

    def __init__(self, handler_fn) -> None:
        self.requests: list[dict] = []
        self._handler_fn = handler_fn
        parent = self

        class _Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                raw_body = self.rfile.read(length) if length > 0 else b""
                try:
                    parsed_body = json.loads(raw_body.decode("utf-8")) if raw_body else None
                except ValueError:
                    parsed_body = raw_body.decode("utf-8", errors="replace")
                req_rec = {
                    "path": self.path,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                    "body": parsed_body,
                }
                parent.requests.append(req_rec)
                status, resp_headers, payload = parent._handler_fn(req_rec)
                if isinstance(payload, (dict, list)):
                    resp_bytes = json.dumps(payload).encode("utf-8")
                    ctype = "application/json"
                else:
                    resp_bytes = str(payload).encode("utf-8")
                    ctype = "text/plain; charset=utf-8"
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(resp_bytes)))
                for hk, hv in (resp_headers or {}).items():
                    self.send_header(hk, hv)
                self.end_headers()
                self.wfile.write(resp_bytes)

            def log_message(self, format: str, *args) -> None:  # noqa: A002
                return

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = self._httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    def __enter__(self) -> _RecorderServer:
        self._thread.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=5.0)


def _walk_values(obj):
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for k, v in obj.items():
            yield from _walk_values(k)
            yield from _walk_values(v)
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            yield from _walk_values(item)


class DpapiKeyStoreTests(unittest.TestCase):
    def test_dpapi_roundtrip_hygiene_and_validation(self) -> None:
        secret = "s" + "k-test-dpapi-roundtrip-987654321"
        with tempfile.TemporaryDirectory() as tmp:
            keys_dir = Path(tmp) / "keys"
            written = set_key("deepseek", f"\n{secret}\r\n", keys_dir=keys_dir)
            self.assertTrue(written.is_file())
            self.assertEqual(written.name, "deepseek.dpapi")

            raw_bytes = written.read_bytes()
            self.assertNotIn(secret.encode("utf-8"), raw_bytes)
            self.assertNotIn(secret.encode("utf-16-le"), raw_bytes)

            self.assertEqual(get_key("deepseek", keys_dir=keys_dir), secret)
            self.assertIsNone(get_key("nonexistent", keys_dir=keys_dir))

            set_key("alpha-provider", "sk-alpha-111", keys_dir=keys_dir)
            self.assertEqual(
                list_configured_providers(keys_dir=keys_dir),
                ["alpha-provider", "deepseek"],
            )

            self.assertTrue(delete_key("deepseek", keys_dir=keys_dir))
            self.assertFalse(delete_key("deepseek", keys_dir=keys_dir))
            self.assertIsNone(get_key("deepseek", keys_dir=keys_dir))
            self.assertEqual(list_configured_providers(keys_dir=keys_dir), ["alpha-provider"])

            # Corrupt DPAPI file fails cleanly without secret leak
            corrupt = keys_dir / "corrupt.dpapi"
            corrupt.write_bytes(b"not-valid-dpapi-ciphertext")
            with self.assertRaises(KeyStoreError):
                get_key("corrupt", keys_dir=keys_dir)

            # Reject empty secrets and unsafe provider IDs
            for empty in ("", "   ", "\r\n"):
                with self.assertRaises(KeyStoreError):
                    set_key("deepseek", empty, keys_dir=keys_dir)
            for bad_prov in ("", ".", "..", "../escape", "a/b", "a\\b", ".hidden", "dot."):
                with self.assertRaises(KeyStoreError):
                    set_key(bad_prov, "sk-123456", keys_dir=keys_dir)

    def test_resolve_keys_dir_env_override_and_redaction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            old = os.environ.get(KEYS_DIR_ENV_VAR)
            try:
                os.environ[KEYS_DIR_ENV_VAR] = tmp
                self.assertEqual(resolve_keys_dir(), Path(tmp))
                explicit = Path(tmp) / "explicit"
                self.assertEqual(resolve_keys_dir(explicit), explicit)
            finally:
                if old is None:
                    os.environ.pop(KEYS_DIR_ENV_VAR, None)
                else:
                    os.environ[KEYS_DIR_ENV_VAR] = old

        sec = "s" + "k-live-secret-token-xyz"
        other_token = "other-token" + "-999999"
        sample = (
            f"Authorization: Bearer {sec} failed; body echoed {sec} "
            f"and Authorization: Bearer {other_token}"
        )
        redacted = redact_secrets(sample, [sec])
        self.assertNotIn(sec, redacted)
        self.assertNotIn(other_token, redacted)
        self.assertIn("[REDACTED]", redacted)

    def test_cli_dispatch_keys_stdin_env_list_delete_no_secret_echo(self) -> None:
        secret_stdin = "s" + "k-cli-stdin-secret-424242"
        secret_env = "s" + "k-cli-env-secret-848484"
        with tempfile.TemporaryDirectory() as tmp:
            keys_dir = Path(tmp) / "cli_keys"

            # --key flag must not exist (and must not abbreviate --keys-dir)
            bad_flag = subprocess.run(
                [sys.executable, "-B", "-m", "dispatch", "keys", "set", "deepseek", "--key", secret_stdin],
                cwd=HUB_ROOT,
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            self.assertEqual(bad_flag.returncode, 2, msg=bad_flag.stderr)

            # non-TTY without --stdin or --env fails immediately instead of blocking on stdin
            non_tty = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-m",
                    "dispatch",
                    "keys",
                    "set",
                    "deepseek",
                    "--keys-dir",
                    str(keys_dir),
                ],
                cwd=HUB_ROOT,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            self.assertEqual(non_tty.returncode, 6, msg=non_tty.stderr)

            # set via --stdin
            p_stdin = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-m",
                    "dispatch",
                    "keys",
                    "set",
                    "deepseek",
                    "--stdin",
                    "--keys-dir",
                    str(keys_dir),
                ],
                cwd=HUB_ROOT,
                input=secret_stdin + "\n",
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            self.assertEqual(p_stdin.returncode, 0, msg=p_stdin.stderr)
            self.assertNotIn(secret_stdin, p_stdin.stdout)
            self.assertNotIn(secret_stdin, p_stdin.stderr)
            self.assertEqual(json.loads(p_stdin.stdout), {"ok": True, "provider": "deepseek"})

            # set via --env
            env = dict(os.environ)
            env["TEST_PROVIDER_KEY"] = secret_env
            p_env = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-m",
                    "dispatch",
                    "keys",
                    "set",
                    "meta-muse",
                    "--env",
                    "TEST_PROVIDER_KEY",
                    "--keys-dir",
                    str(keys_dir),
                ],
                cwd=HUB_ROOT,
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            self.assertEqual(p_env.returncode, 0, msg=p_env.stderr)
            self.assertNotIn(secret_env, p_env.stdout)
            self.assertNotIn(secret_env, p_env.stderr)

            # list --json
            p_list = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-m",
                    "dispatch",
                    "keys",
                    "list",
                    "--keys-dir",
                    str(keys_dir),
                    "--json",
                ],
                cwd=HUB_ROOT,
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            self.assertEqual(p_list.returncode, 0, msg=p_list.stderr)
            list_data = json.loads(p_list.stdout)
            self.assertEqual(list_data["providers"], ["deepseek", "meta-muse"])
            self.assertNotIn(secret_stdin, p_list.stdout)
            self.assertNotIn(secret_env, p_list.stdout)

            # verify decrypted keys via Python API
            self.assertEqual(get_key("deepseek", keys_dir=keys_dir), secret_stdin)
            self.assertEqual(get_key("meta-muse", keys_dir=keys_dir), secret_env)

            # delete
            p_del = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-m",
                    "dispatch",
                    "keys",
                    "delete",
                    "deepseek",
                    "--keys-dir",
                    str(keys_dir),
                    "--json",
                ],
                cwd=HUB_ROOT,
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            self.assertEqual(p_del.returncode, 0, msg=p_del.stderr)
            self.assertTrue(json.loads(p_del.stdout)["deleted"])
            self.assertIsNone(get_key("deepseek", keys_dir=keys_dir))


class OllamaChatAdapterTests(unittest.TestCase):
    def setUp(self) -> None:
        self._saved_guard_env = {
            k: os.environ.pop(k)
            for k in ("WORKER_HUB_JOB", "DISPATCH_PACKET")
            if k in os.environ
        }

    def tearDown(self) -> None:
        for k, v in self._saved_guard_env.items():
            os.environ[k] = v

    def test_loopback_guard_rejects_non_loopback_without_network(self) -> None:
        self.assertTrue(is_loopback_host("127.0.0.1"))
        self.assertTrue(is_loopback_host("localhost"))
        self.assertTrue(is_loopback_host("::1"))
        self.assertFalse(is_loopback_host("203.0.113.10"))
        self.assertFalse(is_loopback_host("api.example.com"))
        self.assertFalse(is_loopback_host("0.0.0.0"))

        for bad_url in ("http://203.0.113.10:11434", "https://api.example.com", "ftp://127.0.0.1:11434"):
            res = run_ollama_chat_adapter(
                {"id": "pkt-bad", "mode": "analyze"},
                lane_id="local.deepseek",
                lane_spec={
                    "launcher": "ollama_chat",
                    "model": "deepseek-r1:14b",
                    "endpoint": bad_url,
                },
                prompt_text="Analyze this.",
            )
            self.assertEqual(res.status, "infrastructure_failure")
            self.assertEqual(res.error_code, "non_loopback_endpoint")
            self.assertEqual(res.usd, 0.0)

    def test_ollama_chat_loopback_server_and_e2e_submit(self) -> None:
        def handler(req):
            if req["path"] != "/api/chat":
                return 404, {}, {"error": "wrong path"}
            return (
                200,
                {},
                {
                    "model": "deepseek-r1:14b",
                    "message": {"role": "assistant", "content": "Loopback Ollama analysis complete."},
                    "done": True,
                    "prompt_eval_count": 42,
                    "eval_count": 19,
                },
            )

        with _RecorderServer(handler) as srv:
            res = run_ollama_chat_adapter(
                {"id": "pkt-ollama-1", "mode": "analyze"},
                lane_id="local.deepseek",
                lane_spec={
                    "launcher": "ollama_chat",
                    "model": "deepseek-r1:14b",
                    "endpoint": srv.base_url,
                },
                prompt_text="Summarize module.",
            )
            self.assertEqual(res.status, "completed")
            self.assertEqual(res.worker_status, "complete")
            self.assertEqual(res.resolved_models, ("deepseek-r1:14b",))
            self.assertEqual(res.tokens_in, 42)
            self.assertEqual(res.tokens_out, 19)
            self.assertEqual(res.usd, 0.0)
            self.assertEqual(res.last_message, "Loopback Ollama analysis complete.")
            self.assertEqual(len(srv.requests), 1)
            self.assertEqual(srv.requests[0]["body"]["stream"], False)
            self.assertEqual(srv.requests[0]["body"]["model"], "deepseek-r1:14b")

            # Also verify e2e submit_packet using lanes.user.json overlay
            with tempfile.TemporaryDirectory() as tmp:
                env = _setup_e2e_workspace(Path(tmp), ollama_url=srv.base_url, openai_url="http://127.0.0.1:9")
                pkt = {
                    "schema": "packet.v1",
                    "id": "e2e-ollama-1",
                    "shape": 6,
                    "mode": "analyze",
                    "title": "Ollama e2e analysis",
                    "brief_file": env["brief"],
                    "workspace": str(env["repo"]),
                    "route_override": "local.deepseek",
                    "isolation": "none",
                    "auto_review": False,
                    "budget": {"usd": 0, "minutes": 5},
                    "origin": {"kind": "coordinator"},
                }
                code, out = submit_packet(
                    pkt,
                    lanes_path=env["lanes"],
                    hub_config_path=env["hub_cfg"],
                    hosts_dir=env["hosts"],
                    host_override="hosta",
                    state_dir_override=env["state"],
                    ledger_override=env["ledger"],
                    user_lanes_path=env["user_lanes"],
                    hub_jobs_dir=env["hub_jobs"],
                    checks_dir=env["checks"],
                    hub_config_override=env["hub_cfg_data"],
                )
                self.assertEqual(code, 0, msg=out)
                self.assertEqual(out["status"], "completed")
                self.assertEqual(out["resolved_models"], ["deepseek-r1:14b"])
                events = [e for e in read_events(env["ledger"]) if e.get("event") == "finished"]
                self.assertEqual(len(events), 1)
                self.assertEqual(events[0]["tokens_in"], 42)
                self.assertEqual(events[0]["tokens_out"], 19)
                self.assertEqual(events[0]["usd"], 0.0)
                self.assertEqual(events[0]["resolved_models"], ["deepseek-r1:14b"])


def _setup_e2e_workspace(root: Path, *, ollama_url: str, openai_url: str) -> dict:
    repo = root / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    (repo / "sample.py").write_text("x = 1\n", encoding="utf-8")

    state_dir = root / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    hub_jobs = root / "hub_jobs"
    hub_jobs.mkdir(parents=True, exist_ok=True)
    checks_dir = root / "checks"
    checks_dir.mkdir(parents=True, exist_ok=True)
    hosts_dir = root / "hosts"
    hosts_dir.mkdir(parents=True, exist_ok=True)
    keys_dir = root / "keys"
    keys_dir.mkdir(parents=True, exist_ok=True)

    (hosts_dir / "hosta.json").write_text(
        json.dumps(
            {
                "schema": "dispatch.host.v1",
                "name": "hosta",
                "computer_names": ["TEST-HOSTA"],
                "state_root": str(root),
                "hub_root": str(HUB_ROOT),
                "launchers": ["hub", "localscout", "vibe"],
                "localscout_root": None,
                "vibe_root": None,
                "peer_ledgers": [],
            }
        ),
        encoding="utf-8",
    )
    (hosts_dir / "hostb.json").write_text(
        json.dumps(
            {
                "schema": "dispatch.host.v1",
                "name": "hostb",
                "computer_names": ["TEST-HOSTB"],
                "state_root": str(root),
                "hub_root": str(HUB_ROOT),
                "launchers": ["hub"],
                "localscout_root": None,
                "vibe_root": None,
                "peer_ledgers": [],
            }
        ),
        encoding="utf-8",
    )

    lanes_path = root / "lanes.json"
    shutil.copyfile(DEFAULT_LANES_PATH, lanes_path)
    hub_cfg_data = json.loads(DEFAULT_HUB_CONFIG_PATH.read_text(encoding="utf-8"))
    hub_cfg_data["jobs_root"] = str(hub_jobs)
    hub_cfg_path = root / "config.json"
    hub_cfg_path.write_text(json.dumps(hub_cfg_data, indent=2), encoding="utf-8")

    user_lanes_data = {
        "schema": USER_LANES_SCHEMA,
        "pools": {
            "ollama_local": {
                "kind": "hardware",
                "max_concurrency": 1,
            },
            "deepseek_api": {
                "kind": "dollars",
                "daily_budget_usd": 0.25,
                "max_concurrency": 2,
            },
        },
        "lanes": {
            "local.deepseek": {
                "pool": "ollama_local",
                "state": "experimental",
                "allowed_when_experimental": ["analyze"],
                "launcher": "ollama_chat",
                "family": "deepseek",
                "modes": ["analyze", "review"],
                "model": "deepseek-r1:14b",
                "hosts": ["hosta"],
            },
            "online.deepseek": {
                "pool": "deepseek_api",
                "state": "experimental",
                "allowed_when_experimental": ["analyze", "review"],
                "launcher": "openai_compat",
                "family": "deepseek",
                "modes": ["analyze", "review", "plan"],
                "model": "deepseek-flash",
                "per_call_usd_cap": 0.15,
            },
        },
        "provider_meta": {
            "local.deepseek": {
                "base_url": ollama_url,
                "model_id": "deepseek-r1:14b",
            },
            "online.deepseek": {
                "base_url": openai_url,
                "model_id": "deepseek-flash",
                "key_provider": "deepseek",
                "pricing": {
                    "input_per_1m_usd": 100.0,
                    "output_per_1m_usd": 200.0,
                },
            },
        },
    }
    user_lanes_path = root / "lanes.user.json"
    user_lanes_path.write_text(json.dumps(user_lanes_data, indent=2), encoding="utf-8")

    brief_path = root / "brief.md"
    brief_path.write_text("Analyze sample.py safely.", encoding="utf-8")

    return {
        "root": root,
        "repo": repo,
        "state": state_dir,
        "ledger": state_dir / "ledger.jsonl",
        "hub_jobs": hub_jobs,
        "checks": checks_dir,
        "hosts": hosts_dir,
        "keys": keys_dir,
        "lanes": lanes_path,
        "user_lanes": user_lanes_path,
        "hub_cfg": hub_cfg_path,
        "hub_cfg_data": hub_cfg_data,
        "brief": str(brief_path),
    }


class OpenAICompatAndBudgetTests(unittest.TestCase):
    def setUp(self) -> None:
        self._saved_guard_env = {
            k: os.environ.pop(k)
            for k in ("WORKER_HUB_JOB", "DISPATCH_PACKET")
            if k in os.environ
        }

    def tearDown(self) -> None:
        for k, v in self._saved_guard_env.items():
            os.environ[k] = v

    def test_generic_dollar_budget_helper_and_mistral_alias(self) -> None:
        cfg = {"kind": "dollars", "daily_budget_usd": 1.00}
        ok, rem, msg = check_dollar_budget(cfg, 0.70, 0.25, pool_name="deepseek_api")
        self.assertTrue(ok)
        self.assertAlmostEqual(rem, 0.30)
        self.assertIsNone(msg)

        ok2, rem2, msg2 = check_dollar_budget(cfg, 0.80, 0.25, pool_name="deepseek_api")
        self.assertFalse(ok2)
        self.assertAlmostEqual(rem2, 0.20)
        self.assertIn("deepseek_api daily budget exceeded", msg2 or "")

        ok_m, _, msg_m = check_mistral_budget(cfg, 0.80, 0.25)
        self.assertFalse(ok_m)
        self.assertIn("mistral daily budget exceeded", msg_m or "")

    def test_openai_compat_e2e_budget_gates_daily_cap_and_429(self) -> None:
        secret = "s" + "k-deepseek-super-secret-xyz987"
        mode_state = {"mode": "ok"}

        def handler(req):
            if req["path"] != "/v1/chat/completions":
                return 404, {}, {"error": f"bad path {req['path']}"}
            auth = req["headers"].get("authorization", "")
            if auth != f"Bearer {secret}":
                return 401, {}, {"error": f"bad auth {auth}"}
            if mode_state["mode"] == "429":
                return (
                    429,
                    {},
                    {"error": {"message": f"Rate limit exceeded for Bearer {secret}"}},
                )
            return (
                200,
                {},
                {
                    "id": "chatcmpl-1",
                    "model": "deepseek-flash",
                    "choices": [
                        {
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "content": "Analysis complete: no issues found.",
                            },
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {
                        "prompt_tokens": 500,
                        "completion_tokens": 500,
                        # Pricing in fixture: $100/1M in + $200/1M out -> 0.05 + 0.10 = $0.15
                    },
                },
            )

        with _RecorderServer(handler) as srv, tempfile.TemporaryDirectory() as tmp:
            env = _setup_e2e_workspace(
                Path(tmp),
                ollama_url="http://127.0.0.1:9",
                openai_url=f"{srv.base_url}/v1",
            )

            # 0. Missing API key returns missing_api_key with ZERO HTTP calls
            missing_res = run_openai_compat_adapter(
                {"id": "pkt-nokey", "mode": "analyze"},
                lane_id="online.deepseek",
                lane_spec={
                    "launcher": "openai_compat",
                    "model": "deepseek-flash",
                    "provider_meta": {"base_url": f"{srv.base_url}/v1", "key_provider": "deepseek"},
                },
                prompt_text="Check.",
                keys_dir=env["keys"],
            )
            self.assertEqual(missing_res.status, "infrastructure_failure")
            self.assertEqual(missing_res.error_code, "missing_api_key")
            self.assertEqual(len(srv.requests), 0)

            # Store secret in DPAPI keystore
            set_key("deepseek", secret, keys_dir=env["keys"])

            def submit_for(pkt_id: str, budget_usd: float) -> tuple[int, dict]:
                pkt = {
                    "schema": "packet.v1",
                    "id": pkt_id,
                    "shape": 6,
                    "mode": "analyze",
                    "title": f"Packet {pkt_id}",
                    "brief_file": env["brief"],
                    "workspace": str(env["repo"]),
                    "route_override": "online.deepseek",
                    "isolation": "none",
                    "auto_review": False,
                    "budget": {"usd": budget_usd, "minutes": 5},
                    "origin": {"kind": "coordinator"},
                }
                return submit_packet(
                    pkt,
                    lanes_path=env["lanes"],
                    hub_config_path=env["hub_cfg"],
                    hosts_dir=env["hosts"],
                    host_override="hostb",
                    state_dir_override=env["state"],
                    ledger_override=env["ledger"],
                    user_lanes_path=env["user_lanes"],
                    keys_dir=env["keys"],
                    hub_jobs_dir=env["hub_jobs"],
                    checks_dir=env["checks"],
                    hub_config_override=env["hub_cfg_data"],
                )

            # 1. Zero-dollar packet on dollar pool maps hard rejection to handback_to_coordinator (exit 5) with ZERO HTTP requests
            code_zero, res_zero = submit_for("pkt-zero-usd", 0.0)
            self.assertEqual(code_zero, 5, msg=res_zero)
            self.assertEqual(res_zero["action"], "handback_to_coordinator", msg=res_zero)
            self.assertTrue(
                any("budget_exceeded: budget.usd=0" in r for r in res_zero.get("reasons", ())),
                msg=res_zero,
            )
            self.assertEqual(len(srv.requests), 0)

            # 2. First paid call (budget $0.20 >= cap $0.15) succeeds and records $0.15 in ledger
            code1, res1 = submit_for("pkt-paid-1", 0.20)
            self.assertEqual(code1, 0, msg=res1)
            self.assertEqual(res1["status"], "completed")
            self.assertEqual(res1["resolved_models"], ["deepseek-flash"])
            self.assertEqual(len(srv.requests), 1)
            self.assertEqual(srv.requests[0]["headers"].get("authorization"), f"Bearer {secret}")

            finished_events = [e for e in read_events(env["ledger"]) if e.get("event") == "finished"]
            self.assertEqual(len(finished_events), 1)
            self.assertEqual(finished_events[0]["tokens_in"], 500)
            self.assertEqual(finished_events[0]["tokens_out"], 500)
            self.assertAlmostEqual(finished_events[0]["usd"], 0.15, places=6)
            self.assertEqual(finished_events[0]["resolved_models"], ["deepseek-flash"])
            self.assertAlmostEqual(
                compute_daily_spend_usd(env["ledger"], pool="deepseek_api"),
                0.15,
                places=6,
            )

            # 3. Second call: spent ($0.15) + per_call_usd_cap ($0.15) = $0.30 > daily_budget_usd ($0.25)
            # Refused with ZERO additional HTTP requests!
            code2, res2 = submit_for("pkt-paid-2-over-daily", 0.20)
            self.assertEqual(code2, 5, msg=res2)
            self.assertEqual(len(srv.requests), 1)
            self.assertTrue(
                any("deepseek_api daily budget exceeded" in r for r in res2.get("reasons", ())),
                msg=res2,
            )

            # 4. Direct adapter HTTP 429 rate-limit test + e2e handback when daily budget has room
            mode_state["mode"] = "429"
            res_429 = run_openai_compat_adapter(
                {"id": "pkt-429-direct", "mode": "analyze"},
                lane_id="online.deepseek",
                lane_spec={
                    "launcher": "openai_compat",
                    "model": "deepseek-flash",
                    "provider_meta": {
                        "base_url": f"{srv.base_url}/v1/chat/completions",
                        "key_provider": "deepseek",
                    },
                },
                prompt_text="Rate limit test.",
                keys_dir=env["keys"],
            )
            self.assertEqual(res_429.status, "quota")
            self.assertEqual(res_429.error_code, "rate_limited")
            self.assertIsNotNone(res_429.parsed_error)
            self.assertTrue(res_429.parsed_error.is_quota)
            self.assertNotIn(secret, res_429.stderr)
            self.assertNotIn(secret, res_429.parsed_error.message)

            # E2E 429 on a fresh pool with headroom maps cleanly to quota -> handback (exit 5)
            user_lanes_obj = json.loads(env["user_lanes"].read_text(encoding="utf-8"))
            user_lanes_obj["pools"]["deepseek_api"]["daily_budget_usd"] = 5.0
            env["user_lanes"].write_text(json.dumps(user_lanes_obj, indent=2), encoding="utf-8")
            code_429, res_e2e_429 = submit_for("pkt-429-e2e", 0.20)
            self.assertEqual(code_429, 5, msg=res_e2e_429)
            pools_on_disk = json.loads((env["state"] / "pools.json").read_text(encoding="utf-8"))
            self.assertEqual(pools_on_disk["deepseek_api"]["state"], "exhausted")
            self.assertNotIn(secret, json.dumps(pools_on_disk))

    def test_secret_leak_audit_on_success_and_401_500_echo_failures(self) -> None:
        secret = "s" + "k-audit-secret-value-never-leak-777"
        behavior = {"status": 200}

        def handler(req):
            if behavior["status"] == 200:
                return (
                    200,
                    {},
                    {
                        "model": "deepseek-flash",
                        "choices": [
                            {
                                "index": 0,
                                "message": {
                                    "role": "assistant",
                                    "content": f"Echoed secret {secret} and Authorization: Bearer {secret}",
                                },
                            }
                        ],
                        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "cost": 0.01},
                    },
                )
            code = behavior["status"]
            return (
                code,
                {},
                {
                    "error": {
                        "message": f"Upstream failed ({code}) with Authorization: Bearer {secret} and key={secret}"
                    }
                },
            )

        with _RecorderServer(handler) as srv, tempfile.TemporaryDirectory() as tmp:
            env = _setup_e2e_workspace(
                Path(tmp),
                ollama_url="http://127.0.0.1:9",
                openai_url=srv.base_url,
            )
            set_key("deepseek", secret, keys_dir=env["keys"])

            returned_objects: list[object] = []

            def run_case(pkt_id: str, http_status: int) -> None:
                behavior["status"] = http_status
                pkt = {
                    "schema": "packet.v1",
                    "id": pkt_id,
                    "shape": 6,
                    "mode": "analyze",
                    "title": f"Audit {pkt_id}",
                    "brief_file": env["brief"],
                    "workspace": str(env["repo"]),
                    "route_override": "online.deepseek",
                    "isolation": "none",
                    "auto_review": False,
                    "budget": {"usd": 0.25, "minutes": 5},
                    "origin": {"kind": "coordinator"},
                }
                code, out = submit_packet(
                    pkt,
                    lanes_path=env["lanes"],
                    hub_config_path=env["hub_cfg"],
                    hosts_dir=env["hosts"],
                    host_override="hosta",
                    state_dir_override=env["state"],
                    ledger_override=env["ledger"],
                    user_lanes_path=env["user_lanes"],
                    keys_dir=env["keys"],
                    hub_jobs_dir=env["hub_jobs"],
                    checks_dir=env["checks"],
                    hub_config_override=env["hub_cfg_data"],
                )
                returned_objects.append((code, out))
                returned_objects.append(
                    get_status(
                        pkt_id,
                        lanes_path=env["lanes"],
                        hub_config_path=env["hub_cfg"],
                        hosts_dir=env["hosts"],
                        host_override="hosta",
                        state_dir_override=env["state"],
                        ledger_override=env["ledger"],
                        user_lanes_path=env["user_lanes"],
                        hub_jobs_dir=env["hub_jobs"],
                    )
                )

            run_case("audit-ok", 200)
            run_case("audit-401", 401)
            run_case("audit-500", 500)

            # Direct adapter check on 401 and 500
            for err_code in (401, 500):
                behavior["status"] = err_code
                ad_res = run_openai_compat_adapter(
                    {"id": f"direct-{err_code}", "mode": "analyze"},
                    lane_id="online.deepseek",
                    lane_spec={
                        "launcher": "openai_compat",
                        "model": "deepseek-flash",
                        "provider_meta": {"base_url": srv.base_url, "key_provider": "deepseek"},
                    },
                    prompt_text="Audit error redaction.",
                    keys_dir=env["keys"],
                )
                self.assertEqual(ad_res.status, "infrastructure_failure")
                self.assertEqual(ad_res.error_code, "auth_failed" if err_code == 401 else "http_500")
                returned_objects.extend([ad_res.stderr, ad_res.stdout, ad_res.last_message, ad_res.parsed_error])

            # Audit ALL returned values in memory
            for val in _walk_values(returned_objects):
                self.assertNotIn(secret, val)

            # Recursively audit EVERY file under state_dir and keys_dir (raw bytes + UTF-16LE)
            secret_utf8 = secret.encode("utf-8")
            secret_utf16 = secret.encode("utf-16-le")
            scanned_files = 0
            for folder in (env["state"], env["keys"]):
                for path in folder.rglob("*"):
                    if path.is_file():
                        scanned_files += 1
                        data = path.read_bytes()
                        self.assertNotIn(secret_utf8, data, msg=f"Secret leaked in {path}")
                        self.assertNotIn(secret_utf16, data, msg=f"UTF-16 secret leaked in {path}")
            self.assertGreater(scanned_files, 0)


if __name__ == "__main__":
    unittest.main()
