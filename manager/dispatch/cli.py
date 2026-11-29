"""Command-line interface for the sub-agent dispatcher (Phases P1-P4)."""

from __future__ import annotations

import argparse
import getpass
import json
import os
from pathlib import Path
import shlex
import sys
from typing import Any, Mapping, Sequence

from . import (
    DEFAULT_HOSTS_DIR,
    DEFAULT_HUB_CONFIG_PATH,
    DEFAULT_LANES_PATH,
    HUB_ROOT,
    RENDERED_DIR,
)
from .bench import (
    BENCH_ROWS,
    DEFAULT_BENCH_DIR,
    build_model_usage_chart,
    discover_bench_tasks,
    render_model_usage_chart_markdown,
    run_bench,
)
from .engine import (
    DispatcherConfigError,
    RecursionGuardError,
    check_recursion_guard,
    drain_queue,
    get_status,
    note_packet,
    resubmit_packet,
    spawn_detached_submit,
    submit_packet,
)
from .keys import (
    KeyStoreError,
    delete_key,
    list_configured_providers,
    set_key,
)
from .ledger import generate_report, import_all_sources, read_events
from .packaging import build_package, run_selftest, run_uninstall
from .planner import (
    build_assignment_table,
    execute_approved_plan,
    extract_core_plan,
    run_plan_workflow,
    validate_plan_v1,
)
from .pools import (
    POOL_STATES,
    dispatch_state_dir,
    evaluate_all_pools,
    load_pools,
    load_runtime_context,
    parse_iso_datetime,
    probe_pool,
    save_pools,
    set_pool_manual,
    utc_now,
)
from .projects import (
    add_project,
    add_project_check,
    list_projects_status,
    load_projects_registry,
    remove_project,
    set_projects_enforced,
)
from .registry import USER_CHAT_LAUNCHERS, is_pseudo_lane, resolve_host, validate_registry
from .render import check_rendered, write_rendered
from .roles import ROLE_NAMES, resolve_role, show_roles_status
from .route import (
    DEFAULT_CHECKS_DIR,
    DEFAULT_HUB_JOBS_DIR,
    apply_lane_pauses,
    dry_run_route,
    inspect_git_workspace,
    load_workspace_checks,
)
from .state import LockTimeoutError

