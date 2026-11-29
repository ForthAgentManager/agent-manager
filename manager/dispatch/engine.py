"""Core execution engine for submit, status, note, resubmit, and drain (Phase P4)."""

from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import uuid
from typing import Any, Callable, Collection, Mapping, Sequence

from . import (
    DEFAULT_HOSTS_DIR,
    DEFAULT_HUB_CONFIG_PATH,
    DEFAULT_LANES_PATH,
    HUB_ROOT,
    PACKAGE_ROOT,
)
from .adapters import AdapterResult
from .adapters.hub import CommandOverrideFn, run_hub_adapter
from .adapters.localscout import (
    LocalScoutRunner,
    SelectorFn,
    query_localscout_selector,
    run_localscout_forth_define,
)
from .adapters.ollama_chat import run_ollama_chat_adapter
from .adapters.openai_compat import run_openai_compat_adapter
from .adapters.vibe import VibeRunner, run_vibe_adapter
from .checks import run_named_checks
from .ledger import append_event, fold_events, load_folded_attempts, packet_history, read_events
from .monitor_spool import emit_monitor_spool_event
from .pools import (
    enrich_pool_snapshot,
    evaluate_all_pools,
    format_utc_iso,
    load_pools,
    load_runtime_context,
    parse_iso_datetime,
    record_quota_exhaustion,
    record_rate_limits,
    save_pools,
    utc_now,
)
from .projects import is_project_registered, list_projects_status
from .prompts import PROMPTS_DIR, build_worker_prompt
from .registry import USER_CHAT_LAUNCHERS, is_pseudo_lane
from .review_tiers import auto_review_config, review_tier
from .route import (
    DEFAULT_CHECKS_DIR,
    DEFAULT_HUB_JOBS_DIR,
    Decision,
    inspect_git_workspace,
    load_running_jobs,
    load_workspace_checks,
    route,
)
from .scope import (
    capture_workspace_snapshot,
    check_resolved_models,
    diff_workspace_snapshots,
)
from .state import (
    LockTimeoutError,
    apply_lane_pauses,
    atomic_write_json,
    atomic_write_text,
    dispatch_lock,
    ensure_worktree,
    get_boot_time,
    list_worktrees,
    load_lane_pauses,
    reap_stale_runs,
    release_slot,
    reserve_slot,
    save_lane_pause,
)

CREATE_BREAKAWAY_FROM_JOB = 0x01000000
AUTO_REVIEW_DIFF_THRESHOLD = 30  # default; lanes.json auto_review.min_diff_lines overrides it


class RecursionGuardError(RuntimeError):
    """Raised when dispatch submit/resubmit/drain is invoked from inside a worker job."""

    def __init__(self, job_id: str, env_var: str) -> None:
        self.job_id = job_id
        self.env_var = env_var
        super().__init__(f"dispatch refused: called from inside worker job {job_id}")


class DispatcherConfigError(ValueError):
    """Raised on bad configuration or missing runtime files (exit code 6)."""


def check_recursion_guard(env: Mapping[str, str] | None = None) -> None:
    """Refuse execution if WORKER_HUB_JOB or DISPATCH_PACKET is present in env."""
    source = env if env is not None else os.environ
    hub_job = (source.get("WORKER_HUB_JOB") or "").strip()
    if hub_job:
        raise RecursionGuardError(hub_job, "WORKER_HUB_JOB")
    pkt_id = (source.get("DISPATCH_PACKET") or "").strip()
    if pkt_id:
        raise RecursionGuardError(pkt_id, "DISPATCH_PACKET")


def _generate_packet_id(now: dt.datetime) -> str:
    return now.astimezone(dt.timezone.utc).strftime("%Y%m%dT%H%M%S") + "-" + uuid.uuid4().hex[:8]


def _resolve_brief_text(
    packet: Mapping[str, Any],
    state_dir: Path,
    *,
    packet_path: Path | None = None,
) -> str:
    raw = str(packet.get("brief_file") or "").strip()
    if not raw:
        raise DispatcherConfigError("Packet has empty brief_file")
    cand = Path(raw)
    candidates: list[Path] = []
    if cand.is_absolute():
        candidates.append(cand)
    else:
        candidates.append(state_dir / cand)
        if packet_path is not None:
            candidates.append(packet_path.resolve().parent / cand)
    for path in candidates:
        if path.is_file():
            return path.read_text(encoding="utf-8-sig")
    raise DispatcherConfigError(f"Brief file not found: {raw} (checked {[str(c) for c in candidates]})")


def _extract_review_verdict(text: str) -> dict[str, Any] | None:
    """Extract trailing JSON review verdict ({verdict, findings}) from reviewer output."""
    if not text:
        return None
    matches = list(re.finditer(r"\{[^{}]*\"verdict\"[^{}]*\}", text, flags=re.DOTALL))
    for match in reversed(matches):
        try:
            obj = json.loads(match.group(0))
        except ValueError:
            continue
        if (
            isinstance(obj, dict)
            and obj.get("verdict") in ("ok", "concerns", "reject")
            and isinstance(obj.get("findings"), list)
            and all(isinstance(f, str) for f in obj["findings"])
        ):
            return {"verdict": obj["verdict"], "findings": obj["findings"]}
    return None


def _run_adapter(
    *,
    packet: Mapping[str, Any],
    attempt_id: str,
    lane_id: str,
    lane_spec: Mapping[str, Any],
    prompt_path: Path,
    prompt_text: str,
    effective_workspace: Path,
    host_cfg: Mapping[str, Any],
    timeout_s: float,
    hub_config: Mapping[str, Any] | None,
    hub_jobs_dir: Path | None,
    hub_command_override: Sequence[str] | CommandOverrideFn | None,
    localscout_runner: LocalScoutRunner | None,
    vibe_runner: VibeRunner | None,
    keys_dir: Path | str | None = None,
    provider_meta: Mapping[str, Any] | None = None,
    now: dt.datetime | None,
    resume_job: str | None = None,
    resume_message: str | None = None,
) -> AdapterResult:
    launcher = str(lane_spec.get("launcher") or "")
    if launcher == "hub":
        return run_hub_adapter(
            packet,
            attempt_id=attempt_id,
            lane_id=lane_id,
            lane_spec=lane_spec,
            prompt_path=prompt_path,
            effective_workspace=effective_workspace,
            timeout_s=timeout_s,
            hub_config=hub_config,
            hub_jobs_dir=hub_jobs_dir,
            command_override=hub_command_override,
            now=now,
            resume_job=resume_job,
            resume_message=resume_message,
        )
    if launcher == "localscout":
        if packet.get("mode") == "forth_define" or lane_id == "local.forth":
            return run_localscout_forth_define(
                packet,
                lane_id=lane_id,
                lane_spec=lane_spec,
                host_cfg=host_cfg,
                timeout_s=timeout_s,
                runner=localscout_runner,
                now=now,
            )
        return AdapterResult(
            status="infrastructure_failure",
            worker_status="unknown",
            error_code="no_cli",
            stderr=f"LocalScout lane {lane_id} has no CLI entry",
        )
    if launcher == "vibe":
        return run_vibe_adapter(
            packet,
            lane_id=lane_id,
            lane_spec=lane_spec,
            prompt_text=prompt_text,
            effective_workspace=effective_workspace,
            host_cfg=host_cfg,
            timeout_s=timeout_s,
            runner=vibe_runner,
            now=now,
        )
    if launcher == "ollama_chat":
        return run_ollama_chat_adapter(
            packet,
            lane_id=lane_id,
            lane_spec=lane_spec,
            prompt_text=prompt_text,
            timeout_s=timeout_s,
            provider_meta=provider_meta,
            now=now,
        )
    if launcher == "openai_compat":
        return run_openai_compat_adapter(
            packet,
            lane_id=lane_id,
            lane_spec=lane_spec,
            prompt_text=prompt_text,
            timeout_s=timeout_s,
            keys_dir=keys_dir,
            provider_meta=provider_meta,
            now=now,
        )
    return AdapterResult(
        status="infrastructure_failure",
        worker_status="unknown",
        error_code="unsupported_launcher",
        stderr=f"Unsupported launcher: {launcher}",
    )


def _write_packet_result(state_dir: Path, packet_id: str, result: Mapping[str, Any]) -> Path:
    path = state_dir / "packets" / packet_id / "result.json"
    atomic_write_json(path, dict(result))
    return path


def _save_packet_copy(state_dir: Path, packet: Mapping[str, Any], brief_text: str) -> Path:
    pkt_id = str(packet["id"])
    pkt_dir = state_dir / "packets" / pkt_id
    pkt_dir.mkdir(parents=True, exist_ok=True)
    brief_dest = pkt_dir / "brief.md"
    if not brief_dest.is_file():
        atomic_write_text(brief_dest, brief_text)
    saved = dict(packet)
    if not Path(str(saved["brief_file"])).is_absolute():
        rel_default = f"packets/{pkt_id}/brief.md"
        if not (state_dir / str(saved["brief_file"])).is_file():
            saved["brief_file"] = rel_default
    pkt_path = pkt_dir / "packet.json"
    atomic_write_json(pkt_path, saved)
    return pkt_path


def _collect_local_selectors(
    lanes_data: Mapping[str, Any],
    host_cfg: Mapping[str, Any],
    *,
    selector_fn: SelectorFn | None,
) -> dict[str, dict[str, Any]] | None:
    if "localscout" not in set(host_cfg.get("launchers", ())) and selector_fn is None:
        return None
    results: dict[str, dict[str, Any]] = {}
    for lane_id, spec in lanes_data.get("lanes", {}).items():
        if spec.get("launcher") == "localscout" and spec.get("state") == "active":
            results[lane_id] = query_localscout_selector(
                lane_id,
                spec,
                host_cfg=host_cfg,
                selector_fn=selector_fn,
            )
    return results


