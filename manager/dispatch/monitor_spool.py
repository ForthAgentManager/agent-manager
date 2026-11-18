"""SubagentMonitor v1 spool adapter for top-level dispatcher worker lifecycle events (X7)."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import time
from typing import Any, Mapping
import uuid

SCHEMA_VERSION = 1
ADAPTER_ID = "forth-coordinator-dispatch"
HOST_APPLICATION = "forth-coordinator"
_sam_repo_dir_env = os.environ.get("SUBAGENT_MONITOR_REPO_DIR")
DEFAULT_SAM_REPO_DIR = Path(_sam_repo_dir_env) if _sam_repo_dir_env else None

_CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
_PRIVATE_KEY_RE = re.compile(r"-{5}BEGIN [A-Z0-9 ]*PRIVATE KEY-{5}")
_ID_SECRET_PATTERNS = (
    re.compile(r"sk-[A-Za-z0-9_\-]{16,}"),
    re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"AIza[0-9A-Za-z_\-]{30,}"),
    re.compile(r"xox[baprs]-[A-Za-z0-9\-]{10,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"(?i)bearer\s+[A-Za-z0-9._\-]{16,}"),
    re.compile(r"eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}"),
    re.compile(r"(?i)(password|passwd|secret|token|api[_-]?key)\s*[=:]\s*\S+"),
    _PRIVATE_KEY_RE,
)
_TEXT_SECRET_PATTERNS = (
    *_ID_SECRET_PATTERNS,
    re.compile(r"[A-Za-z0-9+/=_\-]{40,}"),
)

_SUCCESS_OUTCOMES = frozenset({"pass", "ok", "completed"})


def format_sam_utc_iso(moment: dt.datetime | None = None) -> str:
    """Format a UTC datetime as ISO-8601 with milliseconds ending in 'Z'."""
    target = moment if moment is not None else dt.datetime.now(dt.timezone.utc)
    if target.tzinfo is None:
        target = target.replace(tzinfo=dt.timezone.utc)
    else:
        target = target.astimezone(dt.timezone.utc)
    return target.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def scrub_sam_text(value: Any, limit: int) -> str | None:
    """Return a single-line, secret-scrubbed, length-bounded display string (or None)."""
    if value is None:
        return None
    text = _CONTROL_RE.sub(" ", str(value))
    text = " ".join(text.split())
    if not text:
        return None
    for pattern in _TEXT_SECRET_PATTERNS:
        text = pattern.sub("[redacted]", text)
    if len(text) > limit:
        text = text[: max(limit - 1, 1)] + "…"
    return text or None


def clean_sam_id(value: Any, limit: int = 200) -> str | None:
    """Normalize an opaque ID without ever exposing credential shapes or exceeding limit."""
    if value is None:
        return None
    text = _CONTROL_RE.sub("", str(value)).strip()
    if not text:
        return None
    if any(pattern.search(text) for pattern in _ID_SECRET_PATTERNS):
        return "redacted-" + hashlib.sha256(text.encode("utf-8")).hexdigest()[:20]
    if len(text) > limit:
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]
        keep = max(limit - len(digest) - 1, 1)
        return f"{text[:keep]}-{digest}"
    return text


def map_agent_family(
    lane: str | None = None,
    pool: str | None = None,
    family: str | None = None,
) -> str:
    """Map dispatcher lane/pool/family strictly into SubagentMonitor's ('gpt', 'claude', 'gemini')."""
    lane_l = (lane or "").strip().lower()
    pool_l = (pool or "").strip().lower()
    fam_l = (family or "").strip().lower()

    if (
        pool_l == "anthropic"
        or fam_l in ("anthropic", "claude")
        or lane_l in ("sonnet", "opus", "planner.opus")
        or "claude" in lane_l
        or "sonnet" in lane_l
        or "opus" in lane_l
    ):
        return "claude"

    if (
        pool_l == "google"
        or fam_l in ("google", "gemini")
        or lane_l == "hydrogen-high"
        or "gemini" in lane_l
        or "agy" in lane_l
        or "hydrogen" in lane_l
    ):
        return "gemini"

    return "gpt"


def resolve_monitor_spool_dir(
    spool_dir: Path | str | None = None,
    *,
    allow_auto: bool = True,
    force: bool = False,
    env: Mapping[str, str] | None = None,
    sam_repo_dir: Path | str | None = DEFAULT_SAM_REPO_DIR,
) -> Path | None:
    """Resolve SubagentMonitor's spool directory, or return None when absent/disabled."""
    try:
        if spool_dir is not None:
            raw = str(spool_dir).strip()
            if raw:
                return Path(raw)

        active_env = os.environ if env is None else env

        env_spool = (active_env.get("DISPATCH_SAM_SPOOL_DIR") or "").strip()
        if env_spool:
            return Path(env_spool)

        sam_home = (active_env.get("SAM_HOME") or "").strip()
        if sam_home:
            return Path(sam_home) / "spool"

        if not allow_auto or (active_env.get("DISPATCH_NO_AUTO_SAM") or "").strip() == "1":
            return None

        local_appdata = (active_env.get("LOCALAPPDATA") or "").strip()
        base_local = Path(local_appdata) if local_appdata else (Path.home() / "AppData" / "Local")
        sam_base = base_local / "SubagentMonitor"
        sam_spool = sam_base / "spool"

        if force:
            return sam_spool

        if sam_spool.is_dir():
            return sam_spool

        if sam_base.is_dir() and (sam_base / "ingest.token").is_file():
            return sam_spool

        if sam_base.is_dir() and sam_repo_dir is not None and Path(sam_repo_dir).exists():
            return sam_spool

        return None
    except OSError:
        return None