_NOTE_OUTCOMES = (
    "pass",
    "reasoning_failure",
    "scope_failure",
    "handback",
    "infrastructure_failure",
    "quota",
)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="dispatch",
        description="Deterministic sub-agent dispatcher CLI.",
        allow_abbrev=False,
    )
    parser.add_argument(
        "--host",
        default=None,
        help="Override host selection (defaults to COMPUTERNAME).",
    )
    top_sub = parser.add_subparsers(dest="group", required=True)

    index_parser = top_sub.add_parser("index", help="Index tracked Python and Forth sources offline.")
    index_sub = index_parser.add_subparsers(dest="action", required=True)
    for action in ("build", "status", "find", "refs", "summary"):
        command = index_sub.add_parser(action)
        command.add_argument("--workspace", type=Path, default=None, help="Git workspace to index (defaults to the current Git root).")
        command.add_argument("--state-dir", type=Path, default=None, help="Dispatcher state directory; defaults to manager/.dispatch.")
        if action in ("find", "refs"):
            command.add_argument("name")
        if action == "summary":
            command.add_argument("path", nargs="?", default=None, help="Optional relative source path.")

    reg_parser = top_sub.add_parser("registry", help="Validate, inspect, and render lanes.json.", allow_abbrev=False)
    reg_sub = reg_parser.add_subparsers(dest="action", required=True)

    def add_common_paths(sub: argparse.ArgumentParser) -> None:
        sub.add_argument(
            "--host",
            default=argparse.SUPPRESS,
            help="Override host selection (defaults to COMPUTERNAME).",
        )
        sub.add_argument("--lanes", type=Path, default=DEFAULT_LANES_PATH, help="Path to lanes.json.")
        sub.add_argument(
            "--hub-config",
            type=Path,
            default=DEFAULT_HUB_CONFIG_PATH,
            help="Path to worker-hub config.json.",
        )
        sub.add_argument("--hosts-dir", type=Path, default=DEFAULT_HOSTS_DIR, help="Path to hosts directory.")

    chk = reg_sub.add_parser("check", help="Validate lanes.json, hub config, and host configs.", allow_abbrev=False)
    add_common_paths(chk)
    chk.add_argument(
        "--user-lanes",
        type=Path,
        default=None,
        help="Optional path to lanes.user.json overlay (defaults to lanes.user.json beside lanes.json if present).",
    )
    chk.add_argument("--json", action="store_true", help="Emit machine-readable JSON output.")

    rnd = reg_sub.add_parser("render", help="Render lane and route tables into dispatch/rendered/.", allow_abbrev=False)
    add_common_paths(rnd)
    rnd.add_argument("--out-dir", type=Path, default=RENDERED_DIR, help="Output directory for rendered files.")
    rnd.add_argument(
        "--check",
        action="store_true",
        help="Verify rendered files match lanes.json without modifying them.",
    )

    show = reg_sub.add_parser("show", help="Show resolved lanes and availability for the active host.", allow_abbrev=False)
    add_common_paths(show)
    show.add_argument(
        "--user-lanes",
        type=Path,
        default=None,
        help="Optional path to lanes.user.json overlay (defaults to lanes.user.json beside lanes.json if present).",
    )
    show.add_argument("--json", action="store_true", help="Emit machine-readable JSON output.")

    pools_parser = top_sub.add_parser("pools", help="Inspect, set, and probe provider pools.", allow_abbrev=False)
    pools_sub = pools_parser.add_subparsers(dest="action", required=True)

    def add_pool_paths(sub: argparse.ArgumentParser) -> None:
        add_common_paths(sub)
        sub.add_argument(
            "--user-lanes",
            type=Path,
            default=None,
            help="Optional path to lanes.user.json overlay (defaults to lanes.user.json beside lanes.json if present).",
        )
        sub.add_argument("--state-dir", type=Path, default=None, help="Override dispatcher state directory (.dispatch).")
        sub.add_argument("--ledger", type=Path, default=None, help="Override ledger.jsonl path for spend checks.")
        sub.add_argument("--json", action="store_true", help="Emit machine-readable JSON output.")

    pshow = pools_sub.add_parser("show", help="Show evaluated state of all configured pools.", allow_abbrev=False)
    add_pool_paths(pshow)

    pset = pools_sub.add_parser("set", help="Manually set pool state, usage percentages, or reset window.", allow_abbrev=False)
    add_pool_paths(pset)
    pset.add_argument("pool", help="Pool name (e.g. anthropic, chatgpt, google, mistral, local).")
    pset.add_argument("--state", choices=POOL_STATES, default=None, help="Explicit pool state.")
    pset.add_argument("--pct-5h", type=float, default=None, help="5-hour usage percentage (0-100).")
    pset.add_argument("--pct-week", type=float, default=None, help="Weekly usage percentage (0-100).")
    pset.add_argument("--until", default=None, help="ISO-8601 reset timestamp for exhausted state.")
    pset.add_argument("--reset-in", default=None, help="Relative duration until reset (e.g. 4h44m30s, 90m).")
    pset.add_argument("--spent-usd", type=float, default=None, help="Manual daily USD spend override (dollar pools).")
    pset.add_argument("--job", default=None, help="Optional associated job id.")
    pset.add_argument("--note", default=None, help="Optional diagnostic note.")
    pset.add_argument("--clear", action="store_true", help="Reset pool back to unknown.")

    pprobe = pools_sub.add_parser("probe", help="Probe a pool (mocked until P5) and update pools.json.", allow_abbrev=False)
    add_pool_paths(pprobe)
    pprobe.add_argument("pool", help="Pool name to probe.")
    pprobe.add_argument("--lane", default=None, help="Override probe lane.")
    pprobe.add_argument(
        "--mock-outcome",
        choices=("ok", "quota", "infrastructure_failure"),
        default="ok",
        help="Mock probe outcome for P2-P4 testing (default: ok).",
    )
    pprobe.add_argument("--mock-stdout", default="", help="Optional mock stdout payload for parser testing.")
    pprobe.add_argument("--mock-stderr", default="", help="Optional mock stderr payload for parser testing.")
    pprobe.add_argument("--dry-run", action="store_true", help="Do not persist pools.json.")

    route_parser = top_sub.add_parser("route", help="Deterministically route a packet without launching.", allow_abbrev=False)
    add_pool_paths(route_parser)
    route_parser.add_argument("--packet", type=Path, required=True, help="Path to packet.v1 JSON file.")
    route_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the routing decision without launching any worker.",
    )
    route_parser.add_argument(
        "--hub-jobs-dir",
        type=Path,
        default=DEFAULT_HUB_JOBS_DIR,
        help="Override worker-hub jobs directory for direct-job overlap checks.",
    )
    route_parser.add_argument(
        "--checks-dir",
        type=Path,
        default=DEFAULT_CHECKS_DIR,
        help="Override dispatch/checks directory.",
    )
    route_parser.add_argument(
        "--history",
        type=Path,
        default=None,
        help="Optional JSON file containing prior attempt history list.",
    )
    route_parser.add_argument(
        "--gate",
        action="append",
        default=[],
        help="Mark a spec gate as passed (repeatable, e.g. --gate bakeoff:M10).",
    )
    route_parser.add_argument(
        "--wave-size",
        type=int,
        default=1,
        help="Number of jobs in the planned wave (default: 1).",
    )
    dirty_grp = route_parser.add_mutually_exclusive_group()
    dirty_grp.add_argument("--dirty", action="store_true", help="Treat workspace git tree as dirty.")
    dirty_grp.add_argument("--clean", action="store_true", help="Treat workspace git tree as clean.")

    submit_parser = top_sub.add_parser("submit", help="Route and execute a work packet.", allow_abbrev=False)
    add_pool_paths(submit_parser)
    submit_parser.add_argument("packet_pos", nargs="?", type=Path, default=None, help="Path to packet.v1 JSON file.")
    submit_parser.add_argument("--packet", type=Path, default=None, help="Path to packet.v1 JSON file.")
    submit_parser.add_argument("--wait", action="store_true", help="Run synchronously and wait for completion.")
    submit_parser.add_argument(
        "--hub-jobs-dir",
        type=Path,
        default=DEFAULT_HUB_JOBS_DIR,
        help="Override worker-hub jobs directory.",
    )
    submit_parser.add_argument(
        "--checks-dir",
        type=Path,
        default=DEFAULT_CHECKS_DIR,
        help="Override dispatch/checks directory.",
    )
    submit_parser.add_argument(
        "--gate",
        action="append",
        default=[],
        help="Mark a spec gate as passed (repeatable).",
    )
    submit_parser.add_argument(
        "--wave-size",
        type=int,
        default=1,
        help="Number of jobs in the planned wave (default: 1).",
    )
    submit_parser.add_argument(
        "--keys-dir",
        type=Path,
        default=None,
        help="Override DPAPI keystore directory.",
    )
    submit_parser.add_argument(
        "--plan",
        type=Path,
        default=None,
        help="Path to an approved plan.v1 JSON file (or plan workflow bundle).",
    )
    submit_parser.add_argument(
        "--steps",
        type=str,
        default=None,
        help="Comma-separated step IDs to execute from --plan.",
    )
    submit_parser.add_argument(
        "--all",
        action="store_true",
        help="Execute all steps in --plan.",
    )
    submit_parser.add_argument(
        "--pin",
        action="append",
        default=[],
        help="Pin a plan step to a specific lane (step_id=lane_id, repeatable).",
    )
    submit_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview --plan assignment table without launching workers.",
    )
    submit_parser.add_argument(
        "--workspace",
        type=Path,
        default=None,
        help="Override workspace directory for --plan execution or dry-run.",
    )

    status_parser = top_sub.add_parser("status", help="Show packet status or queue/running overview (reaps stale runs).", allow_abbrev=False)
    add_pool_paths(status_parser)
    status_parser.add_argument("packet_id", nargs="?", default=None, help="Optional packet ID to inspect.")
    status_parser.add_argument(
        "--hub-jobs-dir",
        type=Path,
        default=DEFAULT_HUB_JOBS_DIR,
        help="Override worker-hub jobs directory.",
    )
    status_parser.add_argument(
        "--checks-dir",
        type=Path,
        default=DEFAULT_CHECKS_DIR,
        help="Override dispatch/checks directory.",
    )
    status_parser.add_argument(
        "--now",
        default=None,
        help="Override current UTC timestamp (ISO-8601) for deterministic status evaluation.",
    )

    note_parser = top_sub.add_parser("note", help="Record outcome verification in both dispatcher and hub ledgers.", allow_abbrev=False)
    add_pool_paths(note_parser)
    note_parser.add_argument("packet_id", nargs="?", help="Packet ID to note.")
    note_parser.add_argument("--run", type=Path, default=None, help="Run file to review.")
    note_parser.add_argument("--step", default=None, help="Run step ID to review.")
    note_parser.add_argument("--outcome", choices=_NOTE_OUTCOMES, required=True, help="Verified outcome.")
    note_parser.add_argument("--verification", required=True, help="Evidence / checks run and their results.")
    note_parser.add_argument("--notes", default="", help="Optional reviewer notes.")
    note_parser.add_argument("--by", default="coordinator", help="Reviewer identity (default: coordinator).")
    note_parser.add_argument("--attempt", default=None, help="Optional specific attempt_id (defaults to latest).")
    note_parser.add_argument(
        "--hub-jobs-dir",
        type=Path,
        default=DEFAULT_HUB_JOBS_DIR,
        help="Override worker-hub jobs directory.",
    )

    resubmit_parser = top_sub.add_parser("resubmit", help="Resubmit an existing packet with its prior ledger history.", allow_abbrev=False)
    add_pool_paths(resubmit_parser)
    resubmit_parser.add_argument("packet_id", help="Existing packet ID to resubmit.")
    resubmit_parser.add_argument("--wait", action="store_true", help="Run synchronously and wait for completion.")
    resubmit_parser.add_argument("--resume", action="store_true", help="Continue the prior worker session when possible.")
    resubmit_parser.add_argument("--message-file", type=Path, default=None, help="File containing the message for the resumed worker.")
    resubmit_parser.add_argument(
        "--hub-jobs-dir",
        type=Path,
        default=DEFAULT_HUB_JOBS_DIR,
        help="Override worker-hub jobs directory.",
    )
    resubmit_parser.add_argument(
        "--checks-dir",
        type=Path,
        default=DEFAULT_CHECKS_DIR,
        help="Override dispatch/checks directory.",
    )
    resubmit_parser.add_argument(
        "--gate",
        action="append",
        default=[],
        help="Mark a spec gate as passed (repeatable).",
    )
    resubmit_parser.add_argument(
        "--keys-dir",
        type=Path,
        default=None,
        help="Override DPAPI keystore directory.",
    )

    drain_parser = top_sub.add_parser("drain", help="Reap stale runs and route queued packets whose wake_at has passed.", allow_abbrev=False)
    add_pool_paths(drain_parser)
    drain_parser.add_argument(
        "--hub-jobs-dir",
        type=Path,
        default=DEFAULT_HUB_JOBS_DIR,
        help="Override worker-hub jobs directory.",
    )
    drain_parser.add_argument(
        "--checks-dir",
        type=Path,
        default=DEFAULT_CHECKS_DIR,
        help="Override dispatch/checks directory.",
    )
    drain_parser.add_argument(
        "--gate",
        action="append",
        default=[],
        help="Mark a spec gate as passed (repeatable).",
    )
    drain_parser.add_argument(
        "--keys-dir",
        type=Path,
        default=None,
        help="Override DPAPI keystore directory.",
    )

    report_parser = top_sub.add_parser("report", help="Summarize local and reachable peer ledgers per lane and shape.", allow_abbrev=False)
    add_pool_paths(report_parser)
    report_parser.add_argument(
        "--peer-ledger",
        action="append",
        default=None,
        help="Override peer ledger paths (repeatable; defaults to host config peer_ledgers).",
    )

    ledger_parser = top_sub.add_parser("ledger", help="Ledger inspection and legacy log importers.", allow_abbrev=False)
    ledger_sub = ledger_parser.add_subparsers(dest="action", required=True)
    limp = ledger_sub.add_parser("import", help="Idempotently import legacy hub/terra/agy/vibe/localscout logs.", allow_abbrev=False)
    add_pool_paths(limp)
    limp.add_argument("--hub-jobs-dir", type=Path, default=None, help="Path to worker-hub jobs directory.")
    limp.add_argument("--terra-audit", type=Path, default=None, help="Path to .terra-worker/audit.jsonl.")
    limp.add_argument("--agy-ledger", type=Path, default=None, help="Path to .agy-worker/ledger.jsonl.")
    limp.add_argument("--vibe-ledger", type=Path, default=None, help="Path to .vibe-worker/ledger.jsonl.")
    limp.add_argument("--localscout-calls", type=Path, default=None, help="Path to LocalScout runtime/model-calls.jsonl.")
    limp.add_argument("--dry-run", action="store_true", help="Compute import counts without appending to ledger.jsonl.")

    keys_parser = top_sub.add_parser(
        "keys",
        help="Manage per-user Windows DPAPI API keys.",
        allow_abbrev=False,
    )
    keys_sub = keys_parser.add_subparsers(dest="action", required=True)

    kset = keys_sub.add_parser(
        "set",
        help="Encrypt and store an API key via DPAPI (never via CLI args).",
        allow_abbrev=False,
    )
    kset.add_argument("provider", help="Provider identifier (e.g. deepseek, meta-muse).")
    kset_src = kset.add_mutually_exclusive_group()
    kset_src.add_argument("--env", dest="env_var", default=None, help="Read secret from the named environment variable.")
    kset_src.add_argument("--stdin", action="store_true", help="Read secret from standard input.")
    kset.add_argument("--keys-dir", type=Path, default=None, help="Override DPAPI keystore directory.")
    kset.add_argument("--json", action="store_true", help="Emit machine-readable JSON output.")

    kdel = keys_sub.add_parser(
        "delete",
        help="Remove a stored API key for a provider.",
        allow_abbrev=False,
    )
    kdel.add_argument("provider", help="Provider identifier.")
    kdel.add_argument("--keys-dir", type=Path, default=None, help="Override DPAPI keystore directory.")
    kdel.add_argument("--json", action="store_true", help="Emit machine-readable JSON output.")

    klist = keys_sub.add_parser(
        "list",
        help="List configured provider identifiers (no secrets).",
        allow_abbrev=False,
    )
    klist.add_argument("--keys-dir", type=Path, default=None, help="Override DPAPI keystore directory.")
    klist.add_argument("--json", action="store_true", help="Emit machine-readable JSON output.")

    projects_parser = top_sub.add_parser(
        "projects",
        help="Manage registered project workspaces and user-defined named checks.",
        allow_abbrev=False,
    )
    projects_sub = projects_parser.add_subparsers(dest="action", required=True)

    plist = projects_sub.add_parser("list", help="List registered projects with live git and check status.", allow_abbrev=False)
    add_pool_paths(plist)
    plist.add_argument("--checks-dir", type=Path, default=DEFAULT_CHECKS_DIR, help="Override dispatch/checks directory.")
    plist.add_argument("--hub-jobs-dir", type=Path, default=DEFAULT_HUB_JOBS_DIR, help="Override worker-hub jobs directory.")

    padd = projects_sub.add_parser("add", help="Register a workspace directory in projects.json.", allow_abbrev=False)
    add_pool_paths(padd)
    padd.add_argument("path", type=Path, help="Workspace directory path to register.")
    padd.add_argument("--name", default=None, help="Optional unique project name/slug (defaults to folder basename).")
    padd.add_argument("--checks-file", type=Path, default=None, help="Optional explicit checks JSON path for this project.")

    prem = projects_sub.add_parser("remove", help="Unregister a project by name or directory path.", allow_abbrev=False)
    add_pool_paths(prem)
    prem.add_argument("identifier", help="Registered project name or directory path.")

    pchk = projects_sub.add_parser("add-check", help="Define a user-created named check for a registered project.", allow_abbrev=False)
    add_pool_paths(pchk)
    pchk.add_argument("identifier", help="Registered project name or directory path.")
    pchk.add_argument("check_name", help="Safe check identifier (e.g. unit, lint, build).")
    pchk.add_argument("--cmd", nargs="+", required=True, help="Command string or argv tokens for the check.")
    pchk.add_argument("--cwd", default=".", help="Working directory relative to workspace (default: .).")
    pchk.add_argument("--timeout-s", type=float, default=60.0, help="Check timeout in seconds (default: 60).")
    pchk.add_argument("--checks-dir", type=Path, default=DEFAULT_CHECKS_DIR, help="Override dispatch/checks directory.")

    penf = projects_sub.add_parser("enforce", help="Enable or disable registered-project enforcement on submit.", allow_abbrev=False)
    add_pool_paths(penf)
    penf_grp = penf.add_mutually_exclusive_group(required=True)
    penf_grp.add_argument("--on", action="store_true", help="Require submit workspaces to be registered in projects.json.")
    penf_grp.add_argument("--off", action="store_true", help="Allow any workspace without registration.")

    run_parser = top_sub.add_parser("run", help="Validate and manage run files.", allow_abbrev=False)
    run_sub = run_parser.add_subparsers(dest="action", required=True)
    run_check = run_sub.add_parser("check", help="Validate a run file without executing it.", allow_abbrev=False)
    add_pool_paths(run_check)
    run_check.add_argument("file", type=Path, help="Run file to validate.")
    run_check.add_argument("--checks-dir", type=Path, default=DEFAULT_CHECKS_DIR, help="Override dispatch/checks directory.")
    for action in ("approve", "start", "status", "stop", "report"):
        command = run_sub.add_parser(action, help=f"{action.capitalize()} a run file.", allow_abbrev=False)
        add_pool_paths(command)
        command.add_argument("file", type=Path, help="Run file.")
        command.add_argument("--checks-dir", type=Path, default=DEFAULT_CHECKS_DIR, help="Override dispatch/checks directory.")
        if action == "start":
            command.add_argument("--from", dest="first_step", default=None, help="Start from this step ID.")

    roles_parser = top_sub.add_parser("roles", help="Inspect and resolve configurable coordinator/planner/reviewer roles.", allow_abbrev=False)
    roles_sub = roles_parser.add_subparsers(dest="action", required=True)

    rshow = roles_sub.add_parser("show", help="Show configured roles and live resolved candidates.", allow_abbrev=False)
    add_pool_paths(rshow)

    rres = roles_sub.add_parser("resolve", help="Resolve a single role on the active host.", allow_abbrev=False)
    add_pool_paths(rres)
    rres.add_argument("role", choices=list(ROLE_NAMES), help="Role name to resolve.")
    rres.add_argument(
        "--cross-family-of",
        default=None,
        help="For reviewer role, exclude candidates in the same provider family as this worker lane/model.",
    )

    plan_parser = top_sub.add_parser("plan", help="Run Plan mode (spec -> decompose -> assignment table, 0 worker launches).", allow_abbrev=False)
    add_pool_paths(plan_parser)
    plan_parser.add_argument("--prompt", default="", help="User prompt / task goal for spec and decomposition.")
    plan_parser.add_argument("--prompt-file", type=Path, default=None,
                             help="Read the prompt (for example a short spec) from this UTF-8 file instead of --prompt.")
    plan_parser.add_argument("--runfile", action="store_true", help="Generate a spec and validated run file.")
    plan_parser.add_argument("--name", default=None, help="Base name for generated spec and run file.")
    plan_parser.add_argument("--out-dir", type=Path, default=Path('.'), help="Directory for generated files.")
    plan_parser.add_argument("--project", default=None, help="Registered project name or identifier.")
    plan_parser.add_argument("--workspace", type=Path, default=None, help="Workspace directory path.")
    plan_parser.add_argument("--spec-only", action="store_true", help="Run Stage 1 spec generation only and stop.")
    plan_parser.add_argument("--from-spec", type=Path, default=None, help="Skip Stage 1 and load approved spec JSON from PATH.")
    plan_parser.add_argument("--out", type=Path, default=None, help="Optional output path to save plan bundle JSON.")
    plan_parser.add_argument("--dry-run", action="store_true", help="Preview Plan workflow without launching workers (default behavior).")
    plan_parser.add_argument("--checks-dir", type=Path, default=DEFAULT_CHECKS_DIR, help="Override dispatch/checks directory.")
    plan_parser.add_argument("--gate", action="append", default=[], help="Mark a spec gate as passed (repeatable).")
    plan_parser.add_argument("--keys-dir", type=Path, default=None, help="Override DPAPI keystore directory.")
    plan_parser.add_argument("--budget-usd", type=float, default=0.0, help="Per-step packet USD budget (default: 0).")
    plan_parser.add_argument("--budget-minutes", type=float, default=40.0, help="Per-step packet minute budget (default: 40).")

    bench_parser = top_sub.add_parser("bench", help="Discover, run, and chart deterministic benchmarks (kind: bench).", allow_abbrev=False)
    bench_sub = bench_parser.add_subparsers(dest="action", required=True)

    blist = bench_sub.add_parser("list", help="List available benchmark tasks.", allow_abbrev=False)
    blist.add_argument("--row", type=int, choices=BENCH_ROWS, default=None, help="Filter tasks by route row/shape (4, 6, 8, 10, 11).")
    blist.add_argument("--bench-dir", type=Path, default=DEFAULT_BENCH_DIR, help="Override bench tasks directory.")
    blist.add_argument("--json", action="store_true", help="Emit machine-readable JSON output.")

    brun = bench_sub.add_parser("run", help="Run (or dry-run) benchmark tasks across lanes under quota/budget guards.", allow_abbrev=False)
    brun.add_argument("--host", default=argparse.SUPPRESS, help="Override host selection (defaults to COMPUTERNAME).")
    brun.add_argument("--lanes-file", type=Path, default=DEFAULT_LANES_PATH, dest="lanes_file", help="Path to lanes.json.")
    brun.add_argument("--hub-config", type=Path, default=DEFAULT_HUB_CONFIG_PATH, help="Path to worker-hub config.json.")
    brun.add_argument("--hosts-dir", type=Path, default=DEFAULT_HOSTS_DIR, help="Path to hosts directory.")
    brun.add_argument("--user-lanes", type=Path, default=None, help="Optional path to lanes.user.json overlay.")
    brun.add_argument("--state-dir", type=Path, default=None, help="Override dispatcher state directory (.dispatch).")
    brun.add_argument("--ledger", type=Path, default=None, help="Override ledger.jsonl path.")
    brun.add_argument("--row", type=int, choices=BENCH_ROWS, default=None, help="Filter tasks by route row/shape (4, 6, 8, 10, 11).")
    brun.add_argument("--lanes", dest="lane_ids", default="", help="Comma-separated lane IDs to benchmark (e.g. luna,local.deep).")
    brun.add_argument("--trials", type=int, default=1, help="Initial trials per (task, lane) cell (default: 1).")
    brun.add_argument("--max-calls-per-pool", type=int, default=10, help="Maximum bench calls per pool in this run (default: 10).")
    brun.add_argument("--max-usd", type=float, default=0.0, help="Maximum USD spend allowed for dollar pools (default: 0.0).")
    brun.add_argument("--dry-run", action="store_true", help="Plan matrix and check pools without executing workers or writing ledger events.")
    brun.add_argument("--bench-dir", type=Path, default=DEFAULT_BENCH_DIR, help="Override bench tasks directory.")
    brun.add_argument("--json", action="store_true", help="Emit machine-readable JSON output.")

    bchart = bench_sub.add_parser("chart", help="Render 'Which model for what' usage chart and route diff proposals.", allow_abbrev=False)
    add_pool_paths(bchart)
    bchart.add_argument("--format", choices=("markdown", "json"), default="markdown", help="Output format (default: markdown).")
    bchart.add_argument("--no-real-work", action="store_true", help="Omit real-work ledger metrics column from the chart.")

    pkg_parser = top_sub.add_parser("package", help="Audit stdlib/privacy hygiene and build coordinator release zip + manifest.", allow_abbrev=False)
    pkg_parser.add_argument("--repo-root", type=Path, default=HUB_ROOT, help="Source repository root (default: active HUB_ROOT).")
    pkg_parser.add_argument("--out-dir", type=Path, required=True, help="Output directory for release zips and manifest.v1.json.")
    pkg_parser.add_argument("--version", default="0.1.0", help="Release version string (default: 0.1.0).")
    pkg_parser.add_argument("--include-bench", action="store_true", help="Also package bench-<version>.zip.")
    pkg_parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON output.")

    selftest_parser = top_sub.add_parser("selftest", help="Run non-destructive registry, agent scan, and dry-run route self-tests.", allow_abbrev=False)
    selftest_parser.add_argument("--repo-root", type=Path, default=HUB_ROOT, help="Coordinator root directory (default: active HUB_ROOT).")
    selftest_parser.add_argument("--host", default=argparse.SUPPRESS, help="Override host selection.")
    selftest_parser.add_argument("--no-agents-scan", action="store_true", help="Skip local agents_scan check.")
    selftest_parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON output.")

    uninst_parser = top_sub.add_parser("uninstall", help="Safely enumerate or remove coordinator app/data dirs without touching projects.", allow_abbrev=False)
    uninst_parser.add_argument("--app-dir", type=Path, default=None, help="Installed coordinator app directory.")
    uninst_parser.add_argument("--data-dir", type=Path, default=None, help="Coordinator user data/state directory.")
    uninst_parser.add_argument("--projects-path", type=Path, default=None, help="Optional projects.json path for protection checks.")
    uninst_parser.add_argument("--apply", action="store_true", help="Actually delete target directories (default is dry-run).")
    uninst_parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON output.")

    return parser