def spawn_detached_submit(
    packet: Mapping[str, Any],
    *,
    packet_path: Path | None = None,
    lanes_path: Path = DEFAULT_LANES_PATH,
    hub_config_path: Path = DEFAULT_HUB_CONFIG_PATH,
    hosts_dir: Path = DEFAULT_HOSTS_DIR,
    host_override: str | None = None,
    state_dir_override: Path | None = None,
    ledger_override: Path | None = None,
    user_lanes_path: Path | None = None,
    keys_dir: Path | str | None = None,
    hub_jobs_dir: Path | None = DEFAULT_HUB_JOBS_DIR,
    checks_dir: Path = DEFAULT_CHECKS_DIR,
    passed_gates: Collection[str] = (),
    wave_size: int = 1,
) -> dict[str, Any]:
    """Persist packet with a concrete ID and launch `dispatch submit --wait` detached."""
    check_recursion_guard()
    lanes_data, host_cfg, pools_path, ledger_path = load_runtime_context(
        lanes_path=lanes_path,
        hub_config_path=hub_config_path,
        hosts_dir=hosts_dir,
        host_override=host_override,
        state_dir_override=state_dir_override,
        ledger_override=ledger_override,
        user_lanes_path=user_lanes_path,
    )
    state_dir = pools_path.parent
    pkt = dict(packet)
    if pkt.get("id") in (None, "", "auto"):
        pkt["id"] = _generate_packet_id(utc_now())
    packet_id = str(pkt["id"])
    brief_text = _resolve_brief_text(pkt, state_dir, packet_path=packet_path)
    saved_pkt_path = _save_packet_copy(state_dir, pkt, brief_text)

    _write_packet_result(
        state_dir,
        packet_id,
        {
            "packet_id": packet_id,
            "status": "submitted",
            "exit_code": None,
            "submitted_at": format_utc_iso(utc_now()),
        },
    )

    cmd = [
        sys.executable,
        "-B",
        "-m",
        "dispatch",
        "submit",
        "--wait",
        "--json",
        "--host",
        str(host_cfg["name"]),
        "--packet",
        str(saved_pkt_path),
        "--lanes",
        str(lanes_path),
        "--hub-config",
        str(hub_config_path),
        "--hosts-dir",
        str(hosts_dir),
        "--state-dir",
        str(state_dir),
        "--ledger",
        str(ledger_path),
        "--checks-dir",
        str(checks_dir),
        "--wave-size",
        str(wave_size),
    ]
    if hub_jobs_dir is not None:
        cmd.extend(["--hub-jobs-dir", str(hub_jobs_dir)])
    if user_lanes_path is not None:
        cmd.extend(["--user-lanes", str(user_lanes_path)])
    if keys_dir is not None:
        cmd.extend(["--keys-dir", str(keys_dir)])
    for gate in passed_gates:
        cmd.extend(["--gate", gate])

    log_path = state_dir / "packets" / packet_id / "runner.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    flags = (subprocess.CREATE_NO_WINDOW | subprocess.DETACHED_PROCESS) if os.name == "nt" else 0
    with log_path.open("ab") as log_f:
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=str(HUB_ROOT),
                stdin=subprocess.DEVNULL,
                stdout=log_f,
                stderr=log_f,
                creationflags=flags | (CREATE_BREAKAWAY_FROM_JOB if os.name == "nt" else 0),
                start_new_session=os.name != "nt",
            )
        except OSError:
            proc = subprocess.Popen(
                cmd,
                cwd=str(HUB_ROOT),
                stdin=subprocess.DEVNULL,
                stdout=log_f,
                stderr=log_f,
                creationflags=flags,
                start_new_session=os.name != "nt",
            )

    return {
        "packet_id": packet_id,
        "status": "submitted",
        "runner_pid": proc.pid,
        "result_path": str(state_dir / "packets" / packet_id / "result.json"),
    }