def _lifecycle_fields(lifecycle: str, outcome: str | None) -> tuple[str, int, str]:
    key = lifecycle.strip().lower()
    if key == "launched":
        return "launch_started", 20, "running"
    if key == "finished":
        norm_outcome = (outcome or "").strip().lower()
        if norm_outcome in _SUCCESS_OUTCOMES:
            return "completed", 90, "completed"
        return "failed", 90, "failed"
    if key == "handed_back":
        return "cancelled", 90, "cancelled"
    if key == "crashed":
        return "failed", 90, "failed"
    raise ValueError(f"Unsupported monitor spool lifecycle: {lifecycle!r}")


def build_sam_event(
    lifecycle: str,
    *,
    packet_id: str | None,
    attempt_id: str | None,
    lane: str | None = None,
    pool: str | None = None,
    family: str | None = None,
    hub_job: str | None = None,
    title: str | None = None,
    mode: str | None = None,
    shape: int | str | None = None,
    requested_model: str | None = None,
    actual_model: str | None = None,
    outcome: str | None = None,
    error_code: str | None = None,
    error_summary: str | None = None,
    duration_ms: int | None = None,
    project: str | None = None,
    occurred_at: dt.datetime | None = None,
    event_id: str | None = None,
) -> dict[str, Any]:
    """Construct a whitelisted schema_version=1 SubagentMonitor spool event."""
    event_type, sequence, status = _lifecycle_fields(lifecycle, outcome)

    raw_event_id = clean_sam_id(event_id or uuid.uuid4().hex, 80)
    if not raw_event_id or len(raw_event_id) < 8:
        raw_event_id = uuid.uuid4().hex

    clean_attempt = clean_sam_id(attempt_id, 200)
    clean_session = clean_sam_id(packet_id or attempt_id or raw_event_id, 120) or raw_event_id
    clean_subagent = clean_sam_id(hub_job or attempt_id or clean_session, 200) or clean_session
    if not clean_attempt:
        clean_attempt = clean_subagent

    raw_label = title if isinstance(title, str) and title.strip() else None
    if raw_label is None and (mode is not None or shape is not None):
        mode_part = str(mode).strip() if mode else "task"
        shape_part = str(shape) if shape is not None else "-"
        raw_label = f"{mode_part} (shape {shape_part})"

    event: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "event_id": raw_event_id,
        "event_type": event_type,
        "occurred_at_utc": format_sam_utc_iso(occurred_at),
        "adapter_id": ADAPTER_ID,
        "agent_family": map_agent_family(lane=lane, pool=pool, family=family),
        "session_id": clean_session,
        "launch_attempt_id": clean_attempt,
        "subagent_id": clean_subagent,
        "host_application": HOST_APPLICATION,
        "liveness": "lifecycle",
        "sequence": sequence,
        "status": status,
    }

    task_label = scrub_sam_text(raw_label, 80)
    if task_label is not None:
        event["task_label"] = task_label

    clean_project = scrub_sam_text(project, 80)
    if clean_project is not None:
        event["project"] = clean_project

    req_model = scrub_sam_text(requested_model, 80)
    if req_model is not None:
        event["requested_model"] = req_model

    act_model = scrub_sam_text(actual_model, 80)
    if act_model is not None:
        event["actual_model"] = act_model

    if status in ("failed", "cancelled"):
        clean_err_code = scrub_sam_text(error_code, 60)
        if clean_err_code is not None:
            event["error_code"] = clean_err_code
        clean_err_summary = scrub_sam_text(error_summary, 160)
        if clean_err_summary is not None:
            event["error_summary"] = clean_err_summary

    if duration_ms is not None and not isinstance(duration_ms, bool) and duration_ms >= 0:
        event["monotonic_duration_ms"] = int(duration_ms)

    return event


def emit_monitor_spool_event(
    lifecycle: str,
    *,
    spool_dir: Path | str | None = None,
    allow_auto: bool = True,
    force: bool = False,
    env: Mapping[str, str] | None = None,
    **event_kwargs: Any,
) -> Path | None:
    """Build and atomically write a SubagentMonitor spool event; never raises on failure."""
    tmp_path: Path | None = None
    try:
        target_dir = resolve_monitor_spool_dir(
            spool_dir,
            allow_auto=allow_auto,
            force=force,
            env=env,
        )
        if target_dir is None:
            return None

        event = build_sam_event(lifecycle, **event_kwargs)
        target_dir.mkdir(parents=True, exist_ok=True)
        filename = f"{time.time_ns()}-{event['event_id']}.json"
        tmp_path = target_dir / f"{filename}.tmp"
        final_path = target_dir / filename
        payload = json.dumps(event, separators=(",", ":"), ensure_ascii=False)
        tmp_path.write_text(payload, encoding="utf-8")
        os.replace(tmp_path, final_path)
        return final_path
    except Exception:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        return None