def _cmd_registry_check(args: argparse.Namespace) -> int:
    result = validate_registry(
        lanes_path=args.lanes,
        hub_config_path=args.hub_config,
        hosts_dir=args.hosts_dir,
        user_lanes_path=args.user_lanes,
    )
    if args.json:
        print(json.dumps(result.to_dict(), indent=2))
    else:
        if result.ok:
            lane_count = len(result.lanes_data["lanes"]) if result.lanes_data else 0
            route_count = len(result.lanes_data["routes"]) if result.lanes_data else 0
            host_count = len(result.hosts) if result.hosts else 0
            print(
                f"Registry OK: {lane_count} lanes, {route_count} routes, {host_count} hosts validated."
            )
        else:
            for err in result.errors:
                print(err.format(), file=sys.stderr)
            print(f"Registry check failed with {len(result.errors)} error(s).", file=sys.stderr)
    return 0 if result.ok else 1


def _cmd_registry_render(args: argparse.Namespace) -> int:
    result = validate_registry(
        lanes_path=args.lanes,
        hub_config_path=args.hub_config,
        hosts_dir=args.hosts_dir,
    )
    if not result.ok or result.lanes_data is None:
        for err in result.errors:
            print(err.format(), file=sys.stderr)
        print(f"Cannot render invalid registry ({len(result.errors)} error(s)).", file=sys.stderr)
        return 1

    if args.check:
        problems = check_rendered(result.lanes_data, out_dir=args.out_dir)
        if problems:
            for problem in problems:
                print(problem, file=sys.stderr)
            return 1
        print(f"Rendered files in {args.out_dir} match {args.lanes}.")
        return 0

    written = write_rendered(result.lanes_data, out_dir=args.out_dir)
    for path in written:
        print(f"Rendered: {path}")
    return 0


