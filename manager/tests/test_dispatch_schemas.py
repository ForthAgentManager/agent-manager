"""Schema validation tests for all dispatcher v1 JSON schemas."""

from __future__ import annotations

import json
import unittest

from dispatch import DEFAULT_HOSTS_DIR, DEFAULT_LANES_PATH
from dispatch.schema import SchemaValidationError, validate_json


class SchemaTests(unittest.TestCase):
    def test_live_lanes_and_hosts_validate_against_schemas(self):
        lanes_data = json.loads(DEFAULT_LANES_PATH.read_text(encoding="utf-8"))
        self.assertEqual(validate_json(lanes_data, "lanes.v1.json"), [])

        for host_path in sorted(DEFAULT_HOSTS_DIR.glob("*.json")):
            host_data = json.loads(host_path.read_text(encoding="utf-8"))
            self.assertEqual(validate_json(host_data, "host.v1.json"), [])

    def test_packet_v1_valid_and_invalid(self):
        valid_packet = {
            "id": "pkt-001",
            "shape": 11,
            "mode": "implement",
            "title": "Add caller-supplied tests to agent-run",
            "brief_file": "packets\\pkt-001\\brief.md",
            "workspace": "ws\\forth64",
            "write_scope": ["agent.f", "agent_test.f"],
            "read_scope": ["agent_sentinel.f"],
            "checks": [{"name": "agent-mock-suite"}],
            "acceptance_cases": [],
            "route_override": None,
            "max_rung": "terra-xhigh",
            "isolation": "none",
            "budget": {"usd": 0, "minutes": 40},
            "origin": {"kind": "coordinator", "session": "s-1"},
        }
        self.assertEqual(validate_json(valid_packet, "packet.v1.json"), [])

        bad_bool_shape = dict(valid_packet, shape=True)
        with self.assertRaises(SchemaValidationError):
            validate_json(bad_bool_shape, "packet.v1.json")

        bad_zero_minutes = dict(valid_packet, budget={"usd": 0, "minutes": 0})
        with self.assertRaises(SchemaValidationError):
            validate_json(bad_zero_minutes, "packet.v1.json")

        bad_extra_field = dict(valid_packet, extra="nope")
        with self.assertRaises(SchemaValidationError):
            validate_json(bad_extra_field, "packet.v1.json")

    def test_plan_v1_valid_and_invalid(self):
        valid_plan = {
            "schema": "plan.v1",
            "packets": [
                {
                    "id": "c1",
                    "shape": 11,
                    "mode": "implement",
                    "title": "Implement helper",
                    "brief": "Add helper function",
                    "write_scope": ["a.py"],
                    "checks": [{"name": "unit"}],
                    "depends_on": [],
                }
            ],
        }
        self.assertEqual(validate_json(valid_plan, "plan.v1.json"), [])

        empty_plan = {"schema": "plan.v1", "packets": []}
        with self.assertRaises(SchemaValidationError):
            validate_json(empty_plan, "plan.v1.json")

    def test_decision_v1_valid_and_invalid(self):
        valid_decision = {
            "schema": "decision.v1",
            "action": "launch",
            "chosen": "terra",
            "overridden": False,
            "shape": 11,
            "host": "hostb",
            "wake_at": None,
            "reasons": [],
            "considered": [
                {"lane": "terra", "status": "chosen", "reason": None, "gate": None}
            ],
            "pools": {
                "chatgpt": {"state": "ok", "until": None, "source": None, "seen": None}
            },
        }
        self.assertEqual(validate_json(valid_decision, "decision.v1.json"), [])

        bad_action = dict(valid_decision, action="retry_forever")
        with self.assertRaises(SchemaValidationError):
            validate_json(bad_action, "decision.v1.json")

    def test_ledger_v1_valid_and_invalid(self):
        valid_event = {
            "schema": "ledger.v1",
            "time": "2026-11-14T10:30:00Z",
            "host": "hostb",
            "packet_id": "pkt-001",
            "attempt_id": "pkt-001.1",
            "event": "finished",
            "lane": "planner.opus",
            "kind": "planner",
            "tokens_in": None,
            "tokens_out": None,
            "usd": None,
            "outcome": "unverified",
            "checks": [{"name": "unit", "exit": 0, "seconds": 1.25, "tail": "OK"}],
            "review_verdict": {"verdict": "ok", "findings": []},
        }
        self.assertEqual(validate_json(valid_event, "ledger.v1.json"), [])

        bad_event_type = dict(valid_event, event="invented")
        with self.assertRaises(SchemaValidationError):
            validate_json(bad_event_type, "ledger.v1.json")

        bad_tokens_bool = dict(valid_event, tokens_in=False)
        with self.assertRaises(SchemaValidationError):
            validate_json(bad_tokens_bool, "ledger.v1.json")


if __name__ == "__main__":
    unittest.main()
