"""Tests for X3 configurable roles and P7/X4 Plan mode + plan execution."""

from __future__ import annotations

import copy
import datetime as dt
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from dispatch import DEFAULT_HOSTS_DIR, DEFAULT_HUB_CONFIG_PATH, DEFAULT_LANES_PATH
from dispatch import cli as dispatch_cli
from dispatch.ledger import read_events
from dispatch.planner import (
    PlannerBudget,
    build_assignment_table,
    classify_packet,
    decompose_spec,
    execute_approved_plan,
    extract_core_plan,
    generate_spec,
    run_plan_workflow,
    validate_plan_v1,
)
from dispatch.pools import evaluate_all_pools
from dispatch.registry import validate_registry
from dispatch.roles import ROLE_NAMES, resolve_role, show_roles_status


def _load_clean_lanes() -> dict:
    res = validate_registry(
        lanes_path=DEFAULT_LANES_PATH,
        hub_config_path=DEFAULT_HUB_CONFIG_PATH,
        hosts_dir=DEFAULT_HOSTS_DIR,
        use_user_lanes=False,
    )
    assert res.ok and res.lanes_data is not None
    return res.lanes_data


def _read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _write_json(path: Path, data: object) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return path


def _now_dt() -> dt.datetime:
    return dt.datetime(2026, 11, 14, 15, 0, 0, tzinfo=dt.timezone.utc)


def _sample_spec(goal: str = "Implement widget feature with unit tests") -> dict:
    return {
        "goal": goal,
        "scope": ["src/widget.py", "tests/test_widget.py"],
        "acceptance_criteria": ["widget works", "unit tests pass"],
        "risks": ["edge case on empty input"],
        "open_questions": [],
        "gates": ["design_approved"],
    }


def _sample_plan(*, include_manual_step: bool = False) -> dict:
    packets = [
        {
            "id": "step-1",
            "title": "Add widget core module",
            "shape": 11,
            "mode": "implement",
            "depends_on": [],
            "write_scope": ["src/widget.py"],
            "read_scope": ["src/config.py"],
            "checks": ["unit"],
            "isolation": "none",
            "brief": "Create widget implementation in src/widget.py.",
        },
        {
            "id": "step-2",
            "title": "Add widget tests",
            "shape": 14,
            "mode": "implement",
            "depends_on": ["step-1"],
            "write_scope": ["tests/test_widget.py"],
            "read_scope": ["src/widget.py"],
            "checks": ["unit"],
            "isolation": "none",
            "brief": "Add unit tests in tests/test_widget.py.",
        },
        {
            "id": "step-3",
            "title": "Add independent readme note",
            "shape": 11,
            "mode": "implement",
            "depends_on": [],
            "write_scope": ["docs/widget.md"],
            "read_scope": ["README.md"],
            "checks": [],
            "isolation": "none",
            "brief": "Document widget behavior in docs/widget.md.",
        },
    ]
    if include_manual_step:
        packets.append(
            {
                "id": "step-4",
                "title": "Manual credential setup",
                "shape": 21,
                "mode": "analyze",
                "depends_on": [],
                "write_scope": [],
                "read_scope": ["docs/widget.md"],
                "checks": [],
                "isolation": "none",
                "brief": "Coordinator/user step requiring manual action.",
            }
        )
    return {
        "schema": "plan.v1",
        "summary": "Widget implementation plan",
        "packets": packets,
    }


