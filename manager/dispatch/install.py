"""Set up Agent Manager on this machine: host profile, hub config and lane pauses.

Run by the root ``install.ps1`` (``py -3.11 -B -m dispatch.install``). It scans for the
provider CLIs (read-only; sign-in state comes from each CLI's own status command, never
from credential files), then plans:

- a host profile ``manager/hosts/<computer>.json`` from ``templates/host.example.json``,
  matched to COMPUTERNAME (an existing profile for this computer is kept unless forced);
- ``manager/config.json``: the default workspace and the CLI executables. A config that is
  still the shipped template (or still has the placeholder workspace) is filled in; a
  customised one is kept unless forced;
- runtime pauses (``<state_root>/.dispatch/lane_pauses.json``, reason ``no_cli``) for lanes
  whose CLI is missing. Pauses it set earlier are cleared once the CLI is found; pauses
  from anything else are left alone.

``--dry-run`` writes nothing. Nothing here writes keys or tokens.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
from pathlib import Path
import re
import sys
from typing import Any, Mapping

from . import DEFAULT_HUB_CONFIG_PATH, DEFAULT_HOSTS_DIR, DEFAULT_LANES_PATH, HUB_ROOT
from .agents_scan import AGENT_PRODUCTS, build_executables_block, evaluate_lane_availability, scan_agents
from .state import atomic_write_json, dispatch_lock, load_lane_pauses
from .user_lanes import find_forbidden_api_key_fields

REPO_ROOT = HUB_ROOT.parent
TEMPLATES_DIR = REPO_ROOT / "templates"
DEFAULT_STATE_ROOT = REPO_ROOT / "state"
PLACEHOLDER_WORKSPACE = "REPLACE_WITH_YOUR_WORKSPACE_ROOT"
PAUSE_REASON = "no_cli"
PAUSE_OWNER = "install"
SIGN_IN_COMMANDS = {"claude": "claude auth login", "codex": "codex login", "agy": "agy (sign in from the app)",
                    "vibe": "vibe --setup"}


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def host_name_for(computer_name: str) -> str:
    """File and profile name for a computer: lower case, letters, digits and dashes."""
    return re.sub(r"[^a-z0-9-]+", "-", computer_name.strip().lower()).strip("-") or "host"


def find_host_profile(hosts_dir: Path, computer_name: str) -> Path | None:
    """The host profile whose computer_names include this computer, if any."""
    wanted = computer_name.strip().upper()
    for path in sorted(Path(hosts_dir).glob("*.json")):
        data = _read_json(path) or {}
        names = data.get("computer_names") or []
        if isinstance(names, list) and any(str(name).strip().upper() == wanted for name in names):
            return path
    return None


def _free_host_path(hosts_dir: Path, name: str) -> Path:
    """hosts/<name>.json, or <name>-2.json ... when another computer's profile has that name."""
    path, n = hosts_dir / f"{name}.json", 2
    while path.exists():
        path, n = hosts_dir / f"{name}-{n}.json", n + 1
    return path