def _cmd_registry_show(args: argparse.Namespace) -> int:
    result = validate_registry(
        lanes_path=args.lanes,
        hub_config_path=args.hub_config,
        hosts_dir=args.hosts_dir,
        user_lanes_path=args.user_lanes,
    )
    if not result.ok or result.lanes_data is None:
        for err in result.errors:
            print(err.format(), file=sys.stderr)
        return 1

    try:
        host_cfg = resolve_host(args.host, hosts_dir=args.hosts_dir)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    host_name = host_cfg["name"]
    launchers = set(host_cfg["launchers"])
    lanes_summary = []
    for lane_id, spec in result.lanes_data["lanes"].items():
        if is_pseudo_lane(spec):
            lanes_summary.append({"lane": lane_id, "pseudo": spec["pseudo"], "available_on_host": True})
            continue
        allowed_hosts = spec.get("hosts")
        launcher = spec["launcher"]
        host_ok = (allowed_hosts is None or host_name in allowed_hosts) and (
            launcher in launchers or launcher in USER_CHAT_LAUNCHERS
        )
        lanes_summary.append(
            {
                "lane": lane_id,
                "pool": spec["pool"],
                "state": spec["state"],
                "launcher": spec["launcher"],
                "available_on_host": host_ok,
                "reason": None if host_ok else "not_on_host",
            }
        )

    if args.json:
        print(json.dumps({"host": host_name, "launchers": sorted(launchers), "lanes": lanes_summary}, indent=2))
    else:
        print(f"Host: {host_name} (launchers: {', '.join(sorted(launchers))})")
        for item in lanes_summary:
            if "pseudo" in item:
                print(f"  {item['lane']}: pseudo ({item['pseudo']})")
            else:
                avail = "on_host" if item["available_on_host"] else "not_on_host"
                print(f"  {item['lane']}: state={item['state']} pool={item['pool']} launcher={item['launcher']} [{avail}]")
    return 0


def _cmd_pools_show(args: argparse.Namespace) -> int:
    try:
        lanes_data, host_cfg, pools_path, ledger_path = load_runtime_context(
            lanes_path=args.lanes,
            hub_config_path=args.hub_config,
            hosts_dir=args.hosts_dir,
            host_override=args.host,
            state_dir_override=args.state_dir,
            ledger_override=args.ledger,
            user_lanes_path=args.user_lanes,
        )
        pools_state = load_pools(pools_path, lanes_data)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    evaluated = evaluate_all_pools(lanes_data, pools_state, ledger_path=ledger_path)
    if args.json:
        print(
            json.dumps(
                {
                    "host": host_cfg["name"],
                    "pools_path": str(pools_path),
                    "pools": evaluated,
                },
                indent=2,
            )
        )
    else:
        print(f"Host: {host_cfg['name']} (pools: {pools_path})")
        for name, info in evaluated.items():
            extras = []
            if info.get("pct") is not None:
                extras.append(f"pct={info['pct']:g}% (5h={info.get('pct_5h')}, week={info.get('pct_week')})")
            if info.get("daily_budget_usd") is not None:
                extras.append(f"spend=${info['daily_spent_usd']:.2f}/${info['daily_budget_usd']:.2f}")
            if info.get("until"):
                extras.append(f"until={info['until']}")
            if info.get("source"):
                extras.append(f"source={info['source']}")
            if info.get("reason"):
                extras.append(f"reason={info['reason']}")
            detail = f" ({', '.join(extras)})" if extras else ""
            print(f"  {name}: {info['state']}{detail}")
    return 0


def _cmd_pools_set(args: argparse.Namespace) -> int:
    try:
        lanes_data, host_cfg, pools_path, _ledger_path = load_runtime_context(
            lanes_path=args.lanes,
            hub_config_path=args.hub_config,
            hosts_dir=args.hosts_dir,
            host_override=args.host,
            state_dir_override=args.state_dir,
            ledger_override=args.ledger,
            user_lanes_path=args.user_lanes,
        )
        pools_state = load_pools(pools_path, lanes_data)
        evaluated = set_pool_manual(
            pools_state,
            lanes_data,
            args.pool,
            state=args.state,
            pct_5h=args.pct_5h,
            pct_week=args.pct_week,
            until=args.until,
            reset_in=args.reset_in,
            spent_usd=args.spent_usd,
            job=args.job,
            note=args.note,
            clear=args.clear,
        )
        save_pools(pools_path, pools_state)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps({"host": host_cfg["name"], "pools_path": str(pools_path), "pool": evaluated}, indent=2))
    else:
        print(f"Pool {args.pool} set to state={evaluated['state']} (source={evaluated.get('source')})")
    return 0


def _cmd_pools_probe(args: argparse.Namespace) -> int:
    try:
        lanes_data, host_cfg, pools_path, _ledger_path = load_runtime_context(
            lanes_path=args.lanes,
            hub_config_path=args.hub_config,
            hosts_dir=args.hosts_dir,
            host_override=args.host,
            state_dir_override=args.state_dir,
            ledger_override=args.ledger,
            user_lanes_path=args.user_lanes,
        )
        pools_state = load_pools(pools_path, lanes_data)
        report = probe_pool(
            pools_state,
            lanes_data,
            args.pool,
            lane=args.lane,
            mock_outcome=args.mock_outcome,
            mock_stdout=args.mock_stdout,
            mock_stderr=args.mock_stderr,
            dry_run=args.dry_run,
        )
        if not args.dry_run:
            save_pools(pools_path, pools_state)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps({"host": host_cfg["name"], "pools_path": str(pools_path), **report}, indent=2))
    else:
        mode = "mocked" if report["mocked"] else "live"
        dry = " [dry-run]" if report["dry_run"] else ""
        print(
            f"Probe {args.pool} via {report['lane']} ({mode}{dry}): "
            f"classification={report['parsed']['classification']} -> pool state={report['pool_state']['state']}"
        )
    return 0 if report["parsed"]["classification"] in ("ok", "non_fatal") else 1


_ROUTE_EXIT_CODES = {
    "launch": 0,
    "wait": 0,
    "reject": 2,
    "queue": 4,
    "handback_to_coordinator": 5,
}


