"""LocalScout selector and forth-define adapter (Phase P4)."""

from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any, Callable, Mapping, Sequence

from ..pools import parse_job_output
from . import AdapterResult

LocalScoutRunner = Callable[[list[str], Mapping[str, Any], Mapping[str, Any], float], tuple[int, str, str]]
SelectorFn = Callable[[str, int, Mapping[str, Any]], dict[str, Any]]


def query_localscout_selector(
    lane_id: str,
    lane_spec: Mapping[str, Any],
    *,
    host_cfg: Mapping[str, Any],
    input_tokens: int = 2000,
    selector_fn: SelectorFn | None = None,
) -> dict[str, Any]:
    """Query LocalScout's placement selector or report unavailable on non-LocalScout hosts."""
    task_class = str(lane_spec.get("task_class") or "generate")
    if selector_fn is not None:
        return selector_fn(task_class, input_tokens, lane_spec)

    if "localscout" not in set(host_cfg.get("launchers", ())) or not host_cfg.get("localscout_root"):
        return {
            "action": "unavailable",
            "state": "NONE",
            "hints": [f"localscout not available on host {host_cfg.get('name', 'unknown')}"],
        }

    ls_root = Path(str(host_cfg["localscout_root"]))
    if not ls_root.is_dir():
        return {
            "action": "unavailable",
            "state": "NONE",
            "hints": [f"localscout_root missing: {ls_root}"],
        }

    if str(ls_root) not in sys.path:
        sys.path.insert(0, str(ls_root))
    try:
        from scout_runtime import catalog, hardware, selector  # type: ignore

        hw = hardware.probe()
        cat = catalog.load()
        decision = selector.select(task_class, input_tokens, hw, cat)
        return decision.to_dict()
    except Exception as exc:
        return {
            "action": "unavailable",
            "state": "NONE",
            "hints": [f"selector error: {type(exc).__name__}: {exc}"],
        }


def _format_acceptance_case(idx: int, item: Any) -> str:
    if isinstance(item, Mapping):
        name = str(item["name"]).strip()
        forth = str(item["forth"]).strip()
        return f"{name}={forth}"
    text = str(item).strip()
    if "=" in text:
        return text
    if ":" in text:
        name, _, forth = text.partition(":")
        if name.strip() and forth.strip():
            return f"{name.strip()}={forth.strip()}"
    return f"case_{idx}={text}"


def build_forth_define_command(
    packet: Mapping[str, Any],
    lane_spec: Mapping[str, Any],
    *,
    localscout_root: str | Path,
) -> list[str]:
    """Build `localscout_cli.py forth-define` command arguments from packet.v1."""
    cli_path = Path(localscout_root) / "localscout_cli.py"
    name = str(packet.get("forth_name") or packet.get("title") or packet["id"]).strip()
    effect = str(packet.get("forth_effect") or "").strip()
    task = str(packet.get("title") or packet["id"]).strip()
    cmd = [
        sys.executable,
        "-B",
        str(cli_path),
        "forth-define",
        "--name",
        name,
        "--task",
        task,
    ]
    if effect:
        cmd.extend(["--effect", effect])
    for idx, case in enumerate(packet.get("acceptance_cases") or (), start=1):
        cmd.extend(["--case", _format_acceptance_case(idx, case)])
    model = lane_spec.get("model")
    if model:
        cmd.extend(["--model", str(model)])
    return cmd


def run_localscout_forth_define(
    packet: Mapping[str, Any],
    *,
    lane_id: str,
    lane_spec: Mapping[str, Any],
    host_cfg: Mapping[str, Any],
    timeout_s: float = 600.0,
    runner: LocalScoutRunner | None = None,
    now: dt.datetime | None = None,
) -> AdapterResult:
    """Invoke `localscout_cli.py forth-define` (or a mock runner) and parse its JSON result."""
    ls_root = host_cfg.get("localscout_root") or os.environ.get("FORTH_AGENT_LOCALSCOUT_ROOT") or "LocalScout"
    cmd = build_forth_define_command(packet, lane_spec, localscout_root=ls_root)
    started = time.monotonic()

    if runner is not None:
        exit_code, stdout_text, stderr_text = runner(cmd, packet, lane_spec, timeout_s)
    else:
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(ls_root),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_s,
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
                accepted=False,
            )
        except OSError as exc:
            elapsed = round(time.monotonic() - started, 3)
            return AdapterResult(
                status="infrastructure_failure",
                worker_status="unknown",
                seconds=elapsed,
                error_code="infrastructure_failure",
                stderr=f"{type(exc).__name__}: {exc}",
                accepted=False,
            )

    elapsed = round(time.monotonic() - started, 3)
    payload: dict[str, Any] | None = None
    for line in reversed(stdout_text.splitlines()):
        s = line.strip()
        if s.startswith("{"):
            try:
                obj = json.loads(s)
                if isinstance(obj, dict):
                    payload = obj
                    break
            except ValueError:
                continue

    if payload is not None and "ok" in payload:
        accepted = bool(payload["ok"]) and exit_code == 0
        resolved = tuple(str(m) for m in (payload.get("resolved_models") or ()))
        if not resolved and payload.get("model"):
            resolved = (str(payload["model"]),)
        usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
        tin = usage.get("input_tokens") if isinstance(usage.get("input_tokens"), int) else payload.get("prompt_tokens")
        tout = usage.get("output_tokens") if isinstance(usage.get("output_tokens"), int) else payload.get("output_tokens")
        return AdapterResult(
            status="completed" if accepted else "not_accepted",
            worker_status="complete" if accepted else "incomplete",
            resolved_models=resolved,
            tokens_in=tin if isinstance(tin, int) and not isinstance(tin, bool) else None,
            tokens_out=tout if isinstance(tout, int) and not isinstance(tout, bool) else None,
            usd=None,
            seconds=elapsed,
            error_code=None if accepted else "not_accepted",
            last_message=stdout_text,
            stdout=stdout_text,
            stderr=stderr_text,
            accepted=accepted,
            word_source=payload.get("word_source") or payload.get("source"),
            validation=payload.get("validation") if isinstance(payload.get("validation"), dict) else payload,
            raw_record=payload,
        )

    parsed_err = parse_job_output(
        "localscout",
        stdout=stdout_text,
        stderr=stderr_text,
        exit_code=exit_code,
        now=now,
    )
    return AdapterResult(
        status="timeout" if parsed_err.classification == "timeout" else "infrastructure_failure",
        worker_status="unknown",
        seconds=elapsed,
        error_code=parsed_err.classification,
        parsed_error=parsed_err,
        stdout=stdout_text,
        stderr=stderr_text,
        accepted=False,
    )