def _is_template_config(current: Mapping[str, Any], template: Mapping[str, Any]) -> bool:
    """Still the shipped config apart from the two fields the installer fills in."""
    def strip(cfg: Mapping[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in cfg.items() if k not in ("default_workspace", "executables")}
    return strip(current) == strip(template) and current.get("default_workspace") in (
        template.get("default_workspace"), PLACEHOLDER_WORKSPACE)


def _assert_no_keys(label: str, value: Mapping[str, Any]) -> None:
    errors = find_forbidden_api_key_fields(dict(value), "$")
    if errors:
        raise ValueError(f"Refusing to write {label}: it contains key-like fields ({errors[0].path})")


def plan_install(
    scan: Mapping[str, Any],
    *,
    computer_name: str,
    workspace: str | Path | None = None,
    state_root: str | Path = DEFAULT_STATE_ROOT,
    hosts_dir: Path = DEFAULT_HOSTS_DIR,
    config_path: Path = DEFAULT_HUB_CONFIG_PATH,
    lanes_path: Path = DEFAULT_LANES_PATH,
    templates_dir: Path = TEMPLATES_DIR,
    force_host: bool = False,
    force_config: bool = False,
) -> dict[str, Any]:
    """Work out everything the install would change, without writing anything."""
    actions: list[str] = []
    state_root = Path(state_root).resolve()
    agents_in = scan.get("agents") or {}
    agents = {
        product: {
            "installed": bool((agents_in.get(product) or {}).get("installed")),
            "path": (agents_in.get(product) or {}).get("path"),
            "signed_in": (agents_in.get(product) or {}).get("signed_in") or "unknown",
            "sign_in_detail": (agents_in.get(product) or {}).get("sign_in_detail"),
        }
        for product in AGENT_PRODUCTS
    }

    # Host profile
    existing_host = find_host_profile(hosts_dir, computer_name)
    template_host = _read_json(Path(templates_dir) / "host.example.json")
    if template_host is None:
        raise ValueError(f"Missing template: {Path(templates_dir) / 'host.example.json'}")
    launchers = ["hub"]
    if scan.get("vibe_root") and agents["vibe"]["installed"]:
        launchers.append("vibe")
    new_host = dict(template_host)
    new_host.update(name=host_name_for(computer_name), computer_names=[computer_name.strip().upper()],
                    state_root=str(state_root), launchers=launchers,
                    vibe_root=scan.get("vibe_root"))
    if existing_host is not None and not force_host:
        host_action, host_path = "keep", existing_host
        host_content = _read_json(existing_host) or new_host
        actions.append(f"Keep the existing host profile {existing_host.name} for {computer_name}")
        if "localscout" in host_content.get("launchers", ()) or host_content.get("localscout_root"):
            actions.append("Legacy LocalScout host configuration: remove localscout from launchers and remove localscout_root; use forth.exe agent or configure an enabled lane")
    else:
        host_path = existing_host or _free_host_path(Path(hosts_dir), new_host["name"])
        host_action = "replace" if existing_host is not None else "create"
        if existing_host is None:
            new_host["name"] = host_path.stem
        host_content = new_host
        actions.append(f"{host_action.capitalize()} host profile {host_path.name} "
                       f"(state_root {state_root}, launchers {', '.join(launchers)})")

    # Hub config
    template_cfg = _read_json(Path(templates_dir) / "config.example.json")
    if template_cfg is None:
        raise ValueError(f"Missing template: {Path(templates_dir) / 'config.example.json'}")
    current_cfg = None
    if Path(config_path).exists():
        current_cfg = _read_json(config_path)
        if current_cfg is None:
            raise ValueError(f"{config_path} exists but is not a readable JSON object; fix or move it first")
    workspace_path = str(Path(workspace).resolve()) if workspace else None
    if current_cfg is None:
        config_action, base_cfg, reason = "create", dict(template_cfg), "no config yet"
    elif _is_template_config(current_cfg, template_cfg):
        config_action, base_cfg, reason = "fill", dict(current_cfg), "config is still the shipped template"
    elif force_config:
        config_action, base_cfg, reason = "update", dict(current_cfg), "customised config, update forced"
    else:
        config_action, base_cfg, reason = "keep", dict(current_cfg), "customised config kept"
    config_content = dict(base_cfg)
    if config_action != "keep":
        if workspace_path is None and config_content.get("default_workspace") in (None, "", PLACEHOLDER_WORKSPACE):
            raise ValueError("A default workspace is needed to fill in config.json (--workspace)")
        if workspace_path is not None:
            config_content["default_workspace"] = workspace_path
        executables = {k: v for k, v in (config_content.get("executables") or {}).items()
                       if isinstance(v, str) and Path(v).is_file()}
        executables.update(build_executables_block(scan))
        config_content["executables"] = executables
        actions.append(f"{config_action.capitalize()} {Path(config_path).name}: default_workspace "
                       f"{config_content.get('default_workspace')}, executables for "
                       f"{', '.join(sorted(executables)) or 'none found'}")
    else:
        actions.append(f"Keep {Path(config_path).name} ({reason}; use --force-config to update it)")
    _assert_no_keys("the host profile", host_content)
    _assert_no_keys("config.json", config_content)

    # Lanes: pause the ones whose CLI is missing
    lanes_data = _read_json(lanes_path) or {}
    availability = evaluate_lane_availability(scan, lanes_data=lanes_data, hub_config=config_content,
                                              host_config=host_content)
    no_cli = sorted(lane for lane, info in availability.items()
                    if str(info.get("reason") or "").startswith("not_on_host: missing executable"))
    available = sorted(lane for lane, info in availability.items()
                       if info.get("available_on_host") and "pseudo" not in info)
    pause_dir = Path(host_content.get("state_root") or state_root) / ".dispatch"
    pauses = load_lane_pauses(pause_dir)
    owned = {lane for lane, info in pauses.items()
             if info.get("job") == PAUSE_OWNER and info.get("paused_reason") == PAUSE_REASON}
    add = [lane for lane in no_cli if lane not in pauses]
    clear = sorted(owned - set(no_cli))
    if add:
        actions.append(f"Pause lanes with no CLI ({PAUSE_REASON}): {', '.join(add)}")
    if clear:
        actions.append(f"Clear {PAUSE_REASON} pauses, CLI now found: {', '.join(clear)}")

    sign_in = [f"{product}: not signed in; run `{SIGN_IN_COMMANDS[product]}`"
               for product, info in agents.items() if info["installed"] and info["signed_in"] == "not_signed_in"]
    return {
        "schema": "dispatch.install_plan.v1",
        "computer_name": computer_name,
        "agents": agents,
        "host_profile": {"path": str(host_path), "action": host_action, "content": host_content},
        "config": {"path": str(config_path), "action": config_action, "reason": reason, "content": config_content},
        "workspace": {"path": config_content.get("default_workspace"),
                      "exists": bool(config_content.get("default_workspace"))
                      and Path(str(config_content.get("default_workspace"))).is_dir()},
        "lane_pauses": {"path": str(pause_dir / "lane_pauses.json"), "add": add, "clear": clear},
        "lanes": {"available": available, "paused_no_cli": no_cli},
        "sign_in_needed": sign_in,
        "actions": actions,
    }


def apply_install(plan: Mapping[str, Any], *, now: dt.datetime | None = None) -> list[str]:
    """Write what the plan says. Returns the files written."""
    written: list[str] = []
    host = plan["host_profile"]
    if host["action"] in ("create", "replace"):
        path = Path(host["path"])
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(host["content"], indent=2) + "\n", encoding="utf-8")
        written.append(str(path))
    config = plan["config"]
    if config["action"] in ("create", "fill", "update"):
        path = Path(config["path"])
        path.write_text(json.dumps(config["content"], indent=2) + "\n", encoding="utf-8")
        written.append(str(path))
    state_root = Path(host["content"]["state_root"])
    pause_dir = Path(plan["lane_pauses"]["path"]).parent
    pause_dir.mkdir(parents=True, exist_ok=True)
    pauses_plan = plan["lane_pauses"]
    if pauses_plan["add"] or pauses_plan["clear"]:
        stamp = (now or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        with dispatch_lock(pause_dir):
            # Re-check under the lock: never clear or replace a pause someone else set meanwhile.
            pauses = load_lane_pauses(pause_dir)
            for lane in pauses_plan["clear"]:
                entry = pauses.get(lane) or {}
                if entry.get("job") == PAUSE_OWNER and entry.get("paused_reason") == PAUSE_REASON:
                    del pauses[lane]
            for lane in pauses_plan["add"]:
                if lane not in pauses:
                    pauses[lane] = {"lane": lane, "paused_reason": PAUSE_REASON, "job": PAUSE_OWNER,
                                    "paused_at": stamp}
            atomic_write_json(pause_dir / "lane_pauses.json", pauses)
        written.append(str(pause_dir / "lane_pauses.json"))
    if not state_root.is_dir():
        state_root.mkdir(parents=True, exist_ok=True)
    return written


def _print_text(plan: Mapping[str, Any], written: list[str] | None) -> None:
    print(f"Agent Manager setup for {plan['computer_name']}" + (" (dry run)" if written is None else ""))
    for product, info in plan["agents"].items():
        state = "missing" if not info["installed"] else f"found, sign-in {info['signed_in']}"
        print(f"  {product}: {state}")
    for action in plan["actions"]:
        print(f"  - {action}")
    for note in plan["sign_in_needed"]:
        print(f"  ! {note}")
    if not plan["workspace"]["exists"]:
        print(f"  ! default workspace does not exist yet: {plan['workspace']['path']}")
    if written:
        print("Wrote: " + ", ".join(written))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="dispatch.install", description=__doc__.splitlines()[0])
    parser.add_argument("--workspace", default=None, help="Default workspace (the folder your projects are in).")
    parser.add_argument("--computer-name", default=None, help="Defaults to COMPUTERNAME.")
    parser.add_argument("--state-root", default=str(DEFAULT_STATE_ROOT), help="Where Agent Manager keeps its state.")
    parser.add_argument("--force-host", action="store_true", help="Replace this computer's existing host profile.")
    parser.add_argument("--force-config", action="store_true", help="Update a customised config.json.")
    parser.add_argument("--dry-run", action="store_true", help="Show the plan; write nothing.")
    parser.add_argument("--json", action="store_true", help="Print the plan as JSON.")
    args = parser.parse_args(argv)
    computer = args.computer_name or os.environ.get("COMPUTERNAME") or "localhost"
    try:
        scan = scan_agents(hub_config_path=DEFAULT_HUB_CONFIG_PATH, lanes_path=None)
        plan = plan_install(scan, computer_name=computer, workspace=args.workspace, state_root=args.state_root,
                            force_host=args.force_host, force_config=args.force_config)
        written = None if args.dry_run else apply_install(plan)
    except (OSError, ValueError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}) if args.json else f"Setup failed: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps({**plan, "dry_run": args.dry_run, "written": written or []}, indent=2))
    else:
        _print_text(plan, written)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