def _cmd_route(args: argparse.Namespace) -> int:
    try:
        packet = json.loads(args.packet.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"Cannot read packet {args.packet}: {exc}", file=sys.stderr)
        return 6
    if not isinstance(packet, dict):
        print(f"Packet {args.packet} must be a JSON object", file=sys.stderr)
        return 2

    history: list[dict] = []
    if args.history is not None:
        try:
            loaded_hist = json.loads(args.history.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            print(f"Cannot read history {args.history}: {exc}", file=sys.stderr)
            return 6
        if not isinstance(loaded_hist, list):
            print(f"History {args.history} must be a JSON array", file=sys.stderr)
            return 6
        history = loaded_hist

    dirty_override: bool | None = None
    if args.dirty:
        dirty_override = True
    elif args.clean:
        dirty_override = False

    try:
        decision = dry_run_route(
            packet,
            lanes_path=args.lanes,
            hub_config_path=args.hub_config,
            hosts_dir=args.hosts_dir,
            host_override=args.host,
            state_dir_override=args.state_dir,
            ledger_override=args.ledger,
            user_lanes_path=args.user_lanes,
            hub_jobs_dir=args.hub_jobs_dir,
            checks_dir=args.checks_dir,
            history=history,
            passed_gates=args.gate,
            wave_size=args.wave_size,
            dirty_override=dirty_override,
        )
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 6

    payload = decision.to_dict()
    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        dry = " [dry-run]" if args.dry_run else ""
        chosen = decision.chosen or "-"
        print(
            f"Route{dry}: action={decision.action} chosen={chosen} "
            f"shape={decision.shape} host={decision.host} overridden={decision.overridden}"
        )
        if decision.wake_at:
            print(f"  wake_at={decision.wake_at}")
        if decision.reasons:
            print(f"  reasons={'; '.join(decision.reasons)}")
        for item in decision.considered:
            gate_str = f" gate={item.gate}" if item.gate else ""
            reason_str = f" ({item.reason})" if item.reason else ""
            print(f"  considered {item.lane}: {item.status}{gate_str}{reason_str}")

    return _ROUTE_EXIT_CODES.get(decision.action, 6)


def _parse_plan_pins(pin_args: Sequence[str]) -> dict[str, str]:
    pins: dict[str, str] = {}
    for raw in pin_args:
        if "=" not in raw:
            raise ValueError(f"Invalid --pin specification {raw!r}; expected step_id=lane_id")
        step_id, lane_id = raw.split("=", 1)
        step_id = step_id.strip()
        lane_id = lane_id.strip()
        if not step_id or not lane_id:
            raise ValueError(f"Invalid --pin specification {raw!r}; expected step_id=lane_id")
        pins[step_id] = lane_id
    return pins


def _print_assignment_table(rows: Sequence[dict[str, Any]]) -> None:
    print("Plan assignments:")
    for row in rows:
        deps = ",".join(row.get("depends_on") or ()) or "-"
        lane = row.get("chosen") or "-"
        pool = row.get("pool") or "-"
        tag = "YOURS" if row.get("yours_to_do") else str(row.get("action") or "-")
        reason = f" ({row['reason']})" if row.get("reason") else ""
        print(
            f"  [{tag}] {row['id']} shape={row['shape']} mode={row['mode']} "
            f"deps={deps} -> lane={lane} pool={pool}{reason}"
        )


def _cmd_submit_plan(args: argparse.Namespace) -> int:
    if args.all and args.steps:
        print("--steps and --all cannot be combined", file=sys.stderr)
        return 2
    try:
        lane_pins = _parse_plan_pins(args.pin)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    selected_steps: list[str] | None = None
    if args.steps:
        selected_steps = [s.strip() for s in args.steps.split(",") if s.strip()]
        if not selected_steps:
            print("--steps must specify at least one step ID", file=sys.stderr)
            return 2

    try:
        plan_data = json.loads(args.plan.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"Cannot read plan {args.plan}: {exc}", file=sys.stderr)
        return 6
    if not isinstance(plan_data, dict):
        print(f"Plan {args.plan} must be a JSON object", file=sys.stderr)
        return 2

    eff_workspace = args.workspace or plan_data.get("workspace")
    if not eff_workspace:
        print("submit --plan requires --workspace PATH or a workspace field in the plan JSON", file=sys.stderr)
        return 2

    if args.dry_run:
        ws_path = Path(str(eff_workspace)).resolve()
        core_plan = extract_core_plan(plan_data)
        known_checks = plan_data.get("known_checks")
        if known_checks is None:
            loaded = load_workspace_checks(ws_path, checks_dir=args.checks_dir)
            known_checks = loaded if loaded else None
        errors = validate_plan_v1(core_plan, known_checks=known_checks)
        if errors:
            payload = {"ok": False, "dry_run": True, "error": "invalid_plan", "errors": errors}
            if args.json:
                print(json.dumps(payload, indent=2))
            else:
                for err in errors:
                    print(err, file=sys.stderr)
            return 2
        if selected_steps is not None:
            known_ids = {str(p["id"]) for p in core_plan["packets"]}
            unknown = [s for s in selected_steps if s not in known_ids]
            if unknown:
                print(f"Unknown step id(s) in --steps: {unknown}", file=sys.stderr)
                return 2

        registry, host_cfg, pools_path, ledger_path = load_runtime_context(
            lanes_path=args.lanes,
            hub_config_path=args.hub_config,
            hosts_dir=args.hosts_dir,
            host_override=args.host,
            state_dir_override=args.state_dir,
            ledger_override=args.ledger,
            user_lanes_path=args.user_lanes,
        )
        eff_lanes = apply_lane_pauses(registry, pools_path.parent)
        pools_state = load_pools(pools_path, eff_lanes)
        evaluated_pools = evaluate_all_pools(eff_lanes, pools_state, ledger_path=ledger_path)
        is_git, dirty = inspect_git_workspace(ws_path)
        rows = build_assignment_table(
            core_plan,
            workspace=ws_path,
            registry=eff_lanes,
            pools_state=evaluated_pools,
            host_cfg=host_cfg,
            known_checks=known_checks,
            is_git_repo=is_git,
            workspace_dirty=dirty,
            passed_gates=args.gate,
            selected_steps=selected_steps,
            lane_pins=lane_pins,
        )
        if args.json:
            print(
                json.dumps(
                    {
                        "ok": True,
                        "dry_run": True,
                        "host": host_cfg["name"],
                        "workspace": str(ws_path),
                        "assignments": rows,
                    },
                    indent=2,
                )
            )
        else:
            print(f"Plan dry-run (host={host_cfg['name']}, workspace={ws_path}):")
            _print_assignment_table(rows)
        return 0

    exec_res = execute_approved_plan(
        plan_data,
        workspace=eff_workspace,
        selected_steps=selected_steps,
        lane_pins=lane_pins,
        lanes_path=args.lanes,
        hub_config_path=args.hub_config,
        hosts_dir=args.hosts_dir,
        host_override=args.host,
        state_dir_override=args.state_dir,
        ledger_override=args.ledger,
        user_lanes_path=args.user_lanes,
        keys_dir=args.keys_dir,
        hub_jobs_dir=args.hub_jobs_dir,
        checks_dir=args.checks_dir,
        passed_gates=args.gate,
        wave_size=args.wave_size,
    )
    if args.json:
        print(json.dumps(exec_res, indent=2))
    else:
        print(f"Plan execution: ok={exec_res['ok']} exit={exec_res['exit_code']} workspace={exec_res.get('workspace')}")
        for sid in exec_res.get("order") or ():
            sres = exec_res["results"][sid]
            print(f"  {sid}: status={sres['status']} lane={sres.get('lane') or '-'} exit={sres.get('exit_code')}")
    return int(exec_res.get("exit_code", 1))


def _cmd_submit(args: argparse.Namespace) -> int:
    check_recursion_guard()
    if args.plan is not None:
        return _cmd_submit_plan(args)
    packet_file = args.packet or getattr(args, "packet_pos", None)
    if packet_file is None:
        print("submit requires a packet JSON path (--packet PATH or positional PATH) or --plan PATH", file=sys.stderr)
        return 2
    try:
        packet = json.loads(packet_file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"Cannot read packet {packet_file}: {exc}", file=sys.stderr)
        return 6
    if not isinstance(packet, dict):
        print(f"Packet {packet_file} must be a JSON object", file=sys.stderr)
        return 2

    if not args.wait:
        launched = spawn_detached_submit(
            packet,
            packet_path=packet_file,
            lanes_path=args.lanes,
            hub_config_path=args.hub_config,
            hosts_dir=args.hosts_dir,
            host_override=args.host,
            state_dir_override=args.state_dir,
            ledger_override=args.ledger,
            user_lanes_path=args.user_lanes,
            keys_dir=args.keys_dir,
            hub_jobs_dir=args.hub_jobs_dir,
            checks_dir=args.checks_dir,
            passed_gates=args.gate,
            wave_size=args.wave_size,
        )
        if args.json:
            print(json.dumps(launched, indent=2))
        else:
            print(launched["packet_id"])
        return 0

    exit_code, result = submit_packet(
        packet,
        packet_path=packet_file,
        lanes_path=args.lanes,
        hub_config_path=args.hub_config,
        hosts_dir=args.hosts_dir,
        host_override=args.host,
        state_dir_override=args.state_dir,
        ledger_override=args.ledger,
        user_lanes_path=args.user_lanes,
        keys_dir=args.keys_dir,
        hub_jobs_dir=args.hub_jobs_dir,
        checks_dir=args.checks_dir,
        passed_gates=args.gate,
        wave_size=args.wave_size,
    )
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(
            f"Submit: packet={result.get('packet_id')} status={result.get('status')} "
            f"lane={result.get('lane') or '-'} exit={exit_code}"
        )
        if result.get("wake_at"):
            print(f"  wake_at={result['wake_at']}")
        for reason in result.get("reasons") or ():
            print(f"  reason={reason}")
    return exit_code


def _cmd_status(args: argparse.Namespace) -> int:
    fixed_now = parse_iso_datetime(str(args.now)) if args.now is not None else None
    info = get_status(
        args.packet_id,
        lanes_path=args.lanes,
        hub_config_path=args.hub_config,
        hosts_dir=args.hosts_dir,
        host_override=args.host,
        state_dir_override=args.state_dir,
        ledger_override=args.ledger,
        user_lanes_path=args.user_lanes,
        hub_jobs_dir=args.hub_jobs_dir,
        checks_dir=args.checks_dir,
        now_fn=(lambda: fixed_now) if fixed_now is not None else utc_now,
    )
    if args.json:
        print(json.dumps(info, indent=2))
    else:
        if args.packet_id:
            res = info.get("result") or {}
            print(
                f"Packet {args.packet_id} (host={info['host']}): status={res.get('status', 'unknown')} "
                f"outcome={res.get('outcome', 'unverified')} queued={info['queued']}"
            )
            if info.get("worktree"):
                print(f"  worktree={info['worktree']}")
            for att in info.get("attempts") or ():
                print(
                    f"  attempt {att.get('attempt_id')}: lane={att.get('lane')} "
                    f"status={att.get('status')} outcome={att.get('outcome')}"
                )
        else:
            print(
                f"Host {info['host']} ({info['state_dir']}) [{info.get('generated_at', '-')}]: "
                f"running={len(info['running'])} queued={len(info['queue'])} "
                f"handbacks={len(info.get('handbacks', ()))} review_inbox={len(info.get('review_inbox', ()))} "
                f"projects={len(info.get('projects', ()))} worktrees={len(info['worktrees'])} "
                f"packets={len(info['packets'])}"
            )
            pools = info.get("pools") or {}
            if pools:
                print("  Pools:")
                for pname, pinfo in pools.items():
                    parts = [f"state={pinfo.get('state')}", f"age={pinfo.get('age_label')}"]
                    if pinfo.get("used_pct") is not None:
                        parts.append(f"used={pinfo['used_pct']:g}%")
                    if pinfo.get("daily_budget_usd") is not None:
                        parts.append(
                            f"spend=${pinfo.get('daily_spent_usd', 0.0):.2f}/${pinfo['daily_budget_usd']:.2f}"
                        )
                    if pinfo.get("reset_at"):
                        parts.append(f"reset_at={pinfo['reset_at']}")
                    if pinfo.get("stale"):
                        parts.append("STALE")
                    print(f"    {pname}: {', '.join(parts)}")

            lanes = info.get("lanes") or {}
            if lanes:
                print("  Lanes:")
                for lid, linfo in lanes.items():
                    avail = "on_host" if linfo.get("host_available") else "not_on_host"
                    warn = f" WARN: {linfo['model_mismatch_warning']}" if linfo.get("model_mismatch_warning") else ""
                    model_str = linfo.get("expected_model") or "-"
                    print(
                        f"    {lid}: {linfo.get('state_display')} pool={linfo.get('pool')} "
                        f"{linfo.get('online_or_local')} model={model_str} [{avail}]{warn}"
                    )

            for rjob in info["running"]:
                elapsed = f" elapsed={rjob['elapsed_seconds']}s" if rjob.get("elapsed_seconds") is not None else ""
                print(
                    f"  running {rjob.get('attempt_id')}: lane={rjob.get('lane')} "
                    f"pid={rjob.get('runner_pid')}{elapsed} ws={rjob.get('workspace')}"
                )
            for q in info["queue"]:
                print(f"  queued {q['packet_id']}: wake_at={q.get('wake_at')} title={q.get('title') or '-'}")
            for hb in info.get("handbacks") or ():
                print(
                    f"  handback {hb.get('packet_id')} ({hb.get('attempt_id')}): "
                    f"status={hb.get('status')} note={hb.get('outcome_note') or '-'}"
                )
            for rv in info.get("review_inbox") or ():
                verdict = (rv.get("review_verdict") or {}).get("verdict") if isinstance(rv.get("review_verdict"), dict) else None
                print(
                    f"  review_inbox {rv.get('packet_id')} ({rv.get('attempt_id')}): "
                    f"lane={rv.get('lane')} files={len(rv.get('changed_files') or ())} "
                    f"checks={len(rv.get('checks') or ())} verdict={verdict or '-'}"
                )
            for proj in info.get("projects") or ():
                git_str = f"git:{proj.get('branch') or '-'}" if proj.get("is_git") else "non-git"
                chk_str = f"checks={len(proj.get('checks') or {})}" if proj.get("has_checks") else "no-checks"
                r_cnt = (proj.get("running_jobs") or {}).get("count", 0)
                print(f"  project {proj.get('name')}: {git_str} {chk_str} running={r_cnt} path={proj.get('path')}")
            for wt in info["worktrees"]:
                print(f"  worktree {wt['packet_id']}: {wt['path']} ({wt['branch']})")
    return 0


def _cmd_note(args: argparse.Namespace) -> int:
    packet_form = args.packet_id is not None and args.run is None and args.step is None
    run_form = args.packet_id is None and args.run is not None and args.step is not None
    if not (packet_form or run_form):
        print("Specify either a packet ID or both --run and --step", file=sys.stderr)
        return 2
    if run_form:
        from .run_control import note_run_step

        res = note_run_step(args.run, args.step, state_dir=_resolve_state_dir_from_args(args),
                            outcome=args.outcome, verification=args.verification,
                            notes=args.notes, outcome_by=args.by)
        if args.json:
            print(json.dumps(res, indent=2))
        elif res.get('ok'):
            print(f"Noted step {res['step']} of {res['run_key']}: outcome={res['outcome']}")
        else:
            for reason in res.get('reasons', []):
                print(f"{reason['code']}: {reason['message']}", file=sys.stderr)
        return 0 if res.get('ok') else 3
    try:
        res = note_packet(
            args.packet_id,
            outcome=args.outcome,
            verification=args.verification,
            notes=args.notes,
            outcome_by=args.by,
            attempt_id=args.attempt,
            lanes_path=args.lanes,
            hub_config_path=args.hub_config,
            hosts_dir=args.hosts_dir,
            host_override=args.host,
            state_dir_override=args.state_dir,
            ledger_override=args.ledger,
            user_lanes_path=args.user_lanes,
            hub_jobs_dir=args.hub_jobs_dir,
        )
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(res, indent=2))
    else:
        print(
            f"Noted {res['packet_id']} ({res['attempt_id']}): outcome={res['outcome']} "
            f"hub_job_updated={res['hub_job_updated'] or '-'}"
        )
    return 0


