"""Cross-process locking, atomic writes, slot reservations, worktrees, and stale reaping (Phase P4)."""

from __future__ import annotations

from contextlib import contextmanager
import datetime as dt
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import time
from typing import Any, Iterator

from .pools import format_utc_iso, parse_iso_datetime, utc_now

_WINDOWS_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_WINDOWS_STILL_ACTIVE = 259
_WINDOWS_ERROR_ACCESS_DENIED = 5
_BOOT_TOLERANCE_SECONDS = 60.0

_THREAD_LOCKS_GUARD = threading.Lock()
_THREAD_RLOCKS: dict[str, threading.RLock] = {}
_THREAD_STATE = threading.local()


class LockTimeoutError(TimeoutError):
    """Raised when acquiring dispatch.lock exceeds its timeout."""


def _resolve_lock_path(target: Path) -> Path:
    if target.name.endswith(".lock"):
        return target
    return target / "dispatch.lock"


def _get_thread_rlock(key: str) -> threading.RLock:
    with _THREAD_LOCKS_GUARD:
        rlock = _THREAD_RLOCKS.get(key)
        if rlock is None:
            rlock = threading.RLock()
            _THREAD_RLOCKS[key] = rlock
        return rlock


def _held_depths() -> dict[str, int]:
    depths = getattr(_THREAD_STATE, "depths", None)
    if depths is None:
        depths = {}
        _THREAD_STATE.depths = depths
    return depths


@contextmanager
def dispatch_lock(target: Path, timeout_s: float = 30.0) -> Iterator[None]:
    """Acquire a short cross-process file lock (msvcrt on Windows, fcntl on POSIX).

    Re-entrant within the same thread and serialized across threads via an RLock,
    while using OS file locking across processes.
    """
    lock_path = _resolve_lock_path(target)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    key = str(lock_path.resolve())
    rlock = _get_thread_rlock(key)
    depths = _held_depths()

    with rlock:
        current_depth = depths.get(key, 0)
        if current_depth > 0:
            depths[key] = current_depth + 1
            try:
                yield
            finally:
                depths[key] = current_depth
            return

        deadline = time.monotonic() + timeout_s
        handle = lock_path.open("a+b")
        locked = False
        try:
            while True:
                try:
                    if os.name == "nt":
                        import msvcrt

                        handle.seek(0)
                        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    locked = True
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise LockTimeoutError(
                            f"Timed out acquiring lock {lock_path} after {timeout_s}s"
                        )
                    time.sleep(0.05)
            depths[key] = 1
            yield
        finally:
            depths[key] = 0
            if locked:
                try:
                    if os.name == "nt":
                        import msvcrt

                        handle.seek(0)
                        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
            handle.close()


def atomic_write_text(path: Path, text: str) -> None:
    """Write UTF-8 text atomically via a same-directory temp file and os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
            f.flush()
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def atomic_write_json(path: Path, payload: Any) -> None:
    """Serialize payload as formatted JSON and write atomically."""
    atomic_write_text(path, json.dumps(payload, indent=2) + "\n")


def is_pid_alive(pid: int) -> bool:
    """Return True if a process with the given OS PID is currently running."""
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        k32 = ctypes.windll.kernel32
        handle = k32.OpenProcess(_WINDOWS_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return k32.GetLastError() == _WINDOWS_ERROR_ACCESS_DENIED
        try:
            exit_code = ctypes.c_ulong()
            if not k32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return False
            return exit_code.value == _WINDOWS_STILL_ACTIVE
        finally:
            k32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError as exc:
        return not isinstance(exc, ProcessLookupError)


def get_boot_time() -> dt.datetime:
    """Return the approximate UTC datetime of the current OS boot."""
    if os.name == "nt":
        import ctypes

        k32 = ctypes.windll.kernel32
        k32.GetTickCount64.restype = ctypes.c_uint64
        uptime_ms = int(k32.GetTickCount64())
        boot_epoch = time.time() - (uptime_ms / 1000.0)
        return dt.datetime.fromtimestamp(boot_epoch, tz=dt.timezone.utc).replace(microsecond=0)

    proc_stat = Path("/proc/stat")
    if proc_stat.is_file():
        for line in proc_stat.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("btime "):
                try:
                    btime = int(line.split()[1])
                    return dt.datetime.fromtimestamp(btime, tz=dt.timezone.utc)
                except ValueError:
                    break
    return dt.datetime.fromtimestamp(0, tz=dt.timezone.utc)


def _is_boot_stale(recorded_boot: str | None, current_boot: dt.datetime) -> bool:
    if not recorded_boot:
        return False
    try:
        rec_dt = parse_iso_datetime(recorded_boot)
    except ValueError:
        return True
    return rec_dt < (current_boot - dt.timedelta(seconds=_BOOT_TOLERANCE_SECONDS))


def load_lane_pauses(state_dir: Path) -> dict[str, dict[str, Any]]:
    """Load runtime lane pauses (e.g. model_mismatch pauses) from state_dir/lane_pauses.json."""
    path = state_dir / "lane_pauses.json"
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {k: v for k, v in data.items() if isinstance(k, str) and isinstance(v, dict)}


def save_lane_pause(
    state_dir: Path,
    lane_id: str,
    reason: str,
    *,
    job_id: str | None = None,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Persist a runtime lane pause atomically under dispatch.lock."""
    ref_now = (now or utc_now()).astimezone(dt.timezone.utc)
    entry = {
        "lane": lane_id,
        "paused_reason": reason,
        "job": job_id,
        "paused_at": format_utc_iso(ref_now),
    }
    with dispatch_lock(state_dir):
        pauses = load_lane_pauses(state_dir)
        pauses[lane_id] = entry
        atomic_write_json(state_dir / "lane_pauses.json", pauses)
    return entry


