"""Release packaging, hygiene/stdlib AST audit, self-test, and safe uninstall (C6)."""

from __future__ import annotations

import ast
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sys
from typing import Any, Mapping, Sequence
import zipfile

from . import HUB_ROOT
from .agents_scan import scan_agents
from .registry import EXPECTED_SHAPES, is_pseudo_lane, resolve_host, validate_registry
from .route import route
from .schema import load_schema, validate_against_schema

MAX_COORDINATOR_ZIP_BYTES = 1_048_576  # < 1 MB per Spec §11

PYTHON_RUNTIME_SPEC: dict[str, str] = {
    "version": "3.15.2",
    "url": "https://www.python.org/ftp/python/3.15.2/python-3.15.2-embed-amd64.zip",
    "sha256": "d012f3aa29cf07436dae8aea1fec0fd195c2612a0b059b1f915ae0afb9ad1f62",
    "pth_mode": "keep_import_site_commented_use_PYTHONPATH_or_sys_path",
}

AGENT_CLI_MANIFEST: dict[str, dict[str, str]] = {
    "claude": {"install_hint": "npm install -g @anthropic-ai/claude-code", "pool": "anthropic"},
    "codex": {"install_hint": "npm install -g @openai/codex", "pool": "chatgpt"},
    "agy": {"install_hint": "Install Google Antigravity CLI", "pool": "google"},
    "vibe": {"install_hint": "pip install mistral-vibe", "pool": "mistral"},
    "ollama": {"install_hint": "https://ollama.com/download", "pool": "local"},
}

FORTH_COORDINATOR_CMD_TEMPLATE = """@echo off
setlocal
set "ROOT=%~dp0"
set "PYTHONPATH=%ROOT%;%PYTHONPATH%"
if exist "%ROOT%..\\python\\python.exe" (
    "%ROOT%..\\python\\python.exe" -B -m dispatch %*
    exit /b %ERRORLEVEL%
)
if exist "%ROOT%python\\python.exe" (
    "%ROOT%python\\python.exe" -B -m dispatch %*
    exit /b %ERRORLEVEL%
)
python -B -m dispatch %*
exit /b %ERRORLEVEL%
"""

_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

_FORBIDDEN_BASENAMES = frozenset(
    {
        "config.json",
        "lanes.user.json",
        "projects.json",
        "pools.json",
        "ledger.jsonl",
    }
)
_FORBIDDEN_DIRS = frozenset(
    {
        "__pycache__",
        ".worker-hub",
        ".terra-worker",
        ".agy-worker",
    }
)
_ALLOWED_HOST_STUBS = frozenset({"hosts/.gitkeep", "hosts/template.json"})

_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("openai_key", re.compile(r"sk-[A-Za-z0-9_-]{16,}")),
    ("google_api_key", re.compile(r"AIza[0-9A-Za-z_-]{30,}")),
    ("github_token", re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}")),
    ("aws_access_key", re.compile(r"AKIA[0-9A-Z]{16}")),
    ("private_key_block", re.compile(r"-{5}BEGIN [^\r\n-]*PRIVATE KEY-{5}")),
)

_ALLOWED_LOCAL_MODULES = frozenset({"dispatch", "worker_hub"})

_APP_KNOWN_ITEMS = (
    "coordinator",
    "python",
    "manifest.v1.json",
    "forth-coordinator.cmd",
    "install.json",
)
_DATA_KNOWN_ITEMS = (
    "lanes.user.json",
    "projects.json",
    "pools.json",
    "keys",
    "state",
    "logs",
    "ledger.jsonl",
    "packets",
    "queue",
    "worktrees",
    "dispatch.lock",
    "lane_pauses.json",
    "running.json",
)


class PackageAuditError(ValueError):
    """Raised when package hygiene, secret scanning, or stdlib AST gate fails."""