def submit_packet(
    packet: Mapping[str, Any],
    *,
    packet_path: Path | None = None,
    lanes_path: Path = DEFAULT_LANES_PATH,
    hub_config_path: Path = DEFAULT_HUB_CONFIG_PATH,
    hosts_dir: Path = DEFAULT_HOSTS_DIR,
    host_override: str | None = None,
    state_dir_override: Path | None = None,
    ledger_override: Path | None = None,
    user_lanes_path: Path | None = None,
    keys_dir: Path | str | None = None,
    hub_jobs_dir: Path | None = DEFAULT_HUB_JOBS_DIR,
    checks_dir: Path = DEFAULT_CHECKS_DIR,
    prompts_dir: Path = PROMPTS_DIR,
    history: Sequence[Mapping[str, Any]] = (),
    passed_gates: Collection[str] = (),
    wave_size: int = 1,
    wait_poll_s: float = 0.25,
    hub_config_override: Mapping[str, Any] | None = None,
    hub_command_override: Sequence[str] | CommandOverrideFn | None = None,
    localscout_runner: LocalScoutRunner | None = None,
    vibe_runner: VibeRunner | None = None,
    selector_fn: SelectorFn | None = None,
    now_fn: Callable[[], dt.datetime] = utc_now,
    sam_spool_dir: Path | None = None,
    _allow_auto_review: bool = True,
    resume_job: str | None = None,
    resume_message: str | None = None,
) -> tuple[int, dict[str, Any]]:
    """Run a packet synchronously through routing, execution, checks, and ledger recording."""
    check_recursion_guard()

    lanes_data, host_cfg, pools_path, ledger_path = load_runtime_context(
        lanes_path=lanes_path,
        hub_config_path=hub_config_path,
        hosts_dir=hosts_dir,
        host_override=host_override,
        state_dir_override=state_dir_override,
        ledger_override=ledger_override,
        user_lanes_path=user_lanes_path,
    )
    state_dir = pools_path.parent
    host_name = str(host_cfg["name"])
    hub_cfg = dict(hub_config_override) if hub_config_override is not None else json.loads(
        Path(hub_config_path).read_text(encoding="utf-8")
    )

    ref_now = now_fn().astimezone(dt.timezone.utc)
    pkt = dict(packet)
    if pkt.get("id") in (None, "", "auto"):
        pkt["id"] = _generate_packet_id(ref_now)
    packet_id = str(pkt["id"])
    brief_text = _resolve_brief_text(pkt, state_dir, packet_path=packet_path)
    _save_packet_copy(state_dir, pkt, brief_text)

    is_internal_auto_review = (
        not _allow_auto_review
        and isinstance(pkt.get("origin"), Mapping)
        and pkt["origin"].get("kind") == "dispatcher"
    )
    workspace_raw = str(pkt.get("workspace") or "")
    if not is_internal_auto_review and workspace_raw.strip():
        enforced, registered = is_project_registered(state_dir, workspace_raw)
        if enforced and not registered:
            res = {
                "packet_id": packet_id,
                "status": "rejected",
                "action": "reject",
                "exit_code": 2,
                "reasons": [
                    f"unregistered_project: workspace {workspace_raw!r} is not registered in projects.json"
                ],
            }
            _write_packet_result(state_dir, packet_id, res)
            return 2, res

    budget_minutes = float((pkt.get("budget") or {}).get("minutes") or 30.0)
    deadline_mono = time.monotonic() + (budget_minutes * 60.0)

    own_attempts = packet_history(ledger_path, packet_id)
    attempt_seq = len(own_attempts)
    combined_history: list[dict[str, Any]] = [dict(h) for h in (history or own_attempts)]
    allow_auto_sam = (
        state_dir_override is None
        and ledger_override is None
        and hub_command_override is None
        and hosts_dir == DEFAULT_HOSTS_DIR
    )

    def _emit_sam(
        lifecycle: str,
        *,
        sam_attempt_id: str | None,
        lane: str | None = None,
        spec: Mapping[str, Any] | None = None,
        hub_job: str | None = None,
        actual_model: str | None = None,
        outcome: str | None = None,
        error_code: str | None = None,
        error_summary: str | None = None,
        duration_ms: int | None = None,
        occurred_at: dt.datetime | None = None,
    ) -> None:
        lane_map = spec or {}
        req_model = str(lane_map.get("expect_model") or lane_map.get("model") or "").strip() or None
        emit_monitor_spool_event(
            lifecycle,
            spool_dir=sam_spool_dir,
            allow_auto=allow_auto_sam,
            packet_id=packet_id,
            attempt_id=sam_attempt_id,
            lane=lane,
            pool=lane_map.get("pool"),
            family=lane_map.get("family"),
            hub_job=hub_job,
            title=pkt.get("title"),
            mode=pkt.get("mode"),
            shape=pkt.get("shape"),
            requested_model=req_model,
            actual_model=actual_model,
            outcome=outcome,
            error_code=error_code,
            error_summary=error_summary,
            duration_ms=duration_ms,
            project=Path(workspace_raw).name if workspace_raw.strip() else None,
            occurred_at=occurred_at,
        )

    while True:
        remaining_s = deadline_mono - time.monotonic()
        if remaining_s <= 0:
            res = {
                "packet_id": packet_id,
                "status": "handed_back",
                "action": "handback_to_coordinator",
                "exit_code": 5,
                "reasons": ["budget_minutes_exhausted"],
                "outcome": "unverified",
            }
            _write_packet_result(state_dir, packet_id, res)
            return 5, res

        # Critical section: reap -> evaluate -> route -> reserve
        chosen_lane: str | None = None
        decision: Decision | None = None
        attempt_id: str | None = None
        lane_spec: dict[str, Any] = {}
        known_checks: dict[str, Any] = {}
        reserved = False

        reap_stale_runs(
            state_dir,
            hub_jobs_dir=hub_jobs_dir,
            host_name=host_name,
            now=now_fn(),
        )

        with dispatch_lock(state_dir):
            cur_now = now_fn().astimezone(dt.timezone.utc)
            eff_lanes = apply_lane_pauses(lanes_data, state_dir)
            pools_state = load_pools(pools_path, eff_lanes)
            evaluated_pools = evaluate_all_pools(
                eff_lanes, pools_state, now=cur_now, ledger_path=ledger_path
            )
            running_jobs = load_running_jobs(state_dir, hub_jobs_dir=hub_jobs_dir)

            workspace = str(pkt.get("workspace") or "")
            known_checks = load_workspace_checks(workspace, checks_dir=checks_dir) if workspace else {}
            is_git_repo, workspace_dirty = (
                inspect_git_workspace(workspace) if workspace else (None, False)
            )
            local_sel = _collect_local_selectors(eff_lanes, host_cfg, selector_fn=selector_fn)

            exclude_families: list[str] = []
            if pkt.get("mode") == "review" and pkt.get("parent_id"):
                parent_hist = packet_history(ledger_path, str(pkt["parent_id"]))
                for ph in parent_hist:
                    p_lane = ph.get("lane")
                    if isinstance(p_lane, str) and p_lane in eff_lanes["lanes"]:
                        fam = eff_lanes["lanes"][p_lane].get("family")
                        if isinstance(fam, str) and fam:
                            exclude_families.append(fam)

            decision = route(
                pkt,
                eff_lanes,
                evaluated_pools,
                running_jobs,
                host_cfg,
                combined_history,
                known_checks=known_checks,
                workspace_dirty=workspace_dirty,
                is_git_repo=is_git_repo,
                passed_gates=passed_gates,
                local_selector_results=local_sel,
                wave_size=wave_size,
                exclude_families=exclude_families,
                now=cur_now,
            )

            if decision.action == "reject":
                res = {
                    "packet_id": packet_id,
                    "status": "rejected",
                    "action": "reject",
                    "exit_code": 2,
                    "reasons": list(decision.reasons),
                    "decision": decision.to_dict(),
                }
                _write_packet_result(state_dir, packet_id, res)
                return 2, res

            if decision.action == "queue":
                attempt_seq += 1
                attempt_id = f"{packet_id}.{attempt_seq}"
                queue_dir = state_dir / "queue"
                queue_dir.mkdir(parents=True, exist_ok=True)
                atomic_write_json(
                    queue_dir / f"{packet_id}.json",
                    {
                        "packet_id": packet_id,
                        "wake_at": decision.wake_at,
                        "queued_at": format_utc_iso(cur_now),
                        "reasons": list(decision.reasons),
                        "packet": pkt,
                        "history": combined_history,
                    },
                )
                append_event(
                    ledger_path,
                    {
                        "time": format_utc_iso(cur_now),
                        "host": host_name,
                        "packet_id": packet_id,
                        "attempt_id": attempt_id,
                        "event": "queued",
                        "parent_id": pkt.get("parent_id"),
                        "shape": pkt.get("shape"),
                        "mode": pkt.get("mode"),
                        "kind": "review" if pkt.get("mode") == "review" and pkt.get("parent_id") else "work",
                        "workspace": workspace,
                        "write_scope": list(pkt.get("write_scope") or ()),
                        "decision": {
                            "chosen": None,
                            "considered": [c.to_dict() for c in decision.considered],
                            "overridden": decision.overridden,
                        },
                        "status": "queued",
                        "outcome": "unverified",
                    },
                    state_dir=state_dir,
                )
                res = {
                    "packet_id": packet_id,
                    "attempt_id": attempt_id,
                    "status": "queued",
                    "action": "queue",
                    "wake_at": decision.wake_at,
                    "exit_code": 4,
                    "reasons": list(decision.reasons),
                    "decision": decision.to_dict(),
                }
                _write_packet_result(state_dir, packet_id, res)
                return 4, res

            if decision.action == "handback_to_coordinator":
                attempt_seq += 1
                attempt_id = f"{packet_id}.{attempt_seq}"
                append_event(
                    ledger_path,
                    {
                        "time": format_utc_iso(cur_now),
                        "host": host_name,
                        "packet_id": packet_id,
                        "attempt_id": attempt_id,
                        "event": "handed_back",
                        "parent_id": pkt.get("parent_id"),
                        "shape": pkt.get("shape"),
                        "mode": pkt.get("mode"),
                        "kind": "review" if pkt.get("mode") == "review" and pkt.get("parent_id") else "work",
                        "workspace": workspace,
                        "write_scope": list(pkt.get("write_scope") or ()),
                        "decision": {
                            "chosen": None,
                            "considered": [c.to_dict() for c in decision.considered],
                            "overridden": decision.overridden,
                        },
                        "status": "handed_back",
                        "outcome": "unverified",
                        "outcome_note": "; ".join(decision.reasons),
                    },
                    state_dir=state_dir,
                )
                res = {
                    "packet_id": packet_id,
                    "attempt_id": attempt_id,
                    "status": "handed_back",
                    "action": "handback_to_coordinator",
                    "exit_code": 5,
                    "reasons": list(decision.reasons),
                    "decision": decision.to_dict(),
                    "outcome": "unverified",
                }
                _write_packet_result(state_dir, packet_id, res)
                _emit_sam(
                    "handed_back",
                    sam_attempt_id=attempt_id,
                    error_code="handback_to_coordinator",
                    error_summary="; ".join(decision.reasons),
                    occurred_at=cur_now,
                )
                return 5, res

            if decision.action == "launch":
                assert decision.chosen is not None
                chosen_lane = decision.chosen
                lane_spec = eff_lanes["lanes"][chosen_lane]
                attempt_seq += 1
                attempt_id = f"{packet_id}.{attempt_seq}"
                kind = "review" if pkt.get("mode") == "review" and pkt.get("parent_id") else "work"
                model_label = str(lane_spec.get("expect_model") or lane_spec.get("model") or "")
                reserve_slot(
                    state_dir,
                    {
                        "attempt_id": attempt_id,
                        "packet_id": packet_id,
                        "dispatch_id": attempt_id,
                        "parent_id": pkt.get("parent_id"),
                        "shape": pkt.get("shape"),
                        "mode": pkt["mode"],
                        "lane": chosen_lane,
                        "model": model_label or None,
                        "pool": lane_spec["pool"],
                        "kind": kind,
                        "workspace": workspace,
                        "write_scope": list(pkt.get("write_scope") or ()),
                        "isolation": pkt.get("isolation", "none"),
                        "runner_pid": os.getpid(),
                        "boot_time": format_utc_iso(get_boot_time()),
                        "started_at": format_utc_iso(cur_now),
                    },
                )
                reserved = True
                try:
                    append_event(
                        ledger_path,
                        {
                            "time": format_utc_iso(cur_now),
                            "host": host_name,
                            "packet_id": packet_id,
                            "attempt_id": attempt_id,
                            "event": "routed",
                            "parent_id": pkt.get("parent_id"),
                            "shape": pkt.get("shape"),
                            "mode": pkt["mode"],
                            "lane": chosen_lane,
                            "model": model_label or None,
                            "pool": lane_spec["pool"],
                            "kind": kind,
                            "workspace": workspace,
                            "write_scope": list(pkt.get("write_scope") or ()),
                            "decision": {
                                "chosen": chosen_lane,
                                "considered": [c.to_dict() for c in decision.considered],
                                "overridden": decision.overridden,
                            },
                            "status": "routed",
                            "outcome": "unverified",
                        },
                        state_dir=state_dir,
                    )
                except Exception:
                    release_slot(state_dir, attempt_id)
                    reserved = False
                    raise

        if decision.action == "wait":
            sleep_for = min(wait_poll_s, max(0.01, deadline_mono - time.monotonic()))
            time.sleep(sleep_for)
            continue

        assert chosen_lane is not None and attempt_id is not None and decision is not None
        worktree_path: Path | None = None
        worktree_branch: str | None = None
        sam_launched = False
        sam_terminal_emitted = False
        launch_mono = time.monotonic()
        try:
            pkt_ws = Path(str(pkt["workspace"])).resolve()
            if pkt.get("isolation") == "worktree":
                worktree_path, worktree_branch = ensure_worktree(state_dir, pkt_ws, packet_id)
                eff_ws = worktree_path
            else:
                eff_ws = pkt_ws

            before_snap = capture_workspace_snapshot(
                eff_ws,
                write_scope=pkt.get("write_scope") or (),
                read_scope=pkt.get("read_scope") or (),
            )

            prompt_text = build_worker_prompt(
                pkt,
                brief_text,
                effective_workspace=eff_ws,
                prompts_dir=prompts_dir,
            )
            attempt_dir = state_dir / "packets" / packet_id / "attempts" / attempt_id
            attempt_dir.mkdir(parents=True, exist_ok=True)
            prompt_path = attempt_dir / "prompt.txt"
            atomic_write_text(prompt_path, prompt_text)

            launch_now = now_fn().astimezone(dt.timezone.utc)
            append_event(
                ledger_path,
                {
                    "time": format_utc_iso(launch_now),
                    "host": host_name,
                    "packet_id": packet_id,
                    "attempt_id": attempt_id,
                    "event": "launched",
                    "lane": chosen_lane,
                    "pool": lane_spec["pool"],
                    "status": "running",
                },
                state_dir=state_dir,
            )
            launch_mono = time.monotonic()
            sam_launched = True
            _emit_sam(
                "launched",
                sam_attempt_id=attempt_id,
                lane=chosen_lane,
                spec=lane_spec,
                occurred_at=launch_now,
            )

            lane_timeout = float(lane_spec.get("timeout_s") or 1800.0)
            rem_s = max(1.0, deadline_mono - time.monotonic())
            attempt_timeout = min(lane_timeout, rem_s)

            top_provider_meta = lanes_data.get("provider_meta")
            lane_provider_meta = (
                top_provider_meta.get(chosen_lane)
                if isinstance(top_provider_meta, Mapping)
                and isinstance(top_provider_meta.get(chosen_lane), Mapping)
                else None
            )

            ad_res = _run_adapter(
                packet=pkt,
                attempt_id=attempt_id,
                lane_id=chosen_lane,
                lane_spec=lane_spec,
                prompt_path=prompt_path,
                prompt_text=prompt_text,
                effective_workspace=eff_ws,
                host_cfg=host_cfg,
                timeout_s=attempt_timeout,
                hub_config=hub_cfg,
                hub_jobs_dir=hub_jobs_dir,
                hub_command_override=hub_command_override,
                localscout_runner=localscout_runner,
                vibe_runner=vibe_runner,
                keys_dir=keys_dir,
                provider_meta=lane_provider_meta,
                now=now_fn(),
                resume_job=resume_job,
                resume_message=resume_message,
            )

            after_snap = capture_workspace_snapshot(
                eff_ws,
                write_scope=pkt.get("write_scope") or (),
                read_scope=pkt.get("read_scope") or (),
            )
            scope_diff = diff_workspace_snapshots(
                before_snap,
                after_snap,
                eff_ws,
                write_scope=pkt.get("write_scope") or (),
                mode=str(pkt["mode"]),
            )

            fin_now = now_fn().astimezone(dt.timezone.utc)
            pool_state_after: str | None = None

            if ad_res.status == "quota" and ad_res.parsed_error is not None:
                with dispatch_lock(state_dir):
                    pools_state = load_pools(pools_path, lanes_data)
                    record_quota_exhaustion(
                        pools_state,
                        lane_spec["pool"],
                        ad_res.parsed_error,
                        job_id=ad_res.hub_job_id or attempt_id,
                        now=fin_now,
                    )
                    save_pools(pools_path, pools_state, lock_path=state_dir / "dispatch.lock")
                pool_state_after = "exhausted"
            elif ad_res.rate_limits:
                # The worker CLI reported the plan's own usage windows: keep the pool current.
                with dispatch_lock(state_dir):
                    pools_state = load_pools(pools_path, lanes_data)
                    observed = record_rate_limits(
                        pools_state,
                        lanes_data,
                        lane_spec["pool"],
                        ad_res.rate_limits,
                        job_id=ad_res.hub_job_id or attempt_id,
                        now=fin_now,
                    )
                    if observed is not None:
                        save_pools(pools_path, pools_state, lock_path=state_dir / "dispatch.lock")
                        pool_state_after = observed.get("state")

            append_event(
                ledger_path,
                {
                    "time": format_utc_iso(fin_now),
                    "host": host_name,
                    "packet_id": packet_id,
                    "attempt_id": attempt_id,
                    "event": "finished",
                    "lane": chosen_lane,
                    "pool": lane_spec["pool"],
                    "resolved_models": list(ad_res.resolved_models),
                    "changed_files": list(scope_diff.changed_files),
                    "hub_job": ad_res.hub_job_id,
                    "status": ad_res.status,
                    "error_code": ad_res.error_code,
                    "seconds": ad_res.seconds,
                    "tokens_in": ad_res.tokens_in,
                    "tokens_out": ad_res.tokens_out,
                    "usd": ad_res.usd,
                    "pool_state_after": pool_state_after,
                    "rate_limits": ad_res.rate_limits,
                    "scope_check": scope_diff.scope_check,
                    **(
                        {
                            "resume_of": (ad_res.raw_record or {}).get("resume_of", resume_job),
                            "resume_mode": (ad_res.raw_record or {}).get("resume_mode") if lane_spec.get("launcher") == "hub" else "fresh",
                            "resume_thread_id": (ad_res.raw_record or {}).get("resume_thread_id"),
                            "resume_reason": (ad_res.raw_record or {}).get("resume_reason") if lane_spec.get("launcher") == "hub" else "adapter cannot resume",
                        }
                        if resume_message is not None else {}
                    ),
                },
                state_dir=state_dir,
            )

            # 1. Quota or infrastructure failure mid-job
            elapsed_ms = int(max(0.0, (time.monotonic() - launch_mono) * 1000.0))
            actual_model = ad_res.resolved_models[-1] if ad_res.resolved_models else None
            if ad_res.status in ("quota", "infrastructure_failure", "timeout", "cli_failed"):
                if scope_diff.workspace_untouched:
                    _emit_sam(
                        "finished",
                        sam_attempt_id=attempt_id,
                        lane=chosen_lane,
                        spec=lane_spec,
                        hub_job=ad_res.hub_job_id,
                        actual_model=actual_model,
                        outcome="fail",
                        error_code=ad_res.error_code or ad_res.status,
                        error_summary=ad_res.stderr or ad_res.error_code or ad_res.status,
                        duration_ms=elapsed_ms,
                        occurred_at=fin_now,
                    )
                    sam_terminal_emitted = True
                    combined_history.append(
                        {
                            "lane": chosen_lane,
                            "status": ad_res.status,
                            "error_code": ad_res.error_code or ad_res.status,
                            "same_submit": True,
                            "workspace_untouched": True,
                            "changed_files": [],
                        }
                    )
                    continue

                hb_reason = (
                    f"{ad_res.status}_with_workspace_changes: lane={chosen_lane}, "
                    f"changed_files={list(scope_diff.changed_files)}"
                )
                append_event(
                    ledger_path,
                    {
                        "time": format_utc_iso(now_fn()),
                        "host": host_name,
                        "packet_id": packet_id,
                        "attempt_id": attempt_id,
                        "event": "handed_back",
                        "status": "handed_back",
                        "error_code": ad_res.error_code or ad_res.status,
                        "changed_files": list(scope_diff.changed_files),
                        "outcome": "unverified",
                        "outcome_note": hb_reason,
                    },
                    state_dir=state_dir,
                )
                res = {
                    "packet_id": packet_id,
                    "attempt_id": attempt_id,
                    "lane": chosen_lane,
                    "hub_job": ad_res.hub_job_id,
                    "status": "handed_back",
                    "action": "handback_to_coordinator",
                    "exit_code": 5,
                    "error_code": ad_res.error_code or ad_res.status,
                    "changed_files": list(scope_diff.changed_files),
                    "reasons": [hb_reason],
                    "outcome": "unverified",
                    "worktree_path": str(worktree_path) if worktree_path else None,
                    "branch": worktree_branch,
                }
                _write_packet_result(state_dir, packet_id, res)
                _emit_sam(
                    "handed_back",
                    sam_attempt_id=attempt_id,
                    lane=chosen_lane,
                    spec=lane_spec,
                    hub_job=ad_res.hub_job_id,
                    actual_model=actual_model,
                    error_code=ad_res.error_code or ad_res.status,
                    error_summary=hb_reason,
                    duration_ms=elapsed_ms,
                )
                sam_terminal_emitted = True
                return 5, res

            # 2. Self-verifying lane not accepted -> automatic escalation along route
            if lane_spec.get("self_verifying") and ad_res.accepted is False:
                _emit_sam(
                    "finished",
                    sam_attempt_id=attempt_id,
                    lane=chosen_lane,
                    spec=lane_spec,
                    hub_job=ad_res.hub_job_id,
                    actual_model=actual_model,
                    outcome="fail",
                    error_code="not_accepted",
                    error_summary="self_verifying lane did not accept",
                    duration_ms=elapsed_ms,
                    occurred_at=fin_now,
                )
                sam_terminal_emitted = True
                combined_history.append(
                    {
                        "lane": chosen_lane,
                        "self_verifying": True,
                        "accepted": False,
                        "status": "not_accepted",
                        "error_code": "not_accepted",
                        "same_submit": True,
                    }
                )
                continue

            # 3. Mechanical scope check
            if scope_diff.scope_violation:
                reason = (
                    f"scope_violation: lane={chosen_lane} modified out-of-scope files "
                    f"{list(scope_diff.out_of_scope_files)}"
                )
                append_event(
                    ledger_path,
                    {
                        "time": format_utc_iso(now_fn()),
                        "host": host_name,
                        "packet_id": packet_id,
                        "attempt_id": attempt_id,
                        "event": "handed_back",
                        "status": "scope_violation",
                        "error_code": "scope_violation",
                        "changed_files": list(scope_diff.changed_files),
                        "scope_check": scope_diff.scope_check,
                        "outcome": "unverified",
                        "outcome_note": reason,
                    },
                    state_dir=state_dir,
                )
                res = {
                    "packet_id": packet_id,
                    "attempt_id": attempt_id,
                    "lane": chosen_lane,
                    "hub_job": ad_res.hub_job_id,
                    "status": "scope_violation",
                    "exit_code": 1,
                    "error_code": "scope_violation",
                    "changed_files": list(scope_diff.changed_files),
                    "out_of_scope_files": list(scope_diff.out_of_scope_files),
                    "scope_check": scope_diff.scope_check,
                    "reasons": [reason],
                    "outcome": "unverified",
                    "worktree_path": str(worktree_path) if worktree_path else None,
                    "branch": worktree_branch,
                }
                _write_packet_result(state_dir, packet_id, res)
                _emit_sam(
                    "handed_back",
                    sam_attempt_id=attempt_id,
                    lane=chosen_lane,
                    spec=lane_spec,
                    hub_job=ad_res.hub_job_id,
                    actual_model=actual_model,
                    error_code="scope_violation",
                    error_summary=reason,
                    duration_ms=elapsed_ms,
                )
                sam_terminal_emitted = True
                return 1, res

            # 4. Mechanical model identity check
            model_chk = check_resolved_models(chosen_lane, lane_spec, ad_res.resolved_models)
            if not model_chk.ok:
                pause_reason = f"model_mismatch in job {ad_res.hub_job_id or attempt_id}: {model_chk.reason}"
                save_lane_pause(
                    state_dir,
                    chosen_lane,
                    pause_reason,
                    job_id=ad_res.hub_job_id or attempt_id,
                    now=now_fn(),
                )
                append_event(
                    ledger_path,
                    {
                        "time": format_utc_iso(now_fn()),
                        "host": host_name,
                        "packet_id": packet_id,
                        "attempt_id": attempt_id,
                        "event": "handed_back",
                        "status": "model_mismatch",
                        "error_code": "model_mismatch",
                        "resolved_models": list(ad_res.resolved_models),
                        "outcome": "unverified",
                        "outcome_note": pause_reason,
                    },
                    state_dir=state_dir,
                )
                res = {
                    "packet_id": packet_id,
                    "attempt_id": attempt_id,
                    "lane": chosen_lane,
                    "hub_job": ad_res.hub_job_id,
                    "status": "model_mismatch",
                    "exit_code": 1,
                    "error_code": "model_mismatch",
                    "lane_paused": chosen_lane,
                    "paused_reason": pause_reason,
                    "resolved_models": list(ad_res.resolved_models),
                    "reasons": [pause_reason],
                    "outcome": "unverified",
                    "worktree_path": str(worktree_path) if worktree_path else None,
                    "branch": worktree_branch,
                }
                _write_packet_result(state_dir, packet_id, res)
                _emit_sam(
                    "handed_back",
                    sam_attempt_id=attempt_id,
                    lane=chosen_lane,
                    spec=lane_spec,
                    hub_job=ad_res.hub_job_id,
                    actual_model=actual_model,
                    error_code="model_mismatch",
                    error_summary=pause_reason,
                    duration_ms=elapsed_ms,
                )
                sam_terminal_emitted = True
                return 1, res

            # 5. Worker incomplete check
            if ad_res.worker_status != "complete":
                reason = f"worker_incomplete: lane={chosen_lane} worker_status={ad_res.worker_status}"
                append_event(
                    ledger_path,
                    {
                        "time": format_utc_iso(now_fn()),
                        "host": host_name,
                        "packet_id": packet_id,
                        "attempt_id": attempt_id,
                        "event": "handed_back",
                        "status": "worker_incomplete",
                        "error_code": "worker_incomplete",
                        "outcome": "unverified",
                        "outcome_note": reason,
                    },
                    state_dir=state_dir,
                )
                res = {
                    "packet_id": packet_id,
                    "attempt_id": attempt_id,
                    "lane": chosen_lane,
                    "hub_job": ad_res.hub_job_id,
                    "status": "worker_incomplete",
                    "worker_status": ad_res.worker_status,
                    "exit_code": 1,
                    "error_code": "worker_incomplete",
                    "model_check": model_chk.status,
                    "changed_files": list(scope_diff.changed_files),
                    "reasons": [reason],
                    "outcome": "unverified",
                    "worktree_path": str(worktree_path) if worktree_path else None,
                    "branch": worktree_branch,
                }
                _write_packet_result(state_dir, packet_id, res)
                _emit_sam(
                    "handed_back",
                    sam_attempt_id=attempt_id,
                    lane=chosen_lane,
                    spec=lane_spec,
                    hub_job=ad_res.hub_job_id,
                    actual_model=actual_model,
                    error_code="worker_incomplete",
                    error_summary=reason,
                    duration_ms=elapsed_ms,
                )
                sam_terminal_emitted = True
                return 1, res

            # 6. Named checks runner
            req_checks = list(pkt.get("checks") or ())
            check_results: list[dict[str, Any]] = []
            checks_passed = True
            check_script_changed = False
            if req_checks:
                check_results, checks_passed, check_script_changed = run_named_checks(
                    req_checks,
                    known_checks,
                    packet_workspace=pkt_ws,
                    effective_workspace=eff_ws,
                    changed_files=scope_diff.changed_files,
                    remaining_budget_s=max(1.0, deadline_mono - time.monotonic()),
                )
                append_event(
                    ledger_path,
                    {
                        "time": format_utc_iso(now_fn()),
                        "host": host_name,
                        "packet_id": packet_id,
                        "attempt_id": attempt_id,
                        "event": "checked",
                        "checks": check_results,
                        "check_script_changed": check_script_changed,
                        "status": "checks_passed" if checks_passed else "checks_failed",
                        "error_code": None if checks_passed else "checks_failed",
                    },
                    state_dir=state_dir,
                )

            if not checks_passed:
                res = {
                    "packet_id": packet_id,
                    "attempt_id": attempt_id,
                    "lane": chosen_lane,
                    "hub_job": ad_res.hub_job_id,
                    "status": "checks_failed",
                    "exit_code": 1,
                    "error_code": "checks_failed",
                    "model_check": model_chk.status,
                    "changed_files": list(scope_diff.changed_files),
                    "checks": check_results,
                    "check_script_changed": check_script_changed,
                    "outcome": "unverified",
                    "worktree_path": str(worktree_path) if worktree_path else None,
                    "branch": worktree_branch,
                }
                _write_packet_result(state_dir, packet_id, res)
                _emit_sam(
                    "finished",
                    sam_attempt_id=attempt_id,
                    lane=chosen_lane,
                    spec=lane_spec,
                    hub_job=ad_res.hub_job_id,
                    actual_model=actual_model,
                    outcome="fail",
                    error_code="checks_failed",
                    error_summary="named checks failed",
                    duration_ms=elapsed_ms,
                )
                sam_terminal_emitted = True
                return 1, res

            # 7. Optional auto-review for diffs over auto_review.min_diff_lines (never on review
            # packets), sent to the big or standard review tier (dispatch/review_tiers.py).
            review_verdict: dict[str, Any] | None = None
            auto_review_status: str | None = None
            auto_review_tier: str | None = None
            review_cfg = auto_review_config(lanes_data)
            auto_review_enabled = pkt.get("auto_review")
            if auto_review_enabled is None:
                auto_review_enabled = scope_diff.diff_lines > review_cfg["min_diff_lines"]
            if auto_review_enabled and _allow_auto_review and pkt.get("mode") != "review":
                if not is_git_repo:
                    auto_review_status = "skipped_not_git_workspace"
                elif scope_diff.diff_lines > 0:
                    rev_pkt_id = f"{packet_id}-review"
                    rev_brief_rel = f"packets/{rev_pkt_id}/brief.md"
                    rev_brief_path = state_dir / rev_brief_rel
                    rev_brief_path.parent.mkdir(parents=True, exist_ok=True)
                    atomic_write_text(
                        rev_brief_path,
                        f"Auto-review of {packet_id} ({chosen_lane}) diff ({scope_diff.diff_lines} lines).\n"
                        f"Changed files: {list(scope_diff.changed_files)}\n",
                    )
                    auto_review_tier, review_lanes = review_tier(
                        review_cfg, diff_lines=scope_diff.diff_lines, shape=pkt.get("shape"))
                    rev_pkt = {
                        "schema": "packet.v1",
                        "id": rev_pkt_id,
                        "parent_id": packet_id,
                        "shape": 8,
                        "route_override": review_lanes,
                        "mode": "review",
                        "title": f"Auto-review of {packet_id}",
                        "brief_file": rev_brief_rel,
                        "workspace": str(eff_ws),
                        "read_scope": list(scope_diff.changed_files),
                        "checks": [],
                        "auto_review": False,
                        "budget": {"usd": 0, "minutes": max(1.0, (deadline_mono - time.monotonic()) / 60.0)},
                        "origin": {"kind": "dispatcher", "session": attempt_id},
                    }
                    # Release own reservation before launching child review so concurrency/overlap stays accurate
                    if reserved:
                        with dispatch_lock(state_dir):
                            release_slot(state_dir, attempt_id)
                        reserved = False
                    rev_exit, rev_res = submit_packet(
                        rev_pkt,
                        lanes_path=lanes_path,
                        hub_config_path=hub_config_path,
                        hosts_dir=hosts_dir,
                        host_override=host_name,
                        state_dir_override=state_dir,
                        ledger_override=ledger_path,
                        user_lanes_path=user_lanes_path,
                        keys_dir=keys_dir,
                        hub_jobs_dir=hub_jobs_dir,
                        checks_dir=checks_dir,
                        prompts_dir=prompts_dir,
                        passed_gates=passed_gates,
                        hub_config_override=hub_cfg,
                        hub_command_override=hub_command_override,
                        localscout_runner=localscout_runner,
                        vibe_runner=vibe_runner,
                        selector_fn=selector_fn,
                        now_fn=now_fn,
                        sam_spool_dir=sam_spool_dir,
                        _allow_auto_review=False,
                    )
                    if rev_exit == 0 and isinstance(rev_res.get("last_message"), str):
                        review_verdict = _extract_review_verdict(rev_res["last_message"])
                    if review_verdict is not None:
                        auto_review_status = "completed"
                        append_event(
                            ledger_path,
                            {
                                "time": format_utc_iso(now_fn()),
                                "host": host_name,
                                "packet_id": packet_id,
                                "attempt_id": attempt_id,
                                "event": "reviewed",
                                "review_verdict": review_verdict,
                            },
                            state_dir=state_dir,
                        )
                    else:
                        auto_review_status = f"review_exit_{rev_exit}"

            # 8. All clean!
            res = {
                "packet_id": packet_id,
                "attempt_id": attempt_id,
                "lane": chosen_lane,
                "model": lane_spec.get("expect_model") or lane_spec.get("model"),
                "resolved_models": list(ad_res.resolved_models),
                "model_check": model_chk.status,
                "hub_job": ad_res.hub_job_id,
                "status": "completed",
                "worker_status": ad_res.worker_status,
                "exit_code": 0,
                "changed_files": list(scope_diff.changed_files),
                "diff_lines": scope_diff.diff_lines,
                "scope_check": scope_diff.scope_check,
                "checks": check_results,
                "check_script_changed": check_script_changed,
                "review_verdict": review_verdict,
                "auto_review_status": auto_review_status,
                "auto_review_tier": auto_review_tier,
                "outcome": "unverified",
                "decision": decision.to_dict(),
                "last_message": ad_res.last_message,
                "word_source": ad_res.word_source,
                "validation": ad_res.validation,
                "worktree_path": str(worktree_path) if worktree_path else None,
                "branch": worktree_branch,
            }
            _write_packet_result(state_dir, packet_id, res)
            _emit_sam(
                "finished",
                sam_attempt_id=attempt_id,
                lane=chosen_lane,
                spec=lane_spec,
                hub_job=ad_res.hub_job_id,
                actual_model=actual_model,
                outcome="pass",
                duration_ms=int(max(0.0, (time.monotonic() - launch_mono) * 1000.0)),
            )
            sam_terminal_emitted = True
            return 0, res
        except Exception as exc:
            if sam_launched and not sam_terminal_emitted:
                _emit_sam(
                    "crashed",
                    sam_attempt_id=attempt_id,
                    lane=chosen_lane,
                    spec=lane_spec,
                    error_code=type(exc).__name__,
                    error_summary=str(exc),
                    duration_ms=int(max(0.0, (time.monotonic() - launch_mono) * 1000.0)),
                )
            raise
        finally:
            if reserved and attempt_id is not None:
                with dispatch_lock(state_dir):
                    release_slot(state_dir, attempt_id)


