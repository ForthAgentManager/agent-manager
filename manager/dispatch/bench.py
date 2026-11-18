"""Benchmark runner (`dispatch bench`), deterministic task discovery/grading, and usage chart (Phase C5 / X6)."""

from __future__ import annotations

import collections
import datetime as dt
from fractions import Fraction
import inspect
import json
import math
import os
from pathlib import Path
import re
import statistics
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable, Mapping, Sequence
import uuid

from . import DEFAULT_HOSTS_DIR, DEFAULT_LANES_PATH, HUB_ROOT
from .adapters import AdapterResult
from .engine import _run_adapter, check_recursion_guard
from .ledger import append_event, fold_events
from .pools import (
    compute_daily_spend_usd,
    default_pools_state,
    evaluate_pool,
    format_utc_iso,
    load_pools,
    parse_error_text,
    utc_now,
)
from .prompts import PROMPTS_DIR, build_worker_prompt
from .registry import is_pseudo_lane, load_lanes, normalize_route_entry, resolve_host
from .route import READ_ONLY_MODES
from .scope import capture_workspace_snapshot, diff_workspace_snapshots, path_matches_scope

DEFAULT_BENCH_DIR = HUB_ROOT / "bench"
BENCH_ROWS = (4, 6, 8, 10, 11)
SUPPORTED_GRADING_TYPES = frozenset({"exact_json", "contains_all", "regex", "file_assert"})
_BENCH_MODES = frozenset({"extract", "analyze", "review", "patch", "implement"})
_IGNORED_PARTS = frozenset({".git", "__pycache__", ".pytest_cache"})
_MAX_VARIANCE_TRIALS = 3


def _is_safe_rel_path(raw: str) -> bool:
    if not isinstance(raw, str) or not raw.strip():
        return False
    p = Path(raw)
    if p.is_absolute() or raw.startswith(("/", "\\")):
        return False
    norm = raw.replace("\\", "/")
    parts = [part for part in norm.split("/") if part]
    return bool(parts) and all(part not in (".", "..") for part in parts)


def _norm_rel_path(raw: str) -> str:
    cleaned = raw.replace("\\", "/").strip()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.strip("/")


def _validate_task_dict(data: Mapping[str, Any], path: Path) -> dict[str, Any]:
    if not isinstance(data, Mapping):
        raise ValueError(f"Bench task {path} must be a JSON object")
    if data.get("schema") != "bench.task.v1":
        raise ValueError(f"Bench task {path} must have schema='bench.task.v1'")

    for str_field in ("id", "mode", "title", "brief"):
        val = data.get(str_field)
        if not isinstance(val, str) or not val.strip():
            raise ValueError(f"Bench task {path} missing non-empty string field {str_field!r}")

    if data["mode"] not in _BENCH_MODES:
        raise ValueError(f"Bench task {path} has unsupported mode {data['mode']!r}")

    for int_field in ("row", "shape"):
        val = data.get(int_field)
        if not isinstance(val, int) or isinstance(val, bool) or not (1 <= val <= 22):
            raise ValueError(f"Bench task {path} invalid {int_field!r}: {val!r}")

    for list_field in ("write_scope", "read_scope"):
        val = data.get(list_field)
        if not isinstance(val, list) or not all(isinstance(item, str) and _is_safe_rel_path(item) for item in val):
            raise ValueError(f"Bench task {path} invalid {list_field!r}: expected list of relative paths")

    fixtures = data.get("fixture_files")
    if not isinstance(fixtures, Mapping):
        raise ValueError(f"Bench task {path} missing 'fixture_files' mapping")
    for rel, content in fixtures.items():
        if not isinstance(rel, str) or not _is_safe_rel_path(rel) or not isinstance(content, str):
            raise ValueError(f"Bench task {path} invalid fixture_files entry {rel!r}")

    grading = data.get("grading")
    if not isinstance(grading, Mapping):
        raise ValueError(f"Bench task {path} missing 'grading' object")
    gtype = grading.get("type")
    if gtype not in SUPPORTED_GRADING_TYPES:
        raise ValueError(f"Bench task {path} unsupported grading type {gtype!r}")
    if gtype == "exact_json":
        if not isinstance(grading.get("expected"), Mapping):
            raise ValueError(f"Bench task {path} exact_json grading requires 'expected' object")
    elif gtype == "contains_all":
        tokens = grading.get("tokens")
        forbidden = grading.get("forbidden", [])
        if not isinstance(tokens, list) or not all(isinstance(t, str) and t for t in tokens):
            raise ValueError(f"Bench task {path} contains_all grading requires non-empty string list 'tokens'")
        if not isinstance(forbidden, list) or not all(isinstance(t, str) and t for t in forbidden):
            raise ValueError(f"Bench task {path} contains_all grading 'forbidden' must be list of strings")
    elif gtype == "regex":
        pat = grading.get("pattern")
        if not isinstance(pat, str) or not pat:
            raise ValueError(f"Bench task {path} regex grading requires non-empty 'pattern'")
        try:
            re.compile(pat)
        except re.error as exc:
            raise ValueError(f"Bench task {path} invalid regex {pat!r}: {exc}") from exc
    elif gtype == "file_assert":
        script = grading.get("script")
        if not isinstance(script, str) or not script.strip():
            raise ValueError(f"Bench task {path} file_assert grading requires non-empty 'script'")

    task = dict(data)
    task["task_path"] = str(path)
    return task


