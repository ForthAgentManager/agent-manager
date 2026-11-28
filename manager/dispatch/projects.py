"""Registered project workspace registry, git/check inspection, and enforcement (Spec §10.1, C3)."""

from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path
import re
import subprocess
from typing import Any, Mapping, Sequence

from .pools import format_utc_iso, parse_iso_datetime, utc_now
from .route import DEFAULT_CHECKS_DIR, inspect_git_workspace, load_workspace_checks
from .state import atomic_write_json, dispatch_lock

PROJECTS_SCHEMA = "dispatch.projects.v1"
PROJECTS_FILENAME = "projects.json"

_CHECK_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def projects_file_path(state_dir: Path) -> Path:
    """Return the path to projects.json inside state_dir."""
    return Path(state_dir) / PROJECTS_FILENAME


def normalize_project_path(path: str | Path) -> str:
    """Resolve and normalize a workspace directory path for storage."""
    return str(Path(path).resolve())


def _norm_path_key(path: str | Path) -> str:
    text = str(path).strip()
    if not text:
        return ""
    try:
        resolved = str(Path(text).resolve())
    except OSError:
        resolved = text
    return os.path.normcase(os.path.normpath(resolved))


def _workspace_slug(workspace: str | Path) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(Path(workspace)).lower()).strip("_")


def _unique_project_name(base_name: str, existing_names: set[str]) -> str:
    cleaned = re.sub(r"[\\/]+", "-", base_name.strip()).strip("-") or "project"
    existing_lower = {n.lower() for n in existing_names if n}
    if cleaned.lower() not in existing_lower:
        return cleaned
    idx = 2
    while f"{cleaned}-{idx}".lower() in existing_lower:
        idx += 1
    return f"{cleaned}-{idx}"