def resubmit_packet(
    packet_id: str,
    *,
    wait: bool = True,
    resume: bool = False,
    message: str | None = None,
    lanes_path: Path = DEFAULT_LANES_PATH,
    hub_config_path: Path = DEFAULT_HUB_CONFIG_PATH,
    hosts_dir: Path = DEFAULT_HOSTS_DIR,
    host_override: str | None = None,
    state_dir_override: Path | None = None,
    ledger_override: Path | None = None,
    user_lanes_path: Path | None = None,
    keys_dir: Path | str | None = None,
    hub_jobs_dir: Path | None = DEFAULT_HUB_JOBS_DIR,
    checks_dir: Path = DEFAULT_CHECKS_DIR,
    prompts_dir: Path = PROMPTS_DIR,
    passed_gates: Collection[str] = (),
    **submit_kwargs: Any,
) -> tuple[int, dict[str, Any]]:
    """Re-submit an existing packet using its folded attempt history from the ledger."""
    check_recursion_guard()
    if resume and not wait:
        raise DispatcherConfigError('--resume requires --wait')
    if resume and (message is None or not message.strip()):
        raise DispatcherConfigError('resume requires a non-empty message')
    _lanes_data, host_cfg, pools_path, ledger_path = load_runtime_context(
        lanes_path=lanes_path,
        hub_config_path=hub_config_path,
        hosts_dir=hosts_dir,
        host_override=host_override,
        state_dir_override=state_dir_override,
        ledger_override=ledger_override,
        user_lanes_path=user_lanes_path,
    )
    state_dir = pools_path.parent
    pkt_path = state_dir / "packets" / packet_id / "packet.json"
    if not pkt_path.is_file():
        raise DispatcherConfigError(f"Unknown packet {packet_id!r}: missing {pkt_path}")
    pkt = json.loads(pkt_path.read_text(encoding="utf-8"))
    hist = packet_history(ledger_path, packet_id, parent_id=pkt.get("parent_id"))
    prior_hub_job = next((att.get("hub_job") for att in reversed(hist) if att.get("hub_job")), None) if resume else None

    if not wait:
        launched = spawn_detached_submit(
            pkt,
            packet_path=pkt_path,
            lanes_path=lanes_path,
            hub_config_path=hub_config_path,
            hosts_dir=hosts_dir,
            host_override=host_cfg["name"],
            state_dir_override=state_dir,
            ledger_override=ledger_path,
            user_lanes_path=user_lanes_path,
            keys_dir=keys_dir,
            hub_jobs_dir=hub_jobs_dir,
            checks_dir=checks_dir,
            passed_gates=passed_gates,
        )
        return 0, launched

    return submit_packet(
        pkt,
        packet_path=pkt_path,
        lanes_path=lanes_path,
        hub_config_path=hub_config_path,
        hosts_dir=hosts_dir,
        host_override=host_cfg["name"],
        state_dir_override=state_dir,
        ledger_override=ledger_path,
        user_lanes_path=user_lanes_path,
        keys_dir=keys_dir,
        hub_jobs_dir=hub_jobs_dir,
        checks_dir=checks_dir,
        prompts_dir=prompts_dir,
        history=hist,
        passed_gates=passed_gates,
        resume_job=prior_hub_job,
        resume_message=message if resume else None,
        **submit_kwargs,
    )