def discover_bench_tasks(
    bench_dir: Path = DEFAULT_BENCH_DIR,
    row: int | None = None,
) -> list[dict[str, Any]]:
    """Scan bench/row_*/task_*/task.json, validate task definitions, and optionally filter by row."""
    root = Path(bench_dir)
    if not root.is_dir():
        return []

    tasks: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for task_path in sorted(root.glob("row_*/task_*/task.json")):
        try:
            raw = json.loads(task_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ValueError(f"Cannot load bench task {task_path}: {exc}") from exc
        task = _validate_task_dict(raw, task_path)
        tid = str(task["id"])
        if tid in seen_ids:
            raise ValueError(f"Duplicate bench task id {tid!r} at {task_path}")
        seen_ids.add(tid)
        if row is None or task["row"] == row:
            tasks.append(task)

    tasks.sort(key=lambda t: (int(t["row"]), str(t["id"])))
    return tasks


def _materialize_fixture_workspace(task: Mapping[str, Any], workspace_dir: Path) -> Path:
    ws_root = workspace_dir.resolve()
    ws_root.mkdir(parents=True, exist_ok=True)
    for rel, content in task.get("fixture_files", {}).items():
        if not _is_safe_rel_path(rel):
            raise ValueError(f"Unsafe fixture path {rel!r} in task {task.get('id')}")
        target = (ws_root / rel).resolve()
        if ws_root not in target.parents:
            raise ValueError(f"Fixture path escapes workspace: {rel!r}")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8", newline="\n")
    return ws_root


def _detect_workspace_changes(
    task: Mapping[str, Any],
    isolated_workspace: Path,
) -> tuple[list[str], list[str]]:
    ws = Path(isolated_workspace)
    expected: dict[str, str] = {
        _norm_rel_path(rel): content
        for rel, content in task.get("fixture_files", {}).items()
    }
    actual: dict[str, str] = {}
    if ws.is_dir():
        for item in ws.rglob("*"):
            if not item.is_file():
                continue
            rel_parts = item.relative_to(ws).parts
            if any(part in _IGNORED_PARTS for part in rel_parts):
                continue
            if item.suffix.lower() == ".pyc":
                continue
            rel = _norm_rel_path(item.relative_to(ws).as_posix())
            actual[rel] = item.read_text(encoding="utf-8", errors="replace")

    changed: list[str] = []
    for rel in sorted(set(expected) | set(actual)):
        if rel not in expected or rel not in actual:
            changed.append(rel)
        elif expected[rel].replace("\r\n", "\n") != actual[rel].replace("\r\n", "\n"):
            changed.append(rel)

    mode = str(task.get("mode") or "")
    write_scope = list(task.get("write_scope") or ())
    if mode in READ_ONLY_MODES or not write_scope:
        out_of_scope = list(changed)
    else:
        out_of_scope = [rel for rel in changed if not path_matches_scope(rel, write_scope)]
    return changed, out_of_scope


def _extract_json_dicts(text: str) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []
    stripped = text.strip()
    if stripped:
        try:
            obj = json.loads(stripped)
            if isinstance(obj, dict):
                candidates.append(obj)
        except ValueError:
            pass

    for match in re.finditer(r"```(?:json)?\s*(.*?)\s*```", text, flags=re.IGNORECASE | re.DOTALL):
        block = match.group(1).strip()
        if not block:
            continue
        try:
            obj = json.loads(block)
            if isinstance(obj, dict):
                candidates.append(obj)
        except ValueError:
            continue

    decoder = json.JSONDecoder()
    idx = 0
    n = len(text)
    while idx < n:
        pos = text.find("{", idx)
        if pos == -1:
            break
        try:
            obj, end = decoder.raw_decode(text, pos)
        except ValueError:
            idx = pos + 1
            continue
        if isinstance(obj, dict):
            candidates.append(obj)
        idx = max(pos + 1, end)

    return candidates


def _values_equal(expected: Any, actual: Any) -> bool:
    if isinstance(expected, bool) or isinstance(actual, bool):
        return type(expected) is type(actual) and expected == actual
    if isinstance(expected, (int, float)) and isinstance(actual, (int, float)):
        return math.isclose(float(expected), float(actual), rel_tol=1e-6, abs_tol=1e-9)
    if isinstance(expected, dict) and isinstance(actual, dict):
        if set(expected) != set(actual):
            return False
        return all(_values_equal(expected[k], actual[k]) for k in expected)
    if isinstance(expected, list) and isinstance(actual, list):
        if len(expected) != len(actual):
            return False
        return all(_values_equal(e, a) for e, a in zip(expected, actual))
    return type(expected) is type(actual) and expected == actual


def _match_expected_dict(expected: Mapping[str, Any], candidate: Mapping[str, Any], *, exact: bool) -> tuple[bool, str]:
    if exact and set(candidate) != set(expected):
        return False, f"expected exact keys {sorted(expected)}, got {sorted(candidate)}"
    for key, exp_val in expected.items():
        if key not in candidate:
            return False, f"missing expected key {key!r}"
        if not _values_equal(exp_val, candidate[key]):
            return False, f"key {key!r}: expected {exp_val!r}, got {candidate[key]!r}"
    return True, "matched exact_json"


def grade_bench_result(
    task: Mapping[str, Any],
    response_text: str | None,
    isolated_workspace: str | Path | None,
    *,
    worker_status: str | None = None,
    timed_out: bool = False,
    truncated: bool = False,
) -> dict[str, Any]:
    """Deterministically grade a bench trial result (no LLM-as-judge)."""
    changed_files: list[str] = []
    out_of_scope_files: list[str] = []

    if isolated_workspace is not None:
        ws_path = Path(isolated_workspace)
        if ws_path.exists():
            changed_files, out_of_scope_files = _detect_workspace_changes(task, ws_path)
            if out_of_scope_files:
                return {
                    "passed": False,
                    "outcome": "scope_failure",
                    "reason": f"Modified files outside write_scope: {out_of_scope_files}",
                    "changed_files": changed_files,
                    "out_of_scope_files": out_of_scope_files,
                }

    text = "" if response_text is None else str(response_text)
    if timed_out:
        return {
            "passed": False,
            "outcome": "incomplete",
            "reason": "Trial timed out before completion",
            "changed_files": changed_files,
            "out_of_scope_files": out_of_scope_files,
        }
    if truncated or worker_status in ("incomplete", "timeout"):
        return {
            "passed": False,
            "outcome": "incomplete",
            "reason": f"Worker returned incomplete/truncated status ({worker_status or 'truncated'})",
            "changed_files": changed_files,
            "out_of_scope_files": out_of_scope_files,
        }
    if not text.strip():
        return {
            "passed": False,
            "outcome": "incomplete",
            "reason": "Empty worker output",
            "changed_files": changed_files,
            "out_of_scope_files": out_of_scope_files,
        }
    if re.search(r"^\s*STATUS:\s*INCOMPLETE\b", text, flags=re.IGNORECASE | re.MULTILINE):
        return {
            "passed": False,
            "outcome": "incomplete",
            "reason": "Worker reported STATUS: INCOMPLETE",
            "changed_files": changed_files,
            "out_of_scope_files": out_of_scope_files,
        }

    grading = task["grading"]
    gtype = grading["type"]

    if gtype == "exact_json":
        expected = grading["expected"]
        exact_keys = bool(grading.get("exact", False))
        dicts = _extract_json_dicts(text)
        if not dicts:
            return {
                "passed": False,
                "outcome": "reasoning_failure",
                "reason": "No valid JSON object found in worker output",
                "changed_files": changed_files,
                "out_of_scope_files": out_of_scope_files,
            }
        last_reason = "JSON output did not match expected"
        for cand in reversed(dicts):
            ok, reason = _match_expected_dict(expected, cand, exact=exact_keys)
            if ok:
                return {
                    "passed": True,
                    "outcome": "pass",
                    "reason": reason,
                    "changed_files": changed_files,
                    "out_of_scope_files": out_of_scope_files,
                }
            last_reason = reason
        return {
            "passed": False,
            "outcome": "reasoning_failure",
            "reason": last_reason,
            "changed_files": changed_files,
            "out_of_scope_files": out_of_scope_files,
        }

    if gtype == "contains_all":
        case_sensitive = bool(grading.get("case_sensitive", False))
        haystack = text if case_sensitive else text.lower()
        missing = [
            tok for tok in grading.get("tokens", ())
            if (tok if case_sensitive else tok.lower()) not in haystack
        ]
        found_forbidden = [
            tok for tok in grading.get("forbidden", ())
            if (tok if case_sensitive else tok.lower()) in haystack
        ]
        if missing or found_forbidden:
            parts: list[str] = []
            if missing:
                parts.append(f"missing tokens {missing}")
            if found_forbidden:
                parts.append(f"forbidden tokens present {found_forbidden}")
            return {
                "passed": False,
                "outcome": "reasoning_failure",
                "reason": "; ".join(parts),
                "changed_files": changed_files,
                "out_of_scope_files": out_of_scope_files,
            }
        return {
            "passed": True,
            "outcome": "pass",
            "reason": "matched all required tokens with no forbidden tokens",
            "changed_files": changed_files,
            "out_of_scope_files": out_of_scope_files,
        }

    if gtype == "regex":
        flags = re.MULTILINE if grading.get("multiline", True) else 0
        if grading.get("ignore_case", False):
            flags |= re.IGNORECASE
        if grading.get("dotall", False):
            flags |= re.DOTALL
        pattern = grading["pattern"]
        if not re.search(pattern, text, flags):
            return {
                "passed": False,
                "outcome": "reasoning_failure",
                "reason": f"Response did not match regex {pattern!r}",
                "changed_files": changed_files,
                "out_of_scope_files": out_of_scope_files,
            }
        forbidden_pat = grading.get("forbidden_pattern")
        if isinstance(forbidden_pat, str) and forbidden_pat and re.search(forbidden_pat, text, flags):
            return {
                "passed": False,
                "outcome": "reasoning_failure",
                "reason": f"Response matched forbidden regex {forbidden_pat!r}",
                "changed_files": changed_files,
                "out_of_scope_files": out_of_scope_files,
            }
        return {
            "passed": True,
            "outcome": "pass",
            "reason": f"matched regex {pattern!r}",
            "changed_files": changed_files,
            "out_of_scope_files": out_of_scope_files,
        }

    if gtype == "file_assert":
        if isolated_workspace is None or not Path(isolated_workspace).is_dir():
            return {
                "passed": False,
                "outcome": "reasoning_failure",
                "reason": "file_assert requires an existing isolated_workspace directory",
                "changed_files": changed_files,
                "out_of_scope_files": out_of_scope_files,
            }
        timeout_s = float(grading.get("timeout_s", 30.0))
        expected_exit = int(grading.get("expected_exit", 0))
        try:
            proc = subprocess.run(
                [sys.executable, "-B", "-c", grading["script"]],
                cwd=str(isolated_workspace),
                capture_output=True,
                text=True,
                timeout=timeout_s,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return {
                "passed": False,
                "outcome": "incomplete",
                "reason": f"file_assert script timed out after {timeout_s}s",
                "changed_files": changed_files,
                "out_of_scope_files": out_of_scope_files,
            }
        if proc.returncode != expected_exit:
            detail = (proc.stderr or proc.stdout or "").strip().splitlines()
            tail = detail[-1] if detail else f"exit={proc.returncode}"
            return {
                "passed": False,
                "outcome": "reasoning_failure",
                "reason": f"file_assert exited {proc.returncode} (expected {expected_exit}): {tail[:200]}",
                "changed_files": changed_files,
                "out_of_scope_files": out_of_scope_files,
            }
        return {
            "passed": True,
            "outcome": "pass",
            "reason": "file_assert passed",
            "changed_files": changed_files,
            "out_of_scope_files": out_of_scope_files,
        }

    raise ValueError(f"Unsupported grading type {gtype!r}")


def _resolve_bench_host(host_id: str | None) -> tuple[str, dict[str, Any] | None]:
    if host_id:
        try:
            cfg = resolve_host(host_id, hosts_dir=DEFAULT_HOSTS_DIR)
            return str(cfg["name"]), cfg
        except ValueError:
            return str(host_id), None
    try:
        cfg = resolve_host(None, hosts_dir=DEFAULT_HOSTS_DIR)
        return str(cfg["name"]), cfg
    except ValueError:
        fallback = (os.environ.get("COMPUTERNAME") or "unknown").strip().lower() or "unknown"
        return fallback, None


def _evaluate_pool_map(
    registry: Mapping[str, Any],
    pools_state: Mapping[str, Any],
    *,
    now: dt.datetime,
    ledger_path: Path | None,
) -> tuple[dict[str, dict[str, Any]], dict[str, float]]:
    pools_cfg = registry.get("pools", {})
    evaluated: dict[str, dict[str, Any]] = {}
    initial_spend: dict[str, float] = {}
    for pool_name, pool_cfg in pools_cfg.items():
        raw = pools_state.get(pool_name) if isinstance(pools_state, Mapping) else None
        ledger_spent = None
        if pool_cfg.get("kind") == "dollars":
            ledger_spent = compute_daily_spend_usd(ledger_path, pool=pool_name, now=now)
        if isinstance(raw, Mapping) and "effective_max_concurrency" in raw:
            info = dict(raw)
        else:
            info = evaluate_pool(
                pool_name,
                dict(pool_cfg),
                dict(raw) if isinstance(raw, Mapping) else None,
                now=now,
                ledger_spent_usd=ledger_spent,
            )
        evaluated[pool_name] = info
        if pool_cfg.get("kind") == "dollars":
            initial_spend[pool_name] = max(
                float(ledger_spent or 0.0),
                float(info.get("daily_spent_usd") or 0.0),
            )
    return evaluated, initial_spend


def _default_lanes_for_task(task: Mapping[str, Any], registry: Mapping[str, Any]) -> list[str]:
    shape = task["shape"]
    mode = task["mode"]
    lanes_cfg = registry.get("lanes", {})
    chosen: list[str] = []
    for route_entry in registry.get("routes", ()):
        if route_entry.get("shape") == shape:
            for item in route_entry.get("lanes", ()):
                lane_id, _gate = normalize_route_entry(item)
                spec = lanes_cfg.get(lane_id)
                if not spec or is_pseudo_lane(spec):
                    continue
                if mode in spec.get("modes", ()) and lane_id not in chosen:
                    chosen.append(lane_id)
            break
    return chosen


def _invoke_runner(
    runner_fn: Callable[..., Any],
    task: Mapping[str, Any],
    lane_id: str,
    isolated_workspace: Path,
    trial_index: int,
) -> Any:
    try:
        sig = inspect.signature(runner_fn)
        params = list(sig.parameters.values())
        accepts_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params)
        positional_count = sum(
            1 for p in params
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        )
    except (TypeError, ValueError):
        accepts_varargs = True
        positional_count = 4

    if accepts_varargs or positional_count >= 4:
        return runner_fn(task, lane_id, isolated_workspace, trial_index)
    if positional_count == 3:
        return runner_fn(task, lane_id, isolated_workspace)
    if positional_count == 2:
        return runner_fn(task, lane_id)
    return runner_fn(task)


def _normalize_runner_output(
    raw: Any,
    lane_spec: Mapping[str, Any],
    elapsed_fallback: float,
) -> dict[str, Any]:
    if isinstance(raw, AdapterResult):
        return {
            "response": raw.last_message or raw.stdout,
            "status": raw.status,
            "worker_status": raw.worker_status,
            "error_code": raw.error_code,
            "seconds": round(float(raw.seconds if raw.seconds is not None else elapsed_fallback), 3),
            "usd": float(raw.usd) if raw.usd is not None else 0.0,
            "tokens_in": raw.tokens_in,
            "tokens_out": raw.tokens_out,
            "resolved_models": list(raw.resolved_models),
            "timed_out": raw.status == "timeout",
            "truncated": False,
            "stderr": raw.stderr,
        }
    if isinstance(raw, Mapping):
        resp = raw.get("response")
        if resp is None:
            resp = raw.get("last_message")
        if resp is None:
            resp = raw.get("stdout")
        if resp is None:
            resp = raw.get("text")
        status = str(raw.get("status") or "completed")
        worker_status = raw.get("worker_status")
        error_code = raw.get("error_code")
        sec_val = raw.get("seconds")
        seconds = round(
            float(sec_val) if isinstance(sec_val, (int, float)) and not isinstance(sec_val, bool) else elapsed_fallback,
            3,
        )
        usd_val = raw.get("usd")
        usd = float(usd_val) if isinstance(usd_val, (int, float)) and not isinstance(usd_val, bool) else 0.0
        resolved = raw.get("resolved_models")
        if isinstance(resolved, (list, tuple)):
            resolved_models = [str(m) for m in resolved if isinstance(m, str) and m.strip()]
        else:
            model_hint = lane_spec.get("expect_model") or lane_spec.get("model")
            resolved_models = [str(model_hint)] if model_hint else []
        return {
            "response": "" if resp is None else str(resp),
            "status": status,
            "worker_status": str(worker_status) if worker_status is not None else None,
            "error_code": str(error_code) if error_code is not None else None,
            "seconds": max(0.0, seconds),
            "usd": max(0.0, usd),
            "tokens_in": raw.get("tokens_in") if isinstance(raw.get("tokens_in"), int) else None,
            "tokens_out": raw.get("tokens_out") if isinstance(raw.get("tokens_out"), int) else None,
            "resolved_models": resolved_models,
            "timed_out": bool(raw.get("timed_out", status == "timeout")),
            "truncated": bool(raw.get("truncated", False)),
            "stderr": str(raw.get("stderr") or ""),
        }
    return {
        "response": "" if raw is None else str(raw),
        "status": "completed",
        "worker_status": "complete" if raw else "incomplete",
        "error_code": None,
        "seconds": round(max(0.0, elapsed_fallback), 3),
        "usd": 0.0,
        "tokens_in": None,
        "tokens_out": None,
        "resolved_models": [str(lane_spec.get("expect_model") or lane_spec.get("model"))]
        if (lane_spec.get("expect_model") or lane_spec.get("model"))
        else [],
        "timed_out": False,
        "truncated": False,
        "stderr": "",
    }


def _run_live_bench_trial(
    task: Mapping[str, Any],
    lane_id: str,
    lane_spec: Mapping[str, Any],
    isolated_workspace: Path,
    *,
    host_cfg: Mapping[str, Any] | None,
    attempt_id: str,
    now: dt.datetime,
) -> AdapterResult:
    check_recursion_guard()
    if host_cfg is None:
        return AdapterResult(
            status="infrastructure_failure",
            worker_status="unknown",
            error_code="host_not_configured",
            stderr="Cannot run live bench trial without a resolved host configuration",
        )
    pkt = {
        "schema": "packet.v1",
        "id": attempt_id,
        "shape": task["shape"],
        "mode": task["mode"],
        "title": task["title"],
        "brief_file": "brief.md",
        "workspace": str(isolated_workspace),
        "write_scope": list(task.get("write_scope") or ()),
        "read_scope": list(task.get("read_scope") or ()),
        "checks": [],
        "isolation": "none",
        "budget": {"usd": float(lane_spec.get("per_call_usd_cap") or 0.0), "minutes": 10},
        "origin": {"kind": "bench", "session": attempt_id},
    }
    prompt_text = build_worker_prompt(
        pkt,
        task["brief"],
        effective_workspace=isolated_workspace,
        prompts_dir=PROMPTS_DIR,
    )
    prompt_path = isolated_workspace / ".bench_prompt.txt"
    prompt_path.write_text(prompt_text, encoding="utf-8", newline="\n")
    try:
        return _run_adapter(
            packet=pkt,
            attempt_id=attempt_id,
            lane_id=lane_id,
            lane_spec=lane_spec,
            prompt_path=prompt_path,
            prompt_text=prompt_text,
            effective_workspace=isolated_workspace,
            host_cfg=host_cfg,
            timeout_s=float(lane_spec.get("timeout_s") or 300.0),
            hub_config=None,
            hub_jobs_dir=None,
            hub_command_override=None,
            localscout_runner=None,
            vibe_runner=None,
            now=now,
        )
    finally:
        if prompt_path.exists():
            try:
                prompt_path.unlink()
            except OSError:
                pass


def _check_lane_preconditions(
    *,
    lane_id: str,
    lane_spec: Mapping[str, Any],
    pool_name: str,
    pool_cfg: Mapping[str, Any],
    eval_pool: Mapping[str, Any],
    max_calls_per_pool: int,
    pool_calls: Mapping[str, int],
    max_usd: float,
    run_total_usd: float,
    initial_today_spend: Mapping[str, float],
    run_pool_usd: Mapping[str, float],
) -> tuple[bool, str | None, str | None]:
    state = str(eval_pool.get("state") or "unknown")
    if state in ("low", "exhausted"):
        reason = str(eval_pool.get("reason") or f"pool {pool_name!r} is {state}")
        return False, "paused_low_or_exhausted", f"pool {pool_name} {state}: {reason}"

    if pool_cfg.get("kind") == "dollars":
        call_cap = float(lane_spec.get("per_call_usd_cap") or 0.0)
        if max_usd <= 0.0:
            return False, "budget_limit_reached", f"dollar pool {pool_name!r} blocked: max_usd={max_usd:.2f}"
        if run_total_usd >= max_usd - 1e-9 or run_total_usd + call_cap > max_usd + 1e-9:
            return (
                False,
                "budget_limit_reached",
                f"max_usd budget reached (${run_total_usd:.4f} + cap ${call_cap:.4f} > ${max_usd:.4f})",
            )
        daily_budget = pool_cfg.get("daily_budget_usd")
        if isinstance(daily_budget, (int, float)) and not isinstance(daily_budget, bool):
            projected_day = initial_today_spend.get(pool_name, 0.0) + run_pool_usd.get(pool_name, 0.0) + call_cap
            if projected_day > float(daily_budget) + 1e-9:
                return (
                    False,
                    "budget_limit_reached",
                    f"{pool_name} daily_budget_usd reached (${projected_day:.4f} > ${float(daily_budget):.4f})",
                )

    if pool_calls.get(pool_name, 0) >= max_calls_per_pool:
        return (
            False,
            "call_cap_reached",
            f"max_calls_per_pool ({max_calls_per_pool}) reached for pool {pool_name!r}",
        )

    return True, None, None


def _ledger_disposition_for_trial(
    runner_out: Mapping[str, Any],
    grade: Mapping[str, Any] | None,
) -> tuple[str, str, str | None, str]:
    r_status = str(runner_out.get("status") or "completed").lower()
    r_err = runner_out.get("error_code")
    if r_status == "quota" or r_err in ("quota", "quota_exhausted"):
        return "quota", "quota", str(r_err or "quota"), str(runner_out.get("stderr") or "quota exhausted")
    if r_status in ("infrastructure_failure", "timeout", "cli_failed"):
        return (
            "infrastructure_failure",
            r_status,
            str(r_err or r_status),
            str(runner_out.get("stderr") or f"runner status={r_status}"),
        )

    assert grade is not None
    outcome = str(grade["outcome"])
    reason = str(grade["reason"])
    if outcome == "pass":
        return "pass", "passed", None, reason
    if outcome == "reasoning_failure":
        return "reasoning_failure", "failed", "reasoning_failure", reason
    if outcome == "scope_failure":
        return "scope_failure", "scope_violation", "scope_violation", reason
    return "unverified", "incomplete", "incomplete", reason


def run_bench(
    *,
    row: int | None = None,
    lanes: Sequence[str] = (),
    trials: int = 1,
    max_calls_per_pool: int = 10,
    max_usd: float = 0.0,
    bench_dir: Path = DEFAULT_BENCH_DIR,
    registry: Mapping[str, Any] | None = None,
    pools_state: Mapping[str, Any] | None = None,
    ledger_path: Path | None = None,
    host_id: str | None = None,
    dry_run: bool = False,
    runner_fn: Callable | None = None,
    now: dt.datetime | None = None,
    auto_variance: bool = True,
) -> dict[str, Any]:
    """Run (or dry-run) benchmark tasks across lanes under C-7 quota/budget and variance rules."""
    if trials < 1:
        raise ValueError("trials must be >= 1")
    if max_calls_per_pool < 0:
        raise ValueError("max_calls_per_pool must be >= 0")

    ref_now = (now or utc_now()).astimezone(dt.timezone.utc)
    eff_registry = dict(registry) if registry is not None else load_lanes(DEFAULT_LANES_PATH)
    resolved_host_name, host_cfg = _resolve_bench_host(host_id)
    tasks = discover_bench_tasks(bench_dir=bench_dir, row=row)

    if pools_state is not None:
        raw_pools_state: dict[str, Any] = {k: dict(v) for k, v in pools_state.items() if isinstance(v, Mapping)}
    elif ledger_path is not None and (Path(ledger_path).parent / "pools.json").is_file():
        raw_pools_state = load_pools(Path(ledger_path).parent / "pools.json", eff_registry)
    else:
        raw_pools_state = default_pools_state(eff_registry)

    evaluated_pools, initial_today_spend = _evaluate_pool_map(
        eff_registry,
        raw_pools_state,
        now=ref_now,
        ledger_path=ledger_path,
    )

    pools_cfg = eff_registry.get("pools", {})
    lanes_cfg = eff_registry.get("lanes", {})
    requested_lanes = [str(l).strip() for l in lanes if str(l).strip()]

    pool_calls: dict[str, int] = {p: 0 for p in pools_cfg}
    run_pool_usd: dict[str, float] = {p: 0.0 for p in pools_cfg}
    run_total_usd = 0.0
    paused_lanes: dict[str, dict[str, str]] = {}
    planned: list[dict[str, Any]] = []
    cell_results: list[dict[str, Any]] = []
    run_id = ref_now.strftime("%Y%m%dT%H%M%S") + "-" + uuid.uuid4().hex[:6]

    for task in tasks:
        target_lanes = requested_lanes if requested_lanes else _default_lanes_for_task(task, eff_registry)
        for lane_id in target_lanes:
            lane_spec = lanes_cfg.get(lane_id)
            if not isinstance(lane_spec, Mapping) or is_pseudo_lane(dict(lane_spec)):
                paused_lanes[lane_id] = {
                    "code": "invalid_or_pseudo_lane",
                    "pool": "",
                    "reason": f"Lane {lane_id!r} is missing or a pseudo-lane",
                }
                planned.append(
                    {
                        "task_id": task["id"],
                        "row": task["row"],
                        "shape": task["shape"],
                        "mode": task["mode"],
                        "lane": lane_id,
                        "pool": None,
                        "pool_state": None,
                        "eligible": False,
                        "skip_reason": paused_lanes[lane_id]["reason"],
                    }
                )
                continue

            pool_name = str(lane_spec["pool"])
            pool_cfg = pools_cfg.get(pool_name, {})
            eval_pool = evaluated_pools.get(pool_name, {"state": "unknown"})

            ok_pre, pause_code, pause_reason = _check_lane_preconditions(
                lane_id=lane_id,
                lane_spec=lane_spec,
                pool_name=pool_name,
                pool_cfg=pool_cfg,
                eval_pool=eval_pool,
                max_calls_per_pool=max_calls_per_pool,
                pool_calls=pool_calls,
                max_usd=max_usd,
                run_total_usd=run_total_usd,
                initial_today_spend=initial_today_spend,
                run_pool_usd=run_pool_usd,
            )
            planned.append(
                {
                    "task_id": task["id"],
                    "row": task["row"],
                    "shape": task["shape"],
                    "mode": task["mode"],
                    "lane": lane_id,
                    "pool": pool_name,
                    "pool_state": eval_pool.get("state"),
                    "eligible": ok_pre,
                    "skip_reason": pause_reason,
                }
            )
            if not ok_pre:
                assert pause_code is not None and pause_reason is not None
                paused_lanes.setdefault(
                    lane_id,
                    {"code": pause_code, "pool": pool_name, "reason": pause_reason},
                )
                continue

            if dry_run:
                continue

            # Execute trials for this (task, lane) cell
            trial_records: list[dict[str, Any]] = []
            initial_target = int(trials)
            is_local = (pool_name == "local")
            target_trials = (
                max(initial_target, _MAX_VARIANCE_TRIALS)
                if (auto_variance and is_local)
                else initial_target
            )
            stopped_reason: str | None = None
            stopped_code: str | None = None

            t_idx = 0
            while t_idx < target_trials:
                eval_pool = evaluated_pools.get(pool_name, {"state": "unknown"})
                ok_step, step_code, step_reason = _check_lane_preconditions(
                    lane_id=lane_id,
                    lane_spec=lane_spec,
                    pool_name=pool_name,
                    pool_cfg=pool_cfg,
                    eval_pool=eval_pool,
                    max_calls_per_pool=max_calls_per_pool,
                    pool_calls=pool_calls,
                    max_usd=max_usd,
                    run_total_usd=run_total_usd,
                    initial_today_spend=initial_today_spend,
                    run_pool_usd=run_pool_usd,
                )
                if not ok_step:
                    stopped_code = step_code
                    stopped_reason = step_reason
                    assert step_code is not None and step_reason is not None
                    paused_lanes.setdefault(
                        lane_id,
                        {"code": step_code, "pool": pool_name, "reason": step_reason},
                    )
                    break

                t_idx += 1
                attempt_id = f"bench:{run_id}:{task['id']}:{lane_id}:t{t_idx}"
                model_label = str(lane_spec.get("expect_model") or lane_spec.get("model") or "") or None
                state_dir = Path(ledger_path).parent if ledger_path is not None else None

                with tempfile.TemporaryDirectory(prefix="dispatch-bench-", ignore_cleanup_errors=True) as tmp_ws:
                    iso_ws = _materialize_fixture_workspace(task, Path(tmp_ws))
                    before_snap = capture_workspace_snapshot(
                        iso_ws,
                        write_scope=task.get("write_scope") or (),
                        read_scope=task.get("read_scope") or (),
                    )
                    if ledger_path is not None:
                        append_event(
                            Path(ledger_path),
                            {
                                "schema": "ledger.v1",
                                "time": format_utc_iso(ref_now),
                                "host": resolved_host_name,
                                "packet_id": task["id"],
                                "attempt_id": attempt_id,
                                "event": "launched",
                                "shape": task["shape"],
                                "mode": task["mode"],
                                "lane": lane_id,
                                "model": model_label,
                                "pool": pool_name,
                                "kind": "bench",
                                "write_scope": list(task.get("write_scope") or ()),
                                "status": "running",
                            },
                            state_dir=state_dir,
                        )

                    pool_calls[pool_name] = pool_calls.get(pool_name, 0) + 1
                    t0 = time.monotonic()
                    if runner_fn is not None:
                        raw_out = _invoke_runner(runner_fn, task, lane_id, iso_ws, t_idx)
                    else:
                        raw_out = _run_live_bench_trial(
                            task,
                            lane_id,
                            lane_spec,
                            iso_ws,
                            host_cfg=host_cfg,
                            attempt_id=attempt_id,
                            now=ref_now,
                        )
                    elapsed_s = max(0.0, time.monotonic() - t0)
                    runner_out = _normalize_runner_output(raw_out, lane_spec, elapsed_s)

                    after_snap = capture_workspace_snapshot(
                        iso_ws,
                        write_scope=task.get("write_scope") or (),
                        read_scope=task.get("read_scope") or (),
                    )
                    scope_diff = diff_workspace_snapshots(
                        before_snap,
                        after_snap,
                        iso_ws,
                        write_scope=task.get("write_scope") or (),
                        mode=str(task["mode"]),
                    )

                    r_usd = float(runner_out["usd"])
                    run_total_usd = round(run_total_usd + r_usd, 6)
                    run_pool_usd[pool_name] = round(run_pool_usd.get(pool_name, 0.0) + r_usd, 6)

                    r_status = str(runner_out["status"]).lower()
                    r_err = runner_out["error_code"]
                    pool_state_after: str | None = None
                    if r_status == "quota" or r_err in ("quota", "quota_exhausted"):
                        grade = {
                            "passed": False,
                            "outcome": "quota",
                            "reason": runner_out["stderr"] or "quota exhausted",
                            "changed_files": list(scope_diff.changed_files),
                            "out_of_scope_files": list(scope_diff.out_of_scope_files),
                        }
                        raw_pools_state[pool_name] = {
                            "state": "exhausted",
                            "until": None,
                            "source": "quota_error",
                            "seen": format_utc_iso(ref_now),
                            "note": grade["reason"][:200],
                        }
                        evaluated_pools[pool_name] = evaluate_pool(
                            pool_name,
                            pool_cfg,
                            raw_pools_state[pool_name],
                            now=ref_now,
                        )
                        pool_state_after = "exhausted"
                    elif r_status in ("infrastructure_failure", "timeout", "cli_failed"):
                        grade = {
                            "passed": False,
                            "outcome": "infrastructure_failure",
                            "reason": runner_out["stderr"] or f"runner {r_status}",
                            "changed_files": list(scope_diff.changed_files),
                            "out_of_scope_files": list(scope_diff.out_of_scope_files),
                        }
                    else:
                        g0 = time.monotonic()
                        grade = grade_bench_result(
                            task,
                            runner_out["response"],
                            iso_ws,
                            worker_status=runner_out["worker_status"],
                            timed_out=runner_out["timed_out"],
                            truncated=runner_out["truncated"],
                        )
                        check_elapsed = max(0.0, round(time.monotonic() - g0, 3))
                        grade["check_seconds"] = check_elapsed

                    ledger_outcome, check_status, check_err, note = _ledger_disposition_for_trial(
                        runner_out,
                        grade,
                    )

                    if ledger_path is not None:
                        fin_time = format_utc_iso(ref_now + dt.timedelta(seconds=float(runner_out["seconds"])))
                        append_event(
                            Path(ledger_path),
                            {
                                "schema": "ledger.v1",
                                "time": fin_time,
                                "host": resolved_host_name,
                                "packet_id": task["id"],
                                "attempt_id": attempt_id,
                                "event": "finished",
                                "shape": task["shape"],
                                "mode": task["mode"],
                                "lane": lane_id,
                                "model": model_label,
                                "resolved_models": runner_out["resolved_models"] or None,
                                "pool": pool_name,
                                "kind": "bench",
                                "changed_files": list(grade.get("changed_files") or ()),
                                "status": runner_out["status"],
                                "error_code": runner_out["error_code"],
                                "seconds": runner_out["seconds"],
                                "tokens_in": runner_out["tokens_in"],
                                "tokens_out": runner_out["tokens_out"],
                                "usd": r_usd,
                                "pool_state_after": pool_state_after,
                                "scope_check": scope_diff.scope_check,
                            },
                            state_dir=state_dir,
                        )
                        append_event(
                            Path(ledger_path),
                            {
                                "schema": "ledger.v1",
                                "time": fin_time,
                                "host": resolved_host_name,
                                "packet_id": task["id"],
                                "attempt_id": attempt_id,
                                "event": "checked",
                                "shape": task["shape"],
                                "mode": task["mode"],
                                "lane": lane_id,
                                "pool": pool_name,
                                "kind": "bench",
                                "status": check_status,
                                "error_code": check_err,
                                "checks": [
                                    {
                                        "name": f"bench:{task['grading']['type']}",
                                        "exit": 0 if grade["passed"] else 1,
                                        "seconds": float(grade.get("check_seconds") or 0.0),
                                        "tail": note[:240] if note else None,
                                    }
                                ],
                                "outcome": ledger_outcome,
                                "outcome_by": "bench_grader",
                                "outcome_note": note[:500] if note else None,
                            },
                            state_dir=state_dir,
                        )

                    trial_records.append(
                        {
                            "trial": t_idx,
                            "attempt_id": attempt_id,
                            "passed": bool(grade["passed"]),
                            "outcome": grade["outcome"],
                            "reason": grade["reason"],
                            "seconds": runner_out["seconds"],
                            "usd": r_usd,
                            "changed_files": list(grade.get("changed_files") or ()),
                        }
                    )

                # Disagreement variance expansion: if initial trials disagree and target < 3, expand to 3.
                if auto_variance and t_idx == initial_target and target_trials < _MAX_VARIANCE_TRIALS:
                    passes_so_far = sum(1 for tr in trial_records if tr["passed"])
                    if 0 < passes_so_far < len(trial_records):
                        target_trials = _MAX_VARIANCE_TRIALS

            passed_count = sum(1 for tr in trial_records if tr["passed"])
            total_count = len(trial_records)
            majority_passed = (passed_count * 2 > total_count) if total_count > 0 else False
            cell_results.append(
                {
                    "task_id": task["id"],
                    "row": task["row"],
                    "shape": task["shape"],
                    "mode": task["mode"],
                    "lane": lane_id,
                    "pool": pool_name,
                    "passed": passed_count,
                    "total_trials": total_count,
                    "majority_passed": majority_passed,
                    "fraction": f"{passed_count}/{total_count}",
                    "paused_code": stopped_code,
                    "paused_reason": stopped_reason,
                    "trials": trial_records,
                }
            )

    total_trials = sum(c["total_trials"] for c in cell_results)
    passed_trials = sum(c["passed"] for c in cell_results)
    passed_cells = sum(1 for c in cell_results if c["majority_passed"])

    return {
        "schema": "bench.run.v1",
        "host": resolved_host_name,
        "row": row,
        "dry_run": dry_run,
        "lanes_requested": requested_lanes,
        "trials_requested": trials,
        "max_calls_per_pool": max_calls_per_pool,
        "max_usd": max_usd,
        "tasks_count": len(tasks),
        "planned": planned,
        "pool_checks": evaluated_pools,
        "paused_lanes": paused_lanes,
        "pool_calls": pool_calls,
        "total_usd": round(run_total_usd, 6),
        "results": cell_results,
        "summary": {
            "total_cells": len(cell_results),
            "passed_cells": passed_cells,
            "total_trials": total_trials,
            "passed_trials": passed_trials,
            "paused_lanes": len(paused_lanes),
        },
    }


def _classify_record_disposition(rec: Mapping[str, Any]) -> str | None:
    """Classify a folded ledger record into pass / one of 5 failure buckets / None (ungraded)."""
    outcome = rec.get("outcome")
    error_code = str(rec.get("error_code") or "").lower()
    status = str(rec.get("status") or "").lower()

    if outcome == "pass":
        return "pass"
    if outcome == "reasoning_failure":
        return "reasoning"
    if outcome == "scope_failure" or error_code == "scope_violation":
        return "scope"
    if outcome == "incomplete" or error_code in ("incomplete", "worker_incomplete") or status in ("incomplete", "worker_incomplete"):
        return "incomplete"
    if outcome == "quota" or error_code in ("quota", "quota_exhausted") or status == "quota":
        return "quota"
    if outcome == "infrastructure_failure" or error_code in ("infrastructure_failure", "timeout", "cli_failed", "model_mismatch") or status in ("infrastructure_failure", "timeout", "cli_failed"):
        return "infrastructure"
    if outcome == "handback":
        return "incomplete"
    return None


def _summarize_bench_records(records: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    failures = {
        "reasoning": 0,
        "scope": 0,
        "incomplete": 0,
        "infrastructure": 0,
        "quota": 0,
    }
    passed = 0
    trials = 0
    secs: list[float] = []
    usd_total = 0.0

    for rec in records:
        disp = _classify_record_disposition(rec)
        if disp == "pass":
            passed += 1
            trials += 1
        elif disp in failures:
            failures[disp] += 1
            trials += 1

        sec = rec.get("seconds")
        if isinstance(sec, (int, float)) and not isinstance(sec, bool) and sec >= 0:
            secs.append(float(sec))
        usd = rec.get("usd")
        if isinstance(usd, (int, float)) and not isinstance(usd, bool) and usd >= 0:
            usd_total += float(usd)

    if trials >= 5:
        evidence = "measured"
    elif trials >= 1:
        evidence = "thin"
    else:
        evidence = "prior"

    return {
        "passed": passed,
        "trials": trials,
        "fraction": f"{passed}/{trials}" if trials > 0 else "0/0",
        "evidence": evidence,
        "median_seconds": round(statistics.median(secs), 3) if secs else None,
        "total_usd": round(usd_total, 6),
        "failures": failures,
    }


def _summarize_real_work_records(records: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    passed = 0
    trials = 0
    secs: list[float] = []
    usd_total = 0.0

    for rec in records:
        disp = _classify_record_disposition(rec)
        if disp == "pass":
            passed += 1
            trials += 1
        elif disp is not None:
            trials += 1

        sec = rec.get("seconds")
        if isinstance(sec, (int, float)) and not isinstance(sec, bool) and sec >= 0:
            secs.append(float(sec))
        usd = rec.get("usd")
        if isinstance(usd, (int, float)) and not isinstance(usd, bool) and usd >= 0:
            usd_total += float(usd)

    calls = len(records)
    return {
        "passed": passed,
        "trials": trials,
        "calls": calls,
        "unreviewed": max(0, calls - trials),
        "fraction": f"{passed}/{trials}" if trials > 0 else "0/0",
        "median_seconds": round(statistics.median(secs), 3) if secs else None,
        "total_usd": round(usd_total, 6),
    }


def _lane_dominates(
    later_metrics: Mapping[str, Any],
    earlier_metrics: Mapping[str, Any],
    *,
    highest_measured_rate: Fraction,
) -> tuple[bool, str | None]:
    rate_later = Fraction(later_metrics["passed"], later_metrics["trials"])
    rate_earlier = Fraction(earlier_metrics["passed"], earlier_metrics["trials"])
    if rate_later > rate_earlier:
        return True, (
            f"higher pass fraction ({later_metrics['fraction']} > {earlier_metrics['fraction']})"
        )
    if rate_later == rate_earlier and rate_later == highest_measured_rate:
        med_later = later_metrics.get("median_seconds")
        med_earlier = earlier_metrics.get("median_seconds")
        usd_later = float(later_metrics.get("total_usd") or 0.0)
        usd_earlier = float(earlier_metrics.get("total_usd") or 0.0)
        if (
            isinstance(med_later, (int, float))
            and isinstance(med_earlier, (int, float))
            and med_later > 0
            and med_earlier >= 2.0 * med_later
            and usd_later <= usd_earlier + 1e-9
        ):
            return True, (
                f"tied pass fraction ({later_metrics['fraction']}) with >=2x faster median time "
                f"({med_later}s vs {med_earlier}s) and <= cost (${usd_later:.4f} vs ${usd_earlier:.4f})"
            )
    return False, None


def _compute_route_diff_proposals(
    registry: Mapping[str, Any],
    cell_lookup: Mapping[tuple[int, str], Mapping[str, Any]],
) -> list[dict[str, Any]]:
    proposals: list[dict[str, Any]] = []
    lanes_cfg = registry.get("lanes", {})

    for route_entry in sorted(registry.get("routes", ()), key=lambda r: int(r["shape"])):
        shape = int(route_entry["shape"])
        current_order = [normalize_route_entry(e)[0] for e in route_entry.get("lanes", ())]
        measured_indices: list[int] = []
        for idx, lane_id in enumerate(current_order):
            spec = lanes_cfg.get(lane_id, {})
            if is_pseudo_lane(spec):
                continue
            cell = cell_lookup.get((shape, lane_id))
            if cell and cell.get("evidence") == "measured":
                measured_indices.append(idx)

        if len(measured_indices) < 2:
            continue

        measured_lanes = [current_order[i] for i in measured_indices]
        highest_rate = max(
            Fraction(cell_lookup[(shape, lid)]["passed"], cell_lookup[(shape, lid)]["trials"])
            for lid in measured_lanes
        )

        # Bubble-reorder measured lanes only when a later lane strictly dominates an earlier lane.
        ordered_measured = list(measured_lanes)
        reasons: list[str] = []
        changed = True
        while changed:
            changed = False
            for pos in range(len(ordered_measured) - 1):
                left_id = ordered_measured[pos]
                right_id = ordered_measured[pos + 1]
                dom, reason = _lane_dominates(
                    cell_lookup[(shape, right_id)],
                    cell_lookup[(shape, left_id)],
                    highest_measured_rate=highest_rate,
                )
                if dom:
                    ordered_measured[pos], ordered_measured[pos + 1] = right_id, left_id
                    if reason:
                        reasons.append(f"{right_id} over {left_id}: {reason}")
                    changed = True

        if ordered_measured == measured_lanes:
            continue

        proposed_order = list(current_order)
        for slot_idx, lane_id in zip(measured_indices, ordered_measured):
            proposed_order[slot_idx] = lane_id

        proposals.append(
            {
                "shape": shape,
                "name": str(route_entry.get("name") or f"shape {shape}"),
                "current_order": current_order,
                "proposed_order": proposed_order,
                "reason": "; ".join(dict.fromkeys(reasons)),
            }
        )
    return proposals


def build_model_usage_chart(
    ledger_events: Sequence[Mapping[str, Any]],
    registry: Mapping[str, Any] | None = None,
    *,
    include_real_work: bool = True,
) -> dict[str, Any]:
    """Fold ledger events into a per-(shape, lane) benchmark + real-work chart and route diff proposals."""
    eff_registry = dict(registry) if registry is not None else load_lanes(DEFAULT_LANES_PATH)
    folded = fold_events(ledger_events, key_by_host=False)

    bench_groups: dict[tuple[int, str], list[dict[str, Any]]] = collections.defaultdict(list)
    real_groups: dict[tuple[int, str], list[dict[str, Any]]] = collections.defaultdict(list)
    seen_pairs: set[tuple[int, str]] = set()

    for rec in folded:
        shape = rec.get("shape")
        lane = rec.get("lane")
        if not isinstance(shape, int) or isinstance(shape, bool):
            continue
        if not isinstance(lane, str) or not lane.strip():
            continue
        key = (shape, lane)
        kind = rec.get("kind")
        if kind == "bench":
            bench_groups[key].append(rec)
            seen_pairs.add(key)
        elif kind in ("work", None):
            real_groups[key].append(rec)
            seen_pairs.add(key)

    lanes_cfg = eff_registry.get("lanes", {})
    route_order_index: dict[tuple[int, str], int] = {}
    shape_names: dict[int, str] = {}
    configured_pairs: set[tuple[int, str]] = set()

    for route_entry in eff_registry.get("routes", ()):
        s = int(route_entry["shape"])
        shape_names[s] = str(route_entry.get("name") or f"shape {s}")
        for idx, entry in enumerate(route_entry.get("lanes", ())):
            lane_id, _gate = normalize_route_entry(entry)
            spec = lanes_cfg.get(lane_id, {})
            if is_pseudo_lane(spec):
                continue
            route_order_index[(s, lane_id)] = idx
            if s in BENCH_ROWS:
                configured_pairs.add((s, lane_id))

    all_pairs = sorted(
        seen_pairs | configured_pairs,
        key=lambda pair: (
            pair[0],
            route_order_index.get(pair, 9999),
            pair[1],
        ),
    )

    rows: list[dict[str, Any]] = []
    cell_lookup: dict[tuple[int, str], dict[str, Any]] = {}
    for shape, lane_id in all_pairs:
        bench_metrics = _summarize_bench_records(bench_groups.get((shape, lane_id), ()))
        row_item: dict[str, Any] = {
            "shape": shape,
            "shape_name": shape_names.get(shape, f"shape {shape}"),
            "lane": lane_id,
            **bench_metrics,
        }
        if include_real_work:
            row_item["real_work"] = _summarize_real_work_records(real_groups.get((shape, lane_id), ()))
        rows.append(row_item)
        cell_lookup[(shape, lane_id)] = row_item

    proposals = _compute_route_diff_proposals(eff_registry, cell_lookup)
    return {
        "schema": "bench.chart.v1",
        "include_real_work": include_real_work,
        "rows": rows,
        "route_diff_proposals": proposals,
    }


def render_model_usage_chart_markdown(chart: Mapping[str, Any]) -> str:
    """Render the 'Which model for what' usage chart and route diff proposals as Markdown."""
    from .render import render_model_usage_chart_markdown as _render_md

    return _render_md(chart)