def _cmd_resubmit(args: argparse.Namespace) -> int:
    check_recursion_guard()
    if args.resume != (args.message_file is not None):
        print("--resume and --message-file must be used together", file=sys.stderr)
        return 2
    message = args.message_file.read_text(encoding="utf-8-sig") if args.resume else None
    exit_code, result = resubmit_packet(
        args.packet_id,
        wait=args.wait,
        resume=args.resume,
        message=message,
        lanes_path=args.lanes,
        hub_config_path=args.hub_config,
        hosts_dir=args.hosts_dir,
        host_override=args.host,
        state_dir_override=args.state_dir,
        ledger_override=args.ledger,
        user_lanes_path=args.user_lanes,
        keys_dir=args.keys_dir,
        hub_jobs_dir=args.hub_jobs_dir,
        checks_dir=args.checks_dir,
        passed_gates=args.gate,
    )
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(
            f"Resubmit: packet={result.get('packet_id')} status={result.get('status')} "
            f"lane={result.get('lane') or '-'} exit={exit_code}"
        )
    return exit_code


def _cmd_drain(args: argparse.Namespace) -> int:
    check_recursion_guard()
    summary = drain_queue(
        lanes_path=args.lanes,
        hub_config_path=args.hub_config,
        hosts_dir=args.hosts_dir,
        host_override=args.host,
        state_dir_override=args.state_dir,
        ledger_override=args.ledger,
        user_lanes_path=args.user_lanes,
        keys_dir=args.keys_dir,
        hub_jobs_dir=args.hub_jobs_dir,
        checks_dir=args.checks_dir,
        passed_gates=args.gate,
    )
    if args.json:
        print(json.dumps(summary, indent=2))
    else:
        print(
            f"Drain ({summary['host']}): drained={len(summary['drained'])} "
            f"skipped={len(summary['skipped'])} reaped={len(summary['reaped'])}"
        )
        for item in summary["drained"]:
            print(f"  drained {item['packet_id']}: status={item['status']} exit={item['exit_code']}")
        for item in summary["skipped"]:
            print(f"  skipped {item['packet_id']}: wake_at={item['wake_at']}")
    return 0


def _cmd_report(args: argparse.Namespace) -> int:
    _lanes_data, host_cfg, _pools_path, ledger_path = load_runtime_context(
        lanes_path=args.lanes,
        hub_config_path=args.hub_config,
        hosts_dir=args.hosts_dir,
        host_override=args.host,
        state_dir_override=args.state_dir,
        ledger_override=args.ledger,
        user_lanes_path=args.user_lanes,
    )
    peers = args.peer_ledger if args.peer_ledger is not None else host_cfg.get("peer_ledgers", ())
    report = generate_report(ledger_path, peer_ledgers=peers)
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(
            f"Dispatch report (hosts={', '.join(report['hosts']) or host_cfg['name']}): "
            f"attempts={report['total_attempts']} unreviewed={report['unreviewed']}"
        )
        for peer in report["peer_ledgers"]:
            state = f"reachable ({peer['events']} events)" if peer["reachable"] else f"unreachable ({peer['reason']})"
            print(f"  peer {peer['path']}: {state}")
        print("  By lane:")
        for lane, m in report["by_lane"].items():
            rate = f"{m['clean_rate'] * 100:.1f}%" if m["clean_rate"] is not None else "-"
            med = f"{m['median_seconds']}s" if m["median_seconds"] is not None else "-"
            print(
                f"    {lane}: calls={m['calls']} clean_rate={rate} median_s={med} "
                f"usd=${m['total_usd']:.4f} unreviewed={m['unreviewed']} errors={m['error_codes']}"
            )
        print("  By shape:")
        for shape, m in report["by_shape"].items():
            rate = f"{m['clean_rate'] * 100:.1f}%" if m["clean_rate"] is not None else "-"
            med = f"{m['median_seconds']}s" if m["median_seconds"] is not None else "-"
            print(
                f"    shape {shape}: calls={m['calls']} clean_rate={rate} median_s={med} "
                f"usd=${m['total_usd']:.4f} unreviewed={m['unreviewed']} errors={m['error_codes']}"
            )
    return 0


def _cmd_ledger_import(args: argparse.Namespace) -> int:
    lanes_data, host_cfg, pools_path, ledger_path = load_runtime_context(
        lanes_path=args.lanes,
        hub_config_path=args.hub_config,
        hosts_dir=args.hosts_dir,
        host_override=args.host,
        state_dir_override=args.state_dir,
        ledger_override=args.ledger,
        user_lanes_path=args.user_lanes,
    )
    summary = import_all_sources(
        ledger_path,
        host_name=host_cfg["name"],
        lanes_data=lanes_data,
        state_dir=pools_path.parent,
        hub_jobs_dir=args.hub_jobs_dir,
        terra_audit_path=args.terra_audit,
        agy_ledger_path=args.agy_ledger,
        vibe_ledger_path=args.vibe_ledger,
        localscout_calls_path=args.localscout_calls,
        dry_run=args.dry_run,
    )
    if args.json:
        print(json.dumps({"ledger": str(ledger_path), "dry_run": args.dry_run, "sources": summary}, indent=2))
    else:
        dry = " [dry-run]" if args.dry_run else ""
        print(f"Ledger import{dry} -> {ledger_path}")
        for src, counts in summary.items():
            print(f"  {src}: imported={counts['imported']} skipped={counts['skipped']}")
    return 0


def _stdin_is_interactive() -> bool:
    if sys.stdin is None or not sys.stdin.isatty():
        return False
    if os.name == "nt":
        # Windows CRT _isatty() returns True for NUL (DEVNULL); verify a real console handle.
        try:
            import ctypes
            import msvcrt

            handle = msvcrt.get_osfhandle(sys.stdin.fileno())
            mode = ctypes.c_uint32()
            return bool(ctypes.windll.kernel32.GetConsoleMode(handle, ctypes.byref(mode)))
        except (OSError, AttributeError, ValueError):
            return False
    return True


def _cmd_keys_set(args: argparse.Namespace) -> int:
    if args.env_var is not None:
        secret = os.environ.get(args.env_var)
        if secret is None:
            raise KeyStoreError(f"Environment variable {args.env_var!r} is not set")
    elif args.stdin:
        secret = sys.stdin.read()
    elif not _stdin_is_interactive():
        raise KeyStoreError("Non-interactive 'dispatch keys set' requires --stdin or --env VAR")
    else:
        secret = getpass.getpass(f"API key for {args.provider}: ")

    set_key(args.provider, secret, keys_dir=args.keys_dir)
    print(json.dumps({"ok": True, "provider": args.provider}))
    return 0


def _cmd_keys_delete(args: argparse.Namespace) -> int:
    deleted = delete_key(args.provider, keys_dir=args.keys_dir)
    if args.json:
        print(json.dumps({"ok": True, "provider": args.provider, "deleted": deleted}))
    else:
        state_label = "deleted" if deleted else "not configured"
        print(f"Key for {args.provider}: {state_label}")
    return 0


def _cmd_keys_list(args: argparse.Namespace) -> int:
    providers = list_configured_providers(keys_dir=args.keys_dir)
    if args.json:
        print(json.dumps({"ok": True, "providers": providers}, indent=2))
    else:
        if not providers:
            print("(none)")
        else:
            for provider in providers:
                print(provider)
    return 0


def _resolve_state_dir_from_args(args: argparse.Namespace) -> Path:
    if args.state_dir is not None:
        return args.state_dir
    host_cfg = resolve_host(args.host, hosts_dir=args.hosts_dir)
    return dispatch_state_dir(host_cfg, state_dir_override=args.state_dir)


def _parse_check_cmd_tokens(raw_tokens: Sequence[str]) -> list[str]:
    if len(raw_tokens) == 1:
        single = str(raw_tokens[0]).strip()
        if not single:
            raise ValueError("--cmd must not be empty")
        if any(ch.isspace() for ch in single) and not Path(single).exists():
            parts = shlex.split(single, posix=(os.name != "nt"))
            cleaned: list[str] = []
            for part in parts:
                if len(part) >= 2 and part[0] == part[-1] and part[0] in ('"', "'"):
                    part = part[1:-1]
                if part:
                    cleaned.append(part)
            return cleaned
        return [single]
    return [str(tok) for tok in raw_tokens if str(tok)]


def _run_lanes(args: argparse.Namespace) -> dict:
    """Effective lanes registry (with the user overlay) for checking a run file's RUNNER."""
    from .registry import load_lanes

    return load_lanes(lanes_path=args.lanes, hub_config_path=args.hub_config, hosts_dir=args.hosts_dir,
                      user_lanes_path=args.user_lanes)


def _run_runtime_flags(args: argparse.Namespace, host_cfg: Mapping[str, Any]) -> dict[str, Any]:
    """am_run flags that reproduce this command's configuration in the detached runner."""
    return {
        "--host": host_cfg.get("name"),
        "--lanes": Path(args.lanes).resolve(),
        "--hub-config": Path(args.hub_config).resolve(),
        "--hosts-dir": Path(args.hosts_dir).resolve(),
        "--user-lanes": Path(args.user_lanes).resolve() if args.user_lanes else None,
    }


def _cmd_run_check(args: argparse.Namespace) -> int:
    from .runfile import check_run_file

    result = check_run_file(args.file, state_dir=_resolve_state_dir_from_args(args), checks_dir=args.checks_dir,
                            lanes=_run_lanes(args))
    if args.json:
        print(json.dumps(result, indent=2))
    elif result["ok"]:
        print(f"Run file OK: {result['path']}")
    else:
        for reason in result["reasons"]:
            print(f"{reason['code']}: {reason['message']}")
    return 0 if result["ok"] else 3


