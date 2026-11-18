"""Workspace snapshotting, write-scope verification, and model-identity checks (Phase P4)."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
from pathlib import Path
import re
import subprocess
from typing import Any, Mapping, Sequence

from .route import READ_ONLY_MODES, _glob_to_regex, _has_glob, _norm_rel_scope

_IGNORED_PARTS = frozenset({".git", "__pycache__", ".pytest_cache"})


@dataclass(frozen=True)
class ScopeDiff:
    """Comparison of pre-launch and post-job workspace snapshots."""

    changed_files: tuple[str, ...]
    out_of_scope_files: tuple[str, ...]
    scope_violation: bool
    workspace_untouched: bool
    scope_check: str  # "full" | "partial"
    diff_lines: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "changed_files": list(self.changed_files),
            "out_of_scope_files": list(self.out_of_scope_files),
            "scope_violation": self.scope_violation,
            "workspace_untouched": self.workspace_untouched,
            "scope_check": self.scope_check,
            "diff_lines": self.diff_lines,
        }


@dataclass(frozen=True)
class ModelCheckResult:
    """Outcome of comparing job resolved_models against lane expect_model/model_locked."""

    ok: bool
    status: str  # "ok" | "model_unconfirmed" | "model_mismatch"
    error_code: str | None
    reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "status": self.status,
            "error_code": self.error_code,
            "reason": self.reason,
        }


def _file_fingerprint(path: Path) -> dict[str, Any] | None:
    try:
        st = path.stat()
        if not path.is_file():
            return None
        data = path.read_bytes()
    except OSError:
        return None
    lines = len(data.splitlines()) if data else 0
    return {
        "size": st.st_size,
        "mtime_ns": st.st_mtime_ns,
        "sha256": hashlib.sha256(data).hexdigest(),
        "lines": lines,
    }


def _is_git_repo(ws: Path) -> bool:
    if not ws.is_dir():
        return False
    try:
        proc = subprocess.run(
            ["git", "-C", str(ws), "rev-parse", "--is-inside-work-tree"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        return proc.returncode == 0 and proc.stdout.strip().lower() == "true"
    except (OSError, subprocess.SubprocessError):
        return False


def _git_head_sha(ws: Path) -> str | None:
    proc = subprocess.run(
        ["git", "-C", str(ws), "rev-parse", "--verify", "HEAD"],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    if proc.returncode != 0:
        return None
    return proc.stdout.strip() or None


def _git_status_map(ws: Path) -> dict[str, str]:
    proc = subprocess.run(
        ["git", "-C", str(ws), "-c", "core.quotepath=false", "status", "--porcelain=v1", "-uall"],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    if proc.returncode != 0:
        return {}
    result: dict[str, str] = {}
    for line in proc.stdout.splitlines():
        if len(line) < 4:
            continue
        code = line[:2]
        raw_path = line[3:]
        if " -> " in raw_path:
            raw_path = raw_path.split(" -> ", 1)[1]
        rel = raw_path.replace("\\", "/").strip()
        if rel:
            result[rel] = code
    return result


def _git_numstat_map(ws: Path, rev_args: Sequence[str] = ("HEAD",)) -> dict[str, int]:
    proc = subprocess.run(
        ["git", "-C", str(ws), "-c", "core.quotepath=false", "diff", "--numstat", *rev_args],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    if proc.returncode != 0:
        return {}
    stats: dict[str, int] = {}
    for line in proc.stdout.splitlines():
        parts = line.split("\t", 2)
        if len(parts) != 3:
            continue
        added_s, deleted_s, path_s = parts
        if " -> " in path_s:
            path_s = path_s.split(" -> ", 1)[1]
        rel = path_s.replace("\\", "/").strip()
        try:
            added = int(added_s) if added_s != "-" else 0
            deleted = int(deleted_s) if deleted_s != "-" else 0
            stats[rel] = added + deleted
        except ValueError:
            stats[rel] = 0
    return stats


def path_matches_scope(rel_path: str, patterns: Sequence[str]) -> bool:
    """Return True if a workspace-relative path falls within any write_scope pattern/glob/dir."""
    norm_path = _norm_rel_scope(rel_path)
    if not norm_path:
        return False
    for raw_pat in patterns:
        pat = _norm_rel_scope(raw_pat)
        if not pat:
            continue
        if pat == norm_path:
            return True
        if not _has_glob(pat) and norm_path.startswith(pat + "/"):
            return True
        if _has_glob(pat) and _glob_to_regex(pat).fullmatch(norm_path):
            return True
    return False


def _scan_scoped_files(ws: Path, patterns: Sequence[str]) -> dict[str, dict[str, Any]]:
    files: dict[str, dict[str, Any]] = {}
    if not ws.is_dir():
        return files

    if not patterns:
        for item in ws.rglob("*"):
            if not item.is_file():
                continue
            if any(part in _IGNORED_PARTS for part in item.relative_to(ws).parts):
                continue
            rel = item.relative_to(ws).as_posix()
            st = item.stat()
            files[rel] = {"size": st.st_size, "mtime_ns": st.st_mtime_ns}
        return files

    for item in ws.rglob("*"):
        if not item.is_file():
            continue
        rel_parts = item.relative_to(ws).parts
        if any(part in _IGNORED_PARTS for part in rel_parts):
            continue
        rel = item.relative_to(ws).as_posix()
        if path_matches_scope(rel, patterns):
            st = item.stat()
            files[rel] = {"size": st.st_size, "mtime_ns": st.st_mtime_ns}
    return files


def capture_workspace_snapshot(
    workspace: str | Path,
    *,
    write_scope: Sequence[str] = (),
    read_scope: Sequence[str] = (),
) -> dict[str, Any]:
    """Capture a pre-launch or post-job workspace snapshot."""
    ws = Path(workspace)
    if _is_git_repo(ws):
        head_sha = _git_head_sha(ws)
        status_map = _git_status_map(ws)
        dirty_files: dict[str, dict[str, Any]] = {}
        for rel in status_map:
            fp = _file_fingerprint(ws / rel)
            if fp is not None:
                dirty_files[rel] = fp
        numstat = _git_numstat_map(ws, ("HEAD",)) if head_sha else {}
        return {
            "kind": "git",
            "head_sha": head_sha,
            "status": status_map,
            "dirty_files": dirty_files,
            "numstat": numstat,
        }

    patterns = [p for p in (*write_scope, *read_scope) if isinstance(p, str) and p.strip()]
    return {
        "kind": "stat",
        "patterns": patterns,
        "files": _scan_scoped_files(ws, patterns),
    }


def diff_workspace_snapshots(
    before: Mapping[str, Any],
    after: Mapping[str, Any],
    workspace: str | Path,
    *,
    write_scope: Sequence[str] = (),
    mode: str = "implement",
) -> ScopeDiff:
    """Compare pre-launch and post-job snapshots and check write_scope compliance."""
    ws = Path(workspace)
    changed: set[str] = set()
    diff_lines = 0

    if before.get("kind") == "git" and after.get("kind") == "git":
        scope_check = "full"
        b_status = before.get("status", {})
        a_status = after.get("status", {})
        b_dirty = before.get("dirty_files", {})
        a_dirty = after.get("dirty_files", {})
        b_num = before.get("numstat", {})
        a_num = after.get("numstat", {})

        b_head = before.get("head_sha")
        a_head = after.get("head_sha")
        committed_stats: dict[str, int] = {}
        if b_head and a_head and b_head != a_head:
            committed_stats = _git_numstat_map(ws, (b_head, a_head))
            changed.update(committed_stats.keys())

        for rel, a_code in a_status.items():
            if rel not in b_status:
                changed.add(rel)
            elif b_status[rel] != a_code or b_dirty.get(rel) != a_dirty.get(rel):
                changed.add(rel)

        for rel in b_status:
            if rel not in a_status and rel not in committed_stats:
                # Tracked file might have been modified then reverted; if missing on disk, count it.
                if not (ws / rel).exists():
                    changed.add(rel)

        for rel in changed:
            if rel in committed_stats:
                diff_lines += committed_stats[rel]
            elif rel in a_num:
                diff_lines += abs(a_num[rel] - b_num.get(rel, 0))
            elif rel in a_dirty:
                if rel in b_dirty:
                    diff_lines += max(1, abs(a_dirty[rel].get("lines", 0) - b_dirty[rel].get("lines", 0)))
                else:
                    diff_lines += max(1, a_dirty[rel].get("lines", 0))
            else:
                diff_lines += 1
    else:
        scope_check = "partial"
        b_files = before.get("files", {})
        a_files = after.get("files", {})
        for rel, meta in a_files.items():
            if rel not in b_files or b_files[rel] != meta:
                changed.add(rel)
                fp = _file_fingerprint(ws / rel)
                diff_lines += max(1, fp.get("lines", 1)) if fp else 1
        for rel in b_files:
            if rel not in a_files:
                changed.add(rel)
                diff_lines += 1

    changed_sorted = sorted(changed)
    if mode in READ_ONLY_MODES:
        out_of_scope = list(changed_sorted)
    else:
        out_of_scope = [rel for rel in changed_sorted if not path_matches_scope(rel, write_scope)]

    return ScopeDiff(
        changed_files=tuple(changed_sorted),
        out_of_scope_files=tuple(out_of_scope),
        scope_violation=bool(out_of_scope),
        workspace_untouched=(len(changed_sorted) == 0),
        scope_check=scope_check,
        diff_lines=diff_lines,
    )


def check_resolved_models(
    lane_id: str,
    lane_spec: Mapping[str, Any],
    resolved_models: Sequence[str] | None,
) -> ModelCheckResult:
    """Validate resolved_models against expect_model and model_locked."""
    models = [str(m) for m in (resolved_models or ()) if isinstance(m, str) and m.strip()]
    if not models:
        return ModelCheckResult(
            ok=True,
            status="model_unconfirmed",
            error_code=None,
            reason="resolved_models empty; model identity unconfirmed",
        )

    expect = lane_spec.get("expect_model")
    if not expect:
        return ModelCheckResult(ok=True, status="ok", error_code=None)

    expect_l = str(expect).lower()
    locked = bool(lane_spec.get("model_locked"))

    if locked:
        mismatched = [m for m in models if expect_l not in m.lower()]
        if mismatched:
            return ModelCheckResult(
                ok=False,
                status="model_mismatch",
                error_code="model_mismatch",
                reason=f"locked lane {lane_id!r} requires {expect!r}; got {models}",
            )
        return ModelCheckResult(ok=True, status="ok", error_code=None)

    if any(expect_l in m.lower() for m in models):
        return ModelCheckResult(ok=True, status="ok", error_code=None)

    return ModelCheckResult(
        ok=False,
        status="model_mismatch",
        error_code="model_mismatch",
        reason=f"lane {lane_id!r} expected model containing {expect!r}; got {models}",
    )


def detect_check_script_changed(
    changed_files: Sequence[str],
    requested_checks: Sequence[Mapping[str, Any]],
    check_definitions: Mapping[str, Mapping[str, Any]],
    *,
    packet_workspace: str | Path,
    effective_workspace: str | Path,
) -> bool:
    """Return True if any changed file matches a script/file referenced by a requested check."""
    if not changed_files or not requested_checks:
        return False

    changed_norm = {_norm_rel_scope(f) for f in changed_files if f}
    ws_eff = Path(effective_workspace).resolve()
    ws_pkt = Path(packet_workspace).resolve()

    for req in requested_checks:
        name = req.get("name")
        if not name or name not in check_definitions:
            continue
        defn = check_definitions[name]
        cwd_raw = defn.get("cwd")
        check_cwd = resolve_check_cwd(cwd_raw, packet_workspace=ws_pkt, effective_workspace=ws_eff)
        for token in defn.get("argv", ()):
            if not isinstance(token, str) or not token or token.startswith("-"):
                continue
            cand = Path(token)
            resolved_candidates: list[Path] = []
            if cand.is_absolute():
                resolved_candidates.append(cand.resolve())
            else:
                resolved_candidates.append((check_cwd / cand).resolve())
                resolved_candidates.append((ws_eff / cand).resolve())
            for rc in resolved_candidates:
                for base in (ws_eff, ws_pkt):
                    try:
                        rel = _norm_rel_scope(rc.relative_to(base).as_posix())
                    except ValueError:
                        continue
                    if rel in changed_norm:
                        return True
            token_norm = _norm_rel_scope(token)
            if token_norm in changed_norm:
                return True
    return False


def resolve_check_cwd(
    cwd_raw: str | None,
    *,
    packet_workspace: Path,
    effective_workspace: Path,
) -> Path:
    """Resolve a named check's cwd inside effective_workspace (rebasing worktrees)."""
    if not cwd_raw or str(cwd_raw).strip() in (".", ""):
        return effective_workspace
    p = Path(cwd_raw)
    if not p.is_absolute():
        return (effective_workspace / p).resolve()
    try:
        rel = p.resolve().relative_to(packet_workspace.resolve())
        return (effective_workspace / rel).resolve()
    except ValueError:
        return p.resolve()