def clear_lane_pause(state_dir: Path, lane_id: str) -> bool:
    """Remove a runtime lane pause if present."""
    with dispatch_lock(state_dir):
        pauses = load_lane_pauses(state_dir)
        if lane_id not in pauses:
            return False
        del pauses[lane_id]
        atomic_write_json(state_dir / "lane_pauses.json", pauses)
    return True


def apply_lane_pauses(lanes_data: dict[str, Any], state_dir: Path) -> dict[str, Any]:
    """Return a copy of lanes_data with any runtime lane pauses overlaid."""
    pauses = load_lane_pauses(state_dir)
    if not pauses:
        return lanes_data
    updated = {**lanes_data, "lanes": {k: dict(v) for k, v in lanes_data.get("lanes", {}).items()}}
    for lane_id, pause_info in pauses.items():
        if lane_id in updated["lanes"] and "pseudo" not in updated["lanes"][lane_id]:
            updated["lanes"][lane_id]["state"] = "paused"
            updated["lanes"][lane_id]["paused_reason"] = str(pause_info.get("paused_reason") or "runtime_paused")
    return updated


def reserve_slot(state_dir: Path, reservation: dict[str, Any]) -> Path:
    """Write a running slot reservation atomically (caller should hold dispatch.lock)."""
    attempt_id = str(reservation["attempt_id"])
    running_dir = state_dir / "running"
    running_dir.mkdir(parents=True, exist_ok=True)
    path = running_dir / f"{attempt_id}.json"
    payload = dict(reservation)
    payload.setdefault("runner_pid", os.getpid())
    payload.setdefault("boot_time", format_utc_iso(get_boot_time()))
    atomic_write_json(path, payload)
    return path


def release_slot(state_dir: Path, attempt_id: str) -> bool:
    """Remove a running slot reservation if it exists."""
    path = state_dir / "running" / f"{attempt_id}.json"
    try:
        path.unlink()
        return True
    except FileNotFoundError:
        return False


def list_worktrees(state_dir: Path) -> list[dict[str, Any]]:
    """List existing worktrees under state_dir/worktrees without modifying them."""
    wt_root = state_dir / "worktrees"
    if not wt_root.is_dir():
        return []
    entries: list[dict[str, Any]] = []
    for path in sorted(wt_root.iterdir()):
        if not path.is_dir():
            continue
        branch = f"dispatch/{path.name}"
        entries.append(
            {
                "packet_id": path.name,
                "path": str(path),
                "branch": branch,
            }
        )
    return entries


