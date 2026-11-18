"""Named checks runner for verified workspace checks (Phase P4)."""

from __future__ import annotations

from pathlib import Path
import subprocess
import time
from typing import Any, Mapping, Sequence

from .scope import detect_check_script_changed, resolve_check_cwd

_DEFAULT_TIMEOUT_S = 300.0
_MAX_TAIL_CHARS = 1200


def _tail_text(stdout: str, stderr: str, limit: int = _MAX_TAIL_CHARS) -> str:
    combined = "\n".join(part for part in (stdout.strip(), stderr.strip()) if part)
    if len(combined) <= limit:
        return combined
    return combined[-limit:]


def run_named_checks(
    requested_checks: Sequence[Mapping[str, Any]],
    check_definitions: Mapping[str, Mapping[str, Any]],
    *,
    packet_workspace: str | Path,
    effective_workspace: str | Path,
    changed_files: Sequence[str] = (),
    remaining_budget_s: float | None = None,
) -> tuple[list[dict[str, Any]], bool, bool]:
    """Run all named checks sequentially and return (results, all_passed, check_script_changed)."""
    ws_pkt = Path(packet_workspace).resolve()
    ws_eff = Path(effective_workspace).resolve()
    results: list[dict[str, Any]] = []
    all_passed = True

    for item in requested_checks:
        name = str(item["name"])
        defn = check_definitions.get(name)
        if not defn:
            results.append(
                {
                    "name": name,
                    "exit": 2,
                    "seconds": 0.0,
                    "tail": f"unknown check: {name}",
                }
            )
            all_passed = False
            continue

        argv = [str(a) for a in defn.get("argv", ())]
        if not argv:
            results.append(
                {
                    "name": name,
                    "exit": 2,
                    "seconds": 0.0,
                    "tail": f"check {name!r} has empty argv",
                }
            )
            all_passed = False
            continue

        cwd = resolve_check_cwd(defn.get("cwd"), packet_workspace=ws_pkt, effective_workspace=ws_eff)
        cfg_timeout = float(defn.get("timeout_s") or _DEFAULT_TIMEOUT_S)
        eff_timeout = cfg_timeout if remaining_budget_s is None else max(1.0, min(cfg_timeout, remaining_budget_s))

        started = time.monotonic()
        try:
            proc = subprocess.run(
                argv,
                cwd=str(cwd),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=eff_timeout,
                check=False,
            )
            exit_code = int(proc.returncode)
            tail = _tail_text(proc.stdout or "", proc.stderr or "")
        except subprocess.TimeoutExpired as exc:
            exit_code = 124
            out_s = exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
            err_s = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
            tail = _tail_text(out_s, f"{err_s}\ncheck timed out after {eff_timeout:.1f}s")
        except OSError as exc:
            exit_code = 127
            tail = f"{type(exc).__name__}: {exc}"

        elapsed = round(time.monotonic() - started, 3)
        if exit_code != 0:
            all_passed = False

        results.append(
            {
                "name": name,
                "exit": exit_code,
                "seconds": elapsed,
                "tail": tail,
            }
        )

    script_changed = False
    if all_passed and results:
        script_changed = detect_check_script_changed(
            changed_files,
            requested_checks,
            check_definitions,
            packet_workspace=ws_pkt,
            effective_workspace=ws_eff,
        )

    return results, all_passed, script_changed