def _cmd_run_control(args: argparse.Namespace) -> int:
    from .run_control import approve_run, run_report, run_status, start_run, stop_run

    state_dir = _resolve_state_dir_from_args(args)
    if args.action == "approve":
        result = approve_run(args.file, state_dir=state_dir, checks_dir=args.checks_dir, lanes=_run_lanes(args))
    elif args.action == "start":
        # The runner routes its step packets, which needs the host profile.
        host_cfg = resolve_host(args.host, hosts_dir=args.hosts_dir)
        result = start_run(args.file, state_dir=state_dir, checks_dir=args.checks_dir, from_step=args.first_step,
                           runtime=_run_runtime_flags(args, host_cfg), lanes=_run_lanes(args))
    elif args.action == "status":
        result = run_status(args.file, state_dir=state_dir)
    elif args.action == "report":
        result = run_report(args.file, state_dir=state_dir)
    else:
        result = stop_run(args.file, state_dir=state_dir)
    if args.json:
        print(json.dumps(result, indent=2))
    elif args.action == "report" and result.get("ok", True):
        totals = result['totals']
        print(f"{result['state']}: {totals['finished']}/{totals['steps']} finished, {totals['unverified']} unverified")
        for step in result['steps']:
            print(f"  {step['step']}: {step['status']} nudges={step['nudges']} minutes={step['minutes']} "
                  f"review={step['review_range'] or '-'} lane={step['lane'] or '-'} "
                  f"model={step['model'] or '-'} outcome={step['outcome'] or 'unverified'}")
    elif args.action == "status":
        print(f"{result['state']}: pid={result['pid']} worktree={result['worktree']}")
        for step in result['steps']:
            print(f"  {step.get('step')}: {step.get('status')} nudges={step.get('nudges')} minutes={step.get('minutes')}")
    elif result.get("ok"):
        print(f"{args.action}: {result['run_key']}")
    else:
        for reason in result.get("reasons", []):
            print(f"{reason['code']}: {reason['message']}")
    return 0 if args.action == "status" or result.get("ok", args.action == "report") else 3


def _cmd_projects_list(args: argparse.Namespace) -> int:
    from .ledger import load_folded_attempts
    from .route import load_running_jobs

    state_dir = _resolve_state_dir_from_args(args)
    ledger_path = args.ledger if args.ledger is not None else (state_dir / "ledger.jsonl")
    reg = load_projects_registry(state_dir)
    running = load_running_jobs(state_dir, hub_jobs_dir=args.hub_jobs_dir)
    folded = load_folded_attempts(ledger_path)
    projects = list_projects_status(
        state_dir,
        checks_dir=args.checks_dir,
        running_jobs=running,
        folded_attempts=folded,
    )
    payload = {
        "schema": reg["schema"],
        "state_dir": str(state_dir),
        "enforce_registered": reg["enforce_registered"],
        "projects": projects,
    }
    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        print(f"Projects ({state_dir}, enforce_registered={reg['enforce_registered']}): {len(projects)}")
        for proj in projects:
            git_str = f"git:{proj['branch'] or '-'} clean={proj['clean']}" if proj["is_git"] else "non-git"
            chk_str = f"checks={list(proj['checks'])}" if proj["has_checks"] else "no-checks"
            print(
                f"  {proj['name']}: {git_str} {chk_str} "
                f"running={proj['running_jobs']['count']} last={proj['last_activity'] or '-'} ({proj['path']})"
            )
    return 0


def _cmd_projects_add(args: argparse.Namespace) -> int:
    state_dir = _resolve_state_dir_from_args(args)
    entry = add_project(
        state_dir,
        args.path,
        name=args.name,
        checks_file=args.checks_file,
    )
    if args.json:
        print(json.dumps({"ok": True, "state_dir": str(state_dir), "project": entry}, indent=2))
    else:
        print(f"Added project {entry['name']}: {entry['path']}")
    return 0


def _cmd_projects_remove(args: argparse.Namespace) -> int:
    state_dir = _resolve_state_dir_from_args(args)
    removed = remove_project(state_dir, args.identifier)
    if args.json:
        print(json.dumps({"ok": True, "state_dir": str(state_dir), "removed": removed}, indent=2))
    else:
        print(f"Removed project {removed['name']}: {removed['path']}")
    return 0


def _cmd_projects_add_check(args: argparse.Namespace) -> int:
    check_recursion_guard()
    state_dir = _resolve_state_dir_from_args(args)
    argv = _parse_check_cmd_tokens(args.cmd)
    res = add_project_check(
        state_dir,
        args.identifier,
        args.check_name,
        argv=argv,
        cwd=args.cwd,
        timeout_s=args.timeout_s,
        checks_dir=args.checks_dir,
    )
    if args.json:
        print(json.dumps({"ok": True, "state_dir": str(state_dir), **res}, indent=2))
    else:
        print(f"Added check {res['check_name']} for {res['project']} -> {res['checks_file']}")
    return 0


def _cmd_projects_enforce(args: argparse.Namespace) -> int:
    state_dir = _resolve_state_dir_from_args(args)
    enabled = bool(args.on and not args.off)
    res = set_projects_enforced(state_dir, enabled)
    if args.json:
        print(json.dumps({"ok": True, "state_dir": str(state_dir), **res}, indent=2))
    else:
        print(f"Project enforcement set to {res['enforce_registered']} ({res['project_count']} projects)")
    return 0


def _load_role_eval_context(args: argparse.Namespace):
    lanes_data, host_cfg, pools_path, ledger_path = load_runtime_context(
        lanes_path=args.lanes,
        hub_config_path=args.hub_config,
        hosts_dir=args.hosts_dir,
        host_override=args.host,
        state_dir_override=args.state_dir,
        ledger_override=args.ledger,
        user_lanes_path=args.user_lanes,
    )
    eff_lanes = apply_lane_pauses(lanes_data, pools_path.parent)
    pools_state = load_pools(pools_path, eff_lanes)
    evaluated_pools = evaluate_all_pools(eff_lanes, pools_state, ledger_path=ledger_path)
    ledger_events = read_events(ledger_path) if ledger_path.is_file() else []
    return eff_lanes, host_cfg, evaluated_pools, ledger_events


def _cmd_roles_show(args: argparse.Namespace) -> int:
    try:
        eff_lanes, host_cfg, evaluated_pools, ledger_events = _load_role_eval_context(args)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    status = show_roles_status(
        eff_lanes,
        evaluated_pools,
        host_cfg,
        ledger_events=ledger_events,
    )
    if args.json:
        print(json.dumps(status, indent=2))
    else:
        print(f"Host: {status['host']}")
        for role_name, info in status["resolved"].items():
            chosen = info.get("chosen") or "NONE"
            lane = info.get("lane") or "-"
            pool = info.get("pool") or "-"
            warn = f" [warning: {info['warning']}]" if info.get("warning") else ""
            if info.get("no_thinking_model_available"):
                print(f"  {role_name}: NONE (no_thinking_model_available; offer_write_steps_myself=True)")
            else:
                print(f"  {role_name}: chosen={chosen} lane={lane} pool={pool}{warn}")
    return 0


def _cmd_roles_resolve(args: argparse.Namespace) -> int:
    try:
        eff_lanes, host_cfg, evaluated_pools, ledger_events = _load_role_eval_context(args)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    res = resolve_role(
        args.role,
        eff_lanes,
        evaluated_pools,
        host_cfg,
        ledger_events=ledger_events,
        cross_family_of=args.cross_family_of,
    )
    if args.json:
        print(json.dumps(res, indent=2))
    else:
        if res.get("no_thinking_model_available"):
            print(f"Role {res['role']} on {res['host']}: no thinking model available (offer_write_steps_myself=True)")
        else:
            warn = f" warning={res['warning']!r}" if res.get("warning") else ""
            print(
                f"Role {res['role']} on {res['host']}: chosen={res['chosen']} "
                f"lane={res.get('lane')} pool={res.get('pool')}{warn}"
            )
        for item in res.get("considered") or ():
            reason = f" ({item['reason']})" if item.get("reason") else ""
            print(f"  - {item['candidate']} [{item.get('lane') or '-'}]: {item['status']}{reason}")
    return 0


def _cmd_plan_runfile(args: argparse.Namespace) -> int:
    import re
    from .plan_runfile import plan_spec_and_runfile
    from .projects import _find_project_index

    if not args.prompt.strip() or not args.name or not re.fullmatch(r"[A-Za-z0-9._-]+", args.name) or args.name in (".", ".."):
        print("plan --runfile requires --prompt (or --prompt-file) and a valid --name", file=sys.stderr)
        return 2
    if not args.workspace and not args.project:
        print("plan --runfile requires --workspace or --project", file=sys.stderr)
        return 2
    registry, host_cfg, pools_path, ledger_path = load_runtime_context(
        lanes_path=args.lanes, hub_config_path=args.hub_config, hosts_dir=args.hosts_dir,
        host_override=args.host, state_dir_override=args.state_dir, ledger_override=args.ledger,
        user_lanes_path=args.user_lanes,
    )
    state_dir = pools_path.parent
    project_path = args.workspace
    if project_path is None:
        projects = load_projects_registry(state_dir)["projects"]
        index = _find_project_index(projects, args.project)
        if index is None:
            result = {"ok": False, "stage": "project"}
            if args.json:
                print(json.dumps(result, indent=2))
            else:
                print("Project is not registered", file=sys.stderr)
            return 3
        project_path = projects[index]["path"]
    eff_lanes = apply_lane_pauses(registry, state_dir)
    pools_state = load_pools(pools_path, eff_lanes)
    evaluated = evaluate_all_pools(eff_lanes, pools_state, ledger_path=ledger_path)
    result = plan_spec_and_runfile(
        args.prompt, name=args.name, out_dir=args.out_dir, project_path=project_path,
        state_dir=state_dir, checks_dir=args.checks_dir, registry=eff_lanes,
        pools_state=evaluated, host_id=host_cfg, ledger_path=ledger_path,
    )
    if args.json:
        print(json.dumps(result, indent=2))
    elif result.get("ok"):
        print(f"Spec: {result['spec_path']}\nRun file: {result['runfile_path']}")
    else:
        print(f"Run-file planning failed: {result.get('stage')}", file=sys.stderr)
        if result.get("error"):
            print(f"  {result['error']}", file=sys.stderr)
        for reason in result.get("reasons", []):
            print(f"  {reason['code']}: {reason['message']}", file=sys.stderr)
        for check in result.get("checks_user_must_add", []):
            print(f"  Check you must add: {check}", file=sys.stderr)
    return 0 if result.get("ok") else 2 if result.get("stage") == "args" else 3


