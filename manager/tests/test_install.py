"""Tests for the one-step installer: dispatch/install.py and the root install.ps1 (-DryRun)."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import shutil
import subprocess

import pytest

from dispatch import DEFAULT_HOSTS_DIR, DEFAULT_LANES_PATH, HUB_ROOT
from dispatch.install import PAUSE_OWNER, PAUSE_REASON, apply_install, plan_install
from dispatch.state import load_lane_pauses

REPO_ROOT = HUB_ROOT.parent
TEMPLATES = REPO_ROOT / "templates"
INSTALL_SCRIPT = REPO_ROOT / "install.ps1"
CLAUDE_LANES = {"sonnet", "opus-high", "opus-xhigh"}
AGY_LANES = {"hydrogen-high", "neon-high"}
FAKE_ROOT = "X" + ":"  # a drive that need not exist


def _scan(**installed: bool) -> dict:
    agents = {}
    for product in ("claude", "codex", "agy", "vibe"):
        on = installed.get(product, False)
        agents[product] = {"installed": on, "path": f"{FAKE_ROOT}/tools/{product}.exe" if on else None,
                           "signed_in": "signed_in" if on else "unknown"}
    return {"agents": agents, "localscout_root": None, "vibe_root": None}


@pytest.fixture()
def layout(tmp_path: Path) -> dict:
    hosts = tmp_path / "hosts"
    hosts.mkdir()
    for name in ("hosta.json", "hostb.json"):
        shutil.copy(DEFAULT_HOSTS_DIR / name, hosts / name)
    config = tmp_path / "config.json"
    shutil.copy(TEMPLATES / "config.example.json", config)
    workspace = tmp_path / "projects"
    workspace.mkdir()
    return {"hosts_dir": hosts, "config_path": config, "lanes_path": DEFAULT_LANES_PATH,
            "templates_dir": TEMPLATES, "state_root": tmp_path / "state", "workspace": workspace}


def _plan(layout: dict, scan: dict, **kwargs) -> dict:
    args = {k: v for k, v in layout.items()}
    args.update(kwargs)
    return plan_install(scan, computer_name="MyPc", **args)


def test_fresh_install_writes_host_config_and_no_cli_pauses(layout: dict) -> None:
    plan = _plan(layout, _scan(codex=True))
    assert (plan["host_profile"]["action"], plan["config"]["action"]) == ("create", "fill")
    assert set(plan["lane_pauses"]["add"]) == CLAUDE_LANES | AGY_LANES
    written = apply_install(plan)

    host = json.loads((layout["hosts_dir"] / "mypc.json").read_text(encoding="utf-8"))
    assert (host["name"], host["computer_names"], host["launchers"]) == ("mypc", ["MYPC"], ["hub"])
    assert host["state_root"] == str(layout["state_root"].resolve())
    config = json.loads(layout["config_path"].read_text(encoding="utf-8"))
    assert config["default_workspace"] == str(layout["workspace"].resolve())
    assert config["executables"] == {"codex": f"{FAKE_ROOT}/tools/codex.exe"}
    pauses = load_lane_pauses(layout["state_root"] / ".dispatch")
    assert set(pauses) == CLAUDE_LANES | AGY_LANES
    assert {(p["paused_reason"], p["job"]) for p in pauses.values()} == {(PAUSE_REASON, PAUSE_OWNER)}
    assert len(written) == 3
    for path in written:
        text = Path(path).read_text(encoding="utf-8").lower()
        assert "api_key" not in text and "token" not in text


def test_rerun_keeps_everything_and_clears_only_its_own_pauses(layout: dict) -> None:
    apply_install(_plan(layout, _scan(codex=True)))
    config_before = layout["config_path"].read_text(encoding="utf-8")
    rerun = _plan(layout, _scan(codex=True))
    assert (rerun["host_profile"]["action"], rerun["config"]["action"]) == ("keep", "keep")
    assert (rerun["lane_pauses"]["add"], rerun["lane_pauses"]["clear"]) == ([], [])
    assert apply_install(rerun) == []
    assert layout["config_path"].read_text(encoding="utf-8") == config_before

    # A pause set by something else survives; installer pauses clear once the CLI is found.
    pause_dir = layout["state_root"] / ".dispatch"
    pauses = load_lane_pauses(pause_dir)
    pauses["terra"] = {"lane": "terra", "paused_reason": "model_mismatch", "job": "job-1"}
    (pause_dir / "lane_pauses.json").write_text(json.dumps(pauses), encoding="utf-8")
    later = _plan(layout, _scan(codex=True, claude=True))
    assert set(later["lane_pauses"]["clear"]) == CLAUDE_LANES
    apply_install(later)
    assert set(load_lane_pauses(pause_dir)) == AGY_LANES | {"terra"}


def test_customised_config_is_kept_unless_forced(layout: dict) -> None:
    custom = json.loads(layout["config_path"].read_text(encoding="utf-8"))
    custom.update(default_workspace=f"{FAKE_ROOT}/mine", default_lane="terra")
    layout["config_path"].write_text(json.dumps(custom), encoding="utf-8")
    plan = _plan(layout, _scan(codex=True))
    assert plan["config"]["action"] == "keep"
    forced = _plan(layout, _scan(codex=True), force_config=True)
    assert forced["config"]["action"] == "update"
    apply_install(forced)
    config = json.loads(layout["config_path"].read_text(encoding="utf-8"))
    assert (config["default_lane"], config["default_workspace"]) == ("terra", str(layout["workspace"].resolve()))


def test_existing_host_profile_for_this_computer_is_kept(layout: dict) -> None:
    mine = json.loads((DEFAULT_HOSTS_DIR / "hosta.json").read_text(encoding="utf-8"))
    mine.update(name="work", computer_names=["MYPC"], launchers=["hub"])
    (layout["hosts_dir"] / "work.json").write_text(json.dumps(mine), encoding="utf-8")
    plan = _plan(layout, _scan(codex=True))
    assert (plan["host_profile"]["action"], Path(plan["host_profile"]["path"]).name) == ("keep", "work.json")
    forced = _plan(layout, _scan(codex=True), force_host=True)
    assert (forced["host_profile"]["action"], Path(forced["host_profile"]["path"]).name) == ("replace", "work.json")


def test_dry_run_plan_writes_nothing_and_flags_sign_in(layout: dict) -> None:
    scan = _scan(codex=True)
    scan["agents"]["codex"]["signed_in"] = "not_signed_in"
    before = sorted(p.name for p in layout["hosts_dir"].iterdir())
    plan = _plan(layout, scan)
    assert sorted(p.name for p in layout["hosts_dir"].iterdir()) == before
    assert not layout["state_root"].exists()
    assert plan["sign_in_needed"] == ["codex: not signed in; run `codex login`"]


def test_refuses_to_write_key_like_fields(layout: dict) -> None:
    config = json.loads(layout["config_path"].read_text(encoding="utf-8"))
    config["api_key"] = "x"
    layout["config_path"].write_text(json.dumps(config), encoding="utf-8")
    with pytest.raises(ValueError, match="key-like"):
        _plan(layout, _scan(codex=True))


def test_profile_named_like_this_computer_but_for_another_is_not_overwritten(layout: dict) -> None:
    other = json.loads((DEFAULT_HOSTS_DIR / "hosta.json").read_text(encoding="utf-8"))
    other.update(name="mypc", computer_names=["SOMEONE-ELSE"])
    (layout["hosts_dir"] / "mypc.json").write_text(json.dumps(other), encoding="utf-8")
    plan = _plan(layout, _scan(codex=True))
    assert (plan["host_profile"]["action"], Path(plan["host_profile"]["path"]).name) == ("create", "mypc-2.json")
    apply_install(plan)
    assert json.loads((layout["hosts_dir"] / "mypc.json").read_text(encoding="utf-8")) == other


def test_malformed_config_stops_the_install(layout: dict) -> None:
    layout["config_path"].write_text("{ not json", encoding="utf-8")
    with pytest.raises(ValueError, match="not a readable JSON object"):
        _plan(layout, _scan(codex=True))
    assert layout["config_path"].read_text(encoding="utf-8") == "{ not json"


def test_placeholder_workspace_with_other_customisation_counts_as_customised(layout: dict) -> None:
    config = json.loads(layout["config_path"].read_text(encoding="utf-8"))
    config["default_lane"] = "terra"   # workspace still the placeholder
    layout["config_path"].write_text(json.dumps(config), encoding="utf-8")
    assert _plan(layout, _scan(codex=True))["config"]["action"] == "keep"


def test_pause_changed_after_planning_is_left_alone(layout: dict) -> None:
    apply_install(_plan(layout, _scan(codex=True)))
    later = _plan(layout, _scan(codex=True, claude=True))   # plans to clear the claude lanes
    pause_dir = layout["state_root"] / ".dispatch"
    pauses = load_lane_pauses(pause_dir)
    pauses["sonnet"] = {"lane": "sonnet", "paused_reason": "model_mismatch", "job": "job-9"}  # changed meanwhile
    (pause_dir / "lane_pauses.json").write_text(json.dumps(pauses), encoding="utf-8")
    apply_install(later)
    assert load_lane_pauses(pause_dir)["sonnet"]["paused_reason"] == "model_mismatch"


def _shells() -> list[str]:
    return [exe for exe in (shutil.which("pwsh"), shutil.which("powershell.exe")) if exe]


def _digest(paths: list[Path]) -> str:
    h = hashlib.sha256()
    for path in paths:
        for item in sorted(path.rglob("*")) if path.is_dir() else [path]:
            if item.is_file():
                h.update(str(item).encode() + item.read_bytes())
    return h.hexdigest()


@pytest.mark.skipif(not _shells(), reason="no PowerShell available")
@pytest.mark.parametrize("shell", _shells())
def test_install_ps1_dry_run_plans_and_writes_nothing(shell: str, tmp_path: Path) -> None:
    watched = [HUB_ROOT / "hosts", HUB_ROOT / "config.json", REPO_ROOT / "state"]
    before = _digest(watched)
    proc = subprocess.run([shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(INSTALL_SCRIPT),
                           "-DryRun", "-Workspace", str(tmp_path)],
                          capture_output=True, text=True, encoding="utf-8", check=False, timeout=600)
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["dry_run"] is True
    assert payload["workspace"] == str(tmp_path)
    assert payload["prerequisites"]["python"]["version"].startswith("3.")
    plan = payload["install_plan"]
    assert plan["host_profile"]["action"] in ("create", "keep")
    assert plan["config"]["content"].get("default_workspace")
    assert payload["verification"]["selftest"]["exit_code"] == 0
    assert payload["verification"]["registry_check"]["exit_code"] == 0
    assert any("orchestration-quickstart" in step for step in payload["next_steps"])
    assert _digest(watched) == before
