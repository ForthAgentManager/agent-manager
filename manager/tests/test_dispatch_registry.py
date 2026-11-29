"""Registry validation, lane translation, host resolution, and CLI tests for P1."""

from __future__ import annotations

import copy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from dispatch import (
    DEFAULT_HOSTS_DIR,
    DEFAULT_HUB_CONFIG_PATH,
    DEFAULT_LANES_PATH,
    HUB_ROOT,
)
from dispatch.registry import (
    EXPECTED_SHAPES,
    load_lanes,
    normalize_route_entry,
    resolve_host,
    validate_cross_checks,
    validate_registry,
)
from dispatch.schema import load_schema

FIXTURES_DIR = HUB_ROOT / "tests" / "fixtures" / "registry"


class RegistryTests(unittest.TestCase):
    def setUp(self):
        self.base_lanes = json.loads(DEFAULT_LANES_PATH.read_text(encoding="utf-8"))
        self.base_hub_cfg = json.loads(DEFAULT_HUB_CONFIG_PATH.read_text(encoding="utf-8"))
        self.packet_schema = load_schema("packet.v1.json")

    def _validate_mutated(self, mutator, *, hub_cfg=None, hosts_dir=DEFAULT_HOSTS_DIR):
        data = copy.deepcopy(self.base_lanes)
        mutator(data)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            lanes_path = tmp_dir / "lanes.json"
            lanes_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
            hub_path = DEFAULT_HUB_CONFIG_PATH
            if hub_cfg is not None:
                hub_path = tmp_dir / "config.json"
                hub_path.write_text(json.dumps(hub_cfg, indent=2), encoding="utf-8")
            return validate_registry(
                lanes_path=lanes_path,
                hub_config_path=hub_path,
                hosts_dir=hosts_dir,
            )

    def test_real_registry_passes_and_covers_all_22_shapes_and_translations(self):
        res = validate_registry()
        self.assertTrue(res.ok, msg=[e.format() for e in res.errors])
        self.assertEqual(res.errors, ())

        lanes = res.lanes_data["lanes"]
        expected_lanes = {
            "local.compress",
            "local.plan",
            "local.review",
            "local.forth",
            "luna",
            "terra-medium",
            "terra",
            "terra-xhigh",
            "sonnet",
            "hydrogen-high",
            "neon-high",
            "opus-high",
            "opus-xhigh",
            "sol-high",
            "mistral.extract",
            "mistral.analyze",
            "mistral.review",
            "coordinator",
            "deterministic",
        }
        self.assertEqual(set(lanes), expected_lanes)

        # Spec Section 1 & 4 key lane invariants
        self.assertEqual(lanes["local.compress"]["state"], "paused")
        self.assertEqual(lanes["local.compress"]["paused_reason"], "no_cli")
        self.assertEqual(lanes["local.plan"]["paused_reason"], "no_cli")
        self.assertEqual(lanes["local.review"]["paused_reason"], "no_cli")
        self.assertEqual(lanes["local.forth"]["model"], "q14")
        self.assertTrue(lanes["local.forth"]["self_verifying"])
        self.assertTrue(lanes["hydrogen-high"]["model_locked"])
        self.assertEqual(lanes["hydrogen-high"]["expect_model"], "gemini-4-hydrogen-high")

        routes_by_shape = {r["shape"]: r for r in res.lanes_data["routes"]}
        self.assertEqual(tuple(sorted(routes_by_shape)), EXPECTED_SHAPES)

        # Verify key translations from Spec Section 4 & Section 10
        def route_ids(shape: int) -> list[str]:
            return [normalize_route_entry(e)[0] for e in routes_by_shape[shape]["lanes"]]

        self.assertEqual(route_ids(1), ["deterministic"])
        self.assertEqual(route_ids(2), ["deterministic"])
        self.assertEqual(route_ids(3), ["local.compress", "luna"])
        self.assertEqual(route_ids(4), ["luna", "local.compress", "mistral.extract", "coordinator"])
        self.assertEqual(route_ids(5), ["local.plan", "terra-medium"])
        self.assertEqual(route_ids(6), ["terra-medium", "hydrogen-high", "mistral.analyze", "coordinator"])
        self.assertEqual(route_ids(7), ["local.review", "terra-medium"])
        self.assertEqual(route_ids(8), ["terra", "hydrogen-high", "mistral.review", "coordinator"])
        self.assertEqual(route_ids(9), ["terra-xhigh", "coordinator"])
        self.assertEqual(route_ids(10), ["terra", "hydrogen-high"])
        self.assertEqual(route_ids(11), ["terra", "hydrogen-high", "sonnet"])
        self.assertEqual(route_ids(12), ["sonnet", "coordinator"])
        self.assertEqual(route_ids(13), ["sonnet", "coordinator"])
        self.assertEqual(route_ids(14), ["terra", "hydrogen-high"])
        self.assertEqual(route_ids(15), ["terra-medium", "luna"])
        self.assertEqual(route_ids(16), ["terra", "sonnet"])
        self.assertEqual(route_ids(17), ["terra", "sonnet"])
        self.assertEqual(route_ids(18), ["terra", "sonnet"])
        self.assertEqual(route_ids(19), ["local.forth", "terra", "sonnet"])
        self.assertEqual(routes_by_shape[19]["requires"], ["acceptance_cases"])
        self.assertEqual(route_ids(20), ["coordinator"])
        self.assertEqual(route_ids(21), ["coordinator"])
        self.assertEqual(route_ids(22), ["coordinator"])

        # Gated Mistral entries for M10 bake-off
        for shape_num, expected_lane in ((4, "mistral.extract"), (6, "mistral.analyze"), (8, "mistral.review")):
            gated = [
                normalize_route_entry(e)
                for e in routes_by_shape[shape_num]["lanes"]
                if normalize_route_entry(e)[0] == expected_lane
            ]
            self.assertEqual(gated, [(expected_lane, "bakeoff:M10")])

        # load_lanes convenience wrapper succeeds
        self.assertEqual(load_lanes()["schema"], "dispatch.lanes.v1")

    def test_host_resolution_hostb_and_hosta(self):
        hostb = resolve_host(computer_name="HOSTB")
        self.assertEqual(hostb["name"], "hostb")
        self.assertEqual(hostb["launchers"], ["hub"])
        self.assertEqual(hostb["peer_ledgers"], [])

        hosta = resolve_host(host_override="hosta")
        self.assertEqual(hosta["name"], "hosta")
        self.assertEqual(hosta["launchers"], ["hub", "localscout", "vibe"])

        with self.assertRaises(ValueError):
            resolve_host(host_override="unknown-box")

    def test_file_fixtures_fail_with_named_errors(self):
        res_bad_json = validate_registry(lanes_path=FIXTURES_DIR / "broken_invalid_json.json")
        self.assertFalse(res_bad_json.ok)
        self.assertIn("invalid_json", {e.code for e in res_bad_json.errors})

        res_missing = validate_registry(lanes_path=FIXTURES_DIR / "broken_missing_shapes.json")
        self.assertFalse(res_missing.ok)
        self.assertIn("missing_shape", {e.code for e in res_missing.errors})

        res_unknown = validate_registry(lanes_path=FIXTURES_DIR / "broken_unknown_lane_and_hub.json")
        self.assertFalse(res_unknown.ok)
        codes_unknown = {e.code for e in res_unknown.errors}
        self.assertIn("missing_hub_lane", codes_unknown)
        self.assertIn("unknown_route_lane", codes_unknown)

        res_paused = validate_registry(lanes_path=FIXTURES_DIR / "broken_terminal_paused.json")
        self.assertFalse(res_paused.ok)
        self.assertIn("invalid_route_terminal", {e.code for e in res_paused.errors})

    def test_all_deliberately_broken_cross_checks_named_errors(self):
        # schema_error
        res = self._validate_mutated(lambda d: d.update({"schema": "wrong.v1"}))
        self.assertEqual([e.code for e in res.errors], ["schema_error"])

        # unknown_pool
        res = self._validate_mutated(lambda d: d["lanes"]["luna"].update({"pool": "nonexistent"}))
        self.assertIn("unknown_pool", {e.code for e in res.errors})

        # unknown_probe_lane
        res = self._validate_mutated(lambda d: d["pools"]["chatgpt"].update({"probe_lane": "coordinator"}))
        self.assertIn("unknown_probe_lane", {e.code for e in res.errors})

        # missing_hub_lane
        res = self._validate_mutated(lambda d: d["lanes"]["terra"].update({"hub_lane": "missing-in-hub"}))
        self.assertIn("missing_hub_lane", {e.code for e in res.errors})

        # expect_model_mismatch
        res = self._validate_mutated(lambda d: d["lanes"]["hydrogen-high"].update({"expect_model": "gemini-3-flash"}))
        self.assertIn("expect_model_mismatch", {e.code for e in res.errors})

        # unknown_route_lane
        res = self._validate_mutated(lambda d: d["routes"][2]["lanes"].insert(0, "ghost-lane"))
        self.assertIn("unknown_route_lane", {e.code for e in res.errors})

        # duplicate_shape & missing_shape
        def dup_shape(d):
            d["routes"][1]["shape"] = 1

        res = self._validate_mutated(dup_shape)
        codes = {e.code for e in res.errors}
        self.assertIn("duplicate_shape", codes)
        self.assertIn("missing_shape", codes)

        # invalid_route_terminal (ending in hosta-only lane, experimental gated lane, or deterministic in multi-lane route)
        def host_only_terminal(d):
            d["lanes"]["local.forth"]["hosts"] = ["hosta"]
            d["routes"][18].update({"lanes": ["terra", "local.forth"]})

        res = self._validate_mutated(host_only_terminal)
        self.assertIn("invalid_route_terminal", {e.code for e in res.errors})

        res = self._validate_mutated(
            lambda d: d["routes"][7].update({"lanes": ["terra", {"lane": "mistral.review", "gate": "bakeoff:M10"}]})
        )
        self.assertIn("invalid_route_terminal", {e.code for e in res.errors})

        res = self._validate_mutated(lambda d: d["routes"][2].update({"lanes": ["local.compress", "deterministic"]}))
        self.assertIn("invalid_route_terminal", {e.code for e in res.errors})

        # paused_without_reason
        res = self._validate_mutated(lambda d: d["lanes"]["local.review"].pop("paused_reason"))
        self.assertIn("paused_without_reason", {e.code for e in res.errors})

        # experimental_without_allowed_modes (missing and out-of-modes)
        res = self._validate_mutated(lambda d: d["lanes"]["mistral.analyze"].pop("allowed_when_experimental"))
        self.assertIn("experimental_without_allowed_modes", {e.code for e in res.errors})

        res = self._validate_mutated(
            lambda d: d["lanes"]["mistral.analyze"].update({"allowed_when_experimental": ["implement"]})
        )
        self.assertIn("experimental_without_allowed_modes", {e.code for e in res.errors})

        # unknown_lane_host
        res = self._validate_mutated(lambda d: d["lanes"]["local.forth"].update({"hosts": ["mars"]}))
        self.assertIn("unknown_lane_host", {e.code for e in res.errors})

        # unknown_requires_field
        res = self._validate_mutated(lambda d: d["routes"][0].update({"requires": ["nonexistent_packet_field"]}))
        self.assertIn("unknown_requires_field", {e.code for e in res.errors})

    def test_cross_check_direct_invalid_shape_and_empty_route(self):
        data = copy.deepcopy(self.base_lanes)
        data["routes"][0]["shape"] = 99
        data["routes"][1]["lanes"] = []
        errs = validate_cross_checks(
            data,
            self.base_hub_cfg,
            {"hostb": {}, "hosta": {}},
            packet_schema=self.packet_schema,
        )
        codes = {e.code for e in errs}
        self.assertIn("invalid_shape", codes)
        self.assertIn("empty_route", codes)

    def test_invalid_host_config_detection(self):
        with tempfile.TemporaryDirectory() as tmp:
            hosts_dir = Path(tmp) / "hosts"
            hosts_dir.mkdir()
            (hosts_dir / "bad.json").write_text(json.dumps({"schema": "wrong"}), encoding="utf-8")
            res = validate_registry(hosts_dir=hosts_dir)
            self.assertFalse(res.ok)
            self.assertIn("invalid_host_config", {e.code for e in res.errors})

    def test_cli_registry_check_and_show_exit_codes(self):
        ok_proc = subprocess.run(
            [sys.executable, "-B", "-m", "dispatch", "registry", "check", "--json"],
            cwd=HUB_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(ok_proc.returncode, 0, msg=ok_proc.stderr)
        payload = json.loads(ok_proc.stdout)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["error_count"], 0)

        bad_proc = subprocess.run(
            [
                sys.executable,
                "-B",
                "-m",
                "dispatch",
                "registry",
                "check",
                "--lanes",
                str(FIXTURES_DIR / "broken_missing_shapes.json"),
            ],
            cwd=HUB_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(bad_proc.returncode, 0)
        self.assertIn("[missing_shape]", bad_proc.stderr)

        show_proc = subprocess.run(
            [sys.executable, "-B", "-m", "dispatch", "--host", "hosta", "registry", "show", "--json"],
            cwd=HUB_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(show_proc.returncode, 0, msg=show_proc.stderr)
        show_data = json.loads(show_proc.stdout)
        self.assertEqual(show_data["host"], "hosta")
        by_lane = {item["lane"]: item for item in show_data["lanes"]}
        self.assertTrue(by_lane["local.forth"]["available_on_host"])


if __name__ == "__main__":
    unittest.main()