def ensure_worktree(state_dir: Path, workspace: str | Path, packet_id: str) -> tuple[Path, str]:
    """Create (or reuse if already attached) <state_dir>/worktrees/<packet_id> on branch dispatch/<packet_id>."""
    ws = Path(workspace).resolve()
    wt_root = state_dir / "worktrees"
    wt_root.mkdir(parents=True, exist_ok=True)
    wt_path = wt_root / packet_id
    branch = f"dispatch/{packet_id}"

    if wt_path.exists():
        check = subprocess.run(
            ["git", "-C", str(wt_path), "rev-parse", "--is-inside-work-tree"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if check.returncode == 0 and check.stdout.strip().lower() == "true":
            return wt_path, branch
        raise RuntimeError(f"Worktree path {wt_path} already exists and is not a git worktree")

    branch_exists = subprocess.run(
        ["git", "-C", str(ws), "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    if branch_exists.returncode == 0:
        cmd = ["git", "-C", str(ws), "worktree", "add", str(wt_path), branch]
    else:
        cmd = ["git", "-C", str(ws), "worktree", "add", "-b", branch, str(wt_path), "HEAD"]

    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"Failed to create git worktree {wt_path}: {proc.stderr.strip() or proc.stdout.strip()}")
    return wt_path, branch


def reap_stale_runs(
    state_dir: Path,
    *,
    hub_jobs_dir: Path | None = None,
    host_name: str = "unknown",
    now: dt.datetime | None = None,
    boot_time: dt.datetime | None = None,
) -> list[dict[str, Any]]:
    """Reap dead-PID or prior-boot reservations and stale hub running records under dispatch.lock."""
    from .ledger import append_event

    ref_now = (now or utc_now()).astimezone(dt.timezone.utc)
    now_iso = format_utc_iso(ref_now)
    current_boot = (boot_time or get_boot_time()).astimezone(dt.timezone.utc)
    reaped: list[dict[str, Any]] = []

    with dispatch_lock(state_dir):
        running_dir = state_dir / "running"
        ledger_path = state_dir / "ledger.jsonl"
        reaped_dispatch_ids: set[str] = set()

        if running_dir.is_dir():
            for path in sorted(running_dir.glob("*.json")):
                try:
                    rec = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if not isinstance(rec, dict):
                    continue

                pid = rec.get("runner_pid") if "runner_pid" in rec else rec.get("pid")
                pid_valid = isinstance(pid, int) and not isinstance(pid, bool) and pid > 0
                dead_pid = (not pid_valid) or (not is_pid_alive(int(pid)))
                old_boot = _is_boot_stale(rec.get("boot_time"), current_boot)

                if not (dead_pid or old_boot):
                    continue

                reason = "old_boot" if old_boot and not dead_pid else "dead_pid"
                packet_id = str(rec.get("packet_id") or path.stem.rsplit(".", 1)[0])
                attempt_id = str(rec.get("attempt_id") or path.stem)
                reaped_dispatch_ids.add(attempt_id)

                wt_path = state_dir / "worktrees" / packet_id
                stale_worktree = str(wt_path) if wt_path.is_dir() else None

                crashed_event: dict[str, Any] = {
                    "schema": "ledger.v1",
                    "time": now_iso,
                    "host": host_name,
                    "packet_id": packet_id,
                    "attempt_id": attempt_id,
                    "event": "crashed",
                    "parent_id": rec.get("parent_id"),
                    "shape": rec.get("shape"),
                    "mode": rec.get("mode"),
                    "lane": rec.get("lane"),
                    "model": rec.get("model"),
                    "pool": rec.get("pool"),
                    "kind": rec.get("kind") or "work",
                    "workspace": rec.get("workspace"),
                    "write_scope": rec.get("write_scope"),
                    "hub_job": rec.get("hub_job"),
                    "status": "crashed",
                    "error_code": "dispatcher_died",
                    "outcome": "unverified",
                    "outcome_note": f"reaped stale reservation ({reason}, pid={pid})",
                }
                append_event(ledger_path, crashed_event, state_dir=state_dir)

                hb_reasons = [f"dispatcher_died: reaped stale reservation {attempt_id} ({reason}, pid={pid})"]
                if stale_worktree:
                    hb_reasons.append(f"stale_worktree_preserved: {stale_worktree}")

                result_path = state_dir / "packets" / packet_id / "result.json"
                result_payload = {
                    "packet_id": packet_id,
                    "attempt_id": attempt_id,
                    "status": "handed_back",
                    "action": "handback_to_coordinator",
                    "exit_code": 5,
                    "error_code": "dispatcher_died",
                    "reasons": hb_reasons,
                    "outcome": "unverified",
                    "worktree_path": stale_worktree,
                    "reaped_at": now_iso,
                }
                atomic_write_json(result_path, result_payload)

                try:
                    path.unlink()
                except FileNotFoundError:
                    pass

                reaped.append(
                    {
                        "kind": "reservation",
                        "packet_id": packet_id,
                        "attempt_id": attempt_id,
                        "pid": pid,
                        "reason": reason,
                        "worktree_path": stale_worktree,
                    }
                )

        if hub_jobs_dir is not None and hub_jobs_dir.is_dir():
            for job_file in sorted(hub_jobs_dir.glob("*/job.json")):
                try:
                    job_rec = json.loads(job_file.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if not isinstance(job_rec, dict) or job_rec.get("status") != "running":
                    continue
                rpid = job_rec.get("runner_pid")
                pid_valid = isinstance(rpid, int) and not isinstance(rpid, bool) and rpid > 0
                dead_pid = (not pid_valid) or (not is_pid_alive(int(rpid)))
                old_boot = _is_boot_stale(job_rec.get("started_at"), current_boot)
                if not (dead_pid or old_boot):
                    continue

                reason = "old_boot" if old_boot and not dead_pid else "dead_pid"
                did = job_rec.get("dispatch_id")
                job_id = str(job_rec.get("id") or job_file.parent.name)
                job_rec["status"] = "infrastructure_failure"
                job_rec["error"] = f"Runner died mid-run (reaped by dispatcher: {reason})"
                job_rec["finished_at"] = now_iso
                atomic_write_json(job_file, job_rec)

                reaped.append(
                    {
                        "kind": "hub_job",
                        "hub_job": job_id,
                        "dispatch_id": did,
                        "runner_pid": rpid,
                        "reason": reason,
                    }
                )

    return reaped
