"""Worker-hub adapter using worker_hub.create_job and worker_hub.execute (Phase P4)."""

from __future__ import annotations

import argparse
import datetime as dt
import json
from pathlib import Path
import sys
from typing import Any, Callable, Mapping, Sequence

from .. import HUB_ROOT
from ..pools import extract_codex_rate_limits, find_codex_rollout, parse_job_output
from . import AdapterResult

if str(HUB_ROOT) not in sys.path:
    sys.path.insert(0, str(HUB_ROOT))

import worker_hub  # noqa: E402


CommandOverrideFn = Callable[[str, Mapping[str, Any], Mapping[str, Any]], Sequence[str]]


def _extract_tokens(provider: str, stdout_text: str) -> tuple[int | None, int | None]:
    """Extract input/output tokens from CLI JSON/JSONL output when explicitly reported."""
    tin: int | None = None
    tout: int | None = None

    for line in stdout_text.splitlines():
        s = line.strip()
        if not s.startswith("{"):
            continue
        try:
            obj = json.loads(s)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue

        if provider == "codex" and obj.get("type") == "turn.completed":
            usage = obj.get("usage")
            if isinstance(usage, dict):
                in_val = usage.get("input_tokens")
                out_val = usage.get("output_tokens")
                if isinstance(in_val, int) and not isinstance(in_val, bool):
                    tin = (tin or 0) + in_val
                if isinstance(out_val, int) and not isinstance(out_val, bool):
                    tout = (tout or 0) + out_val
        elif provider == "claude" and obj.get("type") == "result":
            usage = obj.get("usage")
            if isinstance(usage, dict):
                in_parts = [
                    usage.get("input_tokens"),
                    usage.get("cache_creation_input_tokens"),
                    usage.get("cache_read_input_tokens"),
                ]
                if any(isinstance(v, int) and not isinstance(v, bool) for v in in_parts):
                    tin = sum(v for v in in_parts if isinstance(v, int) and not isinstance(v, bool))
                out_val = usage.get("output_tokens")
                if isinstance(out_val, int) and not isinstance(out_val, bool):
                    tout = out_val
        else:
            usage = obj.get("usage")
            if isinstance(usage, dict):
                in_val = usage.get("input_tokens") if "input_tokens" in usage else usage.get("prompt_tokens")
                out_val = usage.get("output_tokens") if "output_tokens" in usage else usage.get("completion_tokens")
                if isinstance(in_val, int) and not isinstance(in_val, bool):
                    tin = (tin or 0) + in_val
                if isinstance(out_val, int) and not isinstance(out_val, bool):
                    tout = (tout or 0) + out_val
    return tin, tout


def run_hub_adapter(
    packet: Mapping[str, Any],
    *,
    attempt_id: str,
    lane_id: str,
    lane_spec: Mapping[str, Any],
    prompt_path: Path,
    effective_workspace: str | Path,
    timeout_s: float,
    hub_config: Mapping[str, Any] | None = None,
    hub_jobs_dir: Path | None = None,
    command_override: Sequence[str] | CommandOverrideFn | None = None,
    resume_job: str | None = None,
    resume_message: str | None = None,
    now: dt.datetime | None = None,
) -> AdapterResult:
    """Create and execute a worker_hub job, returning normalized AdapterResult."""
    cfg = dict(hub_config) if hub_config is not None else worker_hub.config()
    hub_lane = str(lane_spec.get("hub_lane") or lane_id)
    provider = str(cfg.get("lanes", {}).get(hub_lane, {}).get("provider") or lane_spec.get("family") or "codex")

    args = argparse.Namespace(
        workspace=str(effective_workspace),
        timeout=float(timeout_s),
        lane=hub_lane,
        prompt_file=str(prompt_path),
        category=f"shape-{packet.get('shape') or 'none'}-{packet['mode']}",
        rounds=0 if command_override is not None else None,
        dispatch_id=attempt_id,
        dispatch_packet=str(packet["id"]),
        resume_job=resume_job,
        resume_message=resume_message,
    )

    jobs_root = hub_jobs_dir if hub_jobs_dir is not None else worker_hub.JOBS_ROOT
    if command_override is not None:
        cmd_list = (
            list(command_override(hub_lane, lane_spec, packet))
            if callable(command_override)
            else list(command_override)
        )
        orig_command = worker_hub.command
        orig_resume_command = worker_hub.resume_command
        worker_hub.command = lambda _lane, _cfg: list(cmd_list)  # type: ignore[assignment]
        worker_hub.resume_command = lambda _spec, _cfg, _tid: list(cmd_list)  # type: ignore[assignment]
        try:
            job_dir = worker_hub.create_job(args, cfg, dispatch_id=attempt_id, jobs_root=jobs_root)
        finally:
            worker_hub.command = orig_command  # type: ignore[assignment]
            worker_hub.resume_command = orig_resume_command  # type: ignore[assignment]
    else:
        job_dir = worker_hub.create_job(args, cfg, dispatch_id=attempt_id, jobs_root=jobs_root)

    record = worker_hub.execute(job_dir, cfg)
    stdout_path = job_dir / "stdout.jsonl"
    stderr_path = job_dir / "stderr.txt"
    stdout_text = stdout_path.read_text(encoding="utf-8", errors="replace") if stdout_path.is_file() else ""
    stderr_text = stderr_path.read_text(encoding="utf-8", errors="replace") if stderr_path.is_file() else ""
    exit_code = record.get("exit_code")
    parsed_err = parse_job_output(
        provider,
        stdout=stdout_text,
        stderr=stderr_text,
        exit_code=exit_code if isinstance(exit_code, int) else None,
        now=now,
    )

    hub_status = str(record.get("status") or "infrastructure_failure")
    error_code: str | None = None
    norm_status = hub_status

    if parsed_err.is_quota:
        norm_status = "quota"
        error_code = "quota"
    elif hub_status == "timeout" or parsed_err.classification == "timeout":
        norm_status = "timeout"
        error_code = "timeout"
    elif hub_status in ("infrastructure_failure", "cli_failed"):
        norm_status = hub_status
        error_code = parsed_err.classification if parsed_err.classification != "ok" else hub_status

    tin, tout = _extract_tokens(provider, stdout_text)
    rate_limits: dict[str, Any] | None = None
    if provider == "codex":
        tid = worker_hub.thread_id(stdout_path)
        if tid:
            rollout = find_codex_rollout(tid)
            if rollout is not None:
                rate_limits = extract_codex_rate_limits(rollout)

    last_msg = worker_hub.last_message(stdout_path)
    resolved = tuple(str(m) for m in (record.get("resolved_models") or ()))

    return AdapterResult(
        status=norm_status,
        worker_status=record.get("worker_status"),
        resolved_models=resolved,
        tokens_in=tin,
        tokens_out=tout,
        usd=None,
        seconds=float(record.get("elapsed_seconds") or 0.0),
        hub_job_id=str(record.get("id") or job_dir.name),
        error_code=error_code,
        parsed_error=parsed_err,
        last_message=last_msg,
        stdout=stdout_text,
        stderr=stderr_text,
        rate_limits=rate_limits,
        raw_record=record,
    )