_LANE_STATE_SYMBOLS: dict[str, str] = {
    "active": "●",
    "paused": "⏸",
    "experimental": "⚗",
    "retired": "✕",
}
_LOCAL_LAUNCHERS = frozenset({"localscout", "ollama_chat"})
_HANDBACK_STATUSES = frozenset({"handed_back", "scope_violation", "model_mismatch", "worker_incomplete"})
_REVIEW_INBOX_STATUSES = frozenset({"completed", "checks_passed", "checks_failed", "complete", "ok"})


def _read_packet_result_reasons(state_dir: Path, packet_id: str, attempt_id: str | None = None) -> list[str] | None:
    path = state_dir / "packets" / packet_id / "result.json"
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if attempt_id is not None and data.get("attempt_id") not in (None, attempt_id):
        return None
    reasons = data.get("reasons")
    if isinstance(reasons, list):
        return [str(r) for r in reasons]
    return None


def _lane_local_detail(
    launcher: str,
    spec: Mapping[str, Any],
    provider_meta: Mapping[str, Any] | None = None,
) -> str | None:
    if launcher not in _LOCAL_LAUNCHERS:
        return None
    meta: dict[str, Any] = {}
    if isinstance(provider_meta, Mapping):
        meta.update(provider_meta)
    if isinstance(spec.get("provider_meta"), Mapping):
        meta.update(spec["provider_meta"])

    if launcher == "localscout":
        tclass = spec.get("task_class") or "default"
        model = spec.get("model") or "-"
        return f"localscout task_class={tclass} model={model}"
    if launcher == "ollama_chat":
        endpoint = (
            spec.get("endpoint")
            or spec.get("base_url")
            or meta.get("endpoint")
            or meta.get("base_url")
            or "http://127.0.0.1:11434"
        )
        model = spec.get("model") or meta.get("model_id") or spec.get("expect_model") or "-"
        return f"ollama {model} @ {endpoint}"
    return f"{launcher} model={spec.get('model') or '-'}"


