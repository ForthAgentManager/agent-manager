"""Tests for Phase C5 / X6: kind='bench', bench runner, deterministic grading, and usage chart (0 live spend)."""

from __future__ import annotations

import contextlib
import datetime as dt
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from dispatch import HUB_ROOT
from dispatch.bench import (
    BENCH_ROWS,
    build_model_usage_chart,
    discover_bench_tasks,
    grade_bench_result,
    render_model_usage_chart_markdown,
    run_bench,
)
from dispatch.cli import main as cli_main
from dispatch.ledger import append_event, fold_events, read_events
from dispatch.pools import default_pools_state
from dispatch.registry import load_lanes
from dispatch.schema import SchemaValidationError, validate_json

UTC = dt.timezone.utc
NOW = dt.datetime(2026, 11, 14, 15, 0, 0, tzinfo=UTC)

ROW11_SOLUTIONS: dict[str, tuple[str, str]] = {
    "row_11.task_01": (
        "duration.py",
        (
            "import re\n"
            "_UNIT_S = {'d': 86400, 'h': 3600, 'm': 60, 's': 1}\n"
            "def parse_duration(text: str) -> int:\n"
            "    if not isinstance(text, str) or not text:\n"
            "        raise ValueError('empty')\n"
            "    if not re.fullmatch(r'(?:\\d+[dhms])+', text):\n"
            "        raise ValueError(f'bad duration: {text!r}')\n"
            "    return sum(int(n) * _UNIT_S[u] for n, u in re.findall(r'(\\d+)([dhms])', text))\n"
        ),
    ),
    "row_11.task_02": (
        "slug.py",
        (
            "import re\n"
            "def slugify(text: str) -> str:\n"
            "    return re.sub(r'[^a-z0-9]+', '-', text.lower()).strip('-')\n"
        ),
    ),
    "row_11.task_03": (
        "intervals.py",
        (
            "def merge_intervals(intervals):\n"
            "    if not intervals:\n"
            "        return []\n"
            "    ordered = sorted(intervals)\n"
            "    merged = [list(ordered[0])]\n"
            "    for s, e in ordered[1:]:\n"
            "        if s <= merged[-1][1]:\n"
            "            merged[-1][1] = max(merged[-1][1], e)\n"
            "        else:\n"
            "            merged.append([s, e])\n"
            "    return [(s, e) for s, e in merged]\n"
        ),
    ),
    "row_11.task_04": (
        "bucket.py",
        (
            "class TokenBucket:\n"
            "    def __init__(self, capacity: int) -> None:\n"
            "        self.tokens = capacity\n"
            "    def consume(self, amount: int) -> bool:\n"
            "        if amount < 0:\n"
            "            raise ValueError('negative')\n"
            "        if amount > self.tokens:\n"
            "            return False\n"
            "        self.tokens -= amount\n"
            "        return True\n"
        ),
    ),
    "row_11.task_05": (
        "topo.py",
        (
            "def toposort(deps: dict[str, list[str]]) -> list[str]:\n"
            "    pending = {k: set(v) for k, v in deps.items()}\n"
            "    order: list[str] = []\n"
            "    while pending:\n"
            "        ready = sorted(k for k, d in pending.items() if not d)\n"
            "        if not ready:\n"
            "            raise ValueError('cycle detected')\n"
            "        node = ready[0]\n"
            "        del pending[node]\n"
            "        for d in pending.values():\n"
            "            d.discard(node)\n"
            "        order.append(node)\n"
            "    return order\n"
        ),
    ),
}

