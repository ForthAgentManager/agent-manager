"""Validate run files without executing their contents."""
from __future__ import annotations

import ast
from pathlib import Path

from .projects import _load_project_checks, _norm_path_key, load_projects_registry
from .route import DEFAULT_CHECKS_DIR, inspect_git_workspace


_NAMES = {"PROJECT", "BRANCH", "CONTEXT_FILES", "LIMITS", "STEPS", "NUDGES", "CHECKS", "BUILD_CHECK", "SUITE_CHECK", "RUNNER"}
_FIXED = ast.dump(ast.parse("raise SystemExit(am_run.main(__file__))").body[0])


def _scope_parts(value):
    parts = []
    for part in value.replace("\\", "/").split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            if parts:
                parts.pop()
            else:
                raise ValueError("scope escapes the project")
        else:
            parts.append(part)
    return tuple(parts)


def check_run_file(path, *, state_dir, checks_dir=DEFAULT_CHECKS_DIR, lanes=None):
    """Return all detectable reasons a run file cannot be accepted.

    ``lanes`` is the lanes registry; when given, RUNNER lanes must be defined in it.
    """
    result = {"ok": False, "path": str(path), "reasons": [], "steps": 0}
    reasons = result["reasons"]

    def add(code, message, step=None):
        item = {"code": code, "message": message}
        if step is not None:
            item["step"] = str(step)
        reasons.append(item)

    try:
        source = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        add("code", f"Cannot read run file: {exc}")
        return result
    try:
        tree = ast.parse(source, filename=str(path))
    except SyntaxError as exc:
        add("syntax", f"Invalid Python syntax: {exc}")
        return result

    data = {}
    body = tree.body
    fixed_positions = [i for i, node in enumerate(body) if ast.dump(node) == _FIXED]
    if fixed_positions != [len(body) - 1] or not body:
        add("code", "The fixed raise statement must appear exactly once at the end")
    for index, node in enumerate(body):
        if index == 0 and isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            continue
        if ast.dump(node) == _FIXED:
            continue
        if not isinstance(node, ast.Assign) or len(node.targets) != 1 or not isinstance(node.targets[0], ast.Name) or node.targets[0].id not in _NAMES:
            add("code", f"Disallowed statement on line {node.lineno}")
            continue
        name = node.targets[0].id
        if name in data:
            add("code", f"Duplicate assignment to {name}")
        if name == "CHECKS":
            add("checks_in_runfile", "Run files may not define checks")
        try:
            data[name] = ast.literal_eval(node.value)
        except (ValueError, TypeError, SyntaxError, RecursionError, MemoryError):
            add("code", f"{name} must be literal")

    for name in ("PROJECT", "STEPS"):
        if name not in data:
            add("format", f"Missing {name}")
    project = data.get("PROJECT")
    if "PROJECT" in data and (not isinstance(project, str) or not project.strip()):
        add("format", "PROJECT must be a non-empty string")
        project = None
    raw_steps = data.get("STEPS")
    if raw_steps is not None and not isinstance(raw_steps, list):
        add("format", "STEPS must be a list")
        raw_steps = []
    steps = raw_steps or []
    result["steps"] = len(steps)

    table = {}
    if isinstance(project, str) and project.strip():
        registry = load_projects_registry(Path(state_dir))
        key = _norm_path_key(project)
        entry = next((p for p in registry["projects"] if _norm_path_key(p["path"]) == key), None)
        if entry is None:
            add("project_unlisted", f"Project is not registered: {project}")
        else:
            table = _load_project_checks(entry, Path(checks_dir))
        try:
            is_git, _ = inspect_git_workspace(project)
        except (OSError, ValueError):
            is_git = False
        if not is_git:
            add("not_git", f"Project is not inside a git work tree: {project}")

    if "RUNNER" in data:
        runner = data["RUNNER"]
        runner_lanes = [runner] if isinstance(runner, str) else runner
        if not isinstance(runner_lanes, list) or not runner_lanes or any(
            not isinstance(item, str) or not item.strip() for item in runner_lanes
        ):
            add("format", "RUNNER must be a lane name or a non-empty list of lane names")
        elif lanes is not None:
            known = (lanes.get("lanes") or {}) if isinstance(lanes, dict) else {}
            for lane in runner_lanes:
                if lane not in known:
                    add("unknown_lane", f"Unknown RUNNER lane: {lane}")

    for name in ("BUILD_CHECK", "SUITE_CHECK"):
        value = data.get(name)
        if value is not None:
            if not isinstance(value, str) or not value:
                add("format", f"{name} must be a non-empty string")
            elif value not in table:
                add("unknown_check", f"Unknown {name}: {value}")

    seen = set()
    validated = []
    for index, step in enumerate(steps):
        if not isinstance(step, dict):
            add("format", f"Step {index + 1} must be a dictionary")
            continue
        sid = step.get("id")
        label = sid if isinstance(sid, str) and sid else None
        missing = [key for key in ("id", "text", "scope", "checks", "evidence") if key not in step]
        if missing:
            add("format", f"Step {index + 1} missing: {', '.join(missing)}", label)
        if not isinstance(sid, str) or not sid:
            add("format", f"Step {index + 1} needs a non-empty string id")
        elif sid in seen:
            add("format", f"Duplicate step id: {sid}", sid)
        if "text" in step and not isinstance(step["text"], str):
            add("format", "Step text must be a string", label)
        for key in ("scope", "checks", "evidence", "after"):
            value = step.get(key, [])
            if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
                add("format", f"{key} must be a list of strings", label)
        for key in ("parallel", "new_tests"):
            if key in step and not isinstance(step[key], bool):
                add("format", f"{key} must be a boolean", label)
        after = step.get("after", [])
        if isinstance(after, list):
            for dep in after:
                if not isinstance(dep, str) or dep not in seen:
                    add("format", f"Dependency must name an earlier step: {dep}", label)
        checks = step.get("checks", [])
        evidence = step.get("evidence", [])
        if isinstance(checks, list):
            for name in checks:
                if isinstance(name, str) and name not in table:
                    add("unknown_check", f"Unknown check: {name}", label)
        if isinstance(checks, list) and isinstance(evidence, list) and not checks and not evidence:
            add("no_check", "Step has neither checks nor evidence", label)
        scopes = step.get("scope", [])
        normalized = []
        if isinstance(scopes, list) and all(isinstance(s, str) for s in scopes):
            try:
                normalized = [_scope_parts(s) for s in scopes]
            except ValueError as exc:
                add("format", str(exc), label)
        ancestors = set()
        if isinstance(after, list):
            for dep in after:
                if isinstance(dep, str):
                    ancestors.add(dep)
                    for prior in validated:
                        if prior["id"] == dep:
                            ancestors.update(prior["ancestors"])
        if label is not None:
            validated.append({"id": label, "parallel": step.get("parallel") is True, "scopes": normalized, "ancestors": ancestors})
            seen.add(label)

    for i, first in enumerate(validated):
        for second in validated[i + 1:]:
            if not (first["parallel"] and second["parallel"]) or first["id"] in second["ancestors"]:
                continue
            if any(a == b[:len(a)] or b == a[:len(b)] for a in first["scopes"] for b in second["scopes"]):
                add("overlap", f"Parallel steps {first['id']} and {second['id']} have overlapping scopes", second["id"])
    result["ok"] = not reasons
    return result