def _build_lanes_snapshot(
    eff_lanes: Mapping[str, Any],
    host_cfg: Mapping[str, Any],
    raw_pauses: Mapping[str, Mapping[str, Any]],
    folded_attempts: Sequence[Mapping[str, Any]],
) -> dict[str, dict[str, Any]]:
    host_name = str(host_cfg.get("name") or "")
    host_launchers = set(host_cfg.get("launchers", ()))
    top_provider_meta = eff_lanes.get("provider_meta")

    last_reported_by_lane: dict[str, str] = {}
    for rec in sorted(folded_attempts, key=lambda r: str(r.get("time") or "")):
        lane_id = rec.get("lane")
        resolved = rec.get("resolved_models")
        if isinstance(lane_id, str) and lane_id and isinstance(resolved, list):
            clean_models = [str(m).strip() for m in resolved if isinstance(m, str) and m.strip()]
            if clean_models:
                last_reported_by_lane[lane_id] = clean_models[-1]

    snapshot: dict[str, dict[str, Any]] = {}
    for lane_id, spec in eff_lanes.get("lanes", {}).items():
        if not isinstance(spec, Mapping) or is_pseudo_lane(dict(spec)):
            continue
        launcher = str(spec.get("launcher") or "")
        allowed_hosts = spec.get("hosts")
        host_available = (allowed_hosts is None or host_name in allowed_hosts) and (
            launcher in host_launchers or launcher in USER_CHAT_LAUNCHERS
        )

        lane_meta = (
            top_provider_meta.get(lane_id)
            if isinstance(top_provider_meta, Mapping) and isinstance(top_provider_meta.get(lane_id), Mapping)
            else None
        )
        meta_model = None
        if isinstance(spec.get("provider_meta"), Mapping):
            meta_model = spec["provider_meta"].get("model_id")
        if not meta_model and isinstance(lane_meta, Mapping):
            meta_model = lane_meta.get("model_id")

        expected_model = spec.get("expect_model") or spec.get("model") or meta_model or None
        model_locked = bool(spec.get("model_locked") or spec.get("pin_model") or spec.get("expect_model"))
        online_or_local = "local" if launcher in _LOCAL_LAUNCHERS else "online"

        state = str(spec.get("state") or "unknown")
        symbol = _LANE_STATE_SYMBOLS.get(state, "?")
        state_display = f"{symbol} {state}"

        pause_entry = raw_pauses.get(lane_id) if isinstance(raw_pauses, Mapping) else None
        pause_reason: str | None = None
        if isinstance(pause_entry, Mapping) and pause_entry.get("paused_reason"):
            pause_reason = str(pause_entry["paused_reason"])
        elif state == "paused" and spec.get("paused_reason"):
            pause_reason = str(spec["paused_reason"])

        last_reported = last_reported_by_lane.get(lane_id)
        mismatch_warning: str | None = None
        if pause_reason and "model_mismatch" in pause_reason:
            mismatch_warning = pause_reason
        elif expected_model and last_reported and str(expected_model).lower() not in last_reported.lower():
            mismatch_warning = (
                f"last reported model {last_reported!r} differs from expected {expected_model!r}"
            )

        snapshot[lane_id] = {
            "lane": lane_id,
            "family": spec.get("family"),
            "pool": spec.get("pool"),
            "launcher": launcher,
            "host_available": host_available,
            "expected_model": expected_model,
            "model_locked": model_locked,
            "online_or_local": online_or_local,
            "state": state,
            "state_symbol": symbol,
            "state_display": state_display,
            "pause_reason": pause_reason,
            "last_reported_model": last_reported,
            "model_mismatch_warning": mismatch_warning,
            "local_detail": _lane_local_detail(launcher, spec, provider_meta=lane_meta),
        }
    return snapshot


