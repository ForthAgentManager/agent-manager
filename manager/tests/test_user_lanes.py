"""Tests for lanes.user.json overlay, protection checks, containment, and usual-subagent helper (X1)."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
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
from dispatch.registry import load_lanes, normalize_route_entry, validate_registry
from dispatch.user_lanes import (
    USER_LANES_SCHEMA,
    build_usual_subagent_override,
    diff_routes,
    merge_user_lanes,
)


def _valid_user_overlay() -> dict:
    return {
        "schema": USER_LANES_SCHEMA,
        "pools": {
            "ollama_local": {
                "kind": "hardware",
                "max_concurrency": 1,
            },
            "deepseek_api": {
                "kind": "dollars",
                "daily_budget_usd": 1.50,
                "max_concurrency": 2,
            },
        },
        "lanes": {
            "local.deepseek": {
                "pool": "ollama_local",
                "state": "experimental",
                "allowed_when_experimental": [],
                "launcher": "ollama_chat",
                "family": "deepseek",
                "modes": ["analyze", "review", "plan"],
                "model": "deepseek-r1:14b",
                "hosts": ["hosta"],
            },
            "online.deepseek": {
                "pool": "deepseek_api",
                "state": "experimental",
                "allowed_when_experimental": [],
                "launcher": "openai_compat",
                "family": "deepseek",
                "modes": ["compress", "extract", "analyze", "review", "patch"],
                "model": "deepseek-flash",
                "per_call_usd_cap": 0.05,
            },
        },
        "provider_meta": {
            "online.deepseek": {
                "base_url": "https://api.deepseek.com",
                "model_id": "deepseek-flash",
            },
            "local.deepseek": {
                "base_url": "http://127.0.0.1:11434",
                "model_id": "deepseek-r1:14b",
            },
        },
        "route_edits": [
            {
                "shape": 6,
                "lanes": [
                    "local.deepseek",
                    "online.deepseek",
                    "terra-medium",
                    "hydrogen-high",
                    {"lane": "mistral.analyze", "gate": "bakeoff:M10"},
                    "coordinator",
                ],
            }
        ],
    }


class UserLanesTests(unittest.TestCase):
    def setUp(self):
        self.base_lanes = json.loads(DEFAULT_LANES_PATH.read_text(encoding="utf-8"))

    def _validate_with_overlay(
        self,
        overlay: dict | str | None,
        *,
        auto_discover: bool = False,
        explicit_missing: bool = False,
    ):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            lanes_path = tmp_dir / "lanes.json"
            shutil.copyfile(DEFAULT_LANES_PATH, lanes_path)

            if explicit_missing:
                user_path = tmp_dir / "missing.user.json"
                return validate_registry(lanes_path=lanes_path, user_lanes_path=user_path)

            if auto_discover:
                target = tmp_dir / "lanes.user.json"
                if isinstance(overlay, str):
                    target.write_text(overlay, encoding="utf-8")
                elif overlay is not None:
                    target.write_text(json.dumps(overlay, indent=2), encoding="utf-8")
                return validate_registry(lanes_path=lanes_path)

            user_path = tmp_dir / "custom.user.json"
            if isinstance(overlay, str):
                user_path.write_text(overlay, encoding="utf-8")
            else:
                user_path.write_text(json.dumps(overlay, indent=2), encoding="utf-8")
            return validate_registry(lanes_path=lanes_path, user_lanes_path=user_path)

    def test_valid_overlay_auto_discover_and_explicit_and_defaults(self):
        overlay = _valid_user_overlay()
        res_explicit = self._validate_with_overlay(overlay, auto_discover=False)
        self.assertTrue(res_explicit.ok, msg=[e.format() for e in res_explicit.errors])
        self.assertIn("local.deepseek", res_explicit.lanes_data["lanes"])
        self.assertIn("online.deepseek", res_explicit.lanes_data["lanes"])
        self.assertEqual(res_explicit.lanes_data["lanes"]["local.deepseek"]["allowed_when_experimental"], [])
        self.assertEqual(res_explicit.lanes_data["lanes"]["online.deepseek"]["state"], "experimental")

        shape6 = next(r for r in res_explicit.lanes_data["routes"] if r["shape"] == 6)
        self.assertEqual(
            [normalize_route_entry(e)[0] for e in shape6["lanes"]],
            ["local.deepseek", "online.deepseek", "terra-medium", "hydrogen-high", "mistral.analyze", "coordinator"],
        )

        # Auto-discovery beside lanes.json + use_user_lanes=False bypass
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            lanes_path = tmp_dir / "lanes.json"
            shutil.copyfile(DEFAULT_LANES_PATH, lanes_path)
            (tmp_dir / "lanes.user.json").write_text(json.dumps(overlay, indent=2), encoding="utf-8")

            auto_loaded = load_lanes(lanes_path=lanes_path)
            self.assertIn("local.deepseek", auto_loaded["lanes"])

            disabled_loaded = load_lanes(lanes_path=lanes_path, use_user_lanes=False)
            self.assertNotIn("local.deepseek", disabled_loaded["lanes"])

        # Missing or invalid explicit user_lanes_path returns invalid_json
        res_missing = self._validate_with_overlay(None, explicit_missing=True)
        self.assertFalse(res_missing.ok)
        self.assertIn("invalid_json", {e.code for e in res_missing.errors})

        res_bad_json = self._validate_with_overlay("{not valid json", auto_discover=False)
        self.assertFalse(res_bad_json.ok)
        self.assertIn("invalid_json", {e.code for e in res_bad_json.errors})

        # Defaulted state/allowed_when_experimental when omitted on user lane
        minimal = {
            "schema": USER_LANES_SCHEMA,
            "lanes": {
                "local.qwen3": {
                    "pool": "local",
                    "launcher": "ollama_chat",
                    "family": "qwen",
                    "modes": ["analyze"],
                    "model": "qwen3:8b",
                }
            },
        }
        res_min = self._validate_with_overlay(minimal, auto_discover=True)
        self.assertTrue(res_min.ok, msg=[e.format() for e in res_min.errors])
        self.assertEqual(res_min.lanes_data["lanes"]["local.qwen3"]["state"], "experimental")
        self.assertEqual(res_min.lanes_data["lanes"]["local.qwen3"]["allowed_when_experimental"], [])

    def test_shipped_experimental_lane_still_requires_nonempty_allowed_modes(self):
        with tempfile.TemporaryDirectory() as tmp:
            lanes_path = Path(tmp) / "lanes.json"
            data = json.loads(DEFAULT_LANES_PATH.read_text(encoding="utf-8"))
            data["lanes"]["mistral.analyze"]["allowed_when_experimental"] = []
            lanes_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
            res = validate_registry(lanes_path=lanes_path)
            self.assertFalse(res.ok)
            self.assertIn("experimental_without_allowed_modes", {e.code for e in res.errors})

    def test_shipped_protection_errors(self):
        # 1. shipped_pool_modified
        res = self._validate_with_overlay(
            {
                "schema": USER_LANES_SCHEMA,
                "pools": {"chatgpt": {"kind": "window"}},
            }
        )
        self.assertFalse(res.ok)
        self.assertIn("shipped_pool_modified", {e.code for e in res.errors})

        # 2. shipped_lane_modified
        res = self._validate_with_overlay(
            {
                "schema": USER_LANES_SCHEMA,
                "lanes": {
                    "terra": {
                        "pool": "chatgpt",
                        "state": "active",
                        "launcher": "hub",
                        "hub_lane": "terra",
                        "family": "openai",
                        "modes": ["analyze"],
                        "expect_model": "gpt-6.1-terra",
                    }
                },
            }
        )
        self.assertFalse(res.ok)
        self.assertIn("shipped_lane_modified", {e.code for e in res.errors})

        # 3. shipped_gate_removed (gate stripped while keeping lane)
        res = self._validate_with_overlay(
            {
                "schema": USER_LANES_SCHEMA,
                "route_edits": [
                    {
                        "shape": 8,
                        "lanes": ["terra", "hydrogen-high", "mistral.review", "coordinator"],
                    }
                ],
            }
        )
        self.assertFalse(res.ok)
        self.assertIn("shipped_gate_removed", {e.code for e in res.errors})

        # 4. shipped_lane_removed (shipped lane dropped from route)
        res = self._validate_with_overlay(
            {
                "schema": USER_LANES_SCHEMA,
                "route_edits": [
                    {
                        "shape": 11,
                        "lanes": ["terra", "sonnet"],
                    }
                ],
            }
        )
        self.assertFalse(res.ok)
        self.assertIn("shipped_lane_removed", {e.code for e in res.errors})

        # 5. agy_model_lock_violation (expect_model altered & model_locked disabled)
        res = self._validate_with_overlay(
            {
                "schema": USER_LANES_SCHEMA,
                "lanes": {
                    "hydrogen-high": {
                        "pool": "google",
                        "state": "active",
                        "launcher": "hub",
                        "hub_lane": "hydrogen-high",
                        "family": "google",
                        "modes": ["analyze"],
                        "expect_model": "gemini-3-flash",
                        "model_locked": False,
                    }
                },
            }
        )
        self.assertFalse(res.ok)
        codes = {e.code for e in res.errors}
        self.assertIn("agy_model_lock_violation", codes)
        self.assertIn("shipped_lane_modified", codes)

    def test_dollar_containment_readonly_modes_and_api_key_rejection(self):
        # 1. missing_daily_budget (omitted and zero)
        for bad_budget_pool in ({"kind": "dollars"}, {"kind": "dollars", "daily_budget_usd": 0}):
            res = self._validate_with_overlay(
                {
                    "schema": USER_LANES_SCHEMA,
                    "pools": {"bad_dollars": bad_budget_pool},
                }
            )
            self.assertFalse(res.ok)
            self.assertIn("missing_daily_budget", {e.code for e in res.errors})

        # 2. dollar_lane_in_forth_route (shape 19)
        overlay_forth = _valid_user_overlay()
        overlay_forth["route_edits"] = [
            {
                "shape": 19,
                "lanes": ["local.forth", "online.deepseek", "terra", "sonnet"],
            }
        ]
        res = self._validate_with_overlay(overlay_forth)
        self.assertFalse(res.ok)
        self.assertIn("dollar_lane_in_forth_route", {e.code for e in res.errors})

        # 3. v1 read-only mode restriction on ollama_chat and openai_compat
        for launcher, bad_mode in (("ollama_chat", "implement"), ("openai_compat", "forth_define")):
            res = self._validate_with_overlay(
                {
                    "schema": USER_LANES_SCHEMA,
                    "lanes": {
                        f"user.{launcher}": {
                            "pool": "local",
                            "state": "experimental",
                            "allowed_when_experimental": [],
                            "launcher": launcher,
                            "family": "custom",
                            "modes": ["analyze", bad_mode],
                            "model": "test-model",
                        }
                    },
                }
            )
            self.assertFalse(res.ok)
            self.assertIn("unsupported_user_lane_mode", {e.code for e in res.errors})

        # 4. Reject stored API key fields anywhere in lanes.user.json
        for key_field in ("api_key", "apiKey", "secret", "access_token", "password"):
            bad_overlay = _valid_user_overlay()
            bad_overlay["provider_meta"]["online.deepseek"][key_field] = "sk-never-store"
            res = self._validate_with_overlay(bad_overlay)
            self.assertFalse(res.ok)
            self.assertIn("api_key_forbidden", {e.code for e in res.errors})

        # 5. Terminal guarantee still enforced after user route edit
        bad_terminal = _valid_user_overlay()
        bad_terminal["route_edits"] = [
            {
                "shape": 10,
                "lanes": ["terra", "hydrogen-high", "online.deepseek"],
            }
        ]
        res = self._validate_with_overlay(bad_terminal)
        self.assertFalse(res.ok)
        self.assertIn("invalid_route_terminal", {e.code for e in res.errors})

    def test_build_usual_subagent_override_and_diff_routes_for_terra_and_luna(self):
        shipped_routes = {r["shape"]: r for r in self.base_lanes["routes"]}

        # Terra override
        terra_overlay = build_usual_subagent_override(self.base_lanes, "terra")
        self.assertEqual(terra_overlay["schema"], USER_LANES_SCHEMA)
        merged_terra, _user_ids, merge_errs = merge_user_lanes(self.base_lanes, terra_overlay)
        self.assertEqual(merge_errs, [])

        res_terra = self._validate_with_overlay(terra_overlay)
        self.assertTrue(res_terra.ok, msg=[e.format() for e in res_terra.errors])

        terra_routes = {r["shape"]: r for r in res_terra.lanes_data["routes"]}
        # Ineligible for terra: shapes 1/2 (deterministic), 3 (compress), 4 (extract), 5 (plan), 19 (local.forth), 20-22 (coordinator)
        for untouched in (1, 2, 3, 4, 5, 19, 20, 21, 22):
            self.assertEqual(terra_routes[untouched]["lanes"], shipped_routes[untouched]["lanes"])
        # Eligible shapes where terra wasn't already head move terra to index 0 and preserve gates
        for moved in (6, 7, 9, 12, 13, 15):
            self.assertEqual(normalize_route_entry(terra_routes[moved]["lanes"][0])[0], "terra")
        self.assertEqual(
            [normalize_route_entry(e) for e in terra_routes[6]["lanes"]],
            [
                ("terra", None),
                ("terra-medium", None),
                ("hydrogen-high", None),
                ("mistral.analyze", "bakeoff:M10"),
                ("coordinator", None),
            ],
        )

        terra_diff = diff_routes(self.base_lanes, merged_terra)
        self.assertEqual([c["shape"] for c in terra_diff["changes"]], [6, 7, 9, 12, 13, 15])
        self.assertIn("| 6 |", terra_diff["markdown"])
        self.assertIn("`terra`", terra_diff["markdown"])
        self.assertIn("bakeoff:M10", terra_diff["markdown"])

        # Luna override
        luna_overlay = build_usual_subagent_override(self.base_lanes, "luna")
        merged_luna, _user_ids, merge_errs_luna = merge_user_lanes(self.base_lanes, luna_overlay)
        self.assertEqual(merge_errs_luna, [])

        res_luna = self._validate_with_overlay(luna_overlay)
        self.assertTrue(res_luna.ok, msg=[e.format() for e in res_luna.errors])

        luna_routes = {r["shape"]: r for r in res_luna.lanes_data["routes"]}
        # Ineligible for luna: 1/2 deterministic, 5 plan, 19 forth_define/local.forth, 20-22 coordinator
        for untouched in (1, 2, 5, 19, 20, 21, 22):
            self.assertEqual(luna_routes[untouched]["lanes"], shipped_routes[untouched]["lanes"])
        # Shape 3 moves luna to head and preserves terminal guarantee with coordinator
        self.assertEqual(
            [normalize_route_entry(e)[0] for e in luna_routes[3]["lanes"]],
            ["luna", "local.compress", "coordinator"],
        )
        # Shape 4 already starts with luna
        self.assertEqual(luna_routes[4]["lanes"], shipped_routes[4]["lanes"])
        # Shape 8 moves luna to head and preserves mistral.review gate
        self.assertEqual(
            [normalize_route_entry(e) for e in luna_routes[8]["lanes"]],
            [
                ("luna", None),
                ("terra", None),
                ("hydrogen-high", None),
                ("mistral.review", "bakeoff:M10"),
                ("coordinator", None),
            ],
        )
        # Shape 15 moves luna to head and ends in active all-host terra-medium
        self.assertEqual(
            [normalize_route_entry(e)[0] for e in luna_routes[15]["lanes"]],
            ["luna", "terra-medium"],
        )

        luna_diff = diff_routes(self.base_lanes, merged_luna)
        self.assertGreater(luna_diff["changed_count"], 0)
        self.assertIn("### Route Changes", luna_diff["markdown"])

        # Pseudo or unknown lane raises ValueError
        with self.assertRaises(ValueError):
            build_usual_subagent_override(self.base_lanes, "coordinator")
        with self.assertRaises(ValueError):
            build_usual_subagent_override(self.base_lanes, "does-not-exist")

    def test_cli_registry_check_and_show_with_user_lanes(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            valid_path = tmp_dir / "valid.user.json"
            valid_path.write_text(json.dumps(_valid_user_overlay(), indent=2), encoding="utf-8")

            ok_proc = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-m",
                    "dispatch",
                    "registry",
                    "check",
                    "--user-lanes",
                    str(valid_path),
                    "--json",
                ],
                cwd=HUB_ROOT,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(ok_proc.returncode, 0, msg=ok_proc.stderr)
            ok_payload = json.loads(ok_proc.stdout)
            self.assertTrue(ok_payload["ok"])
            self.assertEqual(ok_payload["error_count"], 0)

            show_proc = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-m",
                    "dispatch",
                    "--host",
                    "hosta",
                    "registry",
                    "show",
                    "--user-lanes",
                    str(valid_path),
                    "--json",
                ],
                cwd=HUB_ROOT,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(show_proc.returncode, 0, msg=show_proc.stderr)
            show_payload = json.loads(show_proc.stdout)
            by_lane = {item["lane"]: item for item in show_payload["lanes"]}
            self.assertIn("local.deepseek", by_lane)
            self.assertIn("online.deepseek", by_lane)

            broken_path = tmp_dir / "broken.user.json"
            broken = _valid_user_overlay()
            broken["provider_meta"]["online.deepseek"]["api_key"] = "sk-secret"
            broken["route_edits"] = [{"shape": 19, "lanes": ["local.forth", "online.deepseek", "terra", "sonnet"]}]
            broken_path.write_text(json.dumps(broken, indent=2), encoding="utf-8")

            bad_proc = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-m",
                    "dispatch",
                    "registry",
                    "check",
                    "--user-lanes",
                    str(broken_path),
                    "--json",
                ],
                cwd=HUB_ROOT,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(bad_proc.returncode, 0)
            bad_payload = json.loads(bad_proc.stdout)
            self.assertFalse(bad_payload["ok"])
            codes = {err["code"] for err in bad_payload["errors"]}
            self.assertIn("api_key_forbidden", codes)
            self.assertIn("dollar_lane_in_forth_route", codes)


if __name__ == "__main__":
    unittest.main()
