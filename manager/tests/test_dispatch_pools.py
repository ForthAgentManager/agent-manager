"""Tests for dispatch.pools: sanitized error/quota fixtures, pool rules, and CLI (Phase P2)."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from dispatch import HUB_ROOT
from dispatch.pools import (
    check_mistral_budget,
    compute_daily_spend_usd,
    evaluate_all_pools,
    evaluate_pool,
    extract_codex_rate_limits,
    format_utc_iso,
    load_pools,
    parse_duration_seconds,
    parse_error_text,
    parse_job_output,
    probe_pool,
    record_quota_exhaustion,
    requires_probe,
    resolve_wall_clock_reset,
    save_pools,
    set_pool_manual,
    to_decision_snapshot,
)
from dispatch.registry import load_lanes

ERROR_FIXTURES_DIR = HUB_ROOT / "tests" / "fixtures" / "errors"
FIXED_NOW = dt.datetime(2026, 11, 14, 15, 0, 0, tzinfo=dt.timezone.utc)  # 10:00 AM EST
EST_TZ = dt.timezone(dt.timedelta(hours=-5))


class DurationAndClockTests(unittest.TestCase):
    def test_parse_duration_seconds_handles_multi_day_hours(self):
        self.assertEqual(parse_duration_seconds("4h44m30s"), 4 * 3600 + 44 * 60 + 30)
        self.assertEqual(parse_duration_seconds("109h51m53s"), 109 * 3600 + 51 * 60 + 53)
        self.assertEqual(parse_duration_seconds("3h16m5s"), 3 * 3600 + 16 * 60 + 5)
        self.assertEqual(parse_duration_seconds("90m"), 90 * 60)
        self.assertEqual(parse_duration_seconds("1d2h"), 26 * 3600)
        self.assertIsNone(parse_duration_seconds(""))
        self.assertIsNone(parse_duration_seconds("soon"))

    def test_resolve_wall_clock_same_day_and_next_day_and_dst(self):
        # 10:00 AM EST -> 4:10 PM same day = 21:10 UTC
        same_day = resolve_wall_clock_reset("4:10 PM", now=FIXED_NOW, local_tz=EST_TZ)
        self.assertEqual(same_day, dt.datetime(2026, 11, 14, 21, 10, 0, tzinfo=dt.timezone.utc))

        # 10:00 AM EST -> 9:46 AM already passed today, wraps to next day = 14:46 UTC
        next_day = resolve_wall_clock_reset("9:46 AM", now=FIXED_NOW, local_tz=EST_TZ)
        self.assertEqual(next_day, dt.datetime(2026, 11, 15, 14, 46, 0, tzinfo=dt.timezone.utc))

        # EDT in summer (America/New_York = UTC-4): 10:00 AM EDT -> 5pm EDT = 21:00 UTC
        summer_now = dt.datetime(2026, 7, 14, 14, 0, 0, tzinfo=dt.timezone.utc)
        edt_reset = resolve_wall_clock_reset("5pm", tz_name="America/New_York", now=summer_now)
        self.assertEqual(edt_reset, dt.datetime(2026, 7, 14, 21, 0, 0, tzinfo=dt.timezone.utc))


class ErrorFixtureParserTests(unittest.TestCase):
    def test_manifest_covers_every_fixture_file(self):
        manifest = json.loads((ERROR_FIXTURES_DIR / "manifest.json").read_text(encoding="utf-8"))
        listed = {entry["file"] for entry in manifest["fixtures"]}
        on_disk = {p.name for p in ERROR_FIXTURES_DIR.iterdir() if p.is_file() and p.name != "manifest.json"}
        self.assertEqual(listed, on_disk)

    def test_agy_quota_fixtures(self):
        cases = [
            ("agy_quota_4h44m30s.stderr.txt", "4h44m30s", 4 * 3600 + 44 * 60 + 30),
            ("agy_quota_109h51m53s.stderr.txt", "109h51m53s", 109 * 3600 + 51 * 60 + 53),
            ("agy_quota_10h32m18s.stdout.json", "10h32m18s", 10 * 3600 + 32 * 60 + 18),
            ("agy_quota_retry_glog.log", "3h16m5s", 3 * 3600 + 16 * 60 + 5),
        ]
        for filename, expected_hint, expected_secs in cases:
            with self.subTest(filename=filename):
                text = (ERROR_FIXTURES_DIR / filename).read_text(encoding="utf-8")
                parsed = parse_error_text("agy", text, now=FIXED_NOW)
                self.assertEqual(parsed.classification, "quota")
                self.assertTrue(parsed.is_quota)
                self.assertEqual(parsed.reset_hint, expected_hint)
                self.assertEqual(parsed.reset_at, FIXED_NOW + dt.timedelta(seconds=expected_secs))

    def test_agy_non_quota_fixtures(self):
        infra_files = [
            "agy_network_dns.stderr.txt",
            "agy_cli_flag_error.stderr.txt",
            "agy_invalid_model.stderr.txt",
            "agy_unknown_tool.stderr.txt",
            "agy_permission_denied.stderr.txt",
        ]
        for filename in infra_files:
            with self.subTest(filename=filename):
                text = (ERROR_FIXTURES_DIR / filename).read_text(encoding="utf-8")
                parsed = parse_error_text("agy", text, now=FIXED_NOW)
                self.assertEqual(parsed.classification, "infrastructure_failure")
                self.assertFalse(parsed.is_quota)

        timeout_text = (ERROR_FIXTURES_DIR / "agy_print_timeout.stderr.txt").read_text(encoding="utf-8")
        parsed_to = parse_error_text("agy", timeout_text, now=FIXED_NOW)
        self.assertEqual(parsed_to.classification, "timeout")
        self.assertFalse(parsed_to.is_quota)

    def test_codex_quota_unicode_apostrophe_and_wall_clock(self):
        lines = (ERROR_FIXTURES_DIR / "codex_quota_usage_limit.stdout.jsonl").read_text(encoding="utf-8").splitlines()
        # Lines 0-1: 4:10 PM
        for idx in (0, 1):
            parsed = parse_error_text("codex", lines[idx], now=FIXED_NOW, local_tz=EST_TZ)
            self.assertEqual(parsed.classification, "quota")
            self.assertTrue(parsed.is_quota)
            self.assertEqual(parsed.reset_hint, "4:10 PM")
            self.assertEqual(parsed.reset_at, dt.datetime(2026, 11, 14, 21, 10, 0, tzinfo=dt.timezone.utc))

        # Lines 2-3: 9:46 AM (next day relative to 10:00 AM EST)
        for idx in (2, 3):
            parsed = parse_error_text("codex", lines[idx], now=FIXED_NOW, local_tz=EST_TZ)
            self.assertEqual(parsed.classification, "quota")
            self.assertTrue(parsed.is_quota)
            self.assertEqual(parsed.reset_hint, "9:46 AM")
            self.assertEqual(parsed.reset_at, dt.datetime(2026, 11, 15, 14, 46, 0, tzinfo=dt.timezone.utc))

    def test_codex_reconnect_and_stderr_noise_vs_infra(self):
        reconnect_text = (ERROR_FIXTURES_DIR / "codex_reconnect_and_rmcp.jsonl").read_text(encoding="utf-8")
        parsed_stream = parse_job_output("codex", stdout=reconnect_text, exit_code=0, now=FIXED_NOW)
        self.assertEqual(parsed_stream.classification, "non_fatal")
        self.assertFalse(parsed_stream.is_quota)

        stderr_lines = (ERROR_FIXTURES_DIR / "codex_stderr_infrastructure.txt").read_text(encoding="utf-8").splitlines()
        # First 2 lines appear even on pass jobs -> non_fatal when exit_code == 0
        benign = "\n".join(stderr_lines[:2])
        parsed_benign = parse_job_output("codex", stderr=benign, exit_code=0, now=FIXED_NOW)
        self.assertEqual(parsed_benign.classification, "non_fatal")
        self.assertFalse(parsed_benign.is_quota)

        # Lines 3..7 and the full file are infrastructure_failure, never quota
        for line in stderr_lines[2:]:
            parsed_line = parse_error_text("codex", line, now=FIXED_NOW)
            self.assertEqual(parsed_line.classification, "infrastructure_failure")
            self.assertFalse(parsed_line.is_quota)

        parsed_full = parse_error_text("codex", "\n".join(stderr_lines), now=FIXED_NOW)
        self.assertEqual(parsed_full.classification, "infrastructure_failure")
        self.assertFalse(parsed_full.is_quota)

    def test_claude_quota_and_auth_expired(self):
        lines = (ERROR_FIXTURES_DIR / "claude_quota_session_limit.stdout.jsonl").read_text(encoding="utf-8").splitlines()
        p1 = parse_error_text("claude", lines[0], now=FIXED_NOW)
        self.assertEqual(p1.classification, "quota")
        self.assertTrue(p1.is_quota)
        self.assertEqual(p1.http_status, 429)
        self.assertEqual(p1.reset_hint, "5pm (America/New_York)")
        self.assertEqual(p1.reset_at, dt.datetime(2026, 11, 14, 22, 0, 0, tzinfo=dt.timezone.utc))

        p2 = parse_error_text("claude", lines[1], now=FIXED_NOW)
        self.assertEqual(p2.classification, "quota")
        self.assertTrue(p2.is_quota)
        self.assertEqual(p2.reset_hint, "9:10am (America/New_York)")
        self.assertEqual(p2.reset_at, dt.datetime(2026, 11, 15, 14, 10, 0, tzinfo=dt.timezone.utc))

        auth_text = (ERROR_FIXTURES_DIR / "claude_auth_expired.stdout.json").read_text(encoding="utf-8")
        p_auth = parse_error_text("claude", auth_text, now=FIXED_NOW)
        self.assertEqual(p_auth.classification, "infrastructure_failure")
        self.assertFalse(p_auth.is_quota)

    def test_claude_stream_json_rate_limit_rejected_event(self):
        ev = json.dumps(
            {
                "type": "rate_limit_event",
                "rate_limit_info": {
                    "status": "rejected",
                    "resetsAt": 1794686400,
                    "rateLimitType": "five_hour",
                },
            }
        )
        parsed = parse_error_text("claude", ev, now=FIXED_NOW)
        self.assertEqual(parsed.classification, "quota")
        self.assertTrue(parsed.is_quota)
        self.assertEqual(parsed.reset_at, dt.datetime.fromtimestamp(1794686400, tz=dt.timezone.utc))

    def test_legacy_agyw_and_terra_audit_fixtures(self):
        agyw_lines = (ERROR_FIXTURES_DIR / "agyw_ledger_errors.jsonl").read_text(encoding="utf-8").splitlines()
        for line in agyw_lines:
            obj = json.loads(line)
            parsed = parse_error_text("agyw", line, now=FIXED_NOW)
            if obj["status"] == "quota_exhausted":
                self.assertEqual(parsed.classification, "quota")
                self.assertTrue(parsed.is_quota)
            else:
                self.assertEqual(parsed.classification, "infrastructure_failure")
                self.assertFalse(parsed.is_quota)

        terra_lines = (ERROR_FIXTURES_DIR / "terra_audit_errors.jsonl").read_text(encoding="utf-8").splitlines()
        for line in terra_lines:
            obj = json.loads(line)
            parsed = parse_error_text("terra-mcp-worker", line, now=FIXED_NOW)
            if obj["error_code"] == "quota_exhausted":
                self.assertEqual(parsed.classification, "quota")
                self.assertTrue(parsed.is_quota)
            elif obj["error_code"] == "timeout":
                self.assertEqual(parsed.classification, "timeout")
                self.assertFalse(parsed.is_quota)
            else:
                self.assertEqual(parsed.classification, "infrastructure_failure")
                self.assertFalse(parsed.is_quota)

    def test_vibe_fixtures(self):
        vibe_lines = (ERROR_FIXTURES_DIR / "vibe_errors.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(parse_error_text("vibe", vibe_lines[0]).classification, "limit_reached")
        self.assertEqual(parse_error_text("vibe", vibe_lines[1]).classification, "limit_reached")
        self.assertEqual(parse_error_text("vibe", vibe_lines[2]).classification, "timeout")

        charmap_text = (ERROR_FIXTURES_DIR / "vibe_charmap.stderr.txt").read_text(encoding="utf-8")
        # Lines 3..6 are charmap/sentry only -> infrastructure_failure
        charmap_only = "\n".join(charmap_text.splitlines()[2:])
        p_char = parse_error_text("vibe", charmap_only)
        self.assertEqual(p_char.classification, "infrastructure_failure")
        self.assertFalse(p_char.is_quota)

    def test_unknown_error_text_never_guessed_as_quota(self):
        for provider in ("agy", "codex", "claude", "vibe"):
            parsed = parse_error_text(provider, "Some completely unexpected opaque failure XYZ-999", now=FIXED_NOW)
            self.assertEqual(parsed.classification, "infrastructure_failure")
            self.assertFalse(parsed.is_quota)
            self.assertEqual(parsed.rule_id, "unknown_fallback")

    def test_extract_codex_rate_limits_from_sanitized_rollout(self):
        with tempfile.TemporaryDirectory() as tmp:
            rollout = Path(tmp) / "rollout-sample.jsonl"
            rollout.write_text(
                "\n".join(
                    [
                        json.dumps({"type": "session_meta", "payload": {"id": "thread-1"}}),
                        json.dumps(
                            {
                                "type": "event_msg",
                                "payload": {
                                    "type": "token_count",
                                    "rate_limits": {
                                        "limit_id": "codex",
                                        "plan_type": "plus",
                                        "primary": {"used_percent": 13.0, "window_minutes": 300, "resets_at": 1794663784},
                                        "secondary": {"used_percent": 7.0, "window_minutes": 10080, "resets_at": 1795173310},
                                        "credits": {"has_credits": False, "unlimited": False, "remaining": "0"},
                                    },
                                },
                            }
                        ),
                        json.dumps(
                            {
                                "type": "event_msg",
                                "payload": {
                                    "type": "token_count",
                                    "rate_limits": {
                                        "limit_id": "codex",
                                        "plan_type": "plus",
                                        "primary": {"used_percent": 44.0, "window_minutes": 300, "resets_at": 1794663784},
                                        "secondary": {"used_percent": 12.0, "window_minutes": 10080, "resets_at": 1795173310},
                                        "credits": {"has_credits": False, "unlimited": False, "remaining": "0"},
                                    },
                                },
                            }
                        ),
                    ]
                ),
                encoding="utf-8",
            )
            info = extract_codex_rate_limits(rollout)
            self.assertIsNotNone(info)
            assert info is not None
            self.assertEqual(info["primary_used_percent"], 44.0)
            self.assertEqual(info["secondary_used_percent"], 12.0)
            self.assertEqual(info["primary_window_minutes"], 300)
            self.assertEqual(info["secondary_window_minutes"], 10080)


class PoolRulesTests(unittest.TestCase):
    def setUp(self):
        self.lanes_data = load_lanes()

    def test_anthropic_thresholds_and_staleness_and_concurrency(self):
        cfg = self.lanes_data["pools"]["anthropic"]
        state: dict[str, dict] = {}

        # Below low_pct (70) -> ok, opus allowed
        ok_eval = set_pool_manual(state, self.lanes_data, "anthropic", pct_5h=62, pct_week=40, now=FIXED_NOW)
        self.assertEqual(ok_eval["state"], "ok")
        self.assertEqual(ok_eval["pct"], 62.0)
        self.assertTrue(ok_eval["planner_opus_allowed"])

        # At low_pct (70) and below stop_pct (85) -> low
        low_eval = set_pool_manual(state, self.lanes_data, "anthropic", pct_5h=70, pct_week=30, now=FIXED_NOW)
        self.assertEqual(low_eval["state"], "low")
        self.assertFalse(low_eval["planner_opus_allowed"])

        # Higher of pct_5h / pct_week drives state: pct_week=85 >= stop_pct -> exhausted
        stop_eval = set_pool_manual(state, self.lanes_data, "anthropic", pct_5h=40, pct_week=85, now=FIXED_NOW)
        self.assertEqual(stop_eval["state"], "exhausted")
        self.assertFalse(stop_eval["planner_opus_allowed"])

        # Exactly at 90 min -> not stale yet
        at_90m = evaluate_pool("anthropic", cfg, state["anthropic"], now=FIXED_NOW + dt.timedelta(minutes=90))
        self.assertEqual(at_90m["state"], "exhausted")
        self.assertFalse(at_90m["stale"])

        # Older than 90 min -> unknown, stale=True, concurrency=1, opus disallowed
        past_90m = evaluate_pool(
            "anthropic",
            cfg,
            state["anthropic"],
            now=FIXED_NOW + dt.timedelta(minutes=90, seconds=1),
        )
        self.assertEqual(past_90m["state"], "unknown")
        self.assertTrue(past_90m["stale"])
        self.assertEqual(past_90m["effective_max_concurrency"], 1)
        self.assertFalse(past_90m["planner_opus_allowed"])

    def test_reset_expiry_transitions_exhausted_to_unknown_requiring_probe(self):
        state: dict[str, dict] = {}
        parsed = parse_error_text(
            "agy",
            (ERROR_FIXTURES_DIR / "agy_quota_4h44m30s.stderr.txt").read_text(encoding="utf-8"),
            now=FIXED_NOW,
        )
        record_quota_exhaustion(state, "google", parsed, job_id="job-1", now=FIXED_NOW)

        cfg = self.lanes_data["pools"]["google"]
        before = evaluate_pool("google", cfg, state["google"], now=FIXED_NOW + dt.timedelta(hours=4))
        self.assertEqual(before["state"], "exhausted")

        after = evaluate_pool("google", cfg, state["google"], now=FIXED_NOW + dt.timedelta(hours=5))
        self.assertEqual(after["state"], "unknown")
        self.assertEqual(after["source"], "reset_expired")
        self.assertTrue(after["needs_probe"])
        must_probe, _ = requires_probe("google", after, wave_size=1)
        self.assertTrue(must_probe)

    def test_wave_probe_requirement_for_unknown_pool(self):
        cfg = self.lanes_data["pools"]["chatgpt"]
        ev = evaluate_pool("chatgpt", cfg, None, now=FIXED_NOW)
        self.assertEqual(ev["state"], "unknown")
        self.assertFalse(requires_probe("chatgpt", ev, wave_size=1)[0])
        self.assertTrue(requires_probe("chatgpt", ev, wave_size=5)[0])

    def test_mistral_ledger_daily_spend_and_budget_gate(self):
        cfg = self.lanes_data["pools"]["mistral"]
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "ledger.jsonl"
            events = [
                # Yesterday's spend must not count today
                {
                    "time": format_utc_iso(FIXED_NOW - dt.timedelta(days=1)),
                    "host": "hosta",
                    "packet_id": "p0",
                    "attempt_id": "p0.1",
                    "event": "finished",
                    "pool": "mistral",
                    "usd": 1.90,
                },
                # Today's attempt 1: routed then finished with usd=0.85, then noted without overwriting usd
                {
                    "time": format_utc_iso(FIXED_NOW - dt.timedelta(minutes=30)),
                    "host": "hosta",
                    "packet_id": "p1",
                    "attempt_id": "p1.1",
                    "event": "routed",
                    "pool": "mistral",
                    "usd": None,
                },
                {
                    "time": format_utc_iso(FIXED_NOW - dt.timedelta(minutes=25)),
                    "host": "hosta",
                    "packet_id": "p1",
                    "attempt_id": "p1.1",
                    "event": "finished",
                    "pool": "mistral",
                    "usd": 0.85,
                },
                {
                    "time": format_utc_iso(FIXED_NOW - dt.timedelta(minutes=20)),
                    "host": "hosta",
                    "packet_id": "p1",
                    "attempt_id": "p1.1",
                    "event": "noted",
                    "pool": "mistral",
                    "outcome": "pass",
                },
                # Today's attempt 2: limit_reached still records cost (M6)
                {
                    "time": format_utc_iso(FIXED_NOW - dt.timedelta(minutes=10)),
                    "host": "hosta",
                    "packet_id": "p2",
                    "attempt_id": "p2.1",
                    "event": "finished",
                    "pool": "mistral",
                    "status": "limit_reached",
                    "usd": 1.05,
                },
            ]
            ledger.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")

            spent = compute_daily_spend_usd(ledger, pool="mistral", now=FIXED_NOW)
            self.assertAlmostEqual(spent, 1.90)

            allowed_10, remaining, _ = check_mistral_budget(cfg, spent, 0.10)
            self.assertTrue(allowed_10)
            self.assertAlmostEqual(remaining, 0.10)

            allowed_15, _, reason = check_mistral_budget(cfg, spent, 0.15)
            self.assertFalse(allowed_15)
            self.assertIn("daily budget exceeded", reason or "")

            evaluated = evaluate_all_pools(self.lanes_data, {}, now=FIXED_NOW, ledger_path=ledger)
            self.assertEqual(evaluated["mistral"]["state"], "ok")
            self.assertAlmostEqual(evaluated["mistral"]["daily_spent_usd"], 1.90)

            # Push spend to $2.00 -> exhausted
            ledger.write_text(
                ledger.read_text(encoding="utf-8")
                + json.dumps(
                    {
                        "time": format_utc_iso(FIXED_NOW),
                        "host": "hosta",
                        "packet_id": "p3",
                        "attempt_id": "p3.1",
                        "event": "finished",
                        "pool": "mistral",
                        "usd": 0.10,
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            evaluated_full = evaluate_all_pools(self.lanes_data, {}, now=FIXED_NOW, ledger_path=ledger)
            self.assertEqual(evaluated_full["mistral"]["state"], "exhausted")

    def test_probe_pool_mocked_and_decision_snapshot_and_atomic_save(self):
        state: dict[str, dict] = {}
        ok_res = probe_pool(state, self.lanes_data, "chatgpt", mock_outcome="ok", now=FIXED_NOW)
        self.assertTrue(ok_res["mocked"])
        self.assertEqual(ok_res["lane"], "luna")
        self.assertEqual(ok_res["pool_state"]["state"], "ok")

        quota_res = probe_pool(
            state,
            self.lanes_data,
            "google",
            mock_outcome="quota",
            mock_stderr=(ERROR_FIXTURES_DIR / "agy_quota_4h44m30s.stderr.txt").read_text(encoding="utf-8"),
            now=FIXED_NOW,
        )
        self.assertEqual(quota_res["pool_state"]["state"], "exhausted")
        self.assertEqual(
            quota_res["pool_state"]["until"],
            format_utc_iso(FIXED_NOW + dt.timedelta(seconds=4 * 3600 + 44 * 60 + 30)),
        )

        infra_res = probe_pool(
            state,
            self.lanes_data,
            "anthropic",
            mock_outcome="infrastructure_failure",
            mock_stdout=(ERROR_FIXTURES_DIR / "claude_auth_expired.stdout.json").read_text(encoding="utf-8"),
            now=FIXED_NOW,
        )
        self.assertEqual(infra_res["parsed"]["classification"], "infrastructure_failure")
        self.assertEqual(infra_res["pool_state"]["state"], "unknown")

        with tempfile.TemporaryDirectory() as tmp:
            pools_path = Path(tmp) / "pools.json"
            save_pools(pools_path, state)
            reloaded = load_pools(pools_path, self.lanes_data)
            self.assertEqual(reloaded["chatgpt"]["state"], "ok")
            self.assertEqual(reloaded["google"]["state"], "exhausted")

            snap = to_decision_snapshot(evaluate_all_pools(self.lanes_data, reloaded, now=FIXED_NOW))
            self.assertEqual(set(snap), set(self.lanes_data["pools"]))
            for entry in snap.values():
                self.assertIn(entry["state"], ("ok", "low", "exhausted", "unknown"))


class PoolsCliTests(unittest.TestCase):
    def _run_cli(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-B", "-m", "dispatch", "--host", "hostb", *args],
            cwd=str(HUB_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )

    def test_cli_pools_show_set_and_probe_mocked(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = str(Path(tmp) / ".dispatch")

            # Initial show: all unknown except mistral ok ($0/$2)
            r_show = self._run_cli("pools", "show", "--state-dir", state_dir, "--json")
            self.assertEqual(r_show.returncode, 0, msg=r_show.stderr)
            show_data = json.loads(r_show.stdout)
            self.assertEqual(show_data["pools"]["anthropic"]["state"], "unknown")
            self.assertEqual(show_data["pools"]["google"]["state"], "unknown")
            self.assertEqual(show_data["pools"]["mistral"]["state"], "ok")

            # Set anthropic pct-5h / pct-week
            r_set = self._run_cli(
                "pools", "set", "anthropic", "--pct-5h", "62", "--pct-week", "40", "--state-dir", state_dir, "--json"
            )
            self.assertEqual(r_set.returncode, 0, msg=r_set.stderr)
            self.assertEqual(json.loads(r_set.stdout)["pool"]["state"], "ok")

            # Set anthropic over stop_pct
            r_set_stop = self._run_cli(
                "pools", "set", "anthropic", "--pct-5h", "86", "--state-dir", state_dir, "--json"
            )
            self.assertEqual(r_set_stop.returncode, 0, msg=r_set_stop.stderr)
            self.assertEqual(json.loads(r_set_stop.stdout)["pool"]["state"], "exhausted")

            # Probe chatgpt mocked ok
            r_probe_ok = self._run_cli("pools", "probe", "chatgpt", "--state-dir", state_dir, "--json")
            self.assertEqual(r_probe_ok.returncode, 0, msg=r_probe_ok.stderr)
            probe_ok = json.loads(r_probe_ok.stdout)
            self.assertTrue(probe_ok["mocked"])
            self.assertEqual(probe_ok["pool_state"]["state"], "ok")

            # Probe google mocked quota -> exit 1 and persisted exhausted
            r_probe_q = self._run_cli(
                "pools", "probe", "google", "--mock-outcome", "quota", "--state-dir", state_dir, "--json"
            )
            self.assertEqual(r_probe_q.returncode, 1)
            probe_q = json.loads(r_probe_q.stdout)
            self.assertEqual(probe_q["parsed"]["classification"], "quota")
            self.assertEqual(probe_q["pool_state"]["state"], "exhausted")

            # Dry-run probe does not alter persisted exhausted state
            r_probe_dry = self._run_cli(
                "pools", "probe", "google", "--mock-outcome", "ok", "--dry-run", "--state-dir", state_dir, "--json"
            )
            self.assertEqual(r_probe_dry.returncode, 0)
            r_show2 = self._run_cli("pools", "show", "--state-dir", state_dir, "--json")
            self.assertEqual(json.loads(r_show2.stdout)["pools"]["google"]["state"], "exhausted")

            # Invalid pool fails with exit 2
            r_bad = self._run_cli("pools", "set", "nope", "--state", "ok", "--state-dir", state_dir)
            self.assertEqual(r_bad.returncode, 2)


if __name__ == "__main__":
    unittest.main()