def _enrich_running_jobs(
    running: Sequence[Mapping[str, Any]],
    lanes_cfg: Mapping[str, Any],
    *,
    hub_jobs_dir: Path | None,
    ref_now: dt.datetime,
) -> list[dict[str, Any]]:
    enriched: list[dict[str, Any]] = []
    for raw_job in running:
        job = dict(raw_job)
        direct_hub = bool(job.get("direct_hub", False))
        hub_id = job.get("id")
        if direct_hub and hub_jobs_dir is not None and isinstance(hub_id, str) and hub_id:
            job_file = hub_jobs_dir / hub_id / "job.json"
            if job_file.is_file():
                try:
                    hub_rec = json.loads(job_file.read_text(encoding="utf-8"))
                    if isinstance(hub_rec, dict):
                        job.setdefault("started_at", hub_rec.get("started_at") or hub_rec.get("created_at"))
                        job.setdefault("model", hub_rec.get("requested_model"))
                except (OSError, ValueError):
                    pass

        lane = job.get("lane")
        lane_spec = lanes_cfg.get(lane, {}) if isinstance(lane, str) and isinstance(lanes_cfg, Mapping) else {}
        started_at = job.get("started_at")
        elapsed_seconds: float | None = None
        if isinstance(started_at, str) and started_at.strip():
            try:
                elapsed_seconds = round(max(0.0, (ref_now - parse_iso_datetime(started_at)).total_seconds()), 1)
            except ValueError:
                elapsed_seconds = None

        job["attempt_id"] = job.get("attempt_id") or job.get("id")
        job["packet_id"] = job.get("packet_id") or job.get("id")
        job["lane"] = lane
        job["model"] = job.get("model") or (lane_spec.get("expect_model") or lane_spec.get("model") if isinstance(lane_spec, Mapping) else None)
        job["pool"] = job.get("pool") or (lane_spec.get("pool") if isinstance(lane_spec, Mapping) else None)
        job["workspace"] = job.get("workspace")
        job["started_at"] = started_at
        job["elapsed_seconds"] = elapsed_seconds
        job["runner_pid"] = job.get("runner_pid") if "runner_pid" in job else job.get("pid")
        job["direct_hub"] = direct_hub
        enriched.append(job)
    return enriched