def _cmd_plan(args: argparse.Namespace) -> int:
    if args.prompt_file is not None:
        if args.prompt.strip():
            print("Use either --prompt or --prompt-file, not both", file=sys.stderr)
            return 2
        try:
            args.prompt = args.prompt_file.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeError) as exc:
            print(f"Cannot read prompt file {args.prompt_file}: {exc}", file=sys.stderr)
            return 6
    if args.runfile:
        return _cmd_plan_runfile(args)
    spec_data = None
    if args.from_spec is not None:
        try:
            loaded = json.loads(args.from_spec.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            print(f"Cannot read spec {args.from_spec}: {exc}", file=sys.stderr)
            return 6
        if not isinstance(loaded, dict):
            print(f"Spec file {args.from_spec} must contain a JSON object", file=sys.stderr)
            return 2
        spec_data = loaded["spec"] if isinstance(loaded.get("spec"), dict) else loaded
    elif not args.prompt.strip():
        print("plan requires --prompt TEXT or --from-spec PATH", file=sys.stderr)
        return 2

    res = run_plan_workflow(
        prompt=args.prompt,
        project_name=args.project,
        workspace=args.workspace,
        spec=spec_data,
        spec_only=args.spec_only,
        out_path=args.out,
        lanes_path=args.lanes,
        hub_config_path=args.hub_config,
        hosts_dir=args.hosts_dir,
        host_override=args.host,
        state_dir_override=args.state_dir,
        ledger_override=args.ledger,
        user_lanes_path=args.user_lanes,
        checks_dir=args.checks_dir,
        passed_gates=args.gate,
        keys_dir=args.keys_dir,
        budget_usd=args.budget_usd,
        budget_minutes=args.budget_minutes,
    )
    if args.json:
        print(json.dumps(res, indent=2))
    else:
        if not res.get("ok"):
            print(f"Plan failed at stage={res.get('stage')}: {res.get('error') or res.get('message')}", file=sys.stderr)
            for err in res.get("errors") or ():
                print(f"  {err}", file=sys.stderr)
        else:
            print(f"Plan stage={res['stage']} host={res['host']} workspace={res['workspace']}")
            if res.get("warnings"):
                for warn in res["warnings"]:
                    print(f"  warning: {warn}")
            if res.get("assignments"):
                _print_assignment_table(res["assignments"])
    if res.get("ok"):
        return 0
    if res.get("no_thinking_model_available"):
        return 5
    return 2


def _cmd_bench_list(args: argparse.Namespace) -> int:
    tasks = discover_bench_tasks(bench_dir=args.bench_dir, row=args.row)
    summary = [
        {
            "id": t["id"],
            "row": t["row"],
            "shape": t["shape"],
            "mode": t["mode"],
            "title": t["title"],
            "grading_type": t["grading"]["type"],
            "write_scope": list(t.get("write_scope") or ()),
        }
        for t in tasks
    ]
    if args.json:
        print(json.dumps({"ok": True, "count": len(summary), "tasks": summary}, indent=2))
    else:
        for t in summary:
            print(f"{t['id']:15s} row={t['row']:<2d} mode={t['mode']:<9s} grade={t['grading_type']:<12s} {t['title']}")
        print(f"Total tasks: {len(summary)}")
    return 0


def _cmd_bench_run(args: argparse.Namespace) -> int:
    lanes_data, host_cfg, pools_path, ledger_path = load_runtime_context(
        lanes_path=args.lanes_file,
        hub_config_path=args.hub_config,
        hosts_dir=args.hosts_dir,
        host_override=args.host,
        state_dir_override=args.state_dir,
        ledger_override=args.ledger,
        user_lanes_path=args.user_lanes,
    )
    pools_state = load_pools(pools_path, lanes_data)
    lane_list = [s.strip() for s in str(args.lane_ids or "").split(",") if s.strip()]
    res = run_bench(
        row=args.row,
        lanes=lane_list,
        trials=args.trials,
        max_calls_per_pool=args.max_calls_per_pool,
        max_usd=args.max_usd,
        bench_dir=args.bench_dir,
        registry=lanes_data,
        pools_state=pools_state,
        ledger_path=ledger_path,
        host_id=host_cfg["name"],
        dry_run=bool(args.dry_run),
    )
    if args.json:
        print(json.dumps(res, indent=2))
    else:
        mode_tag = "DRY RUN" if res.get("dry_run") else "RUN"
        summary = res.get("summary") or {}
        print(
            f"Bench {mode_tag} host={res['host']} tasks={res['tasks_count']} "
            f"trials={summary.get('total_trials', 0)} usd=${res['total_usd']:.4f}"
        )
        for cell in res.get("results", ()):
            print(
                f"  {cell['task_id']} x {cell['lane']}: {cell['fraction']} "
                f"(majority={'PASS' if cell['majority_passed'] else 'FAIL'}, paused={cell.get('paused_reason') or '-'})"
            )
        if res.get("paused_lanes"):
            print("Paused lanes:")
            for lane_id, info in sorted(res["paused_lanes"].items()):
                print(f"  {lane_id}: {info['code']} ({info['reason']})")
    return 0


def _cmd_bench_chart(args: argparse.Namespace) -> int:
    lanes_data, _host_cfg, _pools_path, ledger_path = load_runtime_context(
        lanes_path=args.lanes,
        hub_config_path=args.hub_config,
        hosts_dir=args.hosts_dir,
        host_override=args.host,
        state_dir_override=args.state_dir,
        ledger_override=args.ledger,
        user_lanes_path=args.user_lanes,
    )
    events = read_events(ledger_path)
    chart = build_model_usage_chart(
        events,
        lanes_data,
        include_real_work=not bool(args.no_real_work),
    )
    if args.json or args.format == "json":
        print(json.dumps(chart, indent=2))
    else:
        print(render_model_usage_chart_markdown(chart), end="")
    return 0


def _cmd_package(args: argparse.Namespace) -> int:
    res = build_package(
        repo_root=args.repo_root,
        out_dir=args.out_dir,
        version=args.version,
        include_bench=bool(args.include_bench),
    )
    if args.json:
        print(json.dumps(res, indent=2))
    else:
        coord = res["manifest"]["coordinator"]
        print(
            f"Packaged {coord['file']} ({coord['size_bytes']} bytes, sha256={coord['sha256']}) "
            f"-> {res['manifest_path']}"
        )
        if res.get("bench_zip"):
            bench_meta = res["manifest"]["bench"]
            print(f"Packaged {bench_meta['file']} ({bench_meta['size_bytes']} bytes, sha256={bench_meta['sha256']})")
    return 0


def _cmd_selftest(args: argparse.Namespace) -> int:
    res = run_selftest(
        repo_root=args.repo_root,
        host_override=args.host,
        run_agents_scan=not bool(args.no_agents_scan),
    )
    if args.json:
        print(json.dumps(res, indent=2))
    else:
        print(f"Selftest ({res['repo_root']}): {'OK' if res['ok'] else 'FAILED'}")
        for chk in res["checks"]:
            tag = "PASS" if chk["ok"] else "FAIL"
            print(f"  [{tag}] {chk['name']}: {chk['detail']}")
    return 0 if res["ok"] else 1


def _cmd_uninstall(args: argparse.Namespace) -> int:
    res = run_uninstall(
        app_dir=args.app_dir,
        data_dir=args.data_dir,
        dry_run=not bool(args.apply),
        projects_path=args.projects_path,
    )
    if args.json:
        print(json.dumps(res, indent=2))
    else:
        mode = "APPLY" if not res["dry_run"] else "DRY-RUN"
        print(
            f"Uninstall [{mode}]: planned={len(res['planned_removals'])} "
            f"deleted={len(res['deleted'])} protected_projects={len(res['protected_projects'])}"
        )
        for path in res["planned_removals"]:
            print(f"  target: {path}")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    # State symbols (e.g. the paused sign) cannot be encoded on a cp1252 pipe or console;
    # print a replacement character there instead of crashing the command.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass
    parser = _build_parser()
    args = parser.parse_args(argv)

    try:
        if args.group == "index":
            from .code_index import current_workspace, query
            state_dir = args.state_dir if args.state_dir is not None else HUB_ROOT / ".dispatch"
            workspace = args.workspace if args.workspace is not None else current_workspace()
            print(json.dumps(query(workspace, state_dir, args.action, getattr(args, "name", None) or getattr(args, "path", None)), indent=2))
            return 0
        if args.group == "registry":
            if args.action == "check":
                return _cmd_registry_check(args)
            if args.action == "render":
                return _cmd_registry_render(args)
            if args.action == "show":
                return _cmd_registry_show(args)
        elif args.group == "pools":
            if args.action == "show":
                return _cmd_pools_show(args)
            if args.action == "set":
                return _cmd_pools_set(args)
            if args.action == "probe":
                return _cmd_pools_probe(args)
        elif args.group == "route":
            return _cmd_route(args)
        elif args.group == "submit":
            return _cmd_submit(args)
        elif args.group == "status":
            return _cmd_status(args)
        elif args.group == "note":
            return _cmd_note(args)
        elif args.group == "resubmit":
            return _cmd_resubmit(args)
        elif args.group == "drain":
            return _cmd_drain(args)
        elif args.group == "report":
            return _cmd_report(args)
        elif args.group == "ledger":
            if args.action == "import":
                return _cmd_ledger_import(args)
        elif args.group == "keys":
            if args.action == "set":
                return _cmd_keys_set(args)
            if args.action == "delete":
                return _cmd_keys_delete(args)
            if args.action == "list":
                return _cmd_keys_list(args)
        elif args.group == "projects":
            if args.action == "list":
                return _cmd_projects_list(args)
            if args.action == "add":
                return _cmd_projects_add(args)
            if args.action == "remove":
                return _cmd_projects_remove(args)
            if args.action == "add-check":
                return _cmd_projects_add_check(args)
            if args.action == "enforce":
                return _cmd_projects_enforce(args)
        elif args.group == "run":
            if args.action == "check":
                return _cmd_run_check(args)
            return _cmd_run_control(args)
        elif args.group == "roles":
            if args.action == "show":
                return _cmd_roles_show(args)
            if args.action == "resolve":
                return _cmd_roles_resolve(args)
        elif args.group == "plan":
            return _cmd_plan(args)
        elif args.group == "bench":
            if args.action == "list":
                return _cmd_bench_list(args)
            if args.action == "run":
                return _cmd_bench_run(args)
            if args.action == "chart":
                return _cmd_bench_chart(args)
        elif args.group == "package":
            return _cmd_package(args)
        elif args.group == "selftest":
            return _cmd_selftest(args)
        elif args.group == "uninstall":
            return _cmd_uninstall(args)
    except (RecursionGuardError, PermissionError) as exc:
        print(str(exc), file=sys.stderr)
        return 3
    except (LockTimeoutError, DispatcherConfigError, KeyStoreError, ValueError, OSError) as exc:
        print(str(exc), file=sys.stderr)
        return 6

    parser.error(f"Unsupported command: {args.group} {args.action}")
    return 2
