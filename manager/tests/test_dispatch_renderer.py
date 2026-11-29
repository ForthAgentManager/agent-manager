"""Tests for P1 registry rendering and dispatch/rendered/ synchronization."""

from __future__ import annotations

import copy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from dispatch import DEFAULT_LANES_PATH, HUB_ROOT, RENDERED_DIR
from dispatch.registry import load_lanes, normalize_route_entry
from dispatch.render import (
    BEGIN_AGENTS,
    BEGIN_CLAUDE_LANES,
    BEGIN_ROUTING,
    END_AGENTS,
    END_CLAUDE_LANES,
    END_ROUTING,
    check_rendered,
    render_all,
    write_rendered,
)


class RendererTests(unittest.TestCase):
    def setUp(self):
        self.lanes_data = load_lanes(DEFAULT_LANES_PATH)

    def test_rendered_files_exist_and_match_lanes_json(self):
        problems = check_rendered(self.lanes_data, out_dir=RENDERED_DIR)
        self.assertEqual(problems, [])

    def test_rendered_tables_include_every_lane_and_every_shape_in_order(self):
        rendered = render_all(self.lanes_data)
        self.assertEqual(
            set(rendered),
            {
                "claude_lanes.md",
                "agents_lanes.md",
                "worker_routing.md",
                "worker_registry_routing.json",
            },
        )

        claude_md = rendered["claude_lanes.md"]
        self.assertIn(BEGIN_CLAUDE_LANES, claude_md)
        self.assertIn(END_CLAUDE_LANES, claude_md)

        agents_md = rendered["agents_lanes.md"]
        self.assertIn(BEGIN_AGENTS, agents_md)
        self.assertIn(END_AGENTS, agents_md)

        routing_md = rendered["worker_routing.md"]
        self.assertIn(BEGIN_ROUTING, routing_md)
        self.assertIn(END_ROUTING, routing_md)

        # Every lane must appear in all Markdown lane tables
        for lane_id in self.lanes_data["lanes"]:
            self.assertIn(f"`{lane_id}`", claude_md)
            self.assertIn(f"`{lane_id}`", agents_md)
            self.assertIn(f"`{lane_id}`", routing_md)

        # A paused reason and the locked model appear visibly.
        paused = copy.deepcopy(self.lanes_data)
        paused["lanes"]["luna"].update(state="paused", paused_reason="no_cli")
        self.assertIn("paused (no_cli)", render_all(paused)["claude_lanes.md"])
        self.assertIn("gemini-4-hydrogen-high, locked", claude_md)

        # Every route shape 1..22 and its exact lane order must appear in routing_md, agents_md, and JSON matrix
        reg_json = json.loads(rendered["worker_registry_routing.json"])
        matrix_by_shape = {row["shape"]: row for row in reg_json["routing"]["matrix"]}
        self.assertEqual(set(matrix_by_shape), set(range(1, 23)))

        for route in self.lanes_data["routes"]:
            shape = route["shape"]
            self.assertIn(f"| {shape} | {route['name']} |", routing_md)
            self.assertIn(f"| {shape} | {route['name']} |", agents_md)
            expected_ids = [normalize_route_entry(e)[0] for e in route["lanes"]]
            actual_ids = [item["lane"] for item in matrix_by_shape[shape]["route"]]
            self.assertEqual(actual_ids, expected_ids)

    def test_check_rendered_detects_missing_and_stale_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "rendered"
            self.assertEqual(len(check_rendered(self.lanes_data, out_dir=out_dir)), 4)

            write_rendered(self.lanes_data, out_dir=out_dir)
            self.assertEqual(check_rendered(self.lanes_data, out_dir=out_dir), [])

            tampered = out_dir / "claude_lanes.md"
            tampered.write_text("# stale\n", encoding="utf-8")
            problems = check_rendered(self.lanes_data, out_dir=out_dir)
            self.assertEqual(len(problems), 1)
            self.assertIn("claude_lanes.md", problems[0])

    def test_cli_render_check_passes(self):
        proc = subprocess.run(
            [sys.executable, "-B", "-m", "dispatch", "registry", "render", "--check"],
            cwd=HUB_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr + proc.stdout)


if __name__ == "__main__":
    unittest.main()