def _build_handbacks_snapshot(
    state_dir: Path,
    folded_attempts: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    latest_by_packet: dict[str, Mapping[str, Any]] = {}
    for rec in sorted(folded_attempts, key=lambda r: str(r.get("time") or "")):
        key = str(rec.get("packet_id") or rec.get("attempt_id") or "")
        if key:
            latest_by_packet[key] = rec

    handbacks: list[dict[str, Any]] = []
    for rec in latest_by_packet.values():
        status = rec.get("status")
        outcome = rec.get("outcome")
        if status not in _HANDBACK_STATUSES:
            continue
        if outcome not in (None, "unverified"):
            continue
        pkt_id = rec.get("packet_id")
        att_id = rec.get("attempt_id")
        reasons = (
            _read_packet_result_reasons(state_dir, str(pkt_id), str(att_id) if att_id else None)
            if pkt_id
            else None
        )
        note = rec.get("outcome_note")
        if reasons is None:
            reasons = [str(note)] if note else []
        handbacks.append(
            {
                "packet_id": pkt_id,
                "attempt_id": att_id,
                "lane": rec.get("lane"),
                "status": status,
                "error_code": rec.get("error_code"),
                "reasons": reasons,
                "outcome_note": note,
                "time": rec.get("time"),
                "workspace": rec.get("workspace"),
            }
        )
    handbacks.sort(key=lambda item: (str(item.get("time") or ""), str(item.get("attempt_id") or "")))
    return handbacks


def _build_review_inbox(
    folded_attempts: Sequence[Mapping[str, Any]],
    finished_times: Mapping[str, str],
) -> list[dict[str, Any]]:
    inbox: list[dict[str, Any]] = []
    for rec in folded_attempts:
        status = rec.get("status")
        outcome = rec.get("outcome")
        if status not in _REVIEW_INBOX_STATUSES:
            continue
        if outcome not in (None, "unverified"):
            continue
        att_id = str(rec.get("attempt_id") or "")
        inbox.append(
            {
                "packet_id": rec.get("packet_id"),
                "attempt_id": att_id or None,
                "lane": rec.get("lane"),
                "status": status,
                "outcome": outcome or "unverified",
                "changed_files": list(rec.get("changed_files") or ()),
                "checks": rec.get("checks") if rec.get("checks") is not None else [],
                "review_verdict": rec.get("review_verdict"),
                "finished_at": finished_times.get(att_id) or rec.get("time"),
                "workspace": rec.get("workspace"),
            }
        )
    inbox.sort(key=lambda item: (str(item.get("finished_at") or ""), str(item.get("attempt_id") or "")))
    return inbox


def get_status(
    packet_id: str | None = None,
    *,
    lanes_path: Path = DEFAULT_LANES_PATH,
    hub_config_path: Path = DEFAULT_HUB_CONFIG_PATH,
    hosts_dir: Path = DEFAULT_HOSTS_DIR,
    host_override: str | None = None,
    state_dir_override: Path | None = None,
    ledger_override: Path | None = None,
    user_lanes_path: Path | None = None,
    hub_jobs_dir: Path | None = DEFAULT_HUB_JOBS_DIR,
    checks_dir: Path = DEFAULT_CHECKS_DIR,
    now_fn: Callable[[], dt.datetime] = utc_now,
) -> dict[str, Any]:
    """Reap stale runs and return status for one packet or the whole dispatcher state."""
    lanes_data, host_cfg, pools_path, ledger_path = load_runtime_context(
        lanes_path=lanes_path,
        hub_config_path=hub_config_path,
        hosts_dir=hosts_dir,
        host_override=host_override,
        state_dir_override=state_dir_override,
        ledger_override=ledger_override,
        user_lanes_path=user_lanes_path,
    )
    state_dir = pools_path.parent
    ref_now = now_fn().astimezone(dt.timezone.utc)
    reaped = reap_stale_runs(
        state_dir,
        hub_jobs_dir=hub_jobs_dir,
        host_name=str(host_cfg["name"]),
        now=ref_now,
    )

    if packet_id is not None:
        result_path = state_dir / "packets" / packet_id / "result.json"
        packet_path = state_dir / "packets" / packet_id / "packet.json"
        queue_path = state_dir / "queue" / f"{packet_id}.json"
        wt_path = state_dir / "worktrees" / packet_id
        attempts = packet_history(ledger_path, packet_id)
        result_data = json.loads(result_path.read_text(encoding="utf-8")) if result_path.is_file() else None
        if result_data is None and not packet_path.is_file() and not attempts and not queue_path.is_file():
            raise DispatcherConfigError(f"Unknown packet: {packet_id}")
        return {
            "host": host_cfg["name"],
            "packet_id": packet_id,
            "result": result_data,
            "queued": queue_path.is_file(),
            "worktree": str(wt_path) if wt_path.is_dir() else None,
            "attempts": attempts,
            "reaped": reaped,
        }

    eff_lanes = apply_lane_pauses(lanes_data, state_dir)
    raw_pauses = load_lane_pauses(state_dir)
    pools_state = load_pools(pools_path, eff_lanes)
    evaluated_pools = evaluate_all_pools(
        eff_lanes, pools_state, now=ref_now, ledger_path=ledger_path
    )
    pools_cfg = eff_lanes.get("pools", {})
    pools_snapshot = {
        pool_name: enrich_pool_snapshot(
            pool_info,
            pools_cfg.get(pool_name) if isinstance(pools_cfg, Mapping) else None,
            now=ref_now,
        )
        for pool_name, pool_info in evaluated_pools.items()
    }

    events = read_events(ledger_path)
    folded_attempts = fold_events(events, key_by_host=False)
    finished_times: dict[str, str] = {}
    for ev in events:
        if ev.get("event") == "finished":
            aid = ev.get("attempt_id")
            ts = ev.get("time")
            if isinstance(aid, str) and aid and isinstance(ts, str) and ts:
                finished_times[aid] = ts

    raw_running = load_running_jobs(state_dir, hub_jobs_dir=hub_jobs_dir)
    running = _enrich_running_jobs(
        raw_running,
        eff_lanes.get("lanes", {}),
        hub_jobs_dir=hub_jobs_dir,
        ref_now=ref_now,
    )

    queued: list[dict[str, Any]] = []
    q_dir = state_dir / "queue"
    if q_dir.is_dir():
        for qf in sorted(q_dir.glob("*.json")):
            try:
                qdata = json.loads(qf.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(qdata, dict):
                q_pkt_id = str(qdata.get("packet_id") or qf.stem)
                q_pkt = qdata.get("packet") if isinstance(qdata.get("packet"), Mapping) else {}
                q_reasons = qdata.get("reasons")
                if not isinstance(q_reasons, list):
                    q_reasons = _read_packet_result_reasons(state_dir, q_pkt_id) or []
                queued.append(
                    {
                        "packet_id": q_pkt_id,
                        "wake_at": qdata.get("wake_at"),
                        "queued_at": qdata.get("queued_at"),
                        "title": q_pkt.get("title"),
                        "mode": q_pkt.get("mode"),
                        "shape": q_pkt.get("shape"),
                        "route_override": q_pkt.get("route_override"),
                        "workspace": q_pkt.get("workspace"),
                        "reasons": [str(r) for r in q_reasons],
                    }
                )

    worktrees = list_worktrees(state_dir)
    recent: list[dict[str, Any]] = []
    pkts_dir = state_dir / "packets"
    if pkts_dir.is_dir():
        for rf in sorted(pkts_dir.glob("*/result.json")):
            try:
                rdata = json.loads(rf.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(rdata, dict):
                recent.append(
                    {
                        "packet_id": rdata.get("packet_id") or rf.parent.name,
                        "status": rdata.get("status"),
                        "outcome": rdata.get("outcome"),
                        "lane": rdata.get("lane"),
                    }
                )

    lanes_snapshot = _build_lanes_snapshot(eff_lanes, host_cfg, raw_pauses, folded_attempts)
    handbacks = _build_handbacks_snapshot(state_dir, folded_attempts)
    review_inbox = _build_review_inbox(folded_attempts, finished_times)
    projects = list_projects_status(
        state_dir,
        checks_dir=checks_dir,
        running_jobs=running,
        folded_attempts=folded_attempts,
    )

    return {
        "generated_at": format_utc_iso(ref_now),
        "host": host_cfg["name"],
        "state_dir": str(state_dir),
        "pools": pools_snapshot,
        "lanes": lanes_snapshot,
        "running": running,
        "queue": queued,
        "handbacks": handbacks,
        "review_inbox": review_inbox,
        "projects": projects,
        "worktrees": worktrees,
        "packets": recent,
        "reaped": reaped,
    }


def note_packet(
    packet_id: str,
    *,
    outcome: str,
    verification: str,
    notes: str = "",
    outcome_by: str = "coordinator",
    attempt_id: str | None = None,
    lanes_path: Path = DEFAULT_LANES_PATH,
    hub_config_path: Path = DEFAULT_HUB_CONFIG_PATH,
    hosts_dir: Path = DEFAULT_HOSTS_DIR,
    host_override: str | None = None,
    state_dir_override: Path | None = None,
    ledger_override: Path | None = None,
    user_lanes_path: Path | None = None,
    hub_jobs_dir: Path | None = DEFAULT_HUB_JOBS_DIR,
    now_fn: Callable[[], dt.datetime] = utc_now,
) -> dict[str, Any]:
    """Record a verified outcome on both the dispatcher ledger and any linked hub job.json."""
    if not verification.strip():
        raise ValueError("Verification evidence must not be empty")

    _lanes_data, host_cfg, pools_path, ledger_path = load_runtime_context(
        lanes_path=lanes_path,
        hub_config_path=hub_config_path,
        hosts_dir=hosts_dir,
        host_override=host_override,
        state_dir_override=state_dir_override,
        ledger_override=ledger_override,
        user_lanes_path=user_lanes_path,
    )
    state_dir = pools_path.parent
    attempts = packet_history(ledger_path, packet_id)
    if not attempts:
        raise DispatcherConfigError(f"No ledger attempts found for packet {packet_id!r}")

    target_attempt: dict[str, Any] | None = None
    if attempt_id:
        for att in attempts:
            if att.get("attempt_id") == attempt_id:
                target_attempt = att
                break
        if target_attempt is None:
            raise DispatcherConfigError(f"Attempt {attempt_id!r} not found for packet {packet_id!r}")
    else:
        target_attempt = attempts[-1]

    target_aid = str(target_attempt["attempt_id"])
    now_iso = format_utc_iso(now_fn())
    combined_note = f"{verification.strip()}; {notes.strip()}".strip("; ")

    append_event(
        ledger_path,
        {
            "time": now_iso,
            "host": host_cfg["name"],
            "packet_id": packet_id,
            "attempt_id": target_aid,
            "event": "noted",
            "outcome": outcome,
            "outcome_by": outcome_by,
            "outcome_note": combined_note,
        },
        state_dir=state_dir,
    )

    result_path = state_dir / "packets" / packet_id / "result.json"
    if result_path.is_file():
        try:
            res_data = json.loads(result_path.read_text(encoding="utf-8"))
            if isinstance(res_data, dict):
                res_data["outcome"] = outcome
                res_data["outcome_by"] = outcome_by
                res_data["outcome_note"] = combined_note
                atomic_write_json(result_path, res_data)
        except (OSError, ValueError):
            pass

    hub_job_updated: str | None = None
    hub_job_id = target_attempt.get("hub_job")
    if isinstance(hub_job_id, str) and hub_job_id and hub_jobs_dir is not None:
        job_file = hub_jobs_dir / hub_job_id / "job.json"
        if job_file.is_file():
            job_rec = json.loads(job_file.read_text(encoding="utf-8"))
            if isinstance(job_rec, dict):
                job_rec.setdefault("reviews", [])
                job_rec["reviews"].append(
                    {
                        "at": now_iso,
                        "outcome": outcome,
                        "verification": verification.strip(),
                        "notes": notes.strip(),
                        "by": outcome_by,
                    }
                )
                atomic_write_json(job_file, job_rec)
                hub_job_updated = hub_job_id

    return {
        "packet_id": packet_id,
        "attempt_id": target_aid,
        "outcome": outcome,
        "outcome_by": outcome_by,
        "hub_job_updated": hub_job_updated,
    }


def drain_queue(
    *,
    lanes_path: Path = DEFAULT_LANES_PATH,
    hub_config_path: Path = DEFAULT_HUB_CONFIG_PATH,
    hosts_dir: Path = DEFAULT_HOSTS_DIR,
    host_override: str | None = None,
    state_dir_override: Path | None = None,
    ledger_override: Path | None = None,
    user_lanes_path: Path | None = None,
    keys_dir: Path | str | None = None,
    hub_jobs_dir: Path | None = DEFAULT_HUB_JOBS_DIR,
    checks_dir: Path = DEFAULT_CHECKS_DIR,
    prompts_dir: Path = PROMPTS_DIR,
    passed_gates: Collection[str] = (),
    now_fn: Callable[[], dt.datetime] = utc_now,
    **submit_kwargs: Any,
) -> dict[str, Any]:
    """Reap stale runs and route every queued packet whose wake_at has passed."""
    check_recursion_guard()
    _lanes_data, host_cfg, pools_path, ledger_path = load_runtime_context(
        lanes_path=lanes_path,
        hub_config_path=hub_config_path,
        hosts_dir=hosts_dir,
        host_override=host_override,
        state_dir_override=state_dir_override,
        ledger_override=ledger_override,
        user_lanes_path=user_lanes_path,
    )
    state_dir = pools_path.parent
    reaped = reap_stale_runs(
        state_dir,
        hub_jobs_dir=hub_jobs_dir,
        host_name=str(host_cfg["name"]),
        now=now_fn(),
    )

    q_dir = state_dir / "queue"
    drained: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []

    if q_dir.is_dir():
        for q_file in sorted(q_dir.glob("*.json")):
            with dispatch_lock(state_dir):
                if not q_file.is_file():
                    continue
                try:
                    q_entry = json.loads(q_file.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                ref_now = now_fn().astimezone(dt.timezone.utc)
                wake_at = q_entry.get("wake_at")
                if isinstance(wake_at, str) and wake_at.strip():
                    try:
                        if parse_iso_datetime(wake_at) > ref_now:
                            skipped.append(
                                {"packet_id": q_entry.get("packet_id") or q_file.stem, "wake_at": wake_at}
                            )
                            continue
                    except ValueError:
                        pass
                q_file.unlink()

            pkt = q_entry["packet"]
            hist = q_entry.get("history") or []
            exit_code, res = submit_packet(
                pkt,
                lanes_path=lanes_path,
                hub_config_path=hub_config_path,
                hosts_dir=hosts_dir,
                host_override=host_cfg["name"],
                state_dir_override=state_dir,
                ledger_override=ledger_path,
                user_lanes_path=user_lanes_path,
                keys_dir=keys_dir,
                hub_jobs_dir=hub_jobs_dir,
                checks_dir=checks_dir,
                prompts_dir=prompts_dir,
                history=hist,
                passed_gates=passed_gates,
                now_fn=now_fn,
                **submit_kwargs,
            )
            drained.append(
                {
                    "packet_id": pkt["id"],
                    "exit_code": exit_code,
                    "status": res.get("status"),
                }
            )

    return {
        "host": host_cfg["name"],
        "reaped": reaped,
        "drained": drained,
        "skipped": skipped,
    }