class RolesConfigAndOverlayTests(unittest.TestCase):
    def test_shipped_registry_validates_with_roles(self) -> None:
        res = validate_registry(
            lanes_path=DEFAULT_LANES_PATH,
            hub_config_path=DEFAULT_HUB_CONFIG_PATH,
            hosts_dir=DEFAULT_HOSTS_DIR,
            use_user_lanes=False,
        )
        self.assertTrue(res.ok, res.to_dict())
        self.assertEqual(list(res.errors), [])
        roles = res.lanes_data["roles"]
        for rname in ("design", "coordinator", "spec", "planner", "reviewer", "prompt"):
            self.assertIn(rname, roles)
            self.assertGreaterEqual(len(roles[rname]), 1)

    def test_user_lanes_roles_overlay_merge_and_secret_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            user_path = tmp / "lanes.user.json"
            _write_json(
                user_path,
                {
                    "schema": "dispatch.lanes.user.v1",
                    "roles": {
                        "planner": ["sol", "opus"],
                        "usual_subagent": "terra",
                    },
                },
            )
            res = validate_registry(
                lanes_path=DEFAULT_LANES_PATH,
                hub_config_path=DEFAULT_HUB_CONFIG_PATH,
                hosts_dir=DEFAULT_HOSTS_DIR,
                user_lanes_path=user_path,
            )
            self.assertTrue(res.ok, res.to_dict())
            self.assertEqual(res.lanes_data["roles"]["planner"], ["sol", "opus"])
            self.assertEqual(res.lanes_data["roles"]["usual_subagent"], "terra")
            self.assertEqual(res.lanes_data["roles"]["design"], ["neon-high", "opus", "sol"])

            # Secret fields in lanes.user.json must be rejected cleanly.
            _write_json(
                user_path,
                {
                    "schema": "dispatch.lanes.user.v1",
                    "roles": {"planner": ["sol"]},
                    "api_key": "s" + "k-forbidden-secret",
                },
            )
            bad = validate_registry(
                lanes_path=DEFAULT_LANES_PATH,
                hub_config_path=DEFAULT_HUB_CONFIG_PATH,
                hosts_dir=DEFAULT_HOSTS_DIR,
                user_lanes_path=user_path,
            )
            self.assertFalse(bad.ok)
            self.assertTrue(any(err.code == "api_key_forbidden" for err in bad.errors), bad.to_dict())

    def test_user_lanes_rejects_empty_role_list_and_unknown_role(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            user_path = Path(td) / "lanes.user.json"
            _write_json(
                user_path,
                {
                    "schema": "dispatch.lanes.user.v1",
                    "roles": {
                        "planner": [],
                        "unknown_role": ["sol"],
                    },
                },
            )
            res = validate_registry(
                lanes_path=DEFAULT_LANES_PATH,
                hub_config_path=DEFAULT_HUB_CONFIG_PATH,
                hosts_dir=DEFAULT_HOSTS_DIR,
                user_lanes_path=user_path,
            )
            self.assertFalse(res.ok)
            codes = {e.code for e in res.errors}
            self.assertTrue(bool(codes & {"schema_error", "invalid_roles_value", "unknown_role_key"}), codes)


class ResolveRoleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.registry = _load_clean_lanes()
        self.hostb_host = _read_json(DEFAULT_HOSTS_DIR / "hostb.json")
        self.hosta_host = _read_json(DEFAULT_HOSTS_DIR / "hosta.json")

    def _healthy_pools(self) -> dict[str, dict]:
        seen = _now_dt().strftime("%Y-%m-%dT%H:%M:%SZ")
        return {
            "anthropic": {"state": "ok", "pct": 25.0, "pct_5h": 25.0, "pct_week": 25.0, "seen": seen},
            "chatgpt": {"state": "ok"},
            "google": {"state": "ok"},
            "mistral": {"state": "ok"},
            "local": {"state": "ok"},
        }

    def test_preference_order_all_roles_when_healthy(self) -> None:
        pools = evaluate_all_pools(self.registry, self._healthy_pools(), now=_now_dt())
        expected_lanes = {
            "design": "neon-high",
            "coordinator": "sonnet",
            "spec": "planner.opus",
            "planner": "planner.opus",
            "reviewer": "planner.sol",
            "prompt": "sonnet",
        }
        for role_name, expected_lane in expected_lanes.items():
            res = resolve_role(role_name, self.registry, pools, self.hostb_host, now=_now_dt())
            self.assertFalse(res["no_thinking_model_available"], role_name)
            self.assertEqual(res["lane"], expected_lane, f"{role_name}: {res}")

    def test_reviewer_cross_family_filtering(self) -> None:
        pools = evaluate_all_pools(self.registry, self._healthy_pools(), now=_now_dt())
        res_terra = resolve_role(
            "reviewer",
            self.registry,
            pools,
            self.hostb_host,
            cross_family_of="terra",
            now=_now_dt(),
        )
        # Reviewer defaults are sol, opus, neon-high: a Terra (OpenAI) worker skips sol for opus.
        self.assertEqual(res_terra["lane"], "planner.opus")
        self.assertEqual(res_terra["family"], "anthropic")

        # "astra" is an OpenAI display alias -> excludes sol -> selects opus.
        res_astra = resolve_role(
            "reviewer",
            self.registry,
            pools,
            self.hostb_host,
            cross_family_of="astra",
            now=_now_dt(),
        )
        self.assertEqual(res_astra["lane"], "planner.opus")

        # "fable" is an Anthropic display alias -> sol (OpenAI) stays eligible.
        res_fable = resolve_role(
            "reviewer",
            self.registry,
            pools,
            self.hostb_host,
            cross_family_of="fable",
            now=_now_dt(),
        )
        self.assertEqual(res_fable["lane"], "planner.sol")

    def test_anthropic_unknown_skips_opus_picks_next(self) -> None:
        raw_pools = self._healthy_pools()
        raw_pools["anthropic"] = {"state": "unknown"}
        pools = evaluate_all_pools(self.registry, raw_pools, now=_now_dt())

        for role_name in ("spec", "planner"):
            res = resolve_role(role_name, self.registry, pools, self.hostb_host, now=_now_dt())
            self.assertEqual(res["lane"], "neon-high")
            self.assertEqual(res["considered"][0]["status"], "rejected")
            self.assertEqual(res["considered"][0]["reason"], "anthropic_unknown_no_opus")

    def test_anthropic_low_pct_vs_stop_pct_behavior(self) -> None:
        seen = _now_dt().strftime("%Y-%m-%dT%H:%M:%SZ")
        raw_pools = self._healthy_pools()
        raw_pools["anthropic"] = {"state": "low", "pct": 75.0, "pct_5h": 75.0, "pct_week": 30.0, "seen": seen}
        pools = evaluate_all_pools(self.registry, raw_pools, now=_now_dt())

        # spec/planner avoid Anthropic when low_pct -> neon-high
        spec_res = resolve_role("spec", self.registry, pools, self.hostb_host, now=_now_dt())
        self.assertEqual(spec_res["lane"], "neon-high")
        # prompt skips sonnet (low_pct) -> sol -> planner.sol
        prompt_res = resolve_role("prompt", self.registry, pools, self.hostb_host, now=_now_dt())
        self.assertEqual(prompt_res["lane"], "planner.sol")
        # coordinator falls back to its own Anthropic reserve when low_pct
        coord_res = resolve_role("coordinator", self.registry, pools, self.hostb_host, now=_now_dt())
        self.assertEqual(coord_res["lane"], "sonnet")

        # stop_pct blocks BOTH opus and sonnet across all roles including coordinator!
        raw_pools["anthropic"] = {"state": "exhausted", "pct": 90.0, "pct_5h": 90.0, "pct_week": 90.0, "seen": seen}
        stop_pools = evaluate_all_pools(self.registry, raw_pools, now=_now_dt())
        coord_stop = resolve_role("coordinator", self.registry, stop_pools, self.hostb_host, now=_now_dt())
        self.assertTrue(coord_stop["no_thinking_model_available"])
        self.assertIsNone(coord_stop["chosen"])
        self.assertEqual(
            [c["reason"] for c in coord_stop["considered"]],
            ["anthropic_above_stop_pct", "anthropic_above_stop_pct"],
        )

    def test_local_ollama_chat_in_planning_emits_warning(self) -> None:
        reg = copy.deepcopy(self.registry)
        reg["lanes"]["qwen-chat"] = {
            "pool": "local",
            "launcher": "ollama_chat",
            "family": "qwen",
            "model": "qwen2.5:14b",
            "max_concurrency": 1,
            "timeout_s": 120,
            "state": "active",
            "hosts": ["hosta"],
        }
        reg["roles"]["planner"] = ["qwen-chat"]
        pools = evaluate_all_pools(reg, self._healthy_pools(), now=_now_dt())
        res = resolve_role("planner", reg, pools, self.hosta_host, now=_now_dt())
        self.assertFalse(res["no_thinking_model_available"], res)
        self.assertEqual(res["lane"], "qwen-chat")
        self.assertEqual(res["warning"], "free, not measured for planning")

    def test_user_experimental_lane_allowed_as_thinking_model(self) -> None:
        reg = copy.deepcopy(self.registry)
        reg["lanes"]["my-exp-think"] = {
            "pool": "google",
            "launcher": "openai_compat",
            "model": "exp-reasoner",
            "max_concurrency": 1,
            "timeout_s": 120,
            "state": "experimental",
            "allowed_when_experimental": [],
            "hosts": ["hostb"],
        }
        reg["roles"]["planner"] = ["my-exp-think"]
        pools = evaluate_all_pools(reg, self._healthy_pools(), now=_now_dt())
        res = resolve_role("planner", reg, pools, self.hostb_host, now=_now_dt())
        self.assertFalse(res["no_thinking_model_available"], res)
        self.assertEqual(res["lane"], "my-exp-think")

    def test_all_candidates_unusable_refuses_without_silent_substitution(self) -> None:
        raw_pools = {
            "anthropic": {"state": "exhausted", "pct": 92.0, "pct_5h": 92.0, "pct_week": 92.0},
            "chatgpt": {"state": "exhausted"},
            "google": {"state": "exhausted"},
            "mistral": {"state": "exhausted"},
            "local": {"state": "exhausted"},
        }
        pools = evaluate_all_pools(self.registry, raw_pools, now=_now_dt())
        res = resolve_role("planner", self.registry, pools, self.hostb_host, now=_now_dt())
        self.assertIsNone(res["chosen"])
        self.assertIsNone(res["lane"])
        self.assertTrue(res["no_thinking_model_available"])
        self.assertTrue(res["offer_write_steps_myself"])


class PlanValidationAndPlannerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.registry = _load_clean_lanes()
        self.hostb_host = _read_json(DEFAULT_HOSTS_DIR / "hostb.json")
        self.pools = {
            "anthropic": {
                "state": "ok",
                "pct": 15.0,
                "pct_5h": 15.0,
                "pct_week": 15.0,
                "seen": _now_dt().strftime("%Y-%m-%dT%H:%M:%SZ"),
            },
            "chatgpt": {"state": "ok"},
            "google": {"state": "ok"},
            "mistral": {"state": "ok"},
            "local": {"state": "ok"},
        }

    def test_validate_plan_v1_overlap_cycle_and_unknown_check(self) -> None:
        valid = _sample_plan()
        self.assertEqual(validate_plan_v1(valid, known_checks=["unit"]), [])

        # Concurrent overlapping write_scope without depends_on is rejected.
        overlap = copy.deepcopy(valid)
        overlap["packets"][1]["depends_on"] = []
        overlap["packets"][1]["write_scope"] = ["src/widget.py"]
        errs = validate_plan_v1(overlap, known_checks=["unit"])
        self.assertTrue(any("overlapping_concurrent_write_scope" in e for e in errs), errs)

        # Directory prefix overlap is also caught; adding depends_on fixes it.
        dir_overlap = copy.deepcopy(valid)
        dir_overlap["packets"][2]["write_scope"] = ["src/"]
        errs_dir = validate_plan_v1(dir_overlap, known_checks=["unit"])
        self.assertTrue(any("overlapping_concurrent_write_scope" in e for e in errs_dir), errs_dir)
        dir_overlap["packets"][2]["depends_on"] = ["step-1"]
        self.assertEqual(validate_plan_v1(dir_overlap, known_checks=["unit"]), [])

        # Dependency cycle rejected.
        cyclic = copy.deepcopy(valid)
        cyclic["packets"][0]["depends_on"] = ["step-2"]
        errs_cyc = validate_plan_v1(cyclic, known_checks=["unit"])
        self.assertTrue(any("dependency_cycle" in e for e in errs_cyc), errs_cyc)

        # Unknown check rejected.
        bad_chk = copy.deepcopy(valid)
        bad_chk["packets"][0]["checks"] = ["missing_check"]
        errs_chk = validate_plan_v1(bad_chk, known_checks=["unit"])
        self.assertTrue(any("unknown_check" in e for e in errs_chk), errs_chk)

    def test_decompose_repair_retry_success_and_double_failure_refusal(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            ws = tmp / "repo"
            ws.mkdir()
            ledger_path = tmp / "ledger.jsonl"

            # Case 1: Invalid JSON first, repaired on retry -> succeeds and logs ledger kind="planner".
            calls: list[str] = []

            def repair_success_fn(role_dec, prompt_text, stage):
                calls.append(f"{role_dec['lane']}:{stage}")
                if stage == "decompose":
                    return "{not valid json"
                return json.dumps(_sample_plan())

            res = decompose_spec(
                _sample_spec(),
                registry=self.registry,
                pools_state=self.pools,
                host_id=self.hostb_host,
                workspace=ws,
                ledger_path=ledger_path,
                known_checks=["unit"],
                call_fn=repair_success_fn,
                now_fn=_now_dt,
            )
            self.assertTrue(res["ok"], res)
            self.assertEqual(calls, ["planner.opus:decompose", "planner.opus:repair"])
            events = read_events(ledger_path)
            self.assertEqual(len(events), 2)
            self.assertTrue(all(ev["kind"] == "planner" for ev in events))
            self.assertEqual(events[0]["lane"], "planner.opus")

            # Case 2: Overlapping concurrent write_scope first, repaired on retry -> succeeds.
            overlap_plan = _sample_plan()
            overlap_plan["packets"][1]["depends_on"] = []
            overlap_plan["packets"][1]["write_scope"] = ["src/widget.py"]
            repair_prompts: list[str] = []

            def overlap_then_fix_fn(role_dec, prompt_text, stage):
                if stage == "decompose":
                    return json.dumps(overlap_plan)
                repair_prompts.append(prompt_text)
                return json.dumps(_sample_plan())

            res2 = decompose_spec(
                _sample_spec(),
                registry=self.registry,
                pools_state=self.pools,
                host_id=self.hostb_host,
                workspace=ws,
                known_checks=["unit"],
                call_fn=overlap_then_fix_fn,
                now_fn=_now_dt,
            )
            self.assertTrue(res2["ok"], res2)
            self.assertIn("overlapping_concurrent_write_scope", repair_prompts[0])

            # Case 3: Failure after 1 repair attempt -> refuses cleanly.
            def always_broken_fn(role_dec, prompt_text, stage):
                return json.dumps(overlap_plan)

            res3 = decompose_spec(
                _sample_spec(),
                registry=self.registry,
                pools_state=self.pools,
                host_id=self.hostb_host,
                workspace=ws,
                known_checks=["unit"],
                call_fn=always_broken_fn,
                now_fn=_now_dt,
            )
            self.assertFalse(res3["ok"])
            self.assertEqual(res3["error"], "plan_validation_failed_after_repair")
            self.assertTrue(any("overlapping_concurrent_write_scope" in e for e in res3["errors"]))

    def test_planner_budget_call_cap_and_classify(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td) / "repo"
            ws.mkdir()
            ledger_path = Path(td) / "ledger.jsonl"

            budget = PlannerBudget(max_primary_calls=2, max_replans=1, max_repairs_per_call=1)
            # 1st primary call: generate_spec
            s_res = generate_spec(
                "Build widget",
                registry=self.registry,
                pools_state=self.pools,
                host_id=self.hostb_host,
                workspace=ws,
                ledger_path=ledger_path,
                budget=budget,
                call_fn=lambda r, p, st: json.dumps(_sample_spec()),
                now_fn=_now_dt,
            )
            self.assertTrue(s_res["ok"])
            # 2nd primary call: decompose_spec
            d_res = decompose_spec(
                s_res["spec"],
                registry=self.registry,
                pools_state=self.pools,
                host_id=self.hostb_host,
                workspace=ws,
                ledger_path=ledger_path,
                known_checks=["unit"],
                budget=budget,
                call_fn=lambda r, p, st: json.dumps(_sample_plan()),
                now_fn=_now_dt,
            )
            self.assertTrue(d_res["ok"])
            # 3rd primary call exceeds cap
            extra = decompose_spec(
                s_res["spec"],
                registry=self.registry,
                pools_state=self.pools,
                host_id=self.hostb_host,
                workspace=ws,
                budget=budget,
                call_fn=lambda r, p, st: json.dumps(_sample_plan()),
                now_fn=_now_dt,
            )
            self.assertFalse(extra["ok"])
            self.assertEqual(extra["error"], "planner_call_cap_exceeded")

            # classify_packet uses planner role and logs mode="classify"
            cls_res = classify_packet(
                {"id": "pkt-auth", "title": "Implement auth helper", "mode": "implement", "workspace": str(ws)},
                "Implement auth helper",
                registry=self.registry,
                pools_state=self.pools,
                host_id=self.hostb_host,
                ledger_path=ledger_path,
                call_fn=lambda r, p, st: json.dumps(
                    {
                        "shape": 1,
                        "reason": "Single-file helper",
                    }
                ),
                now_fn=_now_dt,
            )
            self.assertTrue(cls_res["ok"])
            self.assertEqual(cls_res["shape"], 1)
            self.assertEqual(cls_res["ledger_event"]["kind"], "planner")
            self.assertEqual(cls_res["ledger_event"]["mode"], "classify")
            classify_events = [ev for ev in read_events(ledger_path) if ev.get("mode") == "classify"]
            # generate_spec (mode='classify') + classify_packet (mode='classify') = 2 events
            self.assertEqual(len(classify_events), 2)
            self.assertEqual(classify_events[0]["kind"], "planner")


class PlanWorkflowAndExecutionE2ETests(unittest.TestCase):
    def _create_project_env(self, root: Path) -> tuple[Path, Path, Path, Path]:
        ws = root / "workspace"
        ws.mkdir(parents=True)
        (ws / "src").mkdir()
        (ws / "src" / "widget.py").write_text("# widget\n", encoding="utf-8")

        state_dir = root / "state"
        checks_dir = root / "checks"
        checks_file = _write_json(
            checks_dir / "workspace.json",
            {
                "unit": {"cmd": [sys.executable, "-c", "print('ok')"]},
            },
        )
        _write_json(
            state_dir / "projects.json",
            {
                "schema": "projects.v1",
                "enforce_registered": True,
                "projects": [
                    {
                        "name": "widget-proj",
                        "path": str(ws.resolve()),
                        "checks_file": str(checks_file.resolve()),
                    }
                ],
            },
        )
        seen_now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        _write_json(
            state_dir / "pools.json",
            {
                "anthropic": {"state": "ok", "pct": 10.0, "pct_5h": 10.0, "pct_week": 10.0, "seen": seen_now},
                "chatgpt": {"state": "ok"},
                "google": {"state": "ok"},
                "mistral": {"state": "ok"},
                "local": {"state": "ok"},
            },
        )
        ledger_path = state_dir / "ledger.jsonl"
        out_path = root / "plan.out.json"
        return ws, state_dir, checks_dir, ledger_path if not out_path else out_path

    def test_full_mocked_plan_workflow_zero_worker_launches(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ws, state_dir, checks_dir, out_path = self._create_project_env(root)
            ledger_path = state_dir / "ledger.jsonl"
            no_user = _write_json(root / "no-user-lanes.json", {"schema": "dispatch.lanes.user.v1"})

            def fake_planner_call(role_dec, prompt_text, stage):
                if stage == "spec":
                    return json.dumps(_sample_spec())
                return json.dumps(_sample_plan(include_manual_step=True))

            with mock.patch("dispatch.engine.submit_packet", side_effect=AssertionError("must not launch worker")):
                bundle = run_plan_workflow(
                    prompt="Implement widget and tests",
                    project_name="widget-proj",
                    workspace=ws,
                    out_path=out_path,
                    host_override="hostb",
                    state_dir_override=state_dir,
                    ledger_override=ledger_path,
                    user_lanes_path=no_user,
                    checks_dir=checks_dir,
                    call_fn=fake_planner_call,
                    now_fn=_now_dt,
                )

            self.assertTrue(bundle["ok"], bundle)
            self.assertTrue(out_path.is_file())
            self.assertEqual(bundle["stage"], "assigned")
            rows = {r["id"]: r for r in bundle["assignments"]}
            self.assertEqual(rows["step-1"]["action"], "launch")
            self.assertIsNotNone(rows["step-1"]["chosen"])
            self.assertFalse(rows["step-1"]["yours_to_do"])
            # Shape 21 manual/coordinator step is marked yours_to_do=True and never launched.
            self.assertTrue(rows["step-4"]["yours_to_do"])
            events = read_events(ledger_path)
            self.assertEqual(len(events), 2)
            self.assertTrue(all(ev["kind"] == "planner" for ev in events))

    def test_execute_approved_plan_dependency_halting_for_exits_1_4_5(self) -> None:
        for fail_exit, expected_status in [(1, "failed_needs_review"), (4, "queued"), (5, "handed_back")]:
            with self.subTest(fail_exit=fail_exit):
                with tempfile.TemporaryDirectory() as td:
                    ws = Path(td) / "ws"
                    ws.mkdir()
                    plan = _sample_plan()
                    seen_packets: list[dict] = []

                    def mock_submit(packet, **kwargs):
                        seen_packets.append(copy.deepcopy(packet))
                        pid = packet["id"]
                        if pid == "step-1":
                            return fail_exit, {"packet_id": pid, "status": expected_status, "lane": "terra"}
                        return 0, {"packet_id": pid, "status": "passed", "lane": "terra"}

                    with mock.patch.dict(os.environ, {"WORKER_HUB_JOB": "", "DISPATCH_PACKET": ""}):
                        res = execute_approved_plan(
                            plan,
                            workspace=ws,
                            lane_pins={"step-3": "terra"},
                            submit_fn=mock_submit,
                            known_checks=["unit"],
                        )
                    self.assertFalse(res["ok"])
                    self.assertEqual(res["exit_code"], fail_exit)
                    # step-2 depends on step-1 so must NOT be submitted
                    self.assertEqual([p["id"] for p in seen_packets], ["step-1", "step-3"])
                    self.assertEqual(seen_packets[1].get("route_override"), ["terra"])
                    self.assertEqual(res["results"]["step-1"]["status"], expected_status)
                    self.assertEqual(res["results"]["step-2"]["status"], "blocked_by_dependency")
                    self.assertEqual(res["results"]["step-2"]["blocked_by"], "step-1")
                    # step-3 is independent and STILL runs and passes
                    self.assertEqual(res["results"]["step-3"]["status"], "passed")
                    self.assertEqual(res["results"]["step-3"]["exit_code"], 0)

    def test_cli_roles_plan_and_submit_plan_commands(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ws, state_dir, checks_dir, out_path = self._create_project_env(root)
            ledger_path = state_dir / "ledger.jsonl"
            no_user = _write_json(root / "no-user.json", {"schema": "dispatch.lanes.user.v1"})

            # 1) dispatch roles show --json
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = dispatch_cli.main(
                    [
                        "roles",
                        "show",
                        "--host",
                        "hostb",
                        "--state-dir",
                        str(state_dir),
                        "--ledger",
                        str(ledger_path),
                        "--user-lanes",
                        str(no_user),
                        "--json",
                    ]
                )
            self.assertEqual(rc, 0)
            roles_out = json.loads(buf.getvalue())
            self.assertEqual(roles_out["resolved"]["spec"]["lane"], "planner.opus")
            self.assertEqual(roles_out["resolved"]["reviewer"]["lane"], "planner.sol")

            # 2) dispatch roles resolve reviewer --cross-family-of terra --json
            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc2 = dispatch_cli.main(
                    [
                        "roles",
                        "resolve",
                        "reviewer",
                        "--cross-family-of",
                        "terra",
                        "--host",
                        "hostb",
                        "--state-dir",
                        str(state_dir),
                        "--ledger",
                        str(ledger_path),
                        "--user-lanes",
                        str(no_user),
                        "--json",
                    ]
                )
            self.assertEqual(rc2, 0)
            rev_out = json.loads(buf2.getvalue())
            self.assertEqual(rev_out["lane"], "planner.opus")

            # 3) dispatch plan --json --out ... (mocked LLM transport)
            plan_file = root / "cli_plan.json"

            def fake_cli_real_call(role_dec, prompt_text, **kwargs):
                if "spec.v1" in prompt_text:
                    return json.dumps(_sample_spec()), "completed", None, None, 10, 20
                return json.dumps(_sample_plan()), "completed", None, None, 10, 20

            buf3 = io.StringIO()
            with mock.patch("dispatch.planner._invoke_real_planner", side_effect=fake_cli_real_call):
                with redirect_stdout(buf3):
                    rc3 = dispatch_cli.main(
                        [
                            "plan",
                            "--prompt",
                            "Implement widget",
                            "--project",
                            "widget-proj",
                            "--workspace",
                            str(ws),
                            "--checks-dir",
                            str(checks_dir),
                            "--host",
                            "hostb",
                            "--state-dir",
                            str(state_dir),
                            "--ledger",
                            str(ledger_path),
                            "--user-lanes",
                            str(no_user),
                            "--out",
                            str(plan_file),
                            "--json",
                        ]
                    )
            self.assertEqual(rc3, 0)
            self.assertTrue(plan_file.is_file())
            cli_plan_res = json.loads(buf3.getvalue())
            self.assertTrue(cli_plan_res["ok"])
            self.assertEqual(len(cli_plan_res["assignments"]), 3)

            # 4) dispatch submit --plan ... --steps step-1,step-3 --pin step-1=terra --dry-run --json
            buf4 = io.StringIO()
            with mock.patch.dict(os.environ, {"WORKER_HUB_JOB": "", "DISPATCH_PACKET": ""}):
                with redirect_stdout(buf4):
                    rc4 = dispatch_cli.main(
                        [
                            "submit",
                            "--plan",
                            str(plan_file),
                            "--steps",
                            "step-1,step-3",
                            "--pin",
                            "step-1=terra",
                            "--dry-run",
                            "--checks-dir",
                            str(checks_dir),
                            "--host",
                            "hostb",
                            "--state-dir",
                            str(state_dir),
                            "--ledger",
                            str(ledger_path),
                            "--user-lanes",
                            str(no_user),
                            "--json",
                        ]
                    )
            self.assertEqual(rc4, 0)
            dry_res = json.loads(buf4.getvalue())
            self.assertTrue(dry_res["dry_run"])
            self.assertEqual([r["id"] for r in dry_res["assignments"]], ["step-1", "step-3"])
            self.assertEqual(dry_res["assignments"][0]["chosen"], "terra")
            self.assertTrue(dry_res["assignments"][0]["overridden"])

            # 5) dispatch submit --plan ... --steps step-1,step-3 --pin step-1=terra --json (mocked submit_packet)
            submitted_calls: list[dict] = []

            def fake_submit_packet(packet, **kwargs):
                submitted_calls.append(copy.deepcopy(packet))
                chosen_lane = (packet.get("route_override") or ["sol"])[0]
                return 0, {"packet_id": packet["id"], "status": "passed", "lane": chosen_lane}

            buf5 = io.StringIO()
            with mock.patch.dict(os.environ, {"WORKER_HUB_JOB": "", "DISPATCH_PACKET": ""}):
                with mock.patch("dispatch.planner.submit_packet", side_effect=fake_submit_packet):
                    with redirect_stdout(buf5):
                        rc5 = dispatch_cli.main(
                            [
                                "submit",
                                "--plan",
                                str(plan_file),
                                "--steps",
                                "step-1,step-3",
                                "--pin",
                                "step-1=terra",
                                "--checks-dir",
                                str(checks_dir),
                                "--host",
                                "hostb",
                                "--state-dir",
                                str(state_dir),
                                "--ledger",
                                str(ledger_path),
                                "--user-lanes",
                                str(no_user),
                                "--json",
                            ]
                        )
            self.assertEqual(rc5, 0)
            exec_res = json.loads(buf5.getvalue())
            self.assertTrue(exec_res["ok"])
            self.assertEqual(exec_res["order"], ["step-1", "step-3"])
            self.assertEqual(submitted_calls[0].get("route_override"), ["terra"])
            self.assertEqual(exec_res["results"]["step-1"]["lane"], "terra")


if __name__ == "__main__":
    unittest.main()
