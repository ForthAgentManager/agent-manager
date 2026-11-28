"""Plan a spec and a literal run file without launching a worker."""
from __future__ import annotations

import json
from pathlib import Path
import pprint
import re
import subprocess

from .planner import build_project_outline, extract_json_object, invoke_planner
from .pools import utc_now
from .projects import _load_project_checks, _norm_path_key, load_projects_registry
from .prompts import PROMPTS_DIR
from .roles import resolve_role
from .runfile import check_run_file


_FIELDS = ("BRANCH", "RUNNER", "CONTEXT_FILES", "LIMITS", "STEPS", "NUDGES", "BUILD_CHECK", "SUITE_CHECK")
_FIXED = "raise SystemExit(am_run.main(__file__))"
# A design call writes a whole spec and run file; allow more than a classify call.
DESIGN_TIMEOUT_S = 900.0


def render_run_file(data: dict, *, project: str, title: str) -> str:
    """Render only permitted literal data and the fixed runner entry point."""
    lines = [repr(str(title)), "PROJECT = " + repr(str(project))]
    for name in _FIELDS:
        if name in data:
            lines.append(name + " = " + pprint.pformat(data[name], width=100, sort_dicts=False))
    lines.append(_FIXED)
    return "\n".join(lines) + "\n"


def plan_spec_and_runfile(prompt, *, name, out_dir, project_path, state_dir, checks_dir,
                          call_fn=None, role_decision=None, registry=None, pools_state=None,
                          host_id=None, ledger_path=None, prompts_dir=PROMPTS_DIR, now_fn=utc_now):
    """Produce and validate a spec and run file, with one repair attempt."""
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9._-]+", name) or name in (".", ".."):
        return {"ok": False, "stage": "args"}
    project = str(Path(project_path).resolve())
    projects = load_projects_registry(Path(state_dir))["projects"]
    entry = next ( (item for item in projects if _norm_path_key(item["path"]) == _norm_path_key(project)), None )
    if entry is None:
        return {"ok": False, "stage": "project"}

    if role_decision is None:
        registry = registry or {}
        pools_state = pools_state or {}
        host_id = host_id or "unknown"
        try:
            role_decision = resolve_role("design", registry, pools_state, host_id, now=now_fn())
        except ValueError:
            role_decision = None
        if not role_decision or role_decision.get("no_thinking_model_available") or not role_decision.get("lane"):
            role_decision = resolve_role("spec", registry, pools_state, host_id, now=now_fn())
    if not role_decision or role_decision.get("no_thinking_model_available") or not role_decision.get("lane"):
        return {"ok": False, "stage": "role", "no_thinking_model_available": True}

    checks = _load_project_checks(entry, Path(checks_dir))
    outline = build_project_outline(project, state_dir=Path(state_dir), checks_dir=Path(checks_dir))
    # Check definitions contain commands; supply only their names to the model.
    outline.pop("checks", None)
    prompt_text = (Path(prompts_dir) / "design_runfile.md").read_text(encoding="utf-8")
    prompt_text += "\n\n## Project outline\n" + json.dumps(outline, ensure_ascii=False, indent=2)
    prompt_text += "\n\n## Check names\n" + json.dumps(sorted(checks), ensure_ascii=False)
    if registry is not None:
        prompt_text += "\n\n## Lanes\n" + json.dumps(sorted(registry.get("lanes", {})), ensure_ascii=False)
    prompt_text += "\n\n## Task\n" + str(prompt)

    output_dir = Path(out_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    spec_path = output_dir / (name + ".md")
    run_path = output_dir / (name + ".run.py")
    reasons = []
    for attempt in (1, 2):
        current_prompt = prompt_text
        if attempt == 2:
            current_prompt += "\n\n## Your previous run file was refused\n" + "\n".join(
                f"{reason['code']}: {reason['message']}" for reason in reasons
            )
        try:
            raw, _ = invoke_planner(role_decision, current_prompt, stage="spec", call_fn=call_fn,
                                    ledger_path=ledger_path, state_dir=state_dir, workspace=project,
                                    registry=registry, now_fn=now_fn, timeout_s=DESIGN_TIMEOUT_S)
        except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
            # The ledger already holds the failed planner attempt; report it instead of a traceback.
            run_path.unlink(missing_ok=True)
            return {"ok": False, "stage": "design_call", "role": role_decision.get("lane"),
                    "error": f"{type(exc).__name__}: {exc}"}
        try:
            reply = extract_json_object(raw)
            spec = reply.get("spec_markdown")
            data = reply.get("runfile")
            missing_checks = reply.get("checks_user_must_add", [])
            if not isinstance(spec, str) or not isinstance(data, dict):
                raise ValueError("spec_markdown must be a string and runfile must be an object")
            if not isinstance(missing_checks, list) or any(not isinstance(item, str) for item in missing_checks):
                raise ValueError("checks_user_must_add must be a list of strings")
        except ValueError as exc:
            reasons = [{"code": "reply_format", "message": str(exc)}]
            continue
        if missing_checks:
            spec_path.write_text(spec, encoding="utf-8")
            run_path.unlink(missing_ok=True)
            return {"ok": False, "stage": "checks", "checks_user_must_add": missing_checks,
                    "spec_path": str(spec_path)}
        run_path.write_text(render_run_file(data, project=project, title=name), encoding="utf-8")
        result = check_run_file(run_path, state_dir=state_dir, checks_dir=checks_dir, lanes=registry or None)
        if result["ok"]:
            spec_path.write_text(spec, encoding="utf-8")
            return {"ok": True, "spec_path": str(spec_path), "runfile_path": str(run_path),
                    "attempts": attempt, "steps": result["steps"], "role": role_decision.get("lane")}
        reasons = result["reasons"]
    run_path.unlink(missing_ok=True)
    return {"ok": False, "stage": "runfile_check", "reasons": reasons, "attempts": 2}