GOOD_RESPONSES: dict[str, str] = {
    "row_04.task_01": '```json\n{"failed_service": "billing", "port": 8443, "error_code": "EADDRINUSE"}\n```',
    "row_04.task_02": '{"anthropic_low_pct": 70, "anthropic_stop_pct": 85, "mistral_daily_budget_usd": 2.5}',
    "row_04.task_03": '{"total_usd": 85.0, "cloud_usd": 20.0, "row_count": 4}',
    "row_04.task_04": '{"total_events": 5, "error_events": 2, "last_failed_lane": "hydrogen-high"}',
    "row_04.task_05": "Enabled routes: /v1/jobs and /v1/tokens.",
    "row_06.task_01": "Bug in paginate: start should use (page - 1) * page_size.",
    "row_06.task_02": "In run_job, call release in a finally block.",
    "row_06.task_03": '{"timeout_s": 60, "retries": 0, "mode": "fast"}',
    "row_06.task_04": "Cache key must include (tenant, item_id).",
    "row_06.task_05": "ANSWER=49",
    "row_08.task_01": "SQL injection in find_user; use parameterized queries.",
    "row_08.task_02": "pass_rate fails with zero division when total == 0.",
    "row_08.task_03": "backup_file has arguments swapped (src and dst).",
    "row_08.task_04": "save_ledger must not swallow the OSError exception.",
    "row_08.task_05": "read_artifact allows path traversal; use resolve() and check parent.",
    "row_10.task_01": "--- a/retry.py\n+++ b/retry.py\n@@ -1 +1 @@\n-    return 1\n+    return min(max_delay, delay)",
    "row_10.task_02": "--- a/parse.py\n+++ b/parse.py\n@@ -1 +1 @@\n+    if not raw.strip(): raise ValueError('empty')",
    "row_10.task_03": "--- a/timer.py\n+++ b/timer.py\n@@ -1 +1 @@\n+    start = time.monotonic()",
    "row_10.task_04": "--- a/check.py\n+++ b/check.py\n+if isinstance(val, bool):",
    "row_10.task_05": "--- a/cfg.py\n+++ b/cfg.py\n+    out = dict(base)",
}


def _good_runner_for_task(task, lane, ws: Path, attempt_idx: int):
    tid = task["id"]
    if tid in ROW11_SOLUTIONS:
        rel_path, code = ROW11_SOLUTIONS[tid]
        (ws / rel_path).write_text(code, encoding="utf-8", newline="\n")
        return {"status": "completed", "stdout": "implemented", "seconds": 2.0, "usd": 0.0}
    return {"status": "completed", "stdout": GOOD_RESPONSES[tid], "seconds": 1.5, "usd": 0.0}


class BenchSchemaAndTasksTests(unittest.TestCase):
    def test_ledger_schema_accepts_bench_and_work(self) -> None:
        base = {
            "time": "2026-11-14T15:00:00Z",
            "host": "test-host",
            "attempt_id": "att-bench-1",
            "packet_id": "row_04.task_01",
            "event": "launched",
            "shape": 4,
            "lane": "luna",
            "pool": "google",
        }
        validate_json({**base, "kind": "bench"}, "ledger.v1.json")
        validate_json({**base, "kind": "work"}, "ledger.v1.json")
        with self.assertRaises(SchemaValidationError):
            validate_json({**base, "kind": "not_a_valid_kind"}, "ledger.v1.json")

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            ledger_path = Path(tmp) / "ledger.jsonl"
            append_event(ledger_path, {**base, "kind": "bench", "event": "launched"}, validate=True)
            append_event(
                ledger_path,
                {
                    "time": "2026-11-14T15:00:02Z",
                    "host": "test-host",
                    "attempt_id": "att-bench-1",
                    "packet_id": "row_04.task_01",
                    "event": "checked",
                    "kind": "bench",
                    "shape": 4,
                    "lane": "luna",
                    "pool": "google",
                    "outcome": "pass",
                    "seconds": 2.0,
                    "usd": 0.0,
                },
                validate=True,
            )
            folded = fold_events(read_events(ledger_path), key_by_host=False)
            self.assertEqual(len(folded), 1)
            self.assertEqual(folded[0]["kind"], "bench")
            self.assertEqual(folded[0]["outcome"], "pass")

    def test_discover_all_25_tasks_and_deterministic_grading(self) -> None:
        tasks = discover_bench_tasks()
        self.assertEqual(len(tasks), 25)
        for row in BENCH_ROWS:
            row_tasks = discover_bench_tasks(row=row)
            self.assertEqual(len(row_tasks), 5, f"row {row} should have 5 tasks")

        for task in tasks:
            with self.subTest(task_id=task["id"]):
                with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
                    ws = Path(tmp)
                    for rel, content in task["fixture_files"].items():
                        target = ws / rel
                        target.parent.mkdir(parents=True, exist_ok=True)
                        target.write_text(content, encoding="utf-8", newline="\n")

                    if task["id"] in ROW11_SOLUTIONS:
                        bad_grade = grade_bench_result(task, "unfinished", ws)
                        self.assertFalse(bad_grade["passed"])
                        self.assertEqual(bad_grade["outcome"], "reasoning_failure")

                        rel_path, code = ROW11_SOLUTIONS[task["id"]]
                        (ws / rel_path).write_text(code, encoding="utf-8", newline="\n")
                        good_grade = grade_bench_result(task, "implemented", ws)
                        self.assertTrue(good_grade["passed"], good_grade)
                        self.assertEqual(good_grade["outcome"], "pass")
                    else:
                        bad_grade = grade_bench_result(task, '{"verdict": "ok"} completely wrong', ws)
                        self.assertFalse(bad_grade["passed"])
                        self.assertEqual(bad_grade["outcome"], "reasoning_failure")

                        good_grade = grade_bench_result(task, GOOD_RESPONSES[task["id"]], ws)
                        self.assertTrue(good_grade["passed"], good_grade)
                        self.assertEqual(good_grade["outcome"], "pass")


class BenchRunnerGuardrailsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.registry = load_lanes()
        self.registry["lanes"]["local.compress"] = {"pool": "local", "state": "active", "launcher": "ollama_chat", "family": "qwen", "modes": ["compress", "extract", "analyze"]}
        self.pools = default_pools_state(self.registry)
        # Keep non-dollar pools comfortably healthy so tests isolate one guardrail at a time.
        self.pools["anthropic"].update({"state": "ok", "pct_5h": 10.0, "pct_week": 10.0, "seen": "2026-11-14T14:55:00Z"})
        self.pools["chatgpt"].update({"state": "ok", "pct_5h": 10.0, "pct_week": 10.0, "seen": "2026-11-14T14:55:00Z"})
        self.pools["google"].update({"state": "ok", "pct_5h": 10.0, "pct_week": 10.0, "seen": "2026-11-14T14:55:00Z"})
        self.pools["local"].update({"state": "ok"})
        self.pools["mistral"].update({"state": "ok"})

    def test_mocked_run_bench_all_rows_and_outcomes(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            ledger_path = Path(tmp) / "ledger.jsonl"
            res = run_bench(
                lanes=("luna",),
                trials=1,
                max_calls_per_pool=50,
                registry=self.registry,
                pools_state=self.pools,
                ledger_path=ledger_path,
                host_id="test-host",
                runner_fn=_good_runner_for_task,
                now=NOW,
            )
            self.assertEqual(res["tasks_count"], 25)
            self.assertEqual(res["summary"]["total_trials"], 25)
            self.assertTrue(all(c["majority_passed"] for c in res["results"]))

            events = read_events(ledger_path)
            self.assertGreaterEqual(len(events), 50)
            self.assertTrue(all(ev["kind"] == "bench" for ev in events))
            folded = fold_events(events, key_by_host=False)
            self.assertEqual(len(folded), 25)
            self.assertTrue(all(r["outcome"] == "pass" for r in folded))

    def test_scope_failure_and_incomplete_and_isolated_repo(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            ledger_path = Path(tmp) / "ledger.jsonl"

            def scope_breaker_runner(task, lane, ws: Path, attempt_idx: int):
                # Mutate both in-scope and out-of-scope file inside isolated temp workspace
                (ws / "rogue_unlisted.txt").write_text("oops", encoding="utf-8")
                return {"status": "completed", "stdout": GOOD_RESPONSES.get(task["id"], "done"), "seconds": 1.0, "usd": 0.0}

            res_scope = run_bench(
                row=11,
                lanes=("luna",),
                trials=1,
                max_calls_per_pool=1,
                registry=self.registry,
                pools_state=self.pools,
                ledger_path=ledger_path,
                host_id="test-host",
                runner_fn=scope_breaker_runner,
                now=NOW,
            )
            self.assertEqual(res_scope["summary"]["total_trials"], 1)
            self.assertEqual(res_scope["results"][0]["trials"][0]["outcome"], "scope_failure")
            self.assertFalse((HUB_ROOT / "rogue_unlisted.txt").exists())

            def incomplete_runner(task, lane, ws: Path, attempt_idx: int):
                return {"status": "completed", "stdout": "   ", "seconds": 0.5, "usd": 0.0}

            res_inc = run_bench(
                row=4,
                lanes=("luna",),
                trials=1,
                max_calls_per_pool=1,
                registry=self.registry,
                pools_state=self.pools,
                ledger_path=ledger_path,
                host_id="test-host",
                runner_fn=incomplete_runner,
                now=NOW,
            )
            self.assertEqual(res_inc["results"][0]["trials"][0]["outcome"], "incomplete")

    def test_c7_low_exhausted_dollar_and_call_cap_guards(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            ledger_path = Path(tmp) / "ledger.jsonl"
            called = 0

            def counting_runner(task, lane, ws: Path, attempt_idx: int):
                nonlocal called
                called += 1
                return _good_runner_for_task(task, lane, ws, attempt_idx)

            # 1) anthropic at pct_5h >= low_pct (70) -> paused_low_or_exhausted, 0 calls
            low_pools = {k: dict(v) for k, v in self.pools.items()}
            low_pools["anthropic"]["pct_5h"] = 72.0
            res_low = run_bench(
                row=4,
                lanes=("sonnet",),
                registry=self.registry,
                pools_state=low_pools,
                ledger_path=ledger_path,
                host_id="test-host",
                runner_fn=counting_runner,
                now=NOW,
            )
            self.assertEqual(called, 0)
            self.assertEqual(res_low["paused_lanes"]["sonnet"]["code"], "paused_low_or_exhausted")

            # 2) exhausted pool -> paused_low_or_exhausted, 0 calls
            exh_pools = {k: dict(v) for k, v in self.pools.items()}
            exh_pools["chatgpt"]["state"] = "exhausted"
            res_exh = run_bench(
                row=4,
                lanes=("luna",),
                registry=self.registry,
                pools_state=exh_pools,
                ledger_path=ledger_path,
                host_id="test-host",
                runner_fn=counting_runner,
                now=NOW,
            )
            self.assertEqual(called, 0)
            self.assertEqual(res_exh["paused_lanes"]["luna"]["code"], "paused_low_or_exhausted")

            # 3) dollar pool with default max_usd=0.0 -> budget_limit_reached, 0 calls
            res_usd = run_bench(
                row=4,
                lanes=("mistral.extract",),
                max_usd=0.0,
                registry=self.registry,
                pools_state=self.pools,
                ledger_path=ledger_path,
                host_id="test-host",
                runner_fn=counting_runner,
                now=NOW,
            )
            self.assertEqual(called, 0)
            self.assertEqual(res_usd["paused_lanes"]["mistral.extract"]["code"], "budget_limit_reached")

            # 4) max_calls_per_pool cap
            res_cap = run_bench(
                row=4,
                lanes=("luna",),
                max_calls_per_pool=2,
                registry=self.registry,
                pools_state=self.pools,
                ledger_path=ledger_path,
                host_id="test-host",
                runner_fn=counting_runner,
                now=NOW,
            )
            self.assertEqual(called, 2)
            self.assertEqual(res_cap["summary"]["total_trials"], 2)
            self.assertEqual(res_cap["paused_lanes"]["luna"]["code"], "call_cap_reached")

    def test_local_variance_and_disagreement_runs_3_trials(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            ledger_path = Path(tmp) / "ledger.jsonl"

            # Local pool starts with trials=1 and runs 3 trials per cell due to local variance rule.
            calls_per_task: dict[str, int] = {}

            def flaky_local_runner(task, lane, ws: Path, attempt_idx: int):
                tid = task["id"]
                calls_per_task[tid] = calls_per_task.get(tid, 0) + 1
                # Pass attempts 1 and 3, fail attempt 2 -> majority 2/3 pass
                if attempt_idx == 2:
                    return {"status": "completed", "stdout": "wrong", "seconds": 1.0, "usd": 0.0}
                return _good_runner_for_task(task, lane, ws, attempt_idx)

            res = run_bench(
                row=4,
                lanes=("local.compress",),
                trials=1,
                max_calls_per_pool=3,
                registry=self.registry,
                pools_state=self.pools,
                ledger_path=ledger_path,
                host_id="test-host",
                runner_fn=flaky_local_runner,
                now=NOW,
            )
            first_cell = res["results"][0]
            self.assertEqual(len(first_cell["trials"]), 3)
            self.assertEqual(first_cell["fraction"], "2/3")
            self.assertTrue(first_cell["majority_passed"])

    def test_dry_run_makes_zero_calls_and_writes_no_ledger(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            ledger_path = Path(tmp) / "ledger.jsonl"
            called = 0

            def forbid_runner(*args, **kwargs):
                nonlocal called
                called += 1
                raise AssertionError("dry_run must not invoke runner")

            res = run_bench(
                row=4,
                lanes=("luna", "local.compress"),
                registry=self.registry,
                pools_state=self.pools,
                ledger_path=ledger_path,
                host_id="test-host",
                dry_run=True,
                runner_fn=forbid_runner,
                now=NOW,
            )
            self.assertTrue(res["dry_run"])
            self.assertEqual(called, 0)
            self.assertEqual(res["summary"]["total_trials"], 0)
            self.assertFalse(ledger_path.exists())
            self.assertEqual(len(res["planned"]), 10)


class UsageChartAndCLITests(unittest.TestCase):
    def _bench_events(
        self,
        *,
        attempt_id: str,
        shape: int,
        lane: str,
        pool: str,
        outcome: str | None,
        seconds: float,
        usd: float = 0.0,
        kind: str | None = "bench",
        status: str = "passed",
        error_code: str | None = None,
    ) -> list[dict]:
        base = {
            "host": "test-host",
            "attempt_id": attempt_id,
            "packet_id": f"row_{shape:02d}.task_01",
            "shape": shape,
            "lane": lane,
            "pool": pool,
            "mode": "extract",
        }
        if kind is not None:
            base["kind"] = kind
        end_ev = {
            **base,
            "time": "2026-11-14T15:00:05Z",
            "event": "checked" if outcome in ("pass", "reasoning_failure", "scope_failure") else "finished",
            "seconds": seconds,
            "usd": usd,
            "status": status,
        }
        if outcome is not None:
            end_ev["outcome"] = outcome
        if error_code is not None:
            end_ev["error_code"] = error_code
        return [
            {**base, "time": "2026-11-14T15:00:00Z", "event": "launched"},
            end_ev,
        ]

    def test_chart_evidence_fractions_failures_and_route_diff_proposal(self) -> None:
        registry = load_lanes()
        registry["lanes"]["local.compress"] = {"pool": "local", "state": "active", "launcher": "ollama_chat", "family": "qwen", "modes": ["compress", "extract", "analyze"]}
        registry["routes"][3]["lanes"].insert(1, "local.compress")
        events: list[dict] = []
        # Row 4 route order in lanes.json is ["luna", "local.compress", ...]
        # Give luna 3/5 bench pass (measured, 5 trials) with 1 reasoning + 1 incomplete + 1 real_work pass
        for i in range(3):
            events.extend(self._bench_events(attempt_id=f"lu-{i}", shape=4, lane="luna", pool="chatgpt", outcome="pass", seconds=12.0))
        events.extend(self._bench_events(attempt_id="lu-3", shape=4, lane="luna", pool="chatgpt", outcome="reasoning_failure", seconds=14.0, status="failed", error_code="reasoning_failure"))
        events.extend(self._bench_events(attempt_id="lu-4", shape=4, lane="luna", pool="chatgpt", outcome="unverified", seconds=5.0, status="incomplete", error_code="incomplete"))
        events.extend(self._bench_events(attempt_id="lu-work-1", shape=4, lane="luna", pool="chatgpt", outcome="pass", seconds=3.0, usd=0.01, kind="work"))

        # Give local.compress 5/5 bench pass (measured) so route diff recommends promoting it ahead of luna
        for i in range(5):
            events.extend(self._bench_events(attempt_id=f"lc-{i}", shape=4, lane="local.compress", pool="local", outcome="pass", seconds=2.0, usd=0.0))

        # Give terra-medium thin evidence (2 trials) on row 4
        events.extend(self._bench_events(attempt_id="tm-0", shape=4, lane="terra-medium", pool="chatgpt", outcome="pass", seconds=4.0))
        events.extend(self._bench_events(attempt_id="tm-1", shape=4, lane="terra-medium", pool="chatgpt", outcome="scope_failure", seconds=4.0, status="scope_violation", error_code="scope_violation"))

        lanes_before = (HUB_ROOT / "lanes.json").read_text(encoding="utf-8")
        chart = build_model_usage_chart(events, registry, include_real_work=True)
        lanes_after = (HUB_ROOT / "lanes.json").read_text(encoding="utf-8")
        self.assertEqual(lanes_before, lanes_after, "build_model_usage_chart must never mutate lanes.json")

        by_key = {(r["shape"], r["lane"]): r for r in chart["rows"]}
        lu = by_key[(4, "luna")]
        self.assertEqual(lu["fraction"], "3/5")
        self.assertEqual(lu["evidence"], "measured")
        self.assertEqual(lu["median_seconds"], 12.0)
        self.assertEqual(lu["failures"]["reasoning"], 1)
        self.assertEqual(lu["failures"]["incomplete"], 1)
        self.assertEqual(lu["real_work"]["fraction"], "1/1")
        self.assertAlmostEqual(lu["real_work"]["total_usd"], 0.01)

        lc = by_key[(4, "local.compress")]
        self.assertEqual(lc["fraction"], "5/5")
        self.assertEqual(lc["evidence"], "measured")

        tm = by_key[(4, "terra-medium")]
        self.assertEqual(tm["fraction"], "1/2")
        self.assertEqual(tm["evidence"], "thin")
        self.assertEqual(tm["failures"]["scope"], 1)

        # Unmeasured lane shows "prior" and "0/0"
        row6_terra = by_key[(6, "terra-medium")]
        self.assertEqual(row6_terra["fraction"], "0/0")
        self.assertEqual(row6_terra["evidence"], "prior")

        # Route diff proposal for shape 4 puts local.compress ahead of luna
        proposals = {p["shape"]: p for p in chart["route_diff_proposals"]}
        self.assertIn(4, proposals)
        p4 = proposals[4]
        self.assertLess(p4["proposed_order"].index("local.compress"), p4["proposed_order"].index("luna"))

        md = render_model_usage_chart_markdown(chart)
        self.assertIn("Bench Result", md)
        self.assertIn("Real Work", md)
        self.assertIn("| 4 ", md)
        self.assertIn("3/5", md)
        self.assertIn("5/5", md)
        self.assertNotIn("%", md)
        self.assertIn("Proposed Route Reorders (review only; lanes.json unchanged)", md)

    def test_cli_bench_list_run_dry_run_and_chart(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            state_dir = Path(tmp) / "state"
            ledger_path = state_dir / "ledger.jsonl"

            # 1) dispatch bench list --json via real CLI invocation
            proc_list = subprocess.run(
                [sys.executable, "-B", "-m", "dispatch", "bench", "list", "--row", "4", "--json"],
                cwd=str(HUB_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_list.returncode, 0, proc_list.stderr)
            list_payload = json.loads(proc_list.stdout)
            self.assertEqual(list_payload["count"], 5)

            # 2) dispatch bench run --dry-run --json via real CLI invocation (0 spend, 0 writes)
            proc_run = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-m",
                    "dispatch",
                    "--host",
                    "hosta",
                    "bench",
                    "run",
                    "--row",
                    "4",
                    "--lanes",
                    "luna",
                    "--dry-run",
                    "--state-dir",
                    str(state_dir),
                    "--ledger",
                    str(ledger_path),
                    "--json",
                ],
                cwd=str(HUB_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_run.returncode, 0, proc_run.stderr)
            run_payload = json.loads(proc_run.stdout)
            self.assertTrue(run_payload["dry_run"])
            self.assertEqual(run_payload["summary"]["total_trials"], 0)
            self.assertFalse(ledger_path.exists())

            # 3) dispatch bench chart --format json and markdown
            state_dir.mkdir(parents=True, exist_ok=True)
            append_event(
                ledger_path,
                {
                    "time": "2026-11-14T15:00:00Z",
                    "host": os.environ.get("COMPUTERNAME", "test-host"),
                    "attempt_id": "cli-bench-1",
                    "packet_id": "row_04.task_01",
                    "event": "checked",
                    "kind": "bench",
                    "shape": 4,
                    "lane": "luna",
                    "pool": "google",
                    "outcome": "pass",
                    "seconds": 1.2,
                    "usd": 0.0,
                },
                validate=True,
            )
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli_main(
                    [
                        "--host",
                        "hosta",
                        "bench",
                        "chart",
                        "--state-dir",
                        str(state_dir),
                        "--ledger",
                        str(ledger_path),
                        "--format",
                        "markdown",
                    ]
                )
            self.assertEqual(rc, 0)
            self.assertIn("Which Model for What", buf.getvalue())
            self.assertIn("1/1", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
