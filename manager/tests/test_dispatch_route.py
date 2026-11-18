"""Table-driven tests for deterministic router, decision records, and CLI dry-run (Phase P3)."""

from __future__ import annotations

import copy
import datetime as dt
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from dispatch import DEFAULT_HOSTS_DIR, DEFAULT_HUB_CONFIG_PATH, DEFAULT_LANES_PATH, HUB_ROOT
from dispatch.pools import format_utc_iso
from dispatch.registry import load_hosts, load_lanes
from dispatch.route import (
    Decision,
    dry_run_route,
    inspect_git_workspace,
    is_pid_alive,
    load_running_jobs,
    load_workspace_checks,
    route,
)
from dispatch.schema import validate_json

FIXED_NOW = dt.datetime(2026, 11, 14, 15, 0, 0, tzinfo=dt.timezone.utc)


def make_packet(**overrides) -> dict:
    pkt = {
        "schema": "packet.v1",
        "id": "pkt-test",
        "shape": 11,
        "mode": "implement",
        "title": "Test packet",
        "brief_file": "packets\\pkt-test\\brief.md",
        "workspace": "ws\\forth64",
        "write_scope": ["agent.f"],
        "read_scope": [],
        "checks": [],
        "acceptance_cases": [],
        "route_override": None,
        "max_rung": None,
        "isolation": "none",
        "budget": {"usd": 0, "minutes": 30},
        "origin": {"kind": "coordinator", "session": "s-test"},
    }
    pkt.update(overrides)
    return pkt


def all_ok_pools() -> dict:
    now_iso = format_utc_iso(FIXED_NOW)
    return {
        "anthropic": {"state": "ok", "pct_5h": 20, "pct_week": 30, "seen": now_iso, "source": "manual_set"},
        "chatgpt": {"state": "ok", "seen": now_iso, "source": "probe_mock"},
        "google": {"state": "ok", "seen": now_iso, "source": "probe_mock"},
        "mistral": {"state": "ok", "daily_spent_usd": 0.0, "spent_date": "2026-11-14", "source": "manual_set"},
        "local": {"state": "ok", "seen": now_iso, "source": "probe_mock"},
    }


class RouteTableTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.registry = load_lanes(
            lanes_path=DEFAULT_LANES_PATH,
            hub_config_path=DEFAULT_HUB_CONFIG_PATH,
            hosts_dir=DEFAULT_HOSTS_DIR,
        )
        cls.hosts, host_errs = load_hosts(DEFAULT_HOSTS_DIR)
        assert not host_errs, host_errs
        cls.hostb = cls.hosts["hostb"]
        cls.hosta = cls.hosts["hosta"]

    def _assert_valid_decision(self, dec: Decision) -> dict:
        payload = dec.to_dict()
        self.assertEqual(validate_json(payload, "decision.v1.json"), [])
        return payload

    def test_table_all_22_shapes_default_and_host_routing(self):
        """Every skills-table shape 1..22 routes deterministically on both HostB and HostA."""
        # Unpause local.* in a cloned registry for HostA shape checks where local is first choice.
        hosta_unpaused = copy.deepcopy(self.registry)
        for lid in ("local.compress", "local.plan", "local.review"):
            hosta_unpaused["lanes"][lid]["state"] = "active"
            hosta_unpaused["lanes"][lid].pop("paused_reason", None)

        cases = [
            # (shape, mode, extra, host_key, registry_override, gates, expected_action, expected_chosen)
            (1, "analyze", {}, "hostb", None, (), "reject", None),
            (2, "analyze", {}, "hostb", None, (), "reject", None),
            (3, "compress", {}, "hostb", None, (), "launch", "luna"),
            (3, "compress", {}, "hosta", hosta_unpaused, (), "launch", "local.compress"),
            (4, "extract", {}, "hostb", None, (), "launch", "luna"),
            (5, "analyze", {}, "hostb", None, (), "launch", "terra-medium"),
            (5, "analyze", {}, "hosta", hosta_unpaused, (), "launch", "local.plan"),
            (6, "analyze", {}, "hostb", None, (), "launch", "terra-medium"),
            (7, "review", {}, "hostb", None, (), "launch", "terra-medium"),
            (7, "review", {}, "hosta", hosta_unpaused, (), "launch", "local.review"),
            (8, "review", {}, "hostb", None, (), "launch", "terra"),
            (9, "analyze", {}, "hostb", None, (), "launch", "terra-xhigh"),
            (10, "patch", {"write_scope": ["a.py"]}, "hostb", None, (), "launch", "terra"),
            (11, "implement", {"write_scope": ["a.py"]}, "hostb", None, (), "launch", "terra"),
            (12, "implement", {"write_scope": ["a.py"]}, "hostb", None, (), "launch", "sonnet"),
            (13, "analyze", {}, "hostb", None, (), "launch", "sonnet"),
            (14, "implement", {"write_scope": ["a_test.py"]}, "hostb", None, (), "launch", "terra"),
            (15, "analyze", {}, "hostb", None, (), "launch", "terra-medium"),
            (16, "implement", {"write_scope": ["word.f"]}, "hostb", None, (), "launch", "terra"),
            (17, "implement", {"write_scope": ["Form1.vb"]}, "hostb", None, (), "launch", "terra"),
            (18, "implement", {"write_scope": ["Plugin.cpp"]}, "hostb", None, (), "launch", "terra"),
            (19, "forth_define", {"acceptance_cases": ["SQ: 3 SQ -> 9"]}, "hostb", None, (), "launch", "terra"),
            (19, "forth_define", {"acceptance_cases": ["SQ: 3 SQ -> 9"]}, "hosta", None, (), "launch", "local.forth"),
            (20, "analyze", {}, "hostb", None, (), "handback_to_coordinator", None),
            (21, "analyze", {}, "hostb", None, (), "handback_to_coordinator", None),
            (22, "analyze", {}, "hostb", None, (), "handback_to_coordinator", None),
        ]

        pools = all_ok_pools()
        for shape, mode, extra, host_key, reg_ov, gates, exp_action, exp_chosen in cases:
            with self.subTest(shape=shape, mode=mode, host=host_key):
                pkt = make_packet(shape=shape, mode=mode, **extra)
                dec = route(
                    pkt,
                    reg_ov or self.registry,
                    pools,
                    [],
                    self.hosts[host_key],
                    [],
                    passed_gates=gates,
                    local_selector_results={"compress": {"action": "run"}, "plan": {"action": "run"}, "review": {"action": "run"}, "generate": {"action": "run"}},
                    now=FIXED_NOW,
                )
                self._assert_valid_decision(dec)
                self.assertEqual(dec.action, exp_action)
                self.assertEqual(dec.chosen, exp_chosen)
                self.assertEqual(dec.shape, shape)

    def test_table_every_shape_across_all_pool_states(self):
        """Exercise every shape 1..22 under ok, low, exhausted(with/without until), and unknown/stale pools."""
        now_iso = format_utc_iso(FIXED_NOW)
        future_iso = format_utc_iso(FIXED_NOW + dt.timedelta(hours=2))
        stale_iso = format_utc_iso(FIXED_NOW - dt.timedelta(minutes=120))

        pool_profiles = {
            "all_ok": all_ok_pools(),
            "all_unknown": {},
            "anthropic_low": {
                **all_ok_pools(),
                "anthropic": {"state": "ok", "pct_5h": 72, "pct_week": 20, "seen": now_iso},
            },
            "anthropic_stale": {
                **all_ok_pools(),
                "anthropic": {"state": "ok", "pct_5h": 20, "seen": stale_iso},
            },
            "all_exhausted_with_reset": {
                "anthropic": {"state": "exhausted", "until": future_iso, "source": "quota_error", "seen": now_iso},
                "chatgpt": {"state": "exhausted", "until": future_iso, "source": "quota_error", "seen": now_iso},
                "google": {"state": "exhausted", "until": future_iso, "source": "quota_error", "seen": now_iso},
                "mistral": {"state": "exhausted", "source": "daily_budget", "seen": now_iso},
                "local": {"state": "exhausted", "until": future_iso, "source": "hardware", "seen": now_iso},
            },
            "all_exhausted_no_reset": {
                "anthropic": {"state": "ok", "pct_5h": 88, "seen": now_iso},
                "chatgpt": {"state": "exhausted", "until": None, "source": "quota_error", "seen": now_iso},
                "google": {"state": "exhausted", "until": None, "source": "quota_error", "seen": now_iso},
                "mistral": {"state": "exhausted", "source": "daily_budget", "seen": now_iso},
                "local": {"state": "exhausted", "until": None, "source": "hardware", "seen": now_iso},
            },
        }

        shape_modes = {
            1: ("analyze", {}),
            2: ("analyze", {}),
            3: ("compress", {}),
            4: ("extract", {}),
            5: ("analyze", {}),
            6: ("analyze", {}),
            7: ("review", {}),
            8: ("review", {}),
            9: ("analyze", {}),
            10: ("patch", {"write_scope": ["a.py"]}),
            11: ("implement", {"write_scope": ["a.py"]}),
            12: ("implement", {"write_scope": ["a.py"]}),
            13: ("analyze", {}),
            14: ("implement", {"write_scope": ["a.py"]}),
            15: ("analyze", {}),
            16: ("implement", {"write_scope": ["a.f"]}),
            17: ("implement", {"write_scope": ["a.vb"]}),
            18: ("implement", {"write_scope": ["a.cpp"]}),
            19: ("forth_define", {"acceptance_cases": ["1 2 + -> 3"]}),
            20: ("analyze", {}),
            21: ("analyze", {}),
            22: ("analyze", {}),
        }

        for profile_name, pools in pool_profiles.items():
            for shape in range(1, 23):
                mode, extra = shape_modes[shape]
                with self.subTest(profile=profile_name, shape=shape):
                    pkt = make_packet(shape=shape, mode=mode, **extra)
                    dec = route(pkt, self.registry, pools, [], self.hostb, [], now=FIXED_NOW)
                    self._assert_valid_decision(dec)
                    if shape in (1, 2):
                        self.assertEqual(dec.action, "reject")
                    elif shape in (20, 21, 22):
                        self.assertEqual(dec.action, "handback_to_coordinator")
                    elif profile_name == "all_exhausted_with_reset":
                        self.assertEqual(dec.action, "queue")
                        self.assertEqual(dec.wake_at, future_iso)
                    elif profile_name == "all_exhausted_no_reset":
                        self.assertEqual(dec.action, "handback_to_coordinator")
                    elif profile_name == "anthropic_low" and shape in (12, 13):
                        self.assertEqual(dec.action, "handback_to_coordinator")
                        self.assertIn("pool_low", dec.reasons[0])

    def test_table_packet_validation_rejections(self):
        """Step 1 rejects invalid schema, missing shape, missing requires, missing write_scope, unknown check, non-git worktree, bad override/max_rung."""
        cases = [
            ("bad_schema", {"budget": {"usd": 0, "minutes": 0}}, {}, None, "minutes"),
            ("missing_shape", {"shape": None}, {}, None, "missing_shape"),
            ("unknown_shape_in_bad_reg", {"shape": 99}, {}, None, "maximum 22"),
            ("missing_requires_shape19", {"shape": 19, "mode": "forth_define", "acceptance_cases": []}, {}, None, "missing_required_field: acceptance_cases"),
            ("missing_requires_none", {"shape": 19, "mode": "forth_define", "acceptance_cases": None}, {}, None, "expected type array"),
            ("missing_write_scope_implement", {"shape": 11, "mode": "implement", "write_scope": []}, {}, None, "missing_write_scope"),
            ("missing_write_scope_patch", {"shape": 10, "mode": "patch", "write_scope": []}, {}, None, "missing_write_scope"),
            ("unknown_named_check", {"checks": [{"name": "missing-suite"}]}, {"known_checks": {"agent-mock-suite"}}, None, "unknown_check: missing-suite"),
            ("unknown_check_no_table", {"checks": [{"name": "any-suite"}]}, {}, None, "unknown_check: any-suite"),
            ("worktree_requires_git", {"isolation": "worktree"}, {"is_git_repo": False}, None, "worktree_requires_git"),
            ("unknown_route_override", {"route_override": "no-such-lane"}, {}, None, "unknown_lane_in_route_override"),
            ("unknown_max_rung", {"max_rung": "no-such-lane"}, {}, None, "unknown_max_rung"),
        ]
        pools = all_ok_pools()
        for name, pkt_ov, kw, reg_ov, expected_substr in cases:
            with self.subTest(case=name):
                pkt = make_packet(**pkt_ov)
                dec = route(pkt, reg_ov or self.registry, pools, [], self.hostb, [], now=FIXED_NOW, **kw)
                self._assert_valid_decision(dec)
                self.assertEqual(dec.action, "reject")
                self.assertIsNone(dec.chosen)
                self.assertTrue(any(expected_substr in r for r in dec.reasons), msg=dec.reasons)

        # Also test unknown_shape directly when schema passes but registry lacks the shape.
        reg_missing = copy.deepcopy(self.registry)
        reg_missing["routes"] = [r for r in reg_missing["routes"] if r["shape"] != 11]
        dec_missing = route(make_packet(shape=11), reg_missing, pools, [], self.hostb, [], now=FIXED_NOW)
        self.assertEqual(dec_missing.action, "reject")
        self.assertIn("unknown_shape: 11", dec_missing.reasons)

        # Valid named check passes
        dec_ok = route(
            make_packet(checks=[{"name": "agent-mock-suite"}]),
            self.registry,
            pools,
            [],
            self.hostb,
            [],
            known_checks={"agent-mock-suite": {"argv": ["echo"]}},
            now=FIXED_NOW,
        )
        self.assertEqual(dec_ok.action, "launch")

    def test_table_gates_experimental_paused_retired_and_family_exclusion(self):
        """Gates, lane states (paused, retired, experimental), and family exclusion work deterministically."""
        reg = copy.deepcopy(self.registry)
        reg["lanes"]["terra"]["state"] = "retired"
        reg["lanes"]["hydrogen-high"]["gate"] = "lane_gate:H1"

        pools = all_ok_pools()
        # 1. Retired terra, gated hydrogen-high (unpassed), experimental mistral without mode
        dec1 = route(
            make_packet(shape=6, mode="analyze", budget={"usd": 1.0, "minutes": 30}),
            self.registry,
            {**pools, "chatgpt": {"state": "exhausted", "source": "quota_error"}, "google": {"state": "exhausted", "source": "quota_error"}},
            [],
            self.hosta,
            [],
            now=FIXED_NOW,
        )
        self._assert_valid_decision(dec1)
        self.assertEqual(dec1.action, "handback_to_coordinator")
        by_lane = {c.lane: c for c in dec1.considered}
        self.assertEqual(by_lane["mistral.analyze"].gate, "bakeoff:M10")
        self.assertIn("gate_not_passed: bakeoff:M10", by_lane["mistral.analyze"].reason or "")

        # 2. Gate passed for mistral.analyze on HostA with usd budget -> launches mistral.analyze
        dec2 = route(
            make_packet(shape=6, mode="analyze", budget={"usd": 0.50, "minutes": 30}),
            self.registry,
            {**pools, "chatgpt": {"state": "exhausted", "source": "quota_error"}, "google": {"state": "exhausted", "source": "quota_error"}},
            [],
            self.hosta,
            [],
            passed_gates={"bakeoff:M10"},
            now=FIXED_NOW,
        )
        self.assertEqual(dec2.action, "launch")
        self.assertEqual(dec2.chosen, "mistral.analyze")

        # 3. Experimental lane disallowed mode via route_override (mistral.analyze only allows analyze, not review)
        dec3 = route(
            make_packet(shape=8, mode="review", route_override="mistral.analyze", budget={"usd": 1.0, "minutes": 30}),
            copy.deepcopy(self.registry) | {"lanes": {**self.registry["lanes"], "mistral.analyze": {**self.registry["lanes"]["mistral.analyze"], "modes": ["analyze", "review"]}}},
            pools,
            [],
            self.hosta,
            [],
            now=FIXED_NOW,
        )
        self.assertEqual(dec3.action, "handback_to_coordinator")
        self.assertIn("experimental_mode_disallowed: review", dec3.reasons[0])

        # 4. Retired lane & lane-level gate
        dec4 = route(
            make_packet(shape=11, mode="implement", write_scope=["a.py"]),
            reg,
            pools,
            [],
            self.hostb,
            [],
            now=FIXED_NOW,
        )
        self.assertEqual(dec4.action, "launch")
        self.assertEqual(dec4.chosen, "sonnet")
        self.assertEqual(dec4.considered[0].reason, "retired")
        self.assertEqual(dec4.considered[1].reason, "gate_not_passed: lane_gate:H1")

        # 5. Exclude implementer family (openai) for shape-8 review -> chooses hydrogen-high (google)
        dec5 = route(
            make_packet(shape=8, mode="review"),
            self.registry,
            pools,
            [],
            self.hostb,
            [],
            exclude_families={"openai"},
            now=FIXED_NOW,
        )
        self.assertEqual(dec5.action, "launch")
        self.assertEqual(dec5.chosen, "hydrogen-high")
        self.assertEqual(dec5.considered[0].reason, "excluded_family: openai")

    def test_table_budget_and_local_selector(self):
        """Dollar budget (budget.usd=0, per_call_usd_cap, daily_budget) and LocalScout selector states."""
        pools = all_ok_pools()

        # budget.usd = 0 rejects mistral.extract even with gate passed
        dec_zero = route(
            make_packet(shape=4, mode="extract", route_override="mistral.extract", budget={"usd": 0, "minutes": 15}),
            self.registry,
            pools,
            [],
            self.hosta,
            [],
            passed_gates={"bakeoff:M10"},
            now=FIXED_NOW,
        )
        self.assertEqual(dec_zero.action, "handback_to_coordinator")
        self.assertIn("budget.usd=0", dec_zero.reasons[0])

        # packet budget.usd = 0.05 < mistral.analyze cap 0.10
        dec_small = route(
            make_packet(shape=6, mode="analyze", route_override="mistral.analyze", budget={"usd": 0.05, "minutes": 15}),
            self.registry,
            pools,
            [],
            self.hosta,
            [],
            passed_gates={"bakeoff:M10"},
            now=FIXED_NOW,
        )
        self.assertEqual(dec_small.action, "handback_to_coordinator")
        self.assertIn("lane cap $0.10 > packet budget.usd $0.05", dec_small.reasons[0])

        # mistral daily spend 1.95 + 0.10 > 2.00 -> daily budget exceeded
        near_cap_pools = {
            **pools,
            "mistral": {"state": "ok", "daily_spent_usd": 1.95, "spent_date": "2026-11-14", "source": "manual_set"},
        }
        dec_daily = route(
            make_packet(shape=6, mode="analyze", route_override="mistral.analyze", budget={"usd": 0.50, "minutes": 15}),
            self.registry,
            near_cap_pools,
            [],
            self.hosta,
            [],
            passed_gates={"bakeoff:M10"},
            now=FIXED_NOW,
        )
        self.assertEqual(dec_daily.action, "handback_to_coordinator")
        self.assertIn("mistral daily budget exceeded", dec_daily.reasons[0])

        # Local selector refuses ("none" with hints) -> escalates shape 19 on HostA to terra
        dec_sel_refuse = route(
            make_packet(shape=19, mode="forth_define", acceptance_cases=["SQ: 2 SQ -> 4"]),
            self.registry,
            pools,
            [],
            self.hosta,
            [],
            local_selector_results={"generate": {"action": "none", "hints": ["GPU reserved by benchmark"]}},
            now=FIXED_NOW,
        )
        self.assertEqual(dec_sel_refuse.action, "launch")
        self.assertEqual(dec_sel_refuse.chosen, "terra")
        self.assertIn("GPU reserved by benchmark", dec_sel_refuse.considered[0].reason or "")

        # Local selector empty dict -> unavailable -> escalates to terra
        dec_sel_empty = route(
            make_packet(shape=19, mode="forth_define", acceptance_cases=["SQ: 2 SQ -> 4"]),
            self.registry,
            pools,
            [],
            self.hosta,
            [],
            local_selector_results={},
            now=FIXED_NOW,
        )
        self.assertEqual(dec_sel_empty.action, "launch")
        self.assertEqual(dec_sel_empty.chosen, "terra")
        self.assertIn("action=unavailable", dec_sel_empty.considered[0].reason or "")

    def test_table_concurrency_overlap_and_direct_hub_jobs(self):
        """Concurrency (lane & pool), file/glob/dir overlap, direct hub jobs, read-only & worktree exemption."""
        pools = all_ok_pools()

        # 1. Lane concurrency full on terra (2/2) -> chooses hydrogen-high
        running_2_terra = [
            {"id": "j1", "lane": "terra", "workspace": "ws\\other-a", "write_scope": ["x.py"]},
            {"id": "j2", "lane": "terra", "workspace": "ws\\other-a", "write_scope": ["y.py"]},
        ]
        dec_conc = route(
            make_packet(shape=11, mode="implement", write_scope=["agent.f"]),
            self.registry,
            pools,
            running_2_terra,
            self.hostb,
            [],
            now=FIXED_NOW,
        )
        self.assertEqual(dec_conc.action, "launch")
        self.assertEqual(dec_conc.chosen, "hydrogen-high")
        self.assertIn("lane_concurrency_full", dec_conc.considered[0].reason or "")

        # 2. Pool concurrency full on anthropic when unknown (effective_max_concurrency=1)
        # Another job in the same pool (e.g. planner.opus) fills pool concurrency even when sonnet lane_running=0
        unknown_anth = {**pools, "anthropic": {}}
        running_1_opus = [{"id": "j-p1", "lane": "planner.opus", "pool": "anthropic", "workspace": "ws\\other-a", "write_scope": []}]
        dec_pool_conc = route(
            make_packet(shape=12, mode="implement", write_scope=["agent.f"]),
            self.registry,
            unknown_anth,
            running_1_opus,
            self.hostb,
            [],
            now=FIXED_NOW,
        )
        self.assertEqual(dec_pool_conc.action, "wait")
        self.assertIn("pool_concurrency_full", dec_pool_conc.reasons[0])

        # 3. Direct hub job in same workspace conflicts with edit packet on ALL lanes -> wait!
        direct_hub = [{"id": "hub-1", "lane": "luna", "workspace": "ws/forth64/", "write_scope": None, "direct_hub": True}]
        dec_direct = route(
            make_packet(shape=11, mode="implement", write_scope=["agent.f"]),
            self.registry,
            pools,
            direct_hub,
            self.hostb,
            [],
            now=FIXED_NOW,
        )
        self.assertEqual(dec_direct.action, "wait")
        self.assertIn("direct hub job hub-1", dec_direct.reasons[0])

        # 4. Direct hub job does NOT conflict with read-only packet or worktree packet
        dec_ro = route(
            make_packet(shape=8, mode="review"),
            self.registry,
            pools,
            direct_hub,
            self.hostb,
            [],
            now=FIXED_NOW,
        )
        self.assertEqual(dec_ro.action, "launch")
        self.assertEqual(dec_ro.chosen, "terra")

        dec_wt = route(
            make_packet(shape=11, mode="implement", write_scope=["agent.f"], isolation="worktree"),
            self.registry,
            pools,
            direct_hub,
            self.hostb,
            [],
            now=FIXED_NOW,
        )
        self.assertEqual(dec_wt.action, "launch")
        self.assertEqual(dec_wt.chosen, "terra")

        # 5. Glob & directory overlap table
        overlap_cases = [
            (["src/a.py"], ["src/a.py"], True),
            (["./src\\a.py"], ["src/b.py"], False),
            (["src"], ["src/sub/a.py"], True),
            (["src/sub/a.py"], ["src"], True),
            (["src/**/*.py"], ["src/sub/a.py"], True),
            (["src/*.py"], ["src/sub/a.py"], False),
            (["src/*.py"], ["src/test_*.py"], True),
            (["src/*.py"], ["src/*.md"], False),
            (["src/*.py"], ["tests/*.py"], False),
            (["src/?.py"], ["src/a.py"], True),
            (["src/[ab].py"], ["src/b.py"], True),
            (["src/[ab.py"], ["src/x.py"], False),
            (["src/**"], ["src/a/b.txt"], True),
        ]
        for pkt_scope, job_scope, should_overlap in overlap_cases:
            with self.subTest(pkt_scope=pkt_scope, job_scope=job_scope):
                running = [{"id": "d1", "lane": "terra", "workspace": "ws\\forth64", "write_scope": job_scope}]
                dec_ov = route(
                    make_packet(shape=11, mode="implement", route_override="terra", write_scope=pkt_scope),
                    self.registry,
                    pools,
                    running,
                    self.hostb,
                    [],
                    now=FIXED_NOW,
                )
                self.assertEqual(dec_ov.action, "wait" if should_overlap else "launch")

        # 6. Running job edge cases: worktree job, read-only job, missing workspace, empty forth_define scope, unknown lane pool
        non_conflicting_jobs = [
            {"id": "wt1", "lane": "luna", "workspace": "ws\\forth64", "write_scope": ["agent.f"], "isolation": "worktree"},
            {"id": "ro1", "lane": "luna", "workspace": "ws\\forth64", "mode": "review", "write_scope": ["agent.f"]},
            {"id": "nows", "lane": "luna", "workspace": "", "write_scope": ["agent.f"]},
            {"id": "other_ws", "lane": "luna", "workspace": "ws\\other-b", "write_scope": ["agent.f"]},
            {"id": "old_lane", "lane": "flash-high", "pool": "google", "workspace": "ws\\other-b", "write_scope": []},
            {"id": "ghost_lane", "lane": "removed-lane", "workspace": "ws\\other-b", "write_scope": []},
        ]
        dec_nc = route(
            make_packet(shape=11, mode="implement", route_override="terra", write_scope=["agent.f"]),
            self.registry,
            pools,
            non_conflicting_jobs,
            self.hostb,
            [],
            now=FIXED_NOW,
        )
        self.assertEqual(dec_nc.action, "launch")

        # forth_define with no write_scope skips file overlap against direct hub job
        dec_fd = route(
            make_packet(shape=19, mode="forth_define", acceptance_cases=["1 1 + -> 2"], write_scope=[]),
            self.registry,
            pools,
            direct_hub,
            self.hostb,
            [],
            now=FIXED_NOW,
        )
        self.assertEqual(dec_fd.action, "launch")
        self.assertEqual(dec_fd.chosen, "terra")

    def test_dirty_tree_and_worktree_and_max_rung(self):
        """Dirty tree rejects needs_clean_tree lanes unless isolation=worktree; max_rung cuts tail."""
        reg = copy.deepcopy(self.registry)
        reg["lanes"]["terra"]["needs_clean_tree"] = True
        pools = all_ok_pools()

        # Dirty tree without worktree skips terra -> chooses hydrogen-high
        dec_dirty = route(
            make_packet(shape=11, mode="implement", write_scope=["a.py"], isolation="none"),
            reg,
            pools,
            [],
            self.hostb,
            [],
            workspace_dirty=True,
            now=FIXED_NOW,
        )
        self.assertEqual(dec_dirty.action, "launch")
        self.assertEqual(dec_dirty.chosen, "hydrogen-high")
        self.assertIn("dirty_tree", dec_dirty.considered[0].reason or "")

        # Dirty tree WITH worktree uses terra
        dec_wt = route(
            make_packet(shape=11, mode="implement", write_scope=["a.py"], isolation="worktree"),
            reg,
            pools,
            [],
            self.hostb,
            [],
            workspace_dirty=True,
            is_git_repo=True,
            now=FIXED_NOW,
        )
        self.assertEqual(dec_wt.action, "launch")
        self.assertEqual(dec_wt.chosen, "terra")

        # max_rung cuts hydrogen-high and sonnet on shape 11; when terra fails in history, hands back
        dec_max = route(
            make_packet(shape=11, mode="implement", write_scope=["a.py"], max_rung="terra"),
            self.registry,
            pools,
            [],
            self.hostb,
            [{"lane": "terra", "outcome": "reasoning_failure"}],
            now=FIXED_NOW,
        )
        self.assertEqual(dec_max.action, "handback_to_coordinator")
        statuses = {c.lane: c.status for c in dec_max.considered}
        self.assertEqual(statuses["terra"], "skipped")
        self.assertEqual(statuses["hydrogen-high"], "skipped")
        self.assertEqual(statuses["sonnet"], "skipped")

        # max_rung not in this route (e.g. terra-xhigh on shape 11, from spec 5.1 example) cuts nothing
        dec_max_absent = route(
            make_packet(shape=11, mode="implement", write_scope=["a.py"], max_rung="terra-xhigh"),
            self.registry,
            pools,
            [],
            self.hostb,
            [],
            now=FIXED_NOW,
        )
        self.assertEqual(dec_max_absent.action, "launch")
        self.assertEqual(dec_max_absent.chosen, "terra")

    def test_table_history_escalation_and_scope_violation(self):
        """History drops failed lane X and everything before X; scope failure or dirty mid-job failure hands back."""
        pools = all_ok_pools()

        # 1. reasoning_failure on hydrogen-high in shape 11 drops BOTH terra and hydrogen-high -> chooses sonnet
        dec1 = route(
            make_packet(shape=11, mode="implement", write_scope=["a.py"]),
            self.registry,
            pools,
            [],
            self.hostb,
            [{"lane": "hydrogen-high", "outcome": "reasoning_failure"}],
            now=FIXED_NOW,
        )
        self.assertEqual(dec1.action, "launch")
        self.assertEqual(dec1.chosen, "sonnet")
        self.assertEqual(dec1.considered[0].lane, "terra")
        self.assertIn("history_escalated_past: hydrogen-high", dec1.considered[0].reason or "")
        self.assertEqual(dec1.considered[1].lane, "hydrogen-high")
        self.assertEqual(dec1.considered[1].reason, "history_failed")

        # 2. self_verifying lane (local.forth) not-accepted on HostA escalates to terra
        dec2 = route(
            make_packet(shape=19, mode="forth_define", acceptance_cases=["SQ: 3 SQ -> 9"]),
            self.registry,
            pools,
            [],
            self.hosta,
            [{"lane": "local.forth", "accepted": False, "status": "not_accepted"}],
            now=FIXED_NOW,
        )
        self.assertEqual(dec2.action, "launch")
        self.assertEqual(dec2.chosen, "terra")

        # 3. same_submit quota/infra with untouched workspace escalates to next lane
        dec3 = route(
            make_packet(shape=11, mode="implement", write_scope=["a.py"]),
            self.registry,
            pools,
            [],
            self.hostb,
            [{"lane": "terra", "outcome": "quota", "same_submit": True, "workspace_untouched": True}],
            now=FIXED_NOW,
        )
        self.assertEqual(dec3.action, "launch")
        self.assertEqual(dec3.chosen, "hydrogen-high")

        # 4. same_submit quota/infra with changed files -> handback_to_coordinator
        dec4 = route(
            make_packet(shape=11, mode="implement", write_scope=["a.py"]),
            self.registry,
            pools,
            [],
            self.hostb,
            [{"lane": "terra", "outcome": "quota", "same_submit": True, "changed_files": ["agent.f"]}],
            now=FIXED_NOW,
        )
        self.assertEqual(dec4.action, "handback_to_coordinator")
        self.assertIn("workspace_changed_on_failed_attempt", dec4.reasons[0])

        # 5. Prior-submit quota (same_submit=False) does NOT skip terra if chatgpt pool is ok again
        dec5 = route(
            make_packet(shape=11, mode="implement", write_scope=["a.py"]),
            self.registry,
            pools,
            [],
            self.hostb,
            [{"lane": "terra", "outcome": "quota", "same_submit": False}],
            now=FIXED_NOW,
        )
        self.assertEqual(dec5.action, "launch")
        self.assertEqual(dec5.chosen, "terra")

        # 6. scope_failure outcome or scope_violation error_code anywhere -> handback_to_coordinator
        for hist in (
            [{"lane": "terra", "outcome": "scope_failure"}],
            [{"lane": "terra", "error_code": "scope_violation"}],
        ):
            dec6 = route(
                make_packet(shape=11, mode="implement", write_scope=["a.py"]),
                self.registry,
                pools,
                [],
                self.hostb,
                hist,
                now=FIXED_NOW,
            )
            self.assertEqual(dec6.action, "handback_to_coordinator")
            self.assertIn("scope_failure_in_history", dec6.reasons[0])

        # 7. History lane not in candidate list does not drop candidates
        dec7 = route(
            make_packet(shape=11, mode="implement", write_scope=["a.py"]),
            self.registry,
            pools,
            [],
            self.hostb,
            [{"lane": "luna", "outcome": "reasoning_failure"}],
            now=FIXED_NOW,
        )
        self.assertEqual(dec7.action, "launch")
        self.assertEqual(dec7.chosen, "terra")

    def test_wait_vs_queue_vs_handback_and_pool_transitions(self):
        """Wait vs queue (earliest reset) vs handback, expired reset -> unknown/probe, wave >= 5, pseudo override."""
        t1 = format_utc_iso(FIXED_NOW + dt.timedelta(minutes=30))
        t2 = format_utc_iso(FIXED_NOW + dt.timedelta(hours=3))
        expired = format_utc_iso(FIXED_NOW - dt.timedelta(minutes=5))

        # 1. Queue picks earliest wake_at across multiple exhausted pools (even when route ends in coordinator!)
        pools_q = {
            **all_ok_pools(),
            "chatgpt": {"state": "exhausted", "until": t2, "source": "quota_error"},
            "google": {"state": "exhausted", "until": t1, "source": "quota_error"},
        }
        dec_q = route(make_packet(shape=6, mode="analyze"), self.registry, pools_q, [], self.hostb, [], now=FIXED_NOW)
        self._assert_valid_decision(dec_q)
        self.assertEqual(dec_q.action, "queue")
        self.assertEqual(dec_q.wake_at, t1)

        # 2. Shape 9 (terra-xhigh -> coordinator) waits when terra-xhigh is concurrency-full
        running_2_tx = [
            {"id": "tx1", "lane": "terra-xhigh", "workspace": "ws\\other-a", "write_scope": ["a.py"]},
            {"id": "tx2", "lane": "terra-xhigh", "workspace": "ws\\other-a", "write_scope": ["b.py"]},
        ]
        dec_w9 = route(
            make_packet(shape=9, mode="analyze"),
            self.registry,
            all_ok_pools(),
            running_2_tx,
            self.hostb,
            [],
            now=FIXED_NOW,
        )
        self.assertEqual(dec_w9.action, "wait")

        # 3. Pre-evaluated pool dict with expired 'until' transitions to unknown + needs_probe
        pre_eval_expired = {
            **all_ok_pools(),
            "chatgpt": {
                "pool": "chatgpt",
                "kind": "window",
                "state": "exhausted",
                "until": expired,
                "source": "quota_error",
                "seen": expired,
                "needs_probe": False,
                "effective_max_concurrency": None,
            },
            "google": {
                "pool": "google",
                "kind": "credits",
                "state": "unknown",
                "until": None,
                "source": None,
                "seen": None,
                "needs_probe": True,
                "effective_max_concurrency": 1,
            },
        }
        dec_exp = route(
            make_packet(shape=6, mode="analyze"),
            self.registry,
            pre_eval_expired,
            [],
            self.hostb,
            [],
            now=FIXED_NOW,
        )
        self.assertEqual(dec_exp.action, "handback_to_coordinator")
        self.assertEqual(dec_exp.pools["chatgpt"]["state"], "unknown")
        self.assertIn("pool_needs_probe", dec_exp.reasons[0])

        # 4. Pre-evaluated pool dict with active (unexpired) 'until' stays queued
        pre_eval_active = {
            **all_ok_pools(),
            "chatgpt": {
                "pool": "chatgpt",
                "kind": "window",
                "state": "exhausted",
                "until": t1,
                "source": "quota_error",
                "seen": format_utc_iso(FIXED_NOW),
                "needs_probe": False,
                "effective_max_concurrency": None,
            },
            "google": {
                "pool": "google",
                "kind": "credits",
                "state": "exhausted",
                "until": t2,
                "source": "quota_error",
                "seen": format_utc_iso(FIXED_NOW),
                "needs_probe": False,
                "effective_max_concurrency": 1,
            },
        }
        dec_act = route(
            make_packet(shape=6, mode="analyze"),
            self.registry,
            pre_eval_active,
            [],
            self.hostb,
            [],
            now=FIXED_NOW,
        )
        self.assertEqual(dec_act.action, "queue")
        self.assertEqual(dec_act.wake_at, t1)

        # 5. Wave >= 5 requires probing unknown chatgpt pool
        dec_wave = route(
            make_packet(shape=5, mode="analyze"),
            self.registry,
            {},
            [],
            self.hostb,
            [],
            wave_size=5,
            now=FIXED_NOW,
        )
        self.assertEqual(dec_wave.action, "handback_to_coordinator")
        self.assertIn("wave of 5 jobs", dec_wave.reasons[1])

        # 6. route_override to deterministic or mode-mismatched lane
        dec_det_ov = route(
            make_packet(shape=None, mode="analyze", route_override=["deterministic"]),
            self.registry,
            all_ok_pools(),
            [],
            self.hostb,
            [],
            now=FIXED_NOW,
        )
        self.assertEqual(dec_det_ov.action, "reject")
        self.assertTrue(dec_det_ov.overridden)

        dec_mode_skip = route(
            make_packet(shape=5, mode="plan"),
            self.registry,
            all_ok_pools(),
            [],
            self.hostb,
            [],
            now=FIXED_NOW,
        )
        self.assertEqual(dec_mode_skip.action, "handback_to_coordinator")
        by_lane_skip = {c.lane: c for c in dec_mode_skip.considered}
        self.assertEqual(by_lane_skip["terra-medium"].status, "skipped")
        self.assertIn("mode_unsupported", by_lane_skip["terra-medium"].reason or "")

        # 7. route_override filtering out all entries by mode leaves empty candidates & skipped_reasons
        dec_all_skipped = route(
            make_packet(shape=11, mode="implement", write_scope=["a.py"], route_override=["local.review"]),
            self.registry,
            all_ok_pools(),
            [],
            self.hostb,
            [],
            now=FIXED_NOW,
        )
        self.assertEqual(dec_all_skipped.action, "handback_to_coordinator")
        self.assertIn("mode_unsupported: implement", dec_all_skipped.reasons[0])


class RouteShellAndCliTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.registry = load_lanes(
            lanes_path=DEFAULT_LANES_PATH,
            hub_config_path=DEFAULT_HUB_CONFIG_PATH,
            hosts_dir=DEFAULT_HOSTS_DIR,
        )
        cls.hosts, host_errs = load_hosts(DEFAULT_HOSTS_DIR)
        assert not host_errs, host_errs
        cls.hostb = cls.hosts["hostb"]
        cls.hosta = cls.hosts["hosta"]

    def _run_cli(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-B", "-m", "dispatch", "--host", "hostb", *args],
            cwd=str(HUB_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )

    def test_is_pid_alive_windows_and_mocked_posix(self):
        self.assertFalse(is_pid_alive(0))
        self.assertFalse(is_pid_alive(-5))
        self.assertTrue(is_pid_alive(os.getpid()))
        self.assertFalse(is_pid_alive(99999999))

        # Cover Windows ACCESS_DENIED and GetExitCodeProcess failure branches
        class FakeK32:
            def OpenProcess(self, *_args):
                return 0

            def GetLastError(self):
                return 5

        with patch("ctypes.windll", create=True) as mock_windll:
            mock_windll.kernel32 = FakeK32()
            self.assertTrue(is_pid_alive(1234))

        class FakeK32BadExit:
            def OpenProcess(self, *_args):
                return 1

            def GetExitCodeProcess(self, *_args):
                return 0

            def CloseHandle(self, _h):
                return 1

        with patch("ctypes.windll", create=True) as mock_windll:
            mock_windll.kernel32 = FakeK32BadExit()
            self.assertFalse(is_pid_alive(1234))

        # Cover POSIX os.kill branches cleanly on Windows
        with patch("dispatch.route.os.name", "posix"):
            with patch("dispatch.route.os.kill", return_value=None):
                self.assertTrue(is_pid_alive(42))
            with patch("dispatch.route.os.kill", side_effect=ProcessLookupError):
                self.assertFalse(is_pid_alive(42))
            with patch("dispatch.route.os.kill", side_effect=PermissionError):
                self.assertTrue(is_pid_alive(42))

    def test_load_running_jobs_checks_and_git_workspace(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / ".dispatch"
            running_dir = state_dir / "running"
            running_dir.mkdir(parents=True)
            hub_jobs = root / "hub_jobs"
            hub_jobs.mkdir()

            # Valid dispatcher reservation (current PID alive), corrupt file, non-dict, dead PID
            (running_dir / "a_live.json").write_text(
                json.dumps({"dispatch_id": "pkt-1", "lane": "terra", "workspace": str(root), "write_scope": ["a.py"], "runner_pid": os.getpid()}),
                encoding="utf-8",
            )
            (running_dir / "b_dead.json").write_text(
                json.dumps({"dispatch_id": "pkt-dead", "lane": "terra", "runner_pid": 99999999}),
                encoding="utf-8",
            )
            (running_dir / "c_bad.json").write_text("{bad", encoding="utf-8")
            (running_dir / "d_list.json").write_text("[]", encoding="utf-8")

            # Hub jobs: 1 direct live, 1 already tracked via dispatch_id, 1 completed, 1 dead pid, 1 corrupt
            for jid, payload in (
                ("hub-live", {"id": "hub-live", "status": "running", "lane": "luna", "workspace": str(root), "runner_pid": os.getpid()}),
                ("hub-dup", {"id": "hub-dup", "dispatch_id": "pkt-1", "status": "running", "lane": "terra", "workspace": str(root), "runner_pid": os.getpid()}),
                ("hub-done", {"id": "hub-done", "status": "completed", "lane": "luna", "workspace": str(root), "runner_pid": os.getpid()}),
                ("hub-dead", {"id": "hub-dead", "status": "running", "lane": "luna", "workspace": str(root), "runner_pid": 99999999}),
            ):
                d = hub_jobs / jid
                d.mkdir()
                (d / "job.json").write_text(json.dumps(payload), encoding="utf-8")
            (hub_jobs / "hub-bad").mkdir()
            (hub_jobs / "hub-bad" / "job.json").write_text("{", encoding="utf-8")

            jobs = load_running_jobs(state_dir, hub_jobs_dir=hub_jobs)
            self.assertEqual(len(jobs), 2)
            self.assertEqual(jobs[0]["dispatch_id"], "pkt-1")
            self.assertTrue(jobs[1]["direct_hub"])
            self.assertEqual(jobs[1]["id"], "hub-live")

            # Checks loader: missing dir -> {}, valid file -> dict, non-dict / corrupt -> {}
            checks_dir = root / "checks"
            self.assertEqual(load_workspace_checks(root, checks_dir), {})
            checks_dir.mkdir()
            ws = root / "myrepo"
            ws.mkdir()
            self.assertEqual(load_workspace_checks(ws, checks_dir), {})
            (checks_dir / "myrepo.json").write_text("{bad", encoding="utf-8")
            self.assertEqual(load_workspace_checks(ws, checks_dir), {})
            (checks_dir / "myrepo.json").write_text(json.dumps({"unit": {"argv": ["echo"], "timeout_s": 5}}), encoding="utf-8")
            self.assertIn("unit", load_workspace_checks(ws, checks_dir))

            # Git workspace inspection: missing dir, non-git dir, clean git repo, dirty git repo, error paths
            self.assertEqual(inspect_git_workspace(root / "missing"), (None, False))
            self.assertEqual(inspect_git_workspace(ws), (False, False))
            subprocess.run(["git", "init"], cwd=ws, capture_output=True, check=True)
            subprocess.run(["git", "config", "user.email", "t" + "@" + "example.invalid"], cwd=ws, capture_output=True, check=True)
            subprocess.run(["git", "config", "user.name", "Tester"], cwd=ws, capture_output=True, check=True)
            (ws / "f.txt").write_text("hi\n", encoding="utf-8")
            subprocess.run(["git", "add", "f.txt"], cwd=ws, capture_output=True, check=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=ws, capture_output=True, check=True)
            self.assertEqual(inspect_git_workspace(ws), (True, False))
            (ws / "f.txt").write_text("dirty\n", encoding="utf-8")
            self.assertEqual(inspect_git_workspace(ws), (True, True))

            with patch("dispatch.route.subprocess.run", side_effect=OSError("no git")):
                self.assertEqual(inspect_git_workspace(ws), (None, False))

            fake_ok = subprocess.CompletedProcess(["git"], 0, stdout="true\n", stderr="")
            fake_bad = subprocess.CompletedProcess(["git"], 1, stdout="", stderr="err")
            with patch("dispatch.route.subprocess.run", side_effect=[fake_ok, fake_bad]):
                self.assertEqual(inspect_git_workspace(ws), (True, False))

            # dry_run_route with dirty_override and empty workspace
            dec_empty_ws = dry_run_route(
                make_packet(shape=1, mode="analyze", workspace=""),
                host_override="hosta",
                state_dir_override=state_dir,
                hub_jobs_dir=hub_jobs,
                checks_dir=checks_dir,
            )
            self.assertEqual(dec_empty_ws.action, "reject")

            dec_dirty_ov = dry_run_route(
                make_packet(shape=11, mode="implement", workspace=str(ws), write_scope=["f.txt"], isolation="worktree"),
                host_override="hosta",
                state_dir_override=state_dir,
                hub_jobs_dir=root / "no_jobs",
                checks_dir=checks_dir,
                dirty_override=True,
            )
            self.assertEqual(dec_dirty_ov.action, "launch")

    def test_cli_route_dry_run_all_exit_codes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = str(root / ".dispatch")
            hub_jobs = root / "hub_jobs"
            hub_jobs.mkdir()
            checks_dir = root / "checks"
            checks_dir.mkdir()
            ws = root / "repo"
            ws.mkdir()
            (checks_dir / "repo.json").write_text(
                json.dumps({"unit": {"cwd": str(ws), "argv": ["echo", "ok"], "timeout_s": 10}}),
                encoding="utf-8",
            )

            pkt_path = root / "pkt.json"
            pkt_path.write_text(
                json.dumps(make_packet(shape=11, mode="implement", workspace=str(ws), write_scope=["a.py"], checks=[{"name": "unit"}])),
                encoding="utf-8",
            )

            # 1. Dry-run launch -> exit 0 (JSON & text)
            r_ok = self._run_cli(
                "route", "--packet", str(pkt_path), "--dry-run", "--state-dir", state_dir,
                "--hub-jobs-dir", str(hub_jobs), "--checks-dir", str(checks_dir), "--clean", "--json",
            )
            self.assertEqual(r_ok.returncode, 0, msg=r_ok.stderr)
            data_ok = json.loads(r_ok.stdout)
            self.assertEqual(validate_json(data_ok, "decision.v1.json"), [])
            self.assertEqual(data_ok["action"], "launch")
            self.assertEqual(data_ok["chosen"], "terra")

            r_txt = self._run_cli(
                "route", "--packet", str(pkt_path), "--dry-run", "--state-dir", state_dir,
                "--hub-jobs-dir", str(hub_jobs), "--checks-dir", str(checks_dir), "--dirty",
            )
            self.assertEqual(r_txt.returncode, 0, msg=r_txt.stderr)
            self.assertIn("Route [dry-run]: action=launch chosen=terra", r_txt.stdout)

            # 2. Live direct hub job in same workspace -> wait (exit 0) after google pool is probed ok
            self._run_cli("pools", "probe", "google", "--mock-outcome", "ok", "--state-dir", state_dir)
            live_dir = hub_jobs / "direct-1"
            live_dir.mkdir()
            # Spawn a short-lived python sleep process so runner_pid is truly alive across subprocess CLI call
            sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(10)"])
            try:
                (live_dir / "job.json").write_text(
                    json.dumps({"id": "direct-1", "status": "running", "lane": "luna", "workspace": str(ws), "runner_pid": sleeper.pid}),
                    encoding="utf-8",
                )
                r_wait = self._run_cli(
                    "route", "--packet", str(pkt_path), "--dry-run", "--state-dir", state_dir,
                    "--hub-jobs-dir", str(hub_jobs), "--checks-dir", str(checks_dir), "--json",
                )
                self.assertEqual(r_wait.returncode, 0, msg=r_wait.stderr)
                self.assertEqual(json.loads(r_wait.stdout)["action"], "wait")
            finally:
                sleeper.terminate()
                sleeper.wait(timeout=5)

            # 3. Deterministic shape -> reject (exit 2)
            det_pkt = root / "det.json"
            det_pkt.write_text(json.dumps(make_packet(shape=1, mode="analyze", workspace=str(ws))), encoding="utf-8")
            r_rej = self._run_cli(
                "route", "--packet", str(det_pkt), "--dry-run", "--state-dir", state_dir,
                "--hub-jobs-dir", str(hub_jobs), "--checks-dir", str(checks_dir),
            )
            self.assertEqual(r_rej.returncode, 2)
            self.assertIn("action=reject", r_rej.stdout)

            # 4. Exhausted pools with reset -> queue (exit 4)
            self._run_cli("pools", "set", "chatgpt", "--state", "exhausted", "--reset-in", "2h", "--state-dir", state_dir)
            self._run_cli("pools", "set", "google", "--state", "exhausted", "--reset-in", "1h", "--state-dir", state_dir)
            self._run_cli("pools", "set", "anthropic", "--pct-5h", "90", "--state-dir", state_dir)
            r_q = self._run_cli(
                "route", "--packet", str(pkt_path), "--dry-run", "--state-dir", state_dir,
                "--hub-jobs-dir", str(hub_jobs), "--checks-dir", str(checks_dir),
            )
            self.assertEqual(r_q.returncode, 4)
            self.assertIn("wake_at=", r_q.stdout)

            # 5. History scope failure -> handback (exit 5)
            hist_path = root / "hist.json"
            hist_path.write_text(json.dumps([{"lane": "terra", "outcome": "scope_failure"}]), encoding="utf-8")
            r_hb = self._run_cli(
                "route", "--packet", str(pkt_path), "--dry-run", "--state-dir", state_dir,
                "--hub-jobs-dir", str(hub_jobs), "--checks-dir", str(checks_dir), "--history", str(hist_path),
            )
            self.assertEqual(r_hb.returncode, 5)
            self.assertIn("action=handback_to_coordinator", r_hb.stdout)

            # 6. Error cases -> exit 6 / exit 2
            r_missing = self._run_cli("route", "--packet", str(root / "nope.json"), "--dry-run")
            self.assertEqual(r_missing.returncode, 6)

            bad_json = root / "list.json"
            bad_json.write_text("[]", encoding="utf-8")
            r_non_obj = self._run_cli("route", "--packet", str(bad_json), "--dry-run")
            self.assertEqual(r_non_obj.returncode, 2)

            r_bad_hist = self._run_cli("route", "--packet", str(pkt_path), "--history", str(root / "nohist.json"))
            self.assertEqual(r_bad_hist.returncode, 6)

            bad_hist_obj = root / "hist_obj.json"
            bad_hist_obj.write_text("{}", encoding="utf-8")
            r_bad_hist2 = self._run_cli("route", "--packet", str(pkt_path), "--history", str(bad_hist_obj))
            self.assertEqual(r_bad_hist2.returncode, 6)

    def test_exhaustive_edge_branches(self):
        """Exercise every remaining defensive/edge branch in route.py."""
        pools = all_ok_pools()

        # 1. Pre-evaluated pool dict non-exhausted, bool shape, host without name, now=None
        pre_eval = {
            name: {
                "pool": name,
                "kind": self.registry["pools"][name]["kind"],
                "state": "ok",
                "until": None,
                "source": "probe_mock",
                "seen": format_utc_iso(FIXED_NOW),
                "needs_probe": False,
                "effective_max_concurrency": None,
            }
            for name in self.registry["pools"]
        }
        pre_eval["chatgpt"]["state"] = "exhausted"
        pre_eval["chatgpt"]["until"] = "   "
        pre_eval["anthropic"]["state"] = "low"
        pre_eval["anthropic"]["reason"] = None
        dec_bool_shape = route(
            make_packet(shape=True, mode="analyze", route_override="terra"),
            self.registry,
            pre_eval,
            [],
            {},
            [],
        )
        self.assertEqual(dec_bool_shape.action, "reject")
        self.assertEqual(dec_bool_shape.host, "unknown")

        dec_over_shape = route(
            make_packet(shape=99, mode="analyze", route_override="terra"),
            self.registry,
            pre_eval,
            [],
            self.hostb,
            [],
            now=FIXED_NOW,
        )
        self.assertEqual(dec_over_shape.action, "reject")

        dec_under_shape = route(
            make_packet(shape=0, mode="analyze", route_override="terra"),
            self.registry,
            pre_eval,
            [],
            self.hostb,
            [],
            now=FIXED_NOW,
        )
        self.assertEqual(dec_under_shape.action, "reject")

        pre_eval_none_until = copy.deepcopy(pre_eval)
        pre_eval_none_until["chatgpt"]["until"] = None
        dec_no_until_eval = route(
            make_packet(shape=11, mode="implement", write_scope=["a.py"]),
            self.registry,
            pre_eval_none_until,
            [],
            self.hostb,
            [],
            now=FIXED_NOW,
        )
        self.assertEqual(dec_no_until_eval.chosen, "hydrogen-high")

        dec_ws_until_eval = route(
            make_packet(shape=11, mode="implement", write_scope=["a.py"]),
            self.registry,
            pre_eval,
            [],
            self.hostb,
            [],
            now=FIXED_NOW,
        )
        self.assertEqual(dec_ws_until_eval.chosen, "hydrogen-high")

        dec_low_no_reason = route(
            make_packet(shape=12, mode="implement", write_scope=["a.py"]),
            self.registry,
            pre_eval,
            [],
            self.hostb,
            [],
            now=FIXED_NOW,
        )
        self.assertEqual(dec_low_no_reason.action, "handback_to_coordinator")
        self.assertIn("pool_low: anthropic (over_low_pct)", dec_low_no_reason.considered[0].reason or "")

        # 2. _validate_packet: requires field omitted (None) & empty-str in custom route
        reg_req = copy.deepcopy(self.registry)
        reg_req["routes"][0]["requires"] = ["forth_name"]
        dec_req_none = route(
            make_packet(shape=1, mode="analyze"),
            reg_req,
            pools,
            [],
            self.hostb,
            [],
            now=FIXED_NOW,
        )
        self.assertEqual(dec_req_none.action, "reject")
        dec_req_empty = route(
            make_packet(shape=1, mode="analyze", forth_name=""),
            reg_req,
            pools,
            [],
            self.hostb,
            [],
            now=FIXED_NOW,
        )
        self.assertEqual(dec_req_empty.action, "reject")

        # 3. _apply_history edge branches
        # - same_submit=True with non-failure outcome ('unverified') does not escalate
        # - same_submit=True with workspace_untouched=False (no changed_files, no lane) -> handback
        # - scope_failure without lane -> handback with lane=unknown
        # - same_submit=True with empty / non-str lane -> no lane added
        # - reasoning_failure with empty / non-str lane -> no lane added
        # - self_verifying on history entry itself, accepted=True (no fail), accepted=False with empty lane
        # - status='not_accepted', error_code='not_accepted'
        dec_h1 = route(
            make_packet(shape=11, mode="implement", write_scope=["a.py"]),
            self.registry,
            pools,
            [],
            self.hostb,
            [
                {"lane": "terra", "outcome": "unverified", "same_submit": True},
                {"lane": "", "outcome": "quota", "same_submit": True, "workspace_untouched": True},
                {"lane": 123, "outcome": "reasoning_failure"},
                {"lane": "terra", "self_verifying": True, "accepted": True},
                {"lane": "", "self_verifying": True, "accepted": False},
            ],
            now=FIXED_NOW,
        )
        self.assertEqual(dec_h1.action, "launch")
        self.assertEqual(dec_h1.chosen, "terra")

        dec_h2 = route(
            make_packet(shape=11, mode="implement", write_scope=["a.py"]),
            self.registry,
            pools,
            [],
            self.hostb,
            [{"error_code": "timeout", "same_submit": True, "workspace_untouched": False}],
            now=FIXED_NOW,
        )
        self.assertEqual(dec_h2.action, "handback_to_coordinator")
        self.assertIn("lane=unknown", dec_h2.reasons[0])

        dec_h_scope_nolane = route(
            make_packet(shape=11, mode="implement", write_scope=["a.py"]),
            self.registry,
            pools,
            [],
            self.hostb,
            [{"outcome": "scope_failure"}],
            now=FIXED_NOW,
        )
        self.assertEqual(dec_h_scope_nolane.action, "handback_to_coordinator")
        self.assertIn("lane=unknown", dec_h_scope_nolane.reasons[0])

        dec_h3 = route(
            make_packet(shape=19, mode="forth_define", acceptance_cases=["1 2 + -> 3"]),
            self.registry,
            pools,
            [],
            self.hosta,
            [{"lane": "local.forth", "error_code": "not_accepted"}],
            now=FIXED_NOW,
        )
        self.assertEqual(dec_h3.chosen, "terra")

        dec_h4 = route(
            make_packet(shape=19, mode="forth_define", acceptance_cases=["1 2 + -> 3"]),
            self.registry,
            pools,
            [],
            self.hosta,
            [{"lane": "local.forth", "status": "not_accepted"}],
            now=FIXED_NOW,
        )
        self.assertEqual(dec_h4.chosen, "terra")

        # 4. Scope / glob edge branches: ././ prefix, ** standalone, a/**/b.py, */ glob segment, no-dot ext, glob ext, empty scope, non-str ws, empty job_scope
        scope_jobs = [
            {"id": "j_bad_ws", "lane": "luna", "workspace": None, "write_scope": ["a.py"]},
            {"id": "j_empty_sc", "lane": "luna", "workspace": "ws\\forth64", "write_scope": []},
            {"id": "j_no_id", "lane": "luna", "workspace": "ws\\forth64", "write_scope": ["other.py"]},
        ]
        for pkt_sc, job_sc, exp_action in (
            (["././src/a.py"], ["src/a.py"], "wait"),
            (["**"], ["a/b/c.py"], "wait"),
            (["a/**/b.py"], ["a/x/b.py"], "wait"),
            (["a/x/b.py"], ["a/**/b.py"], "wait"),
            (["src/**foo.py"], ["src/*.py"], "wait"),
            (["src/*/a.py"], ["tests/*/b.py"], "launch"),
            (["src/*foo"], ["src/*bar.py"], "wait"),
            (["src/*.py"], ["src/*foo"], "wait"),
            (["src/*a.py"], ["src/*b.py"], "wait"),
            (["src/*."], ["src/*.js"], "wait"),
            (["src/*.p*"], ["src/*foo.js"], "wait"),
            (["src/*.rs"], ["src/*.py"], "launch"),
            (["./"], ["src/a.py"], "launch"),
            (["src/a.py"], [""], "launch"),
        ):
            running = [*scope_jobs, {"packet_id": "p_ov", "lane": "luna", "workspace": "ws\\forth64", "write_scope": job_sc}]
            dec_sc = route(
                make_packet(shape=11, mode="implement", route_override="terra", write_scope=pkt_sc),
                self.registry,
                pools,
                running,
                self.hostb,
                [],
                now=FIXED_NOW,
            )
            self.assertEqual(dec_sc.action, exp_action, msg=(pkt_sc, job_sc, dec_sc))

        # Overlap job id fallback chain: packet_id, job_id, and default "running_job"
        for job_rec, exp_substr in (
            ({"packet_id": "pkt-99", "lane": "luna", "workspace": "ws\\forth64", "write_scope": ["a.py"]}, "pkt-99"),
            ({"job_id": "job-88", "lane": "luna", "workspace": "ws\\forth64", "write_scope": ["a.py"]}, "job-88"),
            ({"lane": "luna", "workspace": "ws\\forth64", "write_scope": ["a.py"]}, "running_job"),
        ):
            dec_jid = route(
                make_packet(shape=11, mode="implement", route_override="terra", write_scope=["a.py"]),
                self.registry,
                pools,
                [job_rec],
                self.hostb,
                [],
                now=FIXED_NOW,
            )
            self.assertEqual(dec_jid.action, "wait")
            self.assertIn(exp_substr, dec_jid.reasons[0])

        # Non-direct-hub job with write_scope=None causes overlap without "direct hub job" prefix
        dec_none_scope = route(
            make_packet(shape=11, mode="implement", route_override="terra", write_scope=["a.py"]),
            self.registry,
            pools,
            [{"id": "job-null-scope", "lane": "luna", "workspace": "ws\\forth64", "write_scope": None}],
            self.hostb,
            [],
            now=FIXED_NOW,
        )
        self.assertEqual(dec_none_scope.action, "wait")
        self.assertIn("direct hub job job-null-scope", dec_none_scope.reasons[0])

        # 5. _evaluate_candidate edge branches:
        # - hosts matches but launcher missing on host
        # - paused without paused_reason
        # - pool_max from pool_cfg when effective_max_concurrency is None, and lane_max=None
        # - needs_clean_tree with clean workspace
        # - local_selector_results keyed by lane_id and refused without hints
        reg_edges = copy.deepcopy(self.registry)
        reg_edges["lanes"]["local.forth"]["hosts"] = ["hostb"]  # host matches hostb, launcher localscout missing!
        dec_no_launcher = route(
            make_packet(shape=19, mode="forth_define", acceptance_cases=["1 1 + -> 2"]),
            reg_edges,
            pools,
            [],
            self.hostb,
            [],
            now=FIXED_NOW,
        )
        self.assertIn("not_on_host", dec_no_launcher.considered[0].reason or "")

        reg_edges2 = copy.deepcopy(self.registry)
        reg_edges2["lanes"]["terra"].pop("max_concurrency", None)
        reg_edges2["lanes"]["terra"]["needs_clean_tree"] = True
        reg_edges2["lanes"]["hydrogen-high"]["state"] = "paused"
        reg_edges2["lanes"]["hydrogen-high"].pop("paused_reason", None)
        reg_edges2["pools"]["chatgpt"]["max_concurrency"] = 1
        dec_pool_cfg_max = route(
            make_packet(shape=11, mode="implement", write_scope=["a.py"]),
            reg_edges2,
            pools,
            [
                {"id": "c_none_lane", "lane": None, "workspace": "ws\\other-a", "write_scope": []},
                {"id": "c_unk", "lane": "unknown-lane", "workspace": "ws\\other-a", "write_scope": []},
                {"id": "c1", "lane": "luna", "workspace": "ws\\other-a", "write_scope": []},
            ],
            self.hostb,
            [],
            workspace_dirty=False,
            now=FIXED_NOW,
        )
        self.assertEqual(dec_pool_cfg_max.chosen, "sonnet")
        self.assertIn("pool_concurrency_full: chatgpt (1/1)", dec_pool_cfg_max.considered[0].reason or "")
        self.assertEqual(dec_pool_cfg_max.considered[1].reason, "paused: unspecified")

        # Paused lane with paused_reason evaluated on matching host (shape 5 on hosta)
        dec_paused_with_reason = route(
            make_packet(shape=5, mode="analyze"),
            self.registry,
            pools,
            [],
            self.hosta,
            [],
            now=FIXED_NOW,
        )
        self.assertEqual(dec_paused_with_reason.chosen, "terra-medium")
        self.assertIn("paused:", dec_paused_with_reason.considered[0].reason or "")

        # Experimental lane without allowed_when_experimental and dollar lane without per_call_usd_cap
        reg_exp = copy.deepcopy(self.registry)
        reg_exp["lanes"]["terra"]["state"] = "experimental"
        reg_exp["lanes"]["terra"].pop("allowed_when_experimental", None)
        reg_exp["lanes"]["mistral.analyze"].pop("per_call_usd_cap", None)
        dec_exp_dollar = route(
            make_packet(shape=5, mode="analyze", budget={"usd": 1.0, "minutes": 30}, route_override=["terra", "mistral.analyze"]),
            reg_exp,
            pools,
            [],
            self.hosta,
            [],
            now=FIXED_NOW,
        )
        self.assertEqual(dec_exp_dollar.chosen, "mistral.analyze")
        self.assertIn("experimental_mode_disallowed", dec_exp_dollar.considered[0].reason or "")

        # local.forth on hosta with local_selector_results=None launches directly
        dec_no_selector = route(
            make_packet(shape=19, mode="forth_define", acceptance_cases=["1 1 + -> 2"]),
            self.registry,
            pools,
            [],
            self.hosta,
            [],
            local_selector_results=None,
            now=FIXED_NOW,
        )
        self.assertEqual(dec_no_selector.chosen, "local.forth")

        # Clean tree passes needs_clean_tree
        dec_clean_tree = route(
            make_packet(shape=11, mode="implement", write_scope=["a.py"]),
            reg_edges2,
            pools,
            [],
            self.hostb,
            [],
            workspace_dirty=False,
            now=FIXED_NOW,
        )
        self.assertEqual(dec_clean_tree.chosen, "terra")

        # local_selector keyed by lane_id with action="wait" and no hints
        dec_sel_lane = route(
            make_packet(shape=19, mode="forth_define", acceptance_cases=["1 1 + -> 2"]),
            self.registry,
            pools,
            [],
            self.hosta,
            [],
            local_selector_results={"local.forth": {"action": "wait"}},
            now=FIXED_NOW,
        )
        self.assertEqual(dec_sel_lane.chosen, "terra")
        self.assertEqual(dec_sel_lane.considered[0].reason, "local_selector_refused: action=wait")

        # 6. deterministic without message & coordinator reached after history-skipped lanes
        reg_det = copy.deepcopy(self.registry)
        reg_det["lanes"]["deterministic"].pop("message", None)
        dec_det_nomsg = route(
            make_packet(shape=1, mode="analyze"),
            reg_det,
            pools,
            [],
            self.hostb,
            [],
            now=FIXED_NOW,
        )
        self.assertEqual(dec_det_nomsg.action, "reject")

        dec_coord_hist = route(
            make_packet(shape=9, mode="analyze"),
            self.registry,
            pools,
            [],
            self.hostb,
            [{"lane": "terra-xhigh", "outcome": "reasoning_failure"}],
            now=FIXED_NOW,
        )
        self.assertEqual(dec_coord_hist.action, "handback_to_coordinator")
        self.assertIn("history_failed", dec_coord_hist.reasons)

        # 7. Shell helpers edge branches: load_running_jobs with hub_jobs_dir=None / missing running_dir, non-dict checks, dry_run_route dirty_override=False
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertEqual(load_running_jobs(root / "missing_state", hub_jobs_dir=None), [])

            # Unreadable/corrupt/non-dict checks & running files
            checks_dir = root / "checks"
            checks_dir.mkdir()
            ws = root / "ws"
            ws.mkdir()
            (checks_dir / "ws.json").write_text("[]", encoding="utf-8")
            self.assertEqual(load_workspace_checks(ws, checks_dir), {})

            # hub_jobs with non-dict job.json, non-int/bool runner_pid, missing id, and untracked dispatch_id
            hub_jobs = root / "hub_jobs"
            (hub_jobs / "j_arr").mkdir(parents=True)
            (hub_jobs / "j_arr" / "job.json").write_text("[]", encoding="utf-8")
            (hub_jobs / "j_str_pid").mkdir(parents=True)
            (hub_jobs / "j_str_pid" / "job.json").write_text(
                json.dumps({"status": "running", "runner_pid": "bad"}), encoding="utf-8"
            )
            (hub_jobs / "j_bool_pid").mkdir(parents=True)
            (hub_jobs / "j_bool_pid" / "job.json").write_text(
                json.dumps({"status": "running", "runner_pid": True}), encoding="utf-8"
            )
            (hub_jobs / "j_untracked").mkdir(parents=True)
            (hub_jobs / "j_untracked" / "job.json").write_text(
                json.dumps(
                    {"status": "running", "lane": "luna", "workspace": str(ws), "dispatch_id": "untracked", "runner_pid": os.getpid()}
                ),
                encoding="utf-8",
            )
            running_dir = root / "state" / "running"
            running_dir.mkdir(parents=True)
            (running_dir / "no_did.json").write_text(
                json.dumps({"lane": "luna", "pid": os.getpid(), "attempt_id": "att-1"}), encoding="utf-8"
            )
            (running_dir / "no_any_did.json").write_text(
                json.dumps({"lane": "luna", "pid": os.getpid()}), encoding="utf-8"
            )
            (running_dir / "empty_did.json").write_text(
                json.dumps({"lane": "luna", "pid": os.getpid(), "packet_id": ""}), encoding="utf-8"
            )
            (running_dir / "str_pid.json").write_text(
                json.dumps({"lane": "luna", "pid": "bad"}), encoding="utf-8"
            )
            (running_dir / "bool_pid.json").write_text(
                json.dumps({"lane": "luna", "pid": True}), encoding="utf-8"
            )
            jobs_loaded = load_running_jobs(root / "state", hub_jobs_dir=hub_jobs)
            self.assertEqual(len(jobs_loaded), 4)
            self.assertEqual(jobs_loaded[-1]["id"], "j_untracked")

            # Bare git repo returns (False, False) (returncode 0, stdout='false')
            bare_repo = root / "bare.git"
            bare_repo.mkdir()
            subprocess.run(["git", "init", "--bare"], cwd=bare_repo, capture_output=True, check=True)
            self.assertEqual(inspect_git_workspace(bare_repo), (False, False))

            # Force OSError on read_text to cover OSError handler in load_running_jobs & load_workspace_checks
            with patch.object(Path, "read_text", side_effect=OSError("io error")):
                self.assertEqual(load_running_jobs(root / "state", hub_jobs_dir=hub_jobs), [])
                self.assertEqual(load_workspace_checks(ws, checks_dir), {})

            # dry_run_route with dirty_override=False, isolation="none", now=FIXED_NOW
            dec_dr = dry_run_route(
                make_packet(shape=11, mode="implement", workspace=str(ws), write_scope=["a.py"], isolation="none"),
                host_override="hosta",
                state_dir_override=root / "state2",
                hub_jobs_dir=None,
                checks_dir=checks_dir,
                dirty_override=False,
                now=FIXED_NOW,
            )
            self.assertEqual(dec_dr.action, "launch")

            # dry_run_route with dirty_override=None and non-empty workspace
            dec_ws_no_override = dry_run_route(
                make_packet(shape=1, mode="analyze", workspace=str(ws)),
                host_override="hosta",
                state_dir_override=root / "state2",
                hub_jobs_dir=None,
                checks_dir=checks_dir,
                now=FIXED_NOW,
            )
            self.assertEqual(dec_ws_no_override.action, "reject")

            # dry_run_route with dirty_override=None and empty workspace
            dec_empty_ws = dry_run_route(
                make_packet(shape=1, mode="analyze", workspace=""),
                host_override="hosta",
                state_dir_override=root / "state2",
                hub_jobs_dir=None,
                checks_dir=checks_dir,
                now=FIXED_NOW,
            )
            self.assertEqual(dec_empty_ws.action, "reject")


if __name__ == "__main__":
    unittest.main()