def load_projects_registry(state_dir: Path) -> dict[str, Any]:
    """Load projects.json from state_dir, returning normalized defaults if absent."""
    path = projects_file_path(state_dir)
    if not path.is_file():
        return {
            "schema": PROJECTS_SCHEMA,
            "enforce_registered": False,
            "projects": [],
        }
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw) if raw.strip() else {}
    except (OSError, ValueError) as exc:
        raise ValueError(f"Invalid projects registry {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"Invalid projects registry {path}: expected JSON object")

    raw_projects = data.get("projects") or []
    if not isinstance(raw_projects, list):
        raise ValueError(f"Invalid projects registry {path}: 'projects' must be a list")

    projects: list[dict[str, Any]] = []
    for item in raw_projects:
        if isinstance(item, dict) and isinstance(item.get("path"), str) and item["path"].strip():
            projects.append(dict(item))

    return {
        "schema": str(data.get("schema") or PROJECTS_SCHEMA),
        "enforce_registered": bool(data.get("enforce_registered", False)),
        "projects": projects,
    }


def _save_projects_registry(state_dir: Path, payload: Mapping[str, Any]) -> None:
    atomic_write_json(projects_file_path(state_dir), dict(payload))


def _find_project_index(
    projects: Sequence[Mapping[str, Any]],
    identifier: str | Path,
) -> int | None:
    ident_str = str(identifier).strip()
    if not ident_str:
        return None
    for idx, proj in enumerate(projects):
        if str(proj.get("name") or "") == ident_str:
            return idx
    ident_lower = ident_str.lower()
    for idx, proj in enumerate(projects):
        if str(proj.get("name") or "").lower() == ident_lower:
            return idx
    target_key = _norm_path_key(ident_str)
    if target_key:
        for idx, proj in enumerate(projects):
            if _norm_path_key(str(proj.get("path") or "")) == target_key:
                return idx
    return None


def add_project(
    state_dir: Path,
    path: str | Path,
    *,
    name: str | None = None,
    checks_file: str | Path | None = None,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Register an existing workspace directory in state_dir/projects.json."""
    target = Path(path)
    if not target.is_dir():
        raise ValueError(f"Project directory does not exist: {path}")
    resolved = target.resolve()
    target_key = _norm_path_key(resolved)
    ref_now = (now or utc_now()).astimezone(dt.timezone.utc)

    with dispatch_lock(state_dir):
        reg = load_projects_registry(state_dir)
        for existing in reg["projects"]:
            if _norm_path_key(existing["path"]) == target_key:
                raise ValueError(f"Project path is already registered: {resolved}")

        existing_names = {str(p.get("name") or "") for p in reg["projects"]}
        if name is not None:
            cleaned_name = name.strip()
            if not cleaned_name or "/" in cleaned_name or "\\" in cleaned_name:
                raise ValueError(f"Invalid project name: {name!r}")
            if cleaned_name.lower() in {n.lower() for n in existing_names}:
                raise ValueError(f"Project name already registered: {cleaned_name!r}")
            proj_name = cleaned_name
        else:
            proj_name = _unique_project_name(resolved.name or "project", existing_names)

        entry: dict[str, Any] = {
            "name": proj_name,
            "path": str(resolved),
            "slug": _workspace_slug(resolved),
            "added_at": format_utc_iso(ref_now),
        }
        if checks_file is not None:
            entry["checks_file"] = str(Path(checks_file).resolve())

        reg["projects"].append(entry)
        _save_projects_registry(state_dir, reg)

    return dict(entry)


def remove_project(state_dir: Path, identifier: str | Path) -> dict[str, Any]:
    """Remove a registered project by name or directory path."""
    with dispatch_lock(state_dir):
        reg = load_projects_registry(state_dir)
        idx = _find_project_index(reg["projects"], identifier)
        if idx is None:
            raise ValueError(f"Registered project not found: {identifier!r}")
        removed = reg["projects"].pop(idx)
        _save_projects_registry(state_dir, reg)
    return dict(removed)


def set_projects_enforced(state_dir: Path, enabled: bool) -> dict[str, Any]:
    """Enable or disable registered-project enforcement in state_dir/projects.json."""
    with dispatch_lock(state_dir):
        reg = load_projects_registry(state_dir)
        reg["enforce_registered"] = bool(enabled)
        _save_projects_registry(state_dir, reg)
    return {
        "schema": reg["schema"],
        "enforce_registered": reg["enforce_registered"],
        "project_count": len(reg["projects"]),
    }


def is_project_registered(state_dir: Path, workspace: str | Path) -> tuple[bool, bool]:
    """Return (enforce_registered, is_registered) for a workspace path."""
    reg = load_projects_registry(state_dir)
    enforced = bool(reg.get("enforce_registered", False))
    ws_key = _norm_path_key(workspace)
    if not ws_key:
        return enforced, False
    registered = any(_norm_path_key(p["path"]) == ws_key for p in reg.get("projects", ()))
    if not registered:
        registered = _is_registered_run_worktree(state_dir, workspace, reg)
    return enforced, registered


def _is_registered_run_worktree(state_dir: Path, workspace: str | Path, reg: Mapping[str, Any]) -> bool:
    """A git worktree under <state_dir>/worktrees counts as its registered project's workspace."""
    try:
        ws = Path(workspace).resolve()
        ws.relative_to((Path(state_dir) / "worktrees").resolve())
    except (OSError, ValueError):
        return False
    try:
        out = subprocess.run(
            ["git", "-C", str(ws), "rev-parse", "--git-common-dir"],
            capture_output=True, text=True, timeout=10, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    if out.returncode != 0 or not out.stdout.strip():
        return False
    common = Path(out.stdout.strip())
    if not common.is_absolute():
        common = ws / common
    common_key = _norm_path_key(common)
    return any(_norm_path_key(Path(str(p["path"])) / ".git") == common_key for p in reg.get("projects", ()))


def _resolve_project_checks_path(
    project: Mapping[str, Any],
    checks_dir: Path,
) -> Path:
    explicit = project.get("checks_file")
    if isinstance(explicit, str) and explicit.strip():
        return Path(explicit)
    ws_path = Path(str(project["path"]))
    slug = _workspace_slug(ws_path)
    slug_path = checks_dir / f"{slug}.json"
    if slug_path.is_file():
        return slug_path
    name_path = checks_dir / f"{ws_path.name.lower()}.json"
    if name_path.is_file():
        return name_path
    return slug_path


def add_project_check(
    state_dir: Path,
    identifier: str | Path,
    check_name: str,
    *,
    argv: Sequence[str],
    cwd: str = ".",
    timeout_s: float = 60,
    checks_dir: Path = DEFAULT_CHECKS_DIR,
) -> dict[str, Any]:
    """Add or update a user-defined named check for a registered project."""
    for env_var in ("WORKER_HUB_JOB", "DISPATCH_PACKET"):
        if (os.environ.get(env_var) or "").strip():
            raise PermissionError(f"Workers cannot create project checks ({env_var} is set)")

    clean_name = str(check_name).strip()
    if not _CHECK_NAME_RE.fullmatch(clean_name):
        raise ValueError(
            f"Invalid check name {check_name!r}: must match {_CHECK_NAME_RE.pattern}"
        )

    if isinstance(argv, (str, bytes)) or not isinstance(argv, Sequence):
        raise ValueError("argv must be a non-empty sequence of command arguments")
    clean_argv = [str(part) for part in argv]
    if not clean_argv or any(not part.strip() for part in clean_argv):
        raise ValueError("argv must contain non-empty command arguments")

    clean_cwd = str(cwd).strip()
    if not clean_cwd:
        raise ValueError("cwd must be a non-empty string")

    if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)) or float(timeout_s) <= 0:
        raise ValueError(f"timeout_s must be positive (got {timeout_s!r})")
    norm_timeout: int | float = int(timeout_s) if float(timeout_s).is_integer() else float(timeout_s)

    with dispatch_lock(state_dir):
        reg = load_projects_registry(state_dir)
        idx = _find_project_index(reg["projects"], identifier)
        if idx is None:
            raise ValueError(f"Registered project not found: {identifier!r}")
        project = reg["projects"][idx]
        chk_path = _resolve_project_checks_path(project, Path(checks_dir))

        existing_checks: dict[str, Any] = {}
        if chk_path.is_file():
            try:
                loaded = json.loads(chk_path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise ValueError(f"Invalid checks file {chk_path}: {exc}") from exc
            if not isinstance(loaded, dict):
                raise ValueError(f"Invalid checks file {chk_path}: expected JSON object")
            existing_checks = loaded

        check_entry = {
            "argv": clean_argv,
            "cwd": clean_cwd,
            "timeout_s": norm_timeout,
            "user_defined": True,
        }
        existing_checks[clean_name] = check_entry
        atomic_write_json(chk_path, existing_checks)

    return {
        "project": project["name"],
        "path": project["path"],
        "check_name": clean_name,
        "checks_file": str(chk_path),
        "check": check_entry,
    }


def _inspect_git_branch(ws: Path) -> str | None:
    try:
        proc = subprocess.run(
            ["git", "-C", str(ws), "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode == 0:
        branch = proc.stdout.strip()
        if branch == "HEAD":
            # Detached HEAD: resolve cleanly without error
            return "HEAD"
        return branch or None

    # Handle unborn repository (git init with no commits yet)
    try:
        sym = subprocess.run(
            ["git", "-C", str(ws), "symbolic-ref", "--short", "HEAD"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if sym.returncode == 0:
        return sym.stdout.strip() or None
    return None


def _load_project_checks(project: Mapping[str, Any], checks_dir: Path) -> dict[str, Any]:
    checks = load_workspace_checks(str(project["path"]), checks_dir=checks_dir)
    if checks:
        return checks
    explicit = project.get("checks_file")
    if isinstance(explicit, str) and explicit.strip():
        chk_path = Path(explicit)
        if chk_path.is_file():
            try:
                loaded = json.loads(chk_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    return loaded
            except (OSError, ValueError):
                return {}
    return {}


def _latest_activity_for_workspace(
    proj_key: str,
    folded_attempts: Sequence[Mapping[str, Any]],
) -> str | None:
    best_dt: dt.datetime | None = None
    best_iso: str | None = None
    for rec in folded_attempts:
        ws = rec.get("workspace")
        if not isinstance(ws, str) or not ws.strip():
            continue
        if _norm_path_key(ws) != proj_key:
            continue
        raw_time = rec.get("time")
        if not isinstance(raw_time, str) or not raw_time.strip():
            continue
        try:
            parsed = parse_iso_datetime(raw_time)
        except ValueError:
            if best_iso is None or raw_time > best_iso:
                best_iso = raw_time.strip()
            continue
        if best_dt is None or parsed > best_dt:
            best_dt = parsed
            best_iso = format_utc_iso(parsed)
    return best_iso


def _running_jobs_for_workspace(
    proj_key: str,
    running_jobs: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    ids: list[str] = []
    packet_ids: list[str] = []
    attempt_ids: list[str] = []
    for job in running_jobs:
        ws = job.get("workspace")
        if not isinstance(ws, str) or not ws.strip():
            continue
        if _norm_path_key(ws) != proj_key:
            continue
        att_id = job.get("attempt_id")
        pkt_id = job.get("packet_id")
        hub_id = job.get("id")
        primary = str(att_id or pkt_id or hub_id or "")
        if primary:
            ids.append(primary)
        if isinstance(pkt_id, str) and pkt_id:
            packet_ids.append(pkt_id)
        if isinstance(att_id, str) and att_id:
            attempt_ids.append(att_id)
    return {
        "count": len(ids),
        "ids": ids,
        "packet_ids": packet_ids,
        "attempt_ids": attempt_ids,
    }


def list_projects_status(
    state_dir: Path,
    *,
    checks_dir: Path = DEFAULT_CHECKS_DIR,
    running_jobs: Sequence[Mapping[str, Any]] = (),
    folded_attempts: Sequence[Mapping[str, Any]] = (),
) -> list[dict[str, Any]]:
    """Return live status inspection records for all registered projects."""
    reg = load_projects_registry(state_dir)
    results: list[dict[str, Any]] = []

    for proj in reg.get("projects", ()):
        proj_path = str(proj["path"])
        ws = Path(proj_path)
        exists = ws.is_dir()
        if exists:
            git_flag, dirty = inspect_git_workspace(ws)
            is_git = bool(git_flag is True)
            branch = _inspect_git_branch(ws) if is_git else None
            clean: bool | None = (not dirty) if is_git else None
        else:
            is_git = False
            branch = None
            clean = None

        checks = _load_project_checks(proj, Path(checks_dir))
        proj_key = _norm_path_key(proj_path)
        last_activity = _latest_activity_for_workspace(proj_key, folded_attempts)
        active_jobs = _running_jobs_for_workspace(proj_key, running_jobs)

        results.append(
            {
                "name": str(proj.get("name") or ws.name or proj_path),
                "path": proj_path,
                "exists": exists,
                "is_git": is_git,
                "branch": branch,
                "clean": clean,
                "checks": checks,
                "has_checks": bool(checks),
                "last_activity": last_activity,
                "running_jobs": active_jobs,
            }
        )
    return results
