"""Mistral Vibe worker adapter (Phase P4)."""

from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any, Callable, Mapping

from ..pools import parse_job_output
from . import AdapterResult

VibeRunner = Callable[[list[str], Mapping[str, Any], Mapping[str, Any], float], tuple[int, str, str]]


def build_vibe_command(
    packet: Mapping[str, Any],
    lane_spec: Mapping[str, Any],
    *,
    prompt_text: str,
    effective_workspace: str | Path,
    timeout_s: float,
) -> list[str]:
    """Build `vibe_worker` CLI arguments bounded by per_call_usd_cap and timeout_s."""
    mode = str(packet["mode"])
    subcmd = "review" if mode == "review" else "analyze"
    cmd = [
        sys.executable,
        "-B",
        "-m",
        "vibe_worker",
        subcmd,
        "--objective",
        prompt_text,
        "--workspace-root",
        str(effective_workspace),
        "--timeout",
        str(max(1, int(timeout_s))),
    ]
    cap = lane_spec.get("per_call_usd_cap")
    pkt_usd = packet.get("budget", {}).get("usd")
    caps = [float(v) for v in (cap, pkt_usd) if v is not None]
    if caps:
        cmd.extend(["--max-price", f"{min(caps):.4f}"])
    for path in packet.get("read_scope") or ():
        cmd.extend(["--path", str(path)])
    return cmd


def run_vibe_adapter(
    packet: Mapping[str, Any],
    *,
    lane_id: str,
    lane_spec: Mapping[str, Any],
    prompt_text: str,
    effective_workspace: str | Path,
    host_cfg: Mapping[str, Any],
    timeout_s: float = 300.0,
    runner: VibeRunner | None = None,
    now: dt.datetime | None = None,
) -> AdapterResult:
    """Invoke vibe_worker (or a mock runner), always recording cost_usd when present."""
    vibe_root = host_cfg.get("vibe_root") or os.environ.get("FORTH_AGENT_VIBE_ROOT") or "vibe-worker"
    cmd = build_vibe_command(
        packet,
        lane_spec,
        prompt_text=prompt_text,
        effective_workspace=effective_workspace,
        timeout_s=timeout_s,
    )
    started = time.monotonic()

    if runner is not None:
        exit_code, stdout_text, stderr_text = runner(cmd, packet, lane_spec, timeout_s)
    else:
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(vibe_root),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_s + 5.0,
                check=False,
            )
            exit_code = int(proc.returncode)
            stdout_text = proc.stdout or ""
            stderr_text = proc.stderr or ""
        except subprocess.TimeoutExpired:
            elapsed = round(time.monotonic() - started, 3)
            return AdapterResult(
                status="timeout",
                worker_status="unknown",
                seconds=elapsed,
                error_code="timeout",
            )
        except OSError as exc:
            elapsed = round(time.monotonic() - started, 3)
            return AdapterResult(
                status="infrastructure_failure",
                worker_status="unknown",
                seconds=elapsed,
                error_code="infrastructure_failure",
                stderr=f"{type(exc).__name__}: {exc}",
            )

    elapsed = round(time.monotonic() - started, 3)
    payload: dict[str, Any] | None = None
    stripped = stdout_text.strip()
    if stripped.startswith("{"):
        try:
            obj = json.loads(stripped)
            if isinstance(obj, dict):
                payload = obj
        except ValueError:
            payload = None

    parsed_err = parse_job_output(
        "vibe",
        stdout=stdout_text,
        stderr=stderr_text,
        exit_code=exit_code,
        now=now,
    )

    tin = payload.get("prompt_tokens") if payload else None
    tout = payload.get("completion_tokens") if payload else None
    cost_usd = payload.get("cost_usd") if payload else None
    usd_val = float(cost_usd) if isinstance(cost_usd, (int, float)) and not isinstance(cost_usd, bool) else None
    resolved: tuple[str, ...] = ()
    if payload and payload.get("model"):
        resolved = (str(payload["model"]),)

    if parsed_err.is_quota:
        status = "quota"
        err_code = "quota"
        w_status = "unknown"
    elif parsed_err.classification in ("timeout", "limit_reached", "infrastructure_failure"):
        status = parsed_err.classification
        err_code = parsed_err.classification
        w_status = "incomplete" if parsed_err.classification == "limit_reached" else "unknown"
    elif exit_code == 0:
        status = "completed"
        err_code = None
        w_status = "complete"
    else:
        status = "cli_failed"
        err_code = "cli_failed"
        w_status = "unknown"

    return AdapterResult(
        status=status,
        worker_status=w_status,
        resolved_models=resolved,
        tokens_in=tin if isinstance(tin, int) and not isinstance(tin, bool) else None,
        tokens_out=tout if isinstance(tout, int) and not isinstance(tout, bool) else None,
        usd=usd_val,
        seconds=elapsed,
        error_code=err_code,
        parsed_error=parsed_err,
        last_message=str(payload.get("response") or payload.get("output") or stdout_text) if payload else stdout_text,
        stdout=stdout_text,
        stderr=stderr_text,
        raw_record=payload,
    )