def _utc_iso_now() -> str:
    return (
        dt.datetime.now(dt.timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _sha256_file(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(65536)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest()


def _is_forbidden_rel_path(rel_posix: str) -> str | None:
    norm = rel_posix.replace("\\", "/").lstrip("./")
    lower = norm.lower()
    parts = [p for p in lower.split("/") if p]
    if not parts:
        return "empty relative path"

    basename = parts[-1]
    if any(seg in _FORBIDDEN_DIRS for seg in parts):
        return f"forbidden cache/runtime directory in {norm}"
    if basename.endswith((".pyc", ".pyo")):
        return f"forbidden compiled bytecode file {norm}"
    if basename.endswith(".dpapi"):
        return f"forbidden DPAPI secret file {norm}"
    if basename in _FORBIDDEN_BASENAMES:
        return f"forbidden private/config file {norm}"
    if parts[0] == "out":
        return f"forbidden output directory path {norm}"
    if parts[0] == "hosts" and lower not in _ALLOWED_HOST_STUBS:
        return f"forbidden host config path {norm}"
    return None


def _is_allowed_dispatch_asset(rel_posix: str) -> bool:
    norm = rel_posix.replace("\\", "/").lstrip("./")
    parts = norm.split("/")
    if len(parts) < 2 or parts[0] != "dispatch":
        return False
    if norm.endswith(".py"):
        return True
    if len(parts) == 3 and parts[1] == "schemas" and norm.endswith(".json"):
        return True
    if len(parts) == 3 and parts[1] == "prompts" and norm.endswith(".txt"):
        return True
    if len(parts) == 3 and parts[1] == "rendered" and norm.endswith((".md", ".json")):
        return True
    return False


def _scan_text_for_secrets(path: Path, rel_label: str) -> list[str]:
    try:
        raw = path.read_bytes()
    except OSError as exc:
        return [f"Cannot read {rel_label} for secret scan: {exc}"]
    if b"\x00" in raw:
        return []
    text = raw.decode("utf-8", errors="ignore")
    findings: list[str] = []
    for label, pattern in _SECRET_PATTERNS:
        if pattern.search(text):
            findings.append(f"secret_detected ({label}) in {rel_label}")
    return findings


def _check_python_stdlib_ast(path: Path, rel_label: str) -> list[str]:
    try:
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=rel_label)
    except (OSError, SyntaxError) as exc:
        return [f"ast_parse_failed in {rel_label}: {exc}"]

    allowed_mods = sys.stdlib_module_names | _ALLOWED_LOCAL_MODULES
    rel_norm = rel_label.replace("\\", "/")
    errors: list[str] = []

    top_nodes = set(tree.body)
    for node in ast.walk(tree):
        is_top_level = node in top_nodes
        if isinstance(node, ast.Import):
            for alias in node.names:
                top_mod = alias.name.split(".", 1)[0]
                if top_mod in allowed_mods:
                    continue
                if not is_top_level and rel_norm == "dispatch/adapters/localscout.py" and top_mod == "scout_runtime":
                    continue
                errors.append(f"non_stdlib_import {top_mod!r} in {rel_label}:{node.lineno}")
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0:
                continue
            if node.module:
                top_mod = node.module.split(".", 1)[0]
                if top_mod in allowed_mods:
                    continue
                if not is_top_level and rel_norm == "dispatch/adapters/localscout.py" and top_mod == "scout_runtime":
                    continue
                errors.append(f"non_stdlib_import {top_mod!r} in {rel_label}:{node.lineno}")
    return errors


def _collect_repo_candidates(
    repo_root: Path,
    *,
    include_bench: bool,
) -> tuple[list[str], list[str], list[str], list[str]]:
    """Collect (coordinator_files, bench_files, scan_all_files, errors)."""
    coord_files: list[str] = []
    bench_files: list[str] = []
    scan_files: list[str] = []
    errors: list[str] = []

    worker_hub_path = repo_root / "worker_hub.py"
    if worker_hub_path.is_file():
        coord_files.append("worker_hub.py")
        scan_files.append("worker_hub.py")

    lanes_path = repo_root / "lanes.json"
    if lanes_path.is_file():
        coord_files.append("lanes.json")
        scan_files.append("lanes.json")
    else:
        errors.append(f"Missing required registry file: {lanes_path}")

    dispatch_dir = repo_root / "dispatch"
    if not dispatch_dir.is_dir():
        errors.append(f"Missing required package directory: {dispatch_dir}")
    else:
        for item in sorted(dispatch_dir.rglob("*")):
            if not item.is_file():
                continue
            rel = item.relative_to(repo_root).as_posix()
            parts = rel.lower().split("/")
            if any(seg in _FORBIDDEN_DIRS for seg in parts) or rel.lower().endswith((".pyc", ".pyo")):
                continue
            forbidden_reason = _is_forbidden_rel_path(rel)
            if forbidden_reason is not None:
                errors.append(forbidden_reason)
                continue
            scan_files.append(rel)
            if _is_allowed_dispatch_asset(rel):
                coord_files.append(rel)

    if include_bench:
        bench_dir = repo_root / "bench"
        if bench_dir.is_dir():
            for item in sorted(bench_dir.rglob("*")):
                if not item.is_file():
                    continue
                rel = item.relative_to(repo_root).as_posix()
                parts = rel.lower().split("/")
                if any(seg in _FORBIDDEN_DIRS for seg in parts) or rel.lower().endswith((".pyc", ".pyo")):
                    continue
                forbidden_reason = _is_forbidden_rel_path(rel)
                if forbidden_reason is not None:
                    errors.append(forbidden_reason)
                    continue
                bench_files.append(rel)
                scan_files.append(rel)

    return coord_files, bench_files, scan_files, errors


def audit_package_tree(
    repo_root: Path = HUB_ROOT,
    *,
    candidate_rel_paths: Sequence[str] | None = None,
    include_bench: bool = False,
) -> dict[str, Any]:
    """Audit candidate package paths for forbidden files, secret tokens, and stdlib-only Python imports."""
    root = Path(repo_root).resolve()
    errors: list[str] = []
    coord_files: list[str] = []
    bench_files: list[str] = []
    py_checked: list[str] = []

    if candidate_rel_paths is not None:
        scan_files: list[str] = []
        for raw_rel in candidate_rel_paths:
            rel = str(raw_rel).replace("\\", "/").lstrip("./")
            forbidden_reason = _is_forbidden_rel_path(rel)
            if forbidden_reason is not None:
                errors.append(forbidden_reason)
                continue
            scan_files.append(rel)
            if rel.startswith("bench/"):
                bench_files.append(rel)
            else:
                coord_files.append(rel)
    else:
        coord_files, bench_files, scan_files, collect_errors = _collect_repo_candidates(
            root,
            include_bench=include_bench,
        )
        errors.extend(collect_errors)

    for rel in scan_files:
        path = root / rel
        if not path.is_file():
            continue
        errors.extend(_scan_text_for_secrets(path, rel))
        if rel.endswith(".py") and (rel.startswith("dispatch/") or rel == "worker_hub.py"):
            py_checked.append(rel)
            errors.extend(_check_python_stdlib_ast(path, rel))

    return {
        "ok": len(errors) == 0,
        "errors": errors,
        "coordinator_files": coord_files,
        "bench_files": bench_files,
        "checked_py_files": py_checked,
    }


def _write_zip_from_rel_paths(
    zip_path: Path,
    repo_root: Path,
    rel_paths: Sequence[str],
    *,
    extra_text_entries: Mapping[str, str] | None = None,
) -> None:
    tmp_path = zip_path.with_suffix(".zip.tmp")
    try:
        with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for rel in sorted(set(rel_paths)):
                zf.write(repo_root / rel, arcname=rel.replace("\\", "/"))
            if extra_text_entries:
                for arcname, content in sorted(extra_text_entries.items()):
                    zf.writestr(arcname, content.encode("utf-8"))
        os.replace(tmp_path, zip_path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def build_package(
    *,
    repo_root: Path = HUB_ROOT,
    out_dir: Path,
    version: str = "0.1.0",
    include_bench: bool = False,
) -> dict[str, Any]:
    """Build coordinator-<version>.zip, optional bench-<version>.zip, and manifest.v1.json."""
    clean_ver = str(version).strip()
    if not _VERSION_RE.fullmatch(clean_ver) or ".." in clean_ver:
        raise ValueError(f"Invalid package version: {version!r}")

    root = Path(repo_root).resolve()
    audit = audit_package_tree(root, include_bench=include_bench)
    if not audit["ok"]:
        raise PackageAuditError("Package audit failed: " + "; ".join(audit["errors"]))

    dest_dir = Path(out_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)

    coord_name = f"coordinator-{clean_ver}.zip"
    coord_zip = dest_dir / coord_name
    _write_zip_from_rel_paths(
        coord_zip,
        root,
        audit["coordinator_files"],
        extra_text_entries={"forth-coordinator.cmd": FORTH_COORDINATOR_CMD_TEMPLATE},
    )

    coord_size = coord_zip.stat().st_size
    if coord_size >= MAX_COORDINATOR_ZIP_BYTES:
        raise PackageAuditError(
            f"{coord_name} size {coord_size} bytes exceeds <1 MB limit ({MAX_COORDINATOR_ZIP_BYTES})"
        )

    manifest: dict[str, Any] = {
        "schema": "coordinator.manifest.v1",
        "version": clean_ver,
        "generated_at_utc": _utc_iso_now(),
        "coordinator": {
            "file": coord_name,
            "sha256": _sha256_file(coord_zip),
            "size_bytes": coord_size,
        },
        "python_runtime": dict(PYTHON_RUNTIME_SPEC),
        "agent_clis": {k: dict(v) for k, v in AGENT_CLI_MANIFEST.items()},
    }

    bench_zip: Path | None = None
    if include_bench and audit["bench_files"]:
        bench_name = f"bench-{clean_ver}.zip"
        bench_zip = dest_dir / bench_name
        _write_zip_from_rel_paths(bench_zip, root, audit["bench_files"])
        manifest["bench"] = {
            "file": bench_name,
            "sha256": _sha256_file(bench_zip),
            "size_bytes": bench_zip.stat().st_size,
        }

    manifest_path = dest_dir / "manifest.v1.json"
    tmp_manifest = manifest_path.with_suffix(".json.tmp")
    try:
        tmp_manifest.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp_manifest, manifest_path)
    except Exception:
        try:
            tmp_manifest.unlink(missing_ok=True)
        except OSError:
            pass
        raise

    return {
        "ok": True,
        "version": clean_ver,
        "out_dir": str(dest_dir),
        "coordinator_zip": str(coord_zip),
        "bench_zip": str(bench_zip) if bench_zip is not None else None,
        "manifest_path": str(manifest_path),
        "manifest": manifest,
        "audit": {
            "coordinator_file_count": len(audit["coordinator_files"]) + 1,
            "bench_file_count": len(audit["bench_files"]),
            "checked_py_files": len(audit["checked_py_files"]),
        },
    }


def _standalone_registry_check(lanes_path: Path, schemas_dir: Path) -> tuple[bool, str, dict[str, Any] | None]:
    if not lanes_path.is_file():
        return False, f"Missing lanes.json at {lanes_path}", None
    try:
        lanes_data = json.loads(lanes_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return False, f"Cannot parse lanes.json: {exc}", None

    lanes_schema = load_schema("lanes.v1.json", schemas_dir=schemas_dir)
    schema_errs = validate_against_schema(lanes_data, lanes_schema, path="$")
    if schema_errs:
        return False, "lanes.v1 schema errors: " + "; ".join(schema_errs[:5]), None

    for req_schema in ("plan.v1.json", "ledger.v1.json", "packet.v1.json", "decision.v1.json", "host.v1.json"):
        try:
            loaded = load_schema(req_schema, schemas_dir=schemas_dir)
            if not isinstance(loaded, dict):
                return False, f"Invalid schema {req_schema}: expected JSON object", None
        except (OSError, ValueError) as exc:
            return False, f"Cannot load schema {req_schema}: {exc}", None

    pools = lanes_data.get("pools", {})
    lanes = lanes_data.get("lanes", {})
    routes = lanes_data.get("routes", [])
    errs: list[str] = []

    for lane_id, spec in lanes.items():
        if is_pseudo_lane(spec):
            continue
        if spec.get("pool") not in pools:
            errs.append(f"lane {lane_id!r} references unknown pool {spec.get('pool')!r}")

    seen_shapes: set[int] = set()
    for route_item in routes:
        shape = route_item.get("shape")
        if shape in seen_shapes:
            errs.append(f"duplicate shape {shape}")
        elif isinstance(shape, int):
            seen_shapes.add(shape)
        for entry in route_item.get("lanes", ()):
            lid = entry if isinstance(entry, str) else entry.get("lane")
            if lid not in lanes:
                errs.append(f"shape {shape} references unknown lane {lid!r}")

    missing_shapes = [s for s in EXPECTED_SHAPES if s not in seen_shapes]
    if missing_shapes:
        errs.append(f"missing shapes {missing_shapes}")

    if errs:
        return False, "; ".join(errs[:5]), None

    return (
        True,
        f"standalone schema check passed ({len(lanes)} lanes, {len(routes)} routes; lanes.v1, plan.v1, ledger.v1)",
        lanes_data,
    )


def run_selftest(
    *,
    repo_root: Path = HUB_ROOT,
    host_override: str | None = None,
    run_agents_scan: bool = True,
) -> dict[str, Any]:
    """Run non-destructive registry, agents_scan, and in-memory dry_run_route self-tests."""
    root = Path(repo_root).resolve()
    lanes_path = root / "lanes.json"
    hub_cfg_path = root / "config.json"
    hosts_dir = root / "hosts"
    schemas_dir = root / "dispatch" / "schemas"
    checks: list[dict[str, Any]] = []
    lanes_data: dict[str, Any] | None = None

    # 1. registry_check
    has_full_host_cfg = hub_cfg_path.is_file() and hosts_dir.is_dir() and any(hosts_dir.glob("*.json"))
    if has_full_host_cfg:
        reg_res = validate_registry(
            lanes_path=lanes_path,
            hub_config_path=hub_cfg_path,
            hosts_dir=hosts_dir,
            schemas_dir=schemas_dir,
        )
        if reg_res.ok and reg_res.lanes_data is not None:
            lanes_data = reg_res.lanes_data
            checks.append(
                {
                    "name": "registry_check",
                    "ok": True,
                    "detail": (
                        f"validated {len(lanes_data['lanes'])} lanes, "
                        f"{len(lanes_data['routes'])} routes, {len(reg_res.hosts or {})} hosts"
                    ),
                }
            )
        else:
            checks.append(
                {
                    "name": "registry_check",
                    "ok": False,
                    "detail": "; ".join(e.format() for e in reg_res.errors[:5]),
                }
            )
    else:
        reg_ok, reg_detail, lanes_data = _standalone_registry_check(lanes_path, schemas_dir)
        checks.append({"name": "registry_check", "ok": reg_ok, "detail": reg_detail})

    # 2. agents_scan
    if run_agents_scan:
        try:
            scan_res = scan_agents(
                hub_config_path=hub_cfg_path if hub_cfg_path.is_file() else None,
                lanes_path=lanes_path if lanes_path.is_file() else None,
                hub_root=root,
            )
            agents_map = scan_res.get("agents") if isinstance(scan_res, dict) else None
            scan_ok = isinstance(scan_res, dict) and scan_res.get("schema") == "dispatch.agents_scan.v1" and isinstance(agents_map, dict)
            installed_names = sorted(
                name for name, info in (agents_map or {}).items()
                if isinstance(info, dict) and info.get("installed")
            )
            checks.append(
                {
                    "name": "agents_scan",
                    "ok": scan_ok,
                    "detail": f"installed={installed_names}" if scan_ok else "unexpected agents_scan payload",
                }
            )
        except Exception as exc:
            checks.append({"name": "agents_scan", "ok": False, "detail": f"{type(exc).__name__}: {exc}"})
    else:
        checks.append(
            {
                "name": "agents_scan",
                "ok": True,
                "skipped": True,
                "detail": "skipped (--no-agents-scan)",
            }
        )

    # 3. dry_run_route across representative shapes (4, 6, 8, 11)
    if lanes_data is None:
        checks.append(
            {
                "name": "dry_run_route",
                "ok": False,
                "detail": "skipped: registry_check did not yield lanes_data",
            }
        )
    else:
        try:
            host_cfg: dict[str, Any] | None = None
            if hosts_dir.is_dir() and any(hosts_dir.glob("*.json")):
                try:
                    host_cfg = resolve_host(host_override, hosts_dir=hosts_dir, schemas_dir=schemas_dir)
                except ValueError:
                    if host_override is not None:
                        raise
            if host_cfg is None:
                host_cfg = {
                    "name": host_override or "standalone",
                    "launchers": ["hub", "localscout", "vibe"],
                }

            synthetic_pools = {
                pool_name: {"state": "ok"}
                for pool_name in lanes_data.get("pools", {})
            }
            sample_specs = (
                (4, "extract", None),
                (6, "analyze", None),
                (8, "review", None),
                (11, "implement", ["src/example.py"]),
            )
            routed_summary: list[str] = []
            route_failures: list[str] = []
            for shape_id, mode, write_scope in sample_specs:
                pkt: dict[str, Any] = {
                    "schema": "packet.v1",
                    "id": f"selftest-shape-{shape_id}",
                    "shape": shape_id,
                    "mode": mode,
                    "title": f"Self-test dry-run route shape {shape_id}",
                    "brief_file": "selftest-brief.md",
                    "workspace": str(root),
                    "checks": [],
                    "budget": {"usd": 0, "minutes": 5},
                    "origin": {"kind": "selftest"},
                }
                if write_scope is not None:
                    pkt["write_scope"] = write_scope
                decision = route(
                    pkt,
                    lanes_data,
                    synthetic_pools,
                    running_jobs=[],
                    host=host_cfg,
                    known_checks=(),
                    is_git_repo=True,
                )
                if decision.action != "launch" or not decision.chosen:
                    route_failures.append(
                        f"shape {shape_id} -> action={decision.action} reasons={list(decision.reasons)}"
                    )
                else:
                    routed_summary.append(f"{shape_id}:{decision.chosen}")

            checks.append(
                {
                    "name": "dry_run_route",
                    "ok": len(route_failures) == 0,
                    "detail": (
                        f"host={host_cfg['name']} routed=[{', '.join(routed_summary)}]"
                        if not route_failures
                        else "; ".join(route_failures)
                    ),
                }
            )
        except Exception as exc:
            checks.append({"name": "dry_run_route", "ok": False, "detail": f"{type(exc).__name__}: {exc}"})

    return {
        "ok": all(bool(item.get("ok")) for item in checks),
        "repo_root": str(root),
        "checks": checks,
    }


def _norm_case_path(path: Path) -> Path:
    resolved = path.resolve()
    return Path(os.path.normcase(os.path.normpath(str(resolved))))


def _paths_overlap(target_dir: Path, project_dir: Path) -> bool:
    norm_target = _norm_case_path(target_dir)
    norm_proj = _norm_case_path(project_dir)
    return (
        norm_target == norm_proj
        or norm_target.is_relative_to(norm_proj)
        or norm_proj.is_relative_to(norm_target)
    )


def _load_registered_project_paths(
    data_dir: Path | None,
    projects_path: Path | None,
) -> list[Path]:
    candidates: list[Path] = []
    if projects_path is not None:
        candidates.append(Path(projects_path))
    if data_dir is not None:
        base = Path(data_dir)
        candidates.extend(
            (
                base / "projects.json",
                base / "state" / "projects.json",
                base / ".dispatch" / "projects.json",
            )
        )

    seen_files: set[Path] = set()
    project_roots: list[Path] = []
    for cand in candidates:
        norm_cand = _norm_case_path(cand)
        if norm_cand in seen_files or not cand.is_file():
            continue
        seen_files.add(norm_cand)
        data = json.loads(cand.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError(f"Invalid projects registry {cand}: expected JSON object")
        for item in data.get("projects") or ():
            if isinstance(item, dict) and isinstance(item.get("path"), str) and item["path"].strip():
                project_roots.append(Path(item["path"]).resolve())
    return project_roots


def _collect_dir_targets(root_dir: Path, known_names: tuple[str, ...]) -> list[Path]:
    if not root_dir.exists():
        return []
    targets: list[Path] = []
    seen: set[Path] = set()
    for name in known_names:
        cand = root_dir / name
        if cand.exists() or cand.is_symlink():
            norm = _norm_case_path(cand)
            if norm not in seen:
                seen.add(norm)
                targets.append(cand)
    for child in sorted(root_dir.iterdir()):
        norm = _norm_case_path(child)
        if norm not in seen:
            seen.add(norm)
            targets.append(child)
    targets.append(root_dir)
    return targets


def _delete_path(target: Path) -> None:
    if target.is_symlink() or target.is_file():
        target.unlink()
    elif target.is_dir():
        shutil.rmtree(target)


def run_uninstall(
    *,
    app_dir: Path | None = None,
    data_dir: Path | None = None,
    dry_run: bool = True,
    projects_path: Path | None = None,
) -> dict[str, Any]:
    """Enumerate (and optionally remove) coordinator app/data dirs while protecting registered projects."""
    resolved_app: Path | None = Path(app_dir).resolve() if app_dir is not None else None
    resolved_data: Path | None = Path(data_dir).resolve() if data_dir is not None else None

    if resolved_app is None and resolved_data is None:
        local_app = (os.environ.get("LOCALAPPDATA") or "").strip()
        roaming_app = (os.environ.get("APPDATA") or "").strip()
        default_app = (Path(local_app) if local_app else (Path.home() / "AppData" / "Local")) / "ForthCoordinator"
        default_data = (Path(roaming_app) if roaming_app else (Path.home() / "AppData" / "Roaming")) / "ForthCoordinator"
        if default_app.exists():
            resolved_app = default_app.resolve()
        if default_data.exists():
            resolved_data = default_data.resolve()

    project_roots = _load_registered_project_paths(resolved_data, projects_path)

    for target_label, target_dir in (("app_dir", resolved_app), ("data_dir", resolved_data)):
        if target_dir is None:
            continue
        for proj_root in project_roots:
            if _paths_overlap(target_dir, proj_root):
                raise ValueError(
                    f"Refusing uninstall: {target_label} ({target_dir}) overlaps registered user project ({proj_root})"
                )

    planned_paths: list[Path] = []
    if resolved_app is not None:
        planned_paths.extend(_collect_dir_targets(resolved_app, _APP_KNOWN_ITEMS))
    if resolved_data is not None:
        planned_paths.extend(_collect_dir_targets(resolved_data, _DATA_KNOWN_ITEMS))

    for item in planned_paths:
        for proj_root in project_roots:
            if _paths_overlap(item, proj_root):
                raise ValueError(
                    f"Refusing uninstall: target {item} overlaps registered user project ({proj_root})"
                )

    planned_strs = [str(p) for p in planned_paths]
    deleted: list[str] = []
    if not dry_run:
        # Delete top-level target dirs (after safety checks) or individual items cleanly
        for target_dir in (resolved_app, resolved_data):
            if target_dir is not None and (target_dir.exists() or target_dir.is_symlink()):
                _delete_path(target_dir)
                deleted.append(str(target_dir))

    return {
        "ok": True,
        "dry_run": bool(dry_run),
        "app_dir": str(resolved_app) if resolved_app is not None else None,
        "data_dir": str(resolved_data) if resolved_data is not None else None,
        "protected_projects": [str(p) for p in project_roots],
        "planned_removals": planned_strs,
        "deleted": deleted,
    }
