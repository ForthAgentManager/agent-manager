"""Planner workflow: spec generation, decomposition, validation, repair retry, assignment table, and plan execution (P7 + X4)."""

from __future__ import annotations

from collections import deque
from dataclasses import asdict, dataclass
import datetime as dt
import inspect
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from typing import Any, Callable, Collection, Mapping, Sequence

from . import (
    DEFAULT_HOSTS_DIR,
    DEFAULT_HUB_CONFIG_PATH,
    DEFAULT_LANES_PATH,
    HUB_ROOT,
)
from .adapters.hub import _extract_tokens, run_hub_adapter
from .adapters.ollama_chat import run_ollama_chat_adapter
from .adapters.openai_compat import run_openai_compat_adapter
from .engine import check_recursion_guard, submit_packet
from .ledger import append_event
from .pools import (
    evaluate_all_pools,
    format_utc_iso,
    load_pools,
    load_runtime_context,
    utc_now,
)
from .projects import load_projects_registry
from .prompts import PROMPTS_DIR
from .roles import resolve_role
from .route import (
    DEFAULT_CHECKS_DIR,
    DEFAULT_HUB_JOBS_DIR,
    _scopes_overlap,
    inspect_git_workspace,
    load_workspace_checks,
    route,
)
from .schema import load_schema, validate_against_schema
from .state import apply_lane_pauses, atomic_write_json, atomic_write_text

PlannerCallFn = Callable[[Mapping[str, Any], str, str], Any]

_SKIP_WALK_DIRS = frozenset(
    {
        ".git",
        "__pycache__",
        "node_modules",
        ".worker-hub",
        ".dispatch",
        ".venv",
        "venv",
        ".mypy_cache",
        ".pytest_cache",
    }
)


class PlannerCapExceededError(RuntimeError):
    """Raised when planner primary, replan, or repair call limits are exceeded."""

    def __init__(self, message: str, *, code: str = "planner_call_cap_exceeded") -> None:
        self.code = code
        super().__init__(message)


@dataclass
class PlannerBudget:
    """Tracks planner thinking-model calls per planning session (Spec §5.2, Coordinator §7)."""

    max_primary_calls: int = 2
    max_replans: int = 1
    max_repairs_per_call: int = 1
    primary_calls: int = 0
    replan_calls: int = 0
    repair_calls: int = 0

    @property
    def total_thinking_calls(self) -> int:
        return self.primary_calls + self.replan_calls

    def consume_primary(self, *, is_replan: bool = False) -> None:
        if is_replan:
            if self.replan_calls >= self.max_replans:
                raise PlannerCapExceededError(
                    f"planner_call_cap_exceeded: replan calls {self.replan_calls} >= max {self.max_replans}"
                )
            self.replan_calls += 1
            return
        if self.primary_calls >= self.max_primary_calls:
            raise PlannerCapExceededError(
                f"planner_call_cap_exceeded: primary planner calls {self.primary_calls} >= max {self.max_primary_calls}"
            )
        self.primary_calls += 1

    def consume_repair(self, repairs_for_this_call: int) -> None:
        if repairs_for_this_call >= self.max_repairs_per_call:
            raise PlannerCapExceededError(
                f"planner_call_cap_exceeded: repair retries {repairs_for_this_call} >= max {self.max_repairs_per_call}"
            )
        self.repair_calls += 1

    def to_dict(self) -> dict[str, int]:
        return asdict(self)


def _shapes_summary(registry: Mapping[str, Any]) -> str:
    routes = sorted(
        (r for r in registry.get("routes", ()) if isinstance(r, Mapping) and isinstance(r.get("shape"), int)),
        key=lambda r: int(r["shape"]),
    )
    if not routes:
        return "(no routes defined)"
    lines = []
    for r in routes:
        notes = f" — {r['notes']}" if r.get("notes") else ""
        lines.append(f"- Shape {r['shape']}: {r.get('name', '')}{notes}")
    return "\n".join(lines)


def build_project_outline(
    workspace: str | Path | None = None,
    *,
    project_name: str | None = None,
    state_dir: Path | None = None,
    max_files: int = 60,
    checks_dir: Path = DEFAULT_CHECKS_DIR,
) -> dict[str, Any]:
    """Resolve workspace root and collect a bounded file outline + declared named checks."""
    resolved_ws: Path | None = Path(workspace).resolve() if workspace else None
    resolved_name = project_name
    explicit_checks_file: Path | None = None

    if state_dir is not None and (project_name or resolved_ws is not None):
        reg = load_projects_registry(state_dir)
        for proj in reg.get("projects", ()):
            p_name = str(proj.get("name") or "")
            p_path = Path(str(proj.get("path") or "")).resolve()
            match_by_name = project_name is not None and p_name.lower() == project_name.strip().lower()
            match_by_path = resolved_ws is not None and os.path.normcase(str(p_path)) == os.path.normcase(str(resolved_ws))
            if match_by_name or match_by_path:
                resolved_ws = p_path
                resolved_name = p_name
                if isinstance(proj.get("checks_file"), str) and proj["checks_file"].strip():
                    explicit_checks_file = Path(proj["checks_file"])
                break

    if resolved_ws is None:
        if project_name:
            raise ValueError(f"Unknown project {project_name!r} and no workspace path provided")
        resolved_ws = Path.cwd().resolve()

    if not resolved_name:
        resolved_name = resolved_ws.name or str(resolved_ws)

    files: list[str] = []
    truncated = False
    if resolved_ws.is_dir():
        for root_dir, dirnames, filenames in os.walk(resolved_ws):
            dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_WALK_DIRS and not d.startswith(".git"))
            rel_root = Path(root_dir).relative_to(resolved_ws)
            for fname in sorted(filenames):
                rel_path = (rel_root / fname).as_posix() if str(rel_root) != "." else fname
                files.append(rel_path)
                if len(files) >= max_files:
                    truncated = True
                    break
            if truncated:
                break

    checks = load_workspace_checks(resolved_ws, checks_dir=checks_dir)
    if not checks and explicit_checks_file is not None and explicit_checks_file.is_file():
        try:
            loaded = json.loads(explicit_checks_file.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                checks = loaded
        except (OSError, ValueError):
            checks = {}

    return {
        "project_name": resolved_name,
        "workspace": str(resolved_ws),
        "files": files,
        "truncated": truncated,
        "known_checks": sorted(checks.keys()),
        "checks": checks,
    }


def extract_json_object(raw_text: str) -> dict[str, Any]:
    """Extract a single JSON object from raw text or fenced markdown code blocks."""
    text = (raw_text or "").strip()
    if not text:
        raise ValueError("Planner returned empty output")

    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except ValueError:
        pass

    fence_matches = re.findall(r"```(?:json)?\s*(.*?)```", text, flags=re.IGNORECASE | re.DOTALL)
    for block in fence_matches:
        candidate = block.strip()
        try:
            parsed = json.loads(candidate)
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            pass

    decoder = json.JSONDecoder()
    for idx, ch in enumerate(text):
        if ch == "{":
            try:
                parsed, _end = decoder.raw_decode(text[idx:])
                if isinstance(parsed, dict):
                    return parsed
            except ValueError:
                continue

    raise ValueError("Planner output did not contain a valid JSON object")


def _resolve_cli_exe(provider: str, hub_config: Mapping[str, Any] | None) -> list[str]:
    if str(HUB_ROOT) not in sys.path:
        sys.path.insert(0, str(HUB_ROOT))
    import worker_hub

    cfg = dict(hub_config) if hub_config is not None else worker_hub.config()
    try:
        return list(worker_hub.executable(provider, cfg))
    except FileNotFoundError:
        found = shutil.which(f"{provider}.exe") or shutil.which(provider)
        if found:
            return [found]
        raise


def _codex_failure_text(stdout_text: str, stderr_text: str, limit: int = 1500) -> str:
    """The reason a codex exec call failed: its JSON error events, else the end of stderr.

    Codex reports the real failure as {"type": "error"} / turn.failed events on stdout;
    stderr usually starts with unrelated plugin/MCP connection noise.
    """
    reasons = []
    for line in stdout_text.splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        if ev.get("type") == "error" and ev.get("message"):
            reasons.append(str(ev["message"]))
        elif ev.get("type") == "turn.failed":
            err = ev.get("error")
            reasons.append(str(err.get("message") if isinstance(err, dict) else err))
    if reasons:
        return " | ".join(reasons)[-limit:]
    lines = [ln for ln in stderr_text.splitlines() if "rmcp::" not in ln]
    return ("\n".join(lines).strip() or stderr_text.strip() or stdout_text.strip())[-limit:]


# Reasoning effort for a Codex (Sol) planner call; the user's config.toml is ignored.
PLANNER_CODEX_EFFORT = "high"


def _parse_claude_cli_stdout(stdout_text: str) -> str:
    stripped = stdout_text.strip()
    if not stripped:
        return ""
    try:
        obj = json.loads(stripped)
        if isinstance(obj, dict) and isinstance(obj.get("result"), str):
            return obj["result"]
    except ValueError:
        pass
    for line in reversed(stripped.splitlines()):
        s = line.strip()
        if not s.startswith("{"):
            continue
        try:
            obj = json.loads(s)
        except ValueError:
            continue
        if isinstance(obj, dict) and isinstance(obj.get("result"), str):
            return obj["result"]
    return stripped


def _parse_codex_cli_stdout(stdout_text: str) -> str:
    text = ""
    for line in stdout_text.splitlines():
        s = line.strip()
        if not s.startswith("{"):
            continue
        try:
            ev = json.loads(s)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        item = ev.get("item") if isinstance(ev.get("item"), dict) else None
        if ev.get("type") == "item.completed" and item and item.get("type") == "agent_message":
            if isinstance(item.get("text"), str):
                text = item["text"]
        elif isinstance(ev.get("result"), str):
            text = ev["result"]
        elif isinstance(ev.get("response"), str):
            text = ev["response"]
    return text or stdout_text.strip()


def _invoke_real_planner(
    role_decision: Mapping[str, Any],
    prompt_text: str,
    *,
    workspace: str | None,
    registry: Mapping[str, Any] | None,
    hub_config: Mapping[str, Any] | None,
    keys_dir: Path | str | None,
    timeout_s: float,
) -> tuple[str, str, str | None, float | None, int | None, int | None]:
    lane = str(role_decision.get("lane") or "")
    family = str(role_decision.get("family") or "")
    kind = str(role_decision.get("kind") or "")
    model = str(role_decision.get("model") or "")

    if lane == "planner.opus" or (kind == "cli_planner" and family == "anthropic"):
        exe = _resolve_cli_exe("claude", hub_config)
        cmd = [
            *exe,
            "-p",
            "--model",
            model or "opus",
            "--output-format",
            "json",
            "--tools",
            "",
            "--strict-mcp-config",
            "--no-session-persistence",
        ]
        proc = subprocess.run(
            cmd,
            input=prompt_text,
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            timeout=timeout_s,
            cwd=workspace or str(HUB_ROOT),
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"claude planner failed (exit {proc.returncode}): {proc.stderr.strip() or proc.stdout.strip()}")
        tokens_in, tokens_out = _extract_tokens("claude", proc.stdout)
        return _parse_claude_cli_stdout(proc.stdout), "completed", None, None, tokens_in, tokens_out

    if lane == "planner.sol" or (kind == "cli_planner" and family == "openai"):
        exe = _resolve_cli_exe("codex", hub_config)
        cmd = [
            *exe,
            "exec",
            "--model",
            model or "gpt-6.1-sol",
            "--ignore-user-config",
            "--skip-git-repo-check",
            # A planner reads the project but never edits it.
            "--sandbox",
            "read-only",
            "--disable",
            "apps",
            "--config",
            f"model_reasoning_effort={PLANNER_CODEX_EFFORT}",
            "--json",
            "-",
        ]
        proc = subprocess.run(
            cmd,
            input=prompt_text,
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            timeout=timeout_s,
            cwd=workspace or str(HUB_ROOT),
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"codex planner failed (exit {proc.returncode}): {_codex_failure_text(proc.stdout, proc.stderr)}")
        tokens_in, tokens_out = _extract_tokens("codex", proc.stdout)
        return _parse_codex_cli_stdout(proc.stdout), "completed", None, None, tokens_in, tokens_out

    lanes_cfg = (registry or {}).get("lanes", {})
    lane_spec = dict(lanes_cfg.get(lane, {})) if isinstance(lanes_cfg, Mapping) and lane in lanes_cfg else {}
    launcher = str(lane_spec.get("launcher") or kind or "")
    top_meta = (registry or {}).get("provider_meta")
    lane_meta = top_meta.get(lane) if isinstance(top_meta, Mapping) else None
    dummy_pkt = {
        "id": f"planner-{uuid.uuid4().hex[:8]}",
        "mode": "plan",
        "workspace": workspace or str(HUB_ROOT),
    }

    if launcher == "ollama_chat":
        res = run_ollama_chat_adapter(
            dummy_pkt,
            lane_id=lane,
            lane_spec=lane_spec,
            prompt_text=prompt_text,
            timeout_s=timeout_s,
            provider_meta=lane_meta if isinstance(lane_meta, Mapping) else None,
        )
        if res.status != "completed":
            raise RuntimeError(f"ollama_chat planner {lane!r} failed: {res.stderr or res.error_code}")
        return res.last_message or "", "completed", None, res.usd, res.tokens_in, res.tokens_out

    if launcher == "openai_compat":
        res = run_openai_compat_adapter(
            dummy_pkt,
            lane_id=lane,
            lane_spec=lane_spec,
            prompt_text=prompt_text,
            timeout_s=timeout_s,
            keys_dir=keys_dir,
            provider_meta=lane_meta if isinstance(lane_meta, Mapping) else None,
        )
        if res.status != "completed":
            raise RuntimeError(f"openai_compat planner {lane!r} failed: {res.stderr or res.error_code}")
        return res.last_message or "", "completed", None, res.usd, res.tokens_in, res.tokens_out

    if launcher == "hub":
        with tempfile.TemporaryDirectory() as tmp:
            prompt_file = Path(tmp) / "planner_prompt.txt"
            prompt_file.write_text(prompt_text, encoding="utf-8")
            res = run_hub_adapter(
                dummy_pkt,
                attempt_id=f"{dummy_pkt['id']}.1",
                lane_id=lane,
                lane_spec=lane_spec,
                prompt_path=prompt_file,
                effective_workspace=workspace or str(HUB_ROOT),
                timeout_s=timeout_s,
                hub_config=hub_config,
            )
            if res.status != "completed":
                raise RuntimeError(f"hub planner {lane!r} failed: {res.stderr or res.error_code}")
            return res.last_message or "", "completed", None, res.usd, res.tokens_in, res.tokens_out

    raise RuntimeError(f"Unsupported planner lane {lane!r} (launcher={launcher!r})")


def invoke_planner(
    role_decision: Mapping[str, Any],
    prompt_text: str,
    *,
    stage: str,
    call_fn: PlannerCallFn | None = None,
    ledger_path: Path | None = None,
    state_dir: Path | None = None,
    host_name: str = "unknown",
    job_id: str | None = None,
    workspace: str | None = None,
    registry: Mapping[str, Any] | None = None,
    hub_config: Mapping[str, Any] | None = None,
    keys_dir: Path | str | None = None,
    timeout_s: float = 300.0,
    now_fn: Callable[[], dt.datetime] = utc_now,
) -> tuple[str, dict[str, Any] | None]:
    """Invoke the resolved planner (or mock call_fn) and append a kind='planner' ledger event."""
    if role_decision.get("no_thinking_model_available") or not role_decision.get("lane"):
        raise ValueError("Cannot invoke planner without an available role decision")

    mode_for_ledger = "classify" if stage in ("spec", "classify") else "decompose"
    pkt_id = job_id or f"plan-{uuid.uuid4().hex[:8]}"
    attempt_id = f"{pkt_id}.{uuid.uuid4().hex[:6]}"
    started = time.monotonic()

    status = "completed"
    error_code: str | None = None
    cost_usd: float | None = None
    tokens_in: int | None = None
    tokens_out: int | None = None
    response_text = ""

    try:
        if call_fn is not None:
            raw_out = call_fn(role_decision, prompt_text, stage)
            response_text = json.dumps(raw_out) if isinstance(raw_out, (dict, list)) else str(raw_out)
        else:
            response_text, status, error_code, cost_usd, tokens_in, tokens_out = _invoke_real_planner(
                role_decision,
                prompt_text,
                workspace=workspace,
                registry=registry,
                hub_config=hub_config,
                keys_dir=keys_dir,
                timeout_s=timeout_s,
            )
    except Exception as exc:
        status = "infrastructure_failure"
        error_code = type(exc).__name__
        elapsed = round(max(0.0, time.monotonic() - started), 3)
        if ledger_path is not None:
            append_event(
                ledger_path,
                {
                    "time": format_utc_iso(now_fn()),
                    "host": host_name,
                    "packet_id": pkt_id,
                    "attempt_id": attempt_id,
                    "event": "finished",
                    "mode": mode_for_ledger,
                    "lane": str(role_decision.get("lane")),
                    "model": str(role_decision.get("model")) if role_decision.get("model") else None,
                    "pool": str(role_decision.get("pool")) if role_decision.get("pool") else None,
                    "kind": "planner",
                    "workspace": workspace,
                    "status": status,
                    "error_code": error_code,
                    "seconds": elapsed,
                    "tokens_in": tokens_in,
                    "tokens_out": tokens_out,
                    "usd": cost_usd,
                    "outcome": "unverified",
                },
                state_dir=state_dir,
            )
        raise

    elapsed = round(max(0.0, time.monotonic() - started), 3)
    ledger_event: dict[str, Any] | None = None
    if ledger_path is not None:
        ledger_event = append_event(
            ledger_path,
            {
                "time": format_utc_iso(now_fn()),
                "host": host_name,
                "packet_id": pkt_id,
                "attempt_id": attempt_id,
                "event": "finished",
                "mode": mode_for_ledger,
                "lane": str(role_decision.get("lane")),
                "model": str(role_decision.get("model")) if role_decision.get("model") else None,
                "pool": str(role_decision.get("pool")) if role_decision.get("pool") else None,
                "kind": "planner",
                "workspace": workspace,
                "status": status,
                "error_code": error_code,
                "seconds": elapsed,
                "tokens_in": tokens_in,
                "tokens_out": tokens_out,
                "usd": cost_usd,
                "outcome": "unverified",
            },
            state_dir=state_dir,
        )
    return response_text, ledger_event


def _validate_spec_v1(raw: Mapping[str, Any], known_checks: Collection[str] | None = None) -> tuple[dict[str, Any] | None, list[str]]:
    errors: list[str] = []
    goal = raw.get("goal")
    if not isinstance(goal, str) or not goal.strip():
        errors.append("spec.goal must be a non-empty string")

    normalized: dict[str, Any] = {
        "schema": "spec.v1",
        "goal": goal.strip() if isinstance(goal, str) else "",
    }
    for list_field in ("in_scope", "out_of_scope", "checks", "open_questions"):
        val = raw.get(list_field)
        if val is None:
            normalized[list_field] = []
        elif not isinstance(val, list) or not all(isinstance(x, str) for x in val):
            errors.append(f"spec.{list_field} must be a list of strings")
            normalized[list_field] = []
        else:
            normalized[list_field] = [x.strip() for x in val if x.strip()]

    if known_checks is not None:
        avail = set(known_checks)
        for chk in normalized["checks"]:
            if chk not in avail:
                errors.append(f"unknown_check in spec.checks: {chk!r}")

    return (None, errors) if errors else (normalized, [])


def generate_spec(
    prompt: str,
    *,
    registry: Mapping[str, Any],
    pools_state: Mapping[str, Any],
    host_id: str | Mapping[str, Any],
    workspace: str | Path | None = None,
    project_name: str | None = None,
    state_dir: Path | None = None,
    ledger_path: Path | None = None,
    ledger_events: Sequence[Mapping[str, Any]] = (),
    checks_dir: Path = DEFAULT_CHECKS_DIR,
    prompts_dir: Path = PROMPTS_DIR,
    call_fn: PlannerCallFn | None = None,
    budget: PlannerBudget | None = None,
    job_id: str | None = None,
    hub_config: Mapping[str, Any] | None = None,
    keys_dir: Path | str | None = None,
    now_fn: Callable[[], dt.datetime] = utc_now,
) -> dict[str, Any]:
    """Stage 1: Resolve `spec` role and produce a validated spec.v1 dict (0 worker launches)."""
    ref_now = now_fn().astimezone(dt.timezone.utc)
    role_decision = resolve_role(
        "spec",
        registry,
        pools_state,
        host_id,
        ledger_events=ledger_events,
        now=ref_now,
    )
    if role_decision["no_thinking_model_available"]:
        return {
            "ok": False,
            "no_thinking_model_available": True,
            "offer_write_steps_myself": True,
            "role_decision": role_decision,
        }

    active_budget = budget or PlannerBudget()
    try:
        active_budget.consume_primary(is_replan=False)
    except PlannerCapExceededError as exc:
        return {
            "ok": False,
            "error": exc.code,
            "message": str(exc),
            "budget": active_budget.to_dict(),
            "role_decision": role_decision,
        }

    outline = build_project_outline(
        workspace,
        project_name=project_name,
        state_dir=state_dir,
        checks_dir=checks_dir,
    )
    known_checks = outline["known_checks"]
    template = (prompts_dir / "planner_spec.txt").read_text(encoding="utf-8")
    rendered = template.format(
        project_name=outline["project_name"],
        workspace=outline["workspace"],
        file_outline="\n".join(f"- {f}" for f in outline["files"]) or "(empty)",
        known_checks=", ".join(known_checks) or "(none declared)",
        prompt=prompt.strip(),
    )

    host_name = str(host_id.get("name") if isinstance(host_id, Mapping) else host_id)
    events_written: list[dict[str, Any]] = []
    attempts = 1
    raw_reply, ev = invoke_planner(
        role_decision,
        rendered,
        stage="spec",
        call_fn=call_fn,
        ledger_path=ledger_path,
        state_dir=state_dir,
        host_name=host_name,
        job_id=job_id,
        workspace=outline["workspace"],
        registry=registry,
        hub_config=hub_config,
        keys_dir=keys_dir,
        now_fn=now_fn,
    )
    if ev is not None:
        events_written.append(ev)

    spec_obj: dict[str, Any] | None = None
    errs: list[str] = []
    try:
        parsed = extract_json_object(raw_reply)
        spec_obj, errs = _validate_spec_v1(parsed, known_checks=known_checks if known_checks else None)
    except ValueError as exc:
        errs = [str(exc)]

    if spec_obj is None:
        try:
            active_budget.consume_repair(0)
        except PlannerCapExceededError as exc:
            return {
                "ok": False,
                "error": exc.code,
                "message": str(exc),
                "errors": errs,
                "attempts": attempts,
                "role_decision": role_decision,
                "ledger_events": events_written,
            }
        repair_tpl = (prompts_dir / "planner_repair.txt").read_text(encoding="utf-8")
        repair_prompt = repair_tpl.format(
            target_schema="spec.v1",
            known_checks=", ".join(known_checks) or "(none declared)",
            errors="\n".join(f"- {e}" for e in errs),
            previous_output=raw_reply,
        )
        attempts = 2
        repair_reply, rev = invoke_planner(
            role_decision,
            repair_prompt,
            stage="repair",
            call_fn=call_fn,
            ledger_path=ledger_path,
            state_dir=state_dir,
            host_name=host_name,
            job_id=job_id,
            workspace=outline["workspace"],
            registry=registry,
            hub_config=hub_config,
            keys_dir=keys_dir,
            now_fn=now_fn,
        )
        if rev is not None:
            events_written.append(rev)
        try:
            parsed2 = extract_json_object(repair_reply)
            spec_obj, errs = _validate_spec_v1(parsed2, known_checks=known_checks if known_checks else None)
        except ValueError as exc:
            errs = [str(exc)]

    if spec_obj is None:
        return {
            "ok": False,
            "error": "spec_validation_failed_after_repair",
            "errors": errs,
            "attempts": attempts,
            "role_decision": role_decision,
            "warning": role_decision.get("warning"),
            "ledger_events": events_written,
        }

    return {
        "ok": True,
        "spec": spec_obj,
        "outline": outline,
        "attempts": attempts,
        "role_decision": role_decision,
        "warning": role_decision.get("warning"),
        "ledger_event": events_written[-1] if events_written else None,
        "ledger_events": events_written,
    }


def _normalize_plan_checks(plan_data: Mapping[str, Any]) -> dict[str, Any]:
    """Return a copy of plan_data with string check names normalized to {'name': str} dicts."""
    copy_plan = json.loads(json.dumps(dict(plan_data)))
    packets = copy_plan.get("packets")
    if isinstance(packets, list):
        for pkt in packets:
            if not isinstance(pkt, dict):
                continue
            checks = pkt.get("checks")
            if isinstance(checks, list):
                norm_checks: list[Any] = []
                for chk in checks:
                    if isinstance(chk, str):
                        norm_checks.append({"name": chk})
                    else:
                        norm_checks.append(chk)
                pkt["checks"] = norm_checks
    return copy_plan


def _compute_ancestors(packets: Sequence[Mapping[str, Any]]) -> tuple[dict[str, set[str]], list[str]]:
    """Compute transitive dependency ancestors for each step and return (ancestors, cycle_nodes)."""
    by_id = {str(p["id"]): list(p.get("depends_on") or ()) for p in packets}
    indegree: dict[str, int] = {sid: 0 for sid in by_id}
    children: dict[str, list[str]] = {sid: [] for sid in by_id}

    for sid, deps in by_id.items():
        for dep in deps:
            if dep in by_id and dep != sid:
                children[dep].append(sid)
                indegree[sid] += 1

    queue: deque[str] = deque(sid for sid, deg in indegree.items() if deg == 0)
    topo_order: list[str] = []
    while queue:
        cur = queue.popleft()
        topo_order.append(cur)
        for nxt in children[cur]:
            indegree[nxt] -= 1
            if indegree[nxt] == 0:
                queue.append(nxt)

    cycle_nodes = [sid for sid, deg in indegree.items() if deg > 0]
    ancestors: dict[str, set[str]] = {sid: set() for sid in by_id}
    for sid in topo_order:
        for dep in by_id[sid]:
            if dep in ancestors and dep != sid:
                ancestors[sid].add(dep)
                ancestors[sid].update(ancestors[dep])
    return ancestors, cycle_nodes


def validate_plan_v1(
    plan_data: Mapping[str, Any],
    *,
    known_checks: Collection[str] | Mapping[str, Any] | None = None,
) -> list[str]:
    """Validate a plan.v1 dict against schema, DAG acyclicity, known checks, and concurrent write scopes."""
    if not isinstance(plan_data, Mapping):
        return ["$: plan must be a JSON object"]

    normalized = _normalize_plan_checks(plan_data)
    schema = load_schema("plan.v1.json")
    errors = validate_against_schema(normalized, schema, path="$")
    if errors:
        return errors

    packets: list[dict[str, Any]] = normalized["packets"]
    seen_ids: set[str] = set()
    dup_ids: set[str] = set()
    for pkt in packets:
        sid = pkt["id"]
        if sid in seen_ids:
            dup_ids.add(sid)
            errors.append(f"duplicate_step_id: duplicate step id {sid!r}")
        seen_ids.add(sid)

    for pkt in packets:
        sid = pkt["id"]
        for dep in pkt["depends_on"]:
            if dep == sid:
                errors.append(f"self_dependency: step {sid!r} cannot depend on itself")
            elif dep not in seen_ids:
                errors.append(f"unknown_dependency: step {sid!r} depends on unknown step {dep!r}")

    if known_checks is not None:
        avail = set(known_checks)
        for pkt in packets:
            sid = pkt["id"]
            for chk in pkt["checks"]:
                cname = chk["name"]
                if cname not in avail:
                    errors.append(f"unknown_check: step {sid!r} references unknown check {cname!r}")

    if not dup_ids:
        ancestors, cycle_nodes = _compute_ancestors(packets)
        if cycle_nodes:
            errors.append(f"dependency_cycle: depends_on graph contains a cycle involving {sorted(cycle_nodes)}")
        else:
            n = len(packets)
            for i in range(n):
                pkt_a = packets[i]
                id_a = pkt_a["id"]
                scope_a = pkt_a.get("write_scope") or []
                if not scope_a:
                    continue
                for j in range(i + 1, n):
                    pkt_b = packets[j]
                    id_b = pkt_b["id"]
                    scope_b = pkt_b.get("write_scope") or []
                    if not scope_b:
                        continue
                    if id_a in ancestors[id_b] or id_b in ancestors[id_a]:
                        continue
                    for path_a in scope_a:
                        for path_b in scope_b:
                            if _scopes_overlap(path_a, path_b):
                                errors.append(
                                    f"overlapping_concurrent_write_scope: steps {id_a!r} and {id_b!r} "
                                    f"overlap on {path_a!r} vs {path_b!r} without a dependency edge"
                                )
                                break

    return errors


def decompose_spec(
    spec: Mapping[str, Any] | None = None,
    *,
    prompt: str = "",
    registry: Mapping[str, Any],
    pools_state: Mapping[str, Any],
    host_id: str | Mapping[str, Any],
    workspace: str | Path | None = None,
    project_name: str | None = None,
    state_dir: Path | None = None,
    ledger_path: Path | None = None,
    ledger_events: Sequence[Mapping[str, Any]] = (),
    known_checks: Collection[str] | Mapping[str, Any] | None = None,
    checks_dir: Path = DEFAULT_CHECKS_DIR,
    prompts_dir: Path = PROMPTS_DIR,
    call_fn: PlannerCallFn | None = None,
    budget: PlannerBudget | None = None,
    is_replan: bool = False,
    job_id: str | None = None,
    hub_config: Mapping[str, Any] | None = None,
    keys_dir: Path | str | None = None,
    now_fn: Callable[[], dt.datetime] = utc_now,
) -> dict[str, Any]:
    """Stage 2: Resolve `planner` role, decompose spec into plan.v1, validate, and retry once on failure."""
    ref_now = now_fn().astimezone(dt.timezone.utc)
    role_decision = resolve_role(
        "planner",
        registry,
        pools_state,
        host_id,
        ledger_events=ledger_events,
        now=ref_now,
    )
    if role_decision["no_thinking_model_available"]:
        return {
            "ok": False,
            "no_thinking_model_available": True,
            "offer_write_steps_myself": True,
            "role_decision": role_decision,
        }

    active_budget = budget or PlannerBudget()
    try:
        active_budget.consume_primary(is_replan=is_replan)
    except PlannerCapExceededError as exc:
        return {
            "ok": False,
            "error": exc.code,
            "message": str(exc),
            "budget": active_budget.to_dict(),
            "role_decision": role_decision,
        }

    outline = build_project_outline(
        workspace,
        project_name=project_name,
        state_dir=state_dir,
        checks_dir=checks_dir,
    )
    effective_known_checks: Collection[str] | None = (
        list(known_checks) if known_checks is not None else outline["known_checks"]
    )
    checks_label = ", ".join(sorted(effective_known_checks)) if effective_known_checks else "(none declared)"

    decompose_tpl = (prompts_dir / "planner_decompose.txt").read_text(encoding="utf-8")
    rendered = decompose_tpl.format(
        project_name=outline["project_name"],
        workspace=outline["workspace"],
        file_outline="\n".join(f"- {f}" for f in outline["files"]) or "(empty)",
        known_checks=checks_label,
        shapes_summary=_shapes_summary(registry),
        spec_json=json.dumps(dict(spec), indent=2) if spec is not None else "{}",
        prompt=(prompt or (spec.get("goal") if isinstance(spec, Mapping) else "") or "").strip(),
    )

    host_name = str(host_id.get("name") if isinstance(host_id, Mapping) else host_id)
    events_written: list[dict[str, Any]] = []
    raw_reply, ev = invoke_planner(
        role_decision,
        rendered,
        stage="decompose",
        call_fn=call_fn,
        ledger_path=ledger_path,
        state_dir=state_dir,
        host_name=host_name,
        job_id=job_id,
        workspace=outline["workspace"],
        registry=registry,
        hub_config=hub_config,
        keys_dir=keys_dir,
        now_fn=now_fn,
    )
    if ev is not None:
        events_written.append(ev)

    def _try_parse_and_validate(text: str) -> tuple[dict[str, Any] | None, list[str]]:
        try:
            parsed = extract_json_object(text)
        except ValueError as exc:
            return None, [str(exc)]
        norm = _normalize_plan_checks(parsed)
        norm.setdefault("schema", "plan.v1")
        errs = validate_plan_v1(norm, known_checks=effective_known_checks)
        return (norm, []) if not errs else (None, errs)

    plan_obj, errors = _try_parse_and_validate(raw_reply)
    if plan_obj is not None:
        return {
            "ok": True,
            "plan": plan_obj,
            "outline": outline,
            "attempts": 1,
            "repaired": False,
            "role_decision": role_decision,
            "warning": role_decision.get("warning"),
            "ledger_events": events_written,
        }

    # Exactly 1 repair retry allowed per call (not counted against primary call cap).
    try:
        active_budget.consume_repair(0)
    except PlannerCapExceededError as exc:
        return {
            "ok": False,
            "error": exc.code,
            "message": str(exc),
            "errors": errors,
            "attempts": 1,
            "role_decision": role_decision,
            "ledger_events": events_written,
        }

    repair_tpl = (prompts_dir / "planner_repair.txt").read_text(encoding="utf-8")
    repair_prompt = repair_tpl.format(
        target_schema="plan.v1",
        known_checks=checks_label,
        errors="\n".join(f"- {e}" for e in errors),
        previous_output=raw_reply,
    )
    repair_reply, rev = invoke_planner(
        role_decision,
        repair_prompt,
        stage="repair",
        call_fn=call_fn,
        ledger_path=ledger_path,
        state_dir=state_dir,
        host_name=host_name,
        job_id=job_id,
        workspace=outline["workspace"],
        registry=registry,
        hub_config=hub_config,
        keys_dir=keys_dir,
        now_fn=now_fn,
    )
    if rev is not None:
        events_written.append(rev)

    repaired_plan, repair_errors = _try_parse_and_validate(repair_reply)
    if repaired_plan is not None:
        return {
            "ok": True,
            "plan": repaired_plan,
            "outline": outline,
            "attempts": 2,
            "repaired": True,
            "role_decision": role_decision,
            "warning": role_decision.get("warning"),
            "ledger_events": events_written,
        }

    return {
        "ok": False,
        "error": "plan_validation_failed_after_repair",
        "errors": repair_errors,
        "attempts": 2,
        "role_decision": role_decision,
        "warning": role_decision.get("warning"),
        "ledger_events": events_written,
    }


def classify_packet(
    packet: Mapping[str, Any],
    brief_text: str,
    *,
    registry: Mapping[str, Any],
    pools_state: Mapping[str, Any],
    host_id: str | Mapping[str, Any],
    state_dir: Path | None = None,
    ledger_path: Path | None = None,
    ledger_events: Sequence[Mapping[str, Any]] = (),
    prompts_dir: Path = PROMPTS_DIR,
    call_fn: PlannerCallFn | None = None,
    budget: PlannerBudget | None = None,
    hub_config: Mapping[str, Any] | None = None,
    keys_dir: Path | str | None = None,
    now_fn: Callable[[], dt.datetime] = utc_now,
) -> dict[str, Any]:
    """Classify a packet without a shape into a skills-table shape (1..22)."""
    ref_now = now_fn().astimezone(dt.timezone.utc)
    role_decision = resolve_role(
        "planner",
        registry,
        pools_state,
        host_id,
        ledger_events=ledger_events,
        now=ref_now,
    )
    if role_decision["no_thinking_model_available"]:
        return {
            "ok": False,
            "no_thinking_model_available": True,
            "offer_write_steps_myself": True,
            "role_decision": role_decision,
        }

    active_budget = budget or PlannerBudget()
    try:
        active_budget.consume_primary(is_replan=False)
    except PlannerCapExceededError as exc:
        return {
            "ok": False,
            "error": exc.code,
            "message": str(exc),
            "budget": active_budget.to_dict(),
            "role_decision": role_decision,
        }

    tpl = (prompts_dir / "planner_classify.txt").read_text(encoding="utf-8")
    rendered = tpl.format(
        shapes_summary=_shapes_summary(registry),
        title=str(packet.get("title") or packet.get("id") or "untitled"),
        mode=str(packet.get("mode") or "analyze"),
        brief=brief_text[:4096],
    )
    host_name = str(host_id.get("name") if isinstance(host_id, Mapping) else host_id)
    reply, ev = invoke_planner(
        role_decision,
        rendered,
        stage="classify",
        call_fn=call_fn,
        ledger_path=ledger_path,
        state_dir=state_dir,
        host_name=host_name,
        job_id=str(packet.get("id") or f"classify-{uuid.uuid4().hex[:8]}"),
        workspace=str(packet.get("workspace") or "") or None,
        registry=registry,
        hub_config=hub_config,
        keys_dir=keys_dir,
        now_fn=now_fn,
    )
    parsed = extract_json_object(reply)
    shape = parsed.get("shape")
    if isinstance(shape, bool) or not isinstance(shape, int) or not 1 <= shape <= 22:
        raise ValueError(f"Invalid classified shape: {shape!r}")
    return {
        "ok": True,
        "shape": shape,
        "reason": str(parsed.get("reason") or ""),
        "role_decision": role_decision,
        "ledger_event": ev,
    }


def _step_to_packet(
    step: Mapping[str, Any],
    *,
    workspace: str | Path,
    lane_pins: Mapping[str, str] | None = None,
    budget_usd: float = 0.0,
    budget_minutes: float = 40.0,
    brief_file: str | None = None,
    session_id: str = "plan",
) -> dict[str, Any]:
    step_id = str(step["id"])
    raw_checks = step.get("checks") or ()
    checks = [
        {"name": str(c["name"])} if isinstance(c, Mapping) else {"name": str(c)}
        for c in raw_checks
    ]
    pkt: dict[str, Any] = {
        "schema": "packet.v1",
        "id": step_id,
        "shape": step["shape"],
        "mode": step["mode"],
        "title": step["title"],
        "brief_file": brief_file or f"packets/{step_id}/brief.md",
        "workspace": str(workspace),
        "write_scope": list(step.get("write_scope") or ()),
        "read_scope": list(step.get("read_scope") or ()),
        "checks": checks,
        "isolation": step.get("isolation", "none"),
        "budget": {"usd": float(budget_usd), "minutes": float(budget_minutes)},
        "origin": {"kind": "plan", "session": session_id},
    }
    if lane_pins and step_id in lane_pins:
        pkt["route_override"] = [lane_pins[step_id]]
    return pkt


def build_assignment_table(
    plan_data: Mapping[str, Any],
    *,
    workspace: str | Path,
    registry: Mapping[str, Any],
    pools_state: Mapping[str, Any],
    host_cfg: Mapping[str, Any],
    known_checks: Collection[str] | Mapping[str, Any] | None = None,
    is_git_repo: bool | None = None,
    workspace_dirty: bool = False,
    passed_gates: Collection[str] = (),
    selected_steps: Collection[str] | None = None,
    lane_pins: Mapping[str, str] | None = None,
    budget_usd: float = 0.0,
    budget_minutes: float = 40.0,
    now: dt.datetime | None = None,
) -> list[dict[str, Any]]:
    """Stage 3: Dry-run every plan step through route.route() (0 launches)."""
    selected_set = set(selected_steps) if selected_steps is not None else None
    lanes_cfg = registry.get("lanes", {})
    rows: list[dict[str, Any]] = []

    for step in plan_data.get("packets", ()):
        step_id = str(step["id"])
        if selected_set is not None and step_id not in selected_set:
            continue
        pkt = _step_to_packet(
            step,
            workspace=workspace,
            lane_pins=lane_pins,
            budget_usd=budget_usd,
            budget_minutes=budget_minutes,
        )
        decision = route(
            pkt,
            registry,
            pools_state,
            running_jobs=[],
            host=host_cfg,
            history=(),
            known_checks=known_checks,
            workspace_dirty=workspace_dirty,
            is_git_repo=is_git_repo,
            passed_gates=passed_gates,
            now=now,
        )
        lane_spec = lanes_cfg.get(decision.chosen, {}) if decision.chosen else {}
        yours = (
            step["shape"] in (20, 21, 22)
            or decision.chosen == "coordinator"
            or decision.action != "launch"
        )
        reason = "; ".join(decision.reasons) if decision.reasons else (None if decision.action == "launch" else decision.action)
        rows.append(
            {
                "id": step_id,
                "title": step["title"],
                "shape": step["shape"],
                "mode": step["mode"],
                "depends_on": list(step.get("depends_on") or ()),
                "write_scope": list(step.get("write_scope") or ()),
                "checks": [c["name"] for c in pkt["checks"]],
                "action": decision.action,
                "chosen": decision.chosen,
                "pool": lane_spec.get("pool") if decision.chosen else None,
                "considered": [c.to_dict() for c in decision.considered],
                "estimated_timeout_s": lane_spec.get("timeout_s") if decision.chosen else None,
                "yours_to_do": yours,
                "reason": reason,
                "overridden": decision.overridden,
            }
        )
    return rows


def run_plan_workflow(
    prompt: str = "",
    *,
    project_name: str | None = None,
    workspace: str | Path | None = None,
    spec: Mapping[str, Any] | None = None,
    spec_only: bool = False,
    out_path: Path | None = None,
    lanes_path: Path = DEFAULT_LANES_PATH,
    hub_config_path: Path = DEFAULT_HUB_CONFIG_PATH,
    hosts_dir: Path = DEFAULT_HOSTS_DIR,
    host_override: str | None = None,
    state_dir_override: Path | None = None,
    ledger_override: Path | None = None,
    user_lanes_path: Path | None = None,
    checks_dir: Path = DEFAULT_CHECKS_DIR,
    prompts_dir: Path = PROMPTS_DIR,
    passed_gates: Collection[str] = (),
    keys_dir: Path | str | None = None,
    call_fn: PlannerCallFn | None = None,
    budget: PlannerBudget | None = None,
    budget_usd: float = 0.0,
    budget_minutes: float = 40.0,
    now_fn: Callable[[], dt.datetime] = utc_now,
) -> dict[str, Any]:
    """Run Stage 1 (spec) -> Stage 2 (decompose) -> Stage 3 (assignment table) with 0 worker launches."""
    registry, host_cfg, pools_path, ledger_path = load_runtime_context(
        lanes_path=lanes_path,
        hub_config_path=hub_config_path,
        hosts_dir=hosts_dir,
        host_override=host_override,
        state_dir_override=state_dir_override,
        ledger_override=ledger_override,
        user_lanes_path=user_lanes_path,
    )
    state_dir = pools_path.parent
    eff_lanes = apply_lane_pauses(registry, state_dir)
    ref_now = now_fn().astimezone(dt.timezone.utc)
    pools_state = load_pools(pools_path, eff_lanes)
    pools_before = evaluate_all_pools(eff_lanes, pools_state, now=ref_now, ledger_path=ledger_path)

    outline = build_project_outline(
        workspace,
        project_name=project_name,
        state_dir=state_dir,
        checks_dir=checks_dir,
    )
    ws_path = outline["workspace"]
    known_checks = outline["known_checks"]
    active_budget = budget or PlannerBudget()
    job_id = f"plan-{ref_now.strftime('%Y%m%dT%H%M%S')}-{uuid.uuid4().hex[:6]}"
    hub_cfg = json.loads(Path(hub_config_path).read_text(encoding="utf-8")) if Path(hub_config_path).is_file() else {}

    warnings: list[str] = []
    spec_res: dict[str, Any] | None = None
    active_spec: dict[str, Any]
    if spec is not None:
        active_spec = dict(spec)
    else:
        spec_res = generate_spec(
            prompt,
            registry=eff_lanes,
            pools_state=pools_before,
            host_id=host_cfg,
            workspace=ws_path,
            project_name=outline["project_name"],
            state_dir=state_dir,
            ledger_path=ledger_path,
            checks_dir=checks_dir,
            prompts_dir=prompts_dir,
            call_fn=call_fn,
            budget=active_budget,
            job_id=job_id,
            hub_config=hub_cfg,
            keys_dir=keys_dir,
            now_fn=now_fn,
        )
        if not spec_res.get("ok"):
            return {
                **spec_res,
                "stage": "spec",
                "host": host_cfg["name"],
                "workspace": ws_path,
                "pools_before": pools_before,
            }
        active_spec = spec_res["spec"]
        if spec_res.get("warning"):
            warnings.append(str(spec_res["warning"]))

    if spec_only:
        bundle: dict[str, Any] = {
            "ok": True,
            "stage": "spec",
            "host": host_cfg["name"],
            "workspace": ws_path,
            "project_name": outline["project_name"],
            "spec": active_spec,
            "spec_role": spec_res.get("role_decision") if spec_res else None,
            "warnings": warnings,
            "pools_before": pools_before,
            "pools_after": evaluate_all_pools(
                eff_lanes, load_pools(pools_path, eff_lanes), now=now_fn(), ledger_path=ledger_path
            ),
            "budget": active_budget.to_dict(),
        }
        if out_path is not None:
            atomic_write_json(out_path, bundle)
        return bundle

    dec_res = decompose_spec(
        active_spec,
        prompt=prompt,
        registry=eff_lanes,
        pools_state=pools_before,
        host_id=host_cfg,
        workspace=ws_path,
        project_name=outline["project_name"],
        state_dir=state_dir,
        ledger_path=ledger_path,
        known_checks=known_checks,
        checks_dir=checks_dir,
        prompts_dir=prompts_dir,
        call_fn=call_fn,
        budget=active_budget,
        job_id=job_id,
        hub_config=hub_cfg,
        keys_dir=keys_dir,
        now_fn=now_fn,
    )
    if not dec_res.get("ok"):
        return {
            **dec_res,
            "stage": "decompose",
            "host": host_cfg["name"],
            "workspace": ws_path,
            "spec": active_spec,
            "spec_role": spec_res.get("role_decision") if spec_res else None,
            "pools_before": pools_before,
        }

    if dec_res.get("warning"):
        warnings.append(str(dec_res["warning"]))

    plan = dec_res["plan"]
    is_git_repo, workspace_dirty = inspect_git_workspace(ws_path)
    assignments = build_assignment_table(
        plan,
        workspace=ws_path,
        registry=eff_lanes,
        pools_state=pools_before,
        host_cfg=host_cfg,
        known_checks=known_checks,
        is_git_repo=is_git_repo,
        workspace_dirty=workspace_dirty,
        passed_gates=passed_gates,
        budget_usd=budget_usd,
        budget_minutes=budget_minutes,
        now=now_fn(),
    )

    pools_after = evaluate_all_pools(
        eff_lanes, load_pools(pools_path, eff_lanes), now=now_fn(), ledger_path=ledger_path
    )
    bundle = {
        "ok": True,
        "schema": "plan.v1",
        "summary": plan.get("summary", ""),
        "packets": plan["packets"],
        "stage": "assigned",
        "host": host_cfg["name"],
        "workspace": ws_path,
        "project_name": outline["project_name"],
        "known_checks": known_checks,
        "spec": active_spec,
        "assignments": assignments,
        "spec_role": spec_res.get("role_decision") if spec_res else None,
        "planner_role": dec_res.get("role_decision"),
        "warnings": warnings,
        "pools_before": pools_before,
        "pools_after": pools_after,
        "budget": active_budget.to_dict(),
    }
    if out_path is not None:
        atomic_write_json(out_path, bundle)
    return bundle


def _call_submit_fn(
    fn: Callable[..., tuple[int, dict[str, Any]]],
    packet: dict[str, Any],
    kwargs: Mapping[str, Any],
) -> tuple[int, dict[str, Any]]:
    sig = inspect.signature(fn)
    accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
    if accepts_var_kw:
        return fn(packet, **kwargs)
    filtered = {k: v for k, v in kwargs.items() if k in sig.parameters}
    return fn(packet, **filtered)


def _topological_order(packets: Sequence[Mapping[str, Any]], selected_set: set[str]) -> list[dict[str, Any]]:
    by_id = {str(p["id"]): dict(p) for p in packets if str(p["id"]) in selected_set}
    indegree = {sid: 0 for sid in by_id}
    children: dict[str, list[str]] = {sid: [] for sid in by_id}

    for sid, pkt in by_id.items():
        for dep in pkt.get("depends_on") or ():
            if dep in by_id and dep != sid:
                children[dep].append(sid)
                indegree[sid] += 1

    queue: deque[str] = deque(sid for sid in by_id if indegree[sid] == 0)
    ordered: list[dict[str, Any]] = []
    while queue:
        cur = queue.popleft()
        ordered.append(by_id[cur])
        for nxt in children[cur]:
            indegree[nxt] -= 1
            if indegree[nxt] == 0:
                queue.append(nxt)
    return ordered


def _step_status_from_exit(exit_code: int, raw_status: str | None) -> str:
    if exit_code == 0:
        return "passed"
    if exit_code == 1:
        return "failed_needs_review"
    if exit_code == 4:
        return "queued"
    if exit_code == 5:
        return "handed_back"
    return raw_status or f"exit_{exit_code}"


def extract_core_plan(plan_data: Mapping[str, Any]) -> dict[str, Any]:
    """Extract pure plan.v1 fields from either a raw plan.v1 or a plan workflow bundle."""
    core: dict[str, Any] = {}
    for key in ("schema", "summary", "packets"):
        if key in plan_data:
            core[key] = plan_data[key]
    return core


def execute_approved_plan(
    plan_data: Mapping[str, Any],
    workspace: str | Path | None = None,
    *,
    selected_steps: Collection[str] | None = None,
    lane_pins: Mapping[str, str] | None = None,
    submit_fn: Callable[..., tuple[int, dict[str, Any]]] | None = None,
    known_checks: Collection[str] | Mapping[str, Any] | None = None,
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
    wave_size: int | None = None,
    budget_usd: float = 0.0,
    budget_minutes: float = 40.0,
) -> dict[str, Any]:
    """Stage 4: Execute approved plan steps in topological wave order, halting dependents on failure."""
    check_recursion_guard()

    eff_workspace = workspace or plan_data.get("workspace")
    if not eff_workspace:
        raise ValueError("execute_approved_plan requires workspace path")
    ws_path = Path(str(eff_workspace)).resolve()

    core_plan = extract_core_plan(plan_data)
    core_plan = _normalize_plan_checks(core_plan)
    if known_checks is None and isinstance(plan_data.get("known_checks"), list):
        eff_known_checks: Collection[str] | None = list(plan_data["known_checks"])
    elif known_checks is not None:
        eff_known_checks = known_checks
    else:
        loaded_chk = load_workspace_checks(ws_path, checks_dir=checks_dir)
        eff_known_checks = loaded_chk if loaded_chk else None

    val_errors = validate_plan_v1(core_plan, known_checks=eff_known_checks)
    if val_errors:
        return {
            "ok": False,
            "exit_code": 2,
            "error": "invalid_plan",
            "errors": val_errors,
            "results": {},
            "order": [],
            "halted_steps": [],
        }

    all_ids = [str(p["id"]) for p in core_plan["packets"]]
    if selected_steps is not None:
        unknown = [s for s in selected_steps if s not in set(all_ids)]
        if unknown:
            return {
                "ok": False,
                "exit_code": 2,
                "error": "unknown_steps",
                "errors": [f"Unknown step id(s): {unknown}"],
                "results": {},
                "order": [],
                "halted_steps": [],
            }
        selected_set = set(selected_steps)
    else:
        selected_set = set(all_ids)

    ordered_steps = _topological_order(core_plan["packets"], selected_set)
    effective_submit = submit_fn or submit_packet

    runtime_state_dir = state_dir_override
    if submit_fn is None and runtime_state_dir is None:
        _lanes, _hcfg, pools_path, _lpath = load_runtime_context(
            lanes_path=lanes_path,
            hub_config_path=hub_config_path,
            hosts_dir=hosts_dir,
            host_override=host_override,
            state_dir_override=state_dir_override,
            ledger_override=ledger_override,
            user_lanes_path=user_lanes_path,
        )
        runtime_state_dir = pools_path.parent

    run_tag = uuid.uuid4().hex[:6]
    results: dict[str, dict[str, Any]] = {}
    execution_order: list[str] = []
    halted_steps: list[str] = []

    for step in ordered_steps:
        step_id = str(step["id"])
        execution_order.append(step_id)

        blocking_dep: str | None = None
        blocking_exit: int | None = None
        for dep in step.get("depends_on") or ():
            if dep in selected_set:
                dep_res = results.get(dep)
                if dep_res is None or dep_res.get("exit_code") != 0:
                    blocking_dep = dep
                    blocking_exit = dep_res.get("exit_code") if dep_res else None
                    break

        if blocking_dep is not None:
            results[step_id] = {
                "id": step_id,
                "status": "blocked_by_dependency",
                "exit_code": None,
                "blocked_by": blocking_dep,
                "blocked_exit_code": blocking_exit,
                "reason": f"prerequisite step {blocking_dep!r} halted with exit {blocking_exit}",
            }
            halted_steps.append(step_id)
            continue

        pkt_id = f"{step_id}-{run_tag}" if submit_fn is None else step_id
        brief_rel = f"packets/{pkt_id}/brief.md"
        if runtime_state_dir is not None:
            brief_path = runtime_state_dir / brief_rel
            atomic_write_text(brief_path, str(step["brief"]))

        pkt = _step_to_packet(
            step,
            workspace=ws_path,
            lane_pins=lane_pins,
            budget_usd=budget_usd,
            budget_minutes=budget_minutes,
            brief_file=brief_rel,
            session_id=f"plan-{run_tag}",
        )
        pkt["id"] = pkt_id

        call_kwargs = {
            "lanes_path": lanes_path,
            "hub_config_path": hub_config_path,
            "hosts_dir": hosts_dir,
            "host_override": host_override,
            "state_dir_override": runtime_state_dir,
            "ledger_override": ledger_override,
            "user_lanes_path": user_lanes_path,
            "keys_dir": keys_dir,
            "hub_jobs_dir": hub_jobs_dir,
            "checks_dir": checks_dir,
            "prompts_dir": prompts_dir,
            "passed_gates": passed_gates,
            "wave_size": wave_size if wave_size is not None else len(ordered_steps),
        }
        exit_code, raw_res = _call_submit_fn(effective_submit, pkt, call_kwargs)
        step_status = _step_status_from_exit(exit_code, raw_res.get("status") if isinstance(raw_res, Mapping) else None)
        if exit_code != 0:
            halted_steps.append(step_id)

        results[step_id] = {
            "id": step_id,
            "packet_id": raw_res.get("packet_id", pkt_id) if isinstance(raw_res, Mapping) else pkt_id,
            "status": step_status,
            "exit_code": exit_code,
            "lane": raw_res.get("lane") if isinstance(raw_res, Mapping) else None,
            "changed_files": raw_res.get("changed_files") if isinstance(raw_res, Mapping) else None,
            "checks": raw_res.get("checks") if isinstance(raw_res, Mapping) else None,
            "review_verdict": raw_res.get("review_verdict") if isinstance(raw_res, Mapping) else None,
            "reasons": raw_res.get("reasons") if isinstance(raw_res, Mapping) else None,
            "result": dict(raw_res) if isinstance(raw_res, Mapping) else raw_res,
        }

    all_passed = bool(execution_order) and all(results[sid]["exit_code"] == 0 for sid in execution_order)
    overall_exit = 0
    if not all_passed:
        for sid in execution_order:
            ec = results[sid].get("exit_code")
            if isinstance(ec, int) and ec != 0:
                overall_exit = ec
                break
        if overall_exit == 0:
            overall_exit = 1

    return {
        "ok": all_passed,
        "exit_code": overall_exit,
        "workspace": str(ws_path),
        "order": execution_order,
        "halted_steps": halted_steps,
        "results": results,
    }
