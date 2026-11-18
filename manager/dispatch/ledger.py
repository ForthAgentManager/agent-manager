"""Append-only event ledger (ledger.v1), folding, legacy importers, and report aggregation (Phase P4)."""

from __future__ import annotations

import collections
import datetime as dt
import json
from pathlib import Path
import statistics
from typing import Any, Iterable, Mapping, Sequence

from .pools import format_utc_iso, parse_iso_datetime, utc_now
from .schema import validate_json
from .state import dispatch_lock

OUTCOME_MAP: dict[str, str] = {
    "clean": "pass",
    "pass": "pass",
    "reasoning": "reasoning_failure",
    "reasoning_failure": "reasoning_failure",
    "scope": "scope_failure",
    "scope_failure": "scope_failure",
    "handback": "handback",
    "infrastructure_failure": "infrastructure_failure",
    "quota": "quota",
    "unverified": "unverified",
}

CANONICAL_FOLDED_FIELDS = (
    "time",
    "host",
    "packet_id",
    "attempt_id",
    "parent_id",
    "shape",
    "mode",
    "lane",
    "model",
    "resolved_models",
    "pool",
    "kind",
    "workspace",
    "write_scope",
    "changed_files",
    "hub_job",
    "decision",
    "status",
    "error_code",
    "seconds",
    "tokens_in",
    "tokens_out",
    "usd",
    "pool_state_after",
    "checks",
    "check_script_changed",
    "scope_check",
    "review_verdict",
    "outcome",
    "outcome_by",
    "outcome_note",
    "imported",
    "source",
    "source_id",
)

_PROVIDER_POOL_MAP = {
    "codex": "chatgpt",
    "openai": "chatgpt",
    "claude": "anthropic",
    "anthropic": "anthropic",
    "agy": "google",
    "google": "google",
    "vibe": "mistral",
    "mistral": "mistral",
    "localscout": "local",
    "qwen": "local",
}


def normalize_outcome(raw: Any) -> str | None:
    """Map legacy and current outcome strings to canonical ledger.v1 outcome enums."""
    if not isinstance(raw, str):
        return None
    return OUTCOME_MAP.get(raw.strip().lower())


def _safe_iso(raw: Any, fallback: str) -> str:
    if isinstance(raw, str) and raw.strip():
        try:
            return format_utc_iso(parse_iso_datetime(raw))
        except ValueError:
            return raw.strip()
    return fallback


def append_event(
    ledger_path: Path,
    event_data: Mapping[str, Any],
    *,
    state_dir: Path | None = None,
    validate: bool = True,
) -> dict[str, Any]:
    """Validate and append one ledger.v1 event under dispatch.lock."""
    payload = dict(event_data)
    payload.setdefault("schema", "ledger.v1")
    if validate:
        validate_json(payload, "ledger.v1.json")

    lock_target = state_dir or ledger_path.parent
    line = json.dumps(payload, separators=(",", ":"), ensure_ascii=False) + "\n"
    with dispatch_lock(lock_target):
        ledger_path.parent.mkdir(parents=True, exist_ok=True)
        with ledger_path.open("a", encoding="utf-8", newline="\n") as f:
            f.write(line)
            f.flush()
    return payload


def read_events(ledger_path: Path) -> list[dict[str, Any]]:
    """Read all valid JSON objects from a ledger.jsonl file."""
    if not ledger_path.is_file():
        return []
    events: list[dict[str, Any]] = []
    for raw in ledger_path.read_text(encoding="utf-8", errors="replace").splitlines():
        s = raw.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
        except ValueError:
            continue
        if isinstance(obj, dict):
            events.append(obj)
    return events


def fold_events(
    events: Iterable[Mapping[str, Any]],
    *,
    key_by_host: bool = False,
) -> list[dict[str, Any]]:
    """Fold event stream per attempt_id (later non-null fields override earlier ones)."""
    folded: dict[Any, dict[str, Any]] = {}
    for ev in events:
        attempt_id = ev.get("attempt_id")
        if not isinstance(attempt_id, str) or not attempt_id:
            continue
        host = str(ev.get("host") or "unknown")
        key = (host, attempt_id) if key_by_host else attempt_id
        rec = folded.get(key)
        if rec is None:
            rec = {field: None for field in CANONICAL_FOLDED_FIELDS}
            rec["attempt_id"] = attempt_id
            rec["outcome"] = "unverified"
            folded[key] = rec
        for field, value in ev.items():
            if field in ("schema", "event"):
                continue
            if value is not None or field not in rec:
                rec[field] = value
    return list(folded.values())


def load_folded_attempts(ledger_path: Path) -> list[dict[str, Any]]:
    """Load and fold all attempts in a single host's ledger.jsonl."""
    return fold_events(read_events(ledger_path), key_by_host=False)


def packet_history(
    ledger_path: Path,
    packet_id: str,
    *,
    parent_id: str | None = None,
) -> list[dict[str, Any]]:
    """Return folded attempt records for packet_id (and optional parent_id)."""
    target_ids = {packet_id}
    if parent_id:
        target_ids.add(parent_id)
    attempts = [
        rec for rec in load_folded_attempts(ledger_path) if rec.get("packet_id") in target_ids
    ]
    attempts.sort(key=lambda r: str(r.get("time") or ""))
    return attempts


def _existing_import_index(ledger_path: Path) -> tuple[set[tuple[str, str]], set[str]]:
    keys: set[tuple[str, str]] = set()
    attempt_ids: set[str] = set()
    for ev in read_events(ledger_path):
        src = ev.get("source")
        sid = ev.get("source_id")
        if isinstance(src, str) and src and isinstance(sid, str) and sid:
            keys.add((src, sid))
        aid = ev.get("attempt_id")
        if isinstance(aid, str) and aid:
            attempt_ids.add(aid)
    return keys, attempt_ids


def _append_imported_batch(
    ledger_path: Path,
    events: Sequence[dict[str, Any]],
    *,
    state_dir: Path | None = None,
    dry_run: bool = False,
) -> int:
    if not events:
        return 0
    for ev in events:
        ev.setdefault("schema", "ledger.v1")
        validate_json(ev, "ledger.v1.json")
    if dry_run:
        return len(events)
    lock_target = state_dir or ledger_path.parent
    with dispatch_lock(lock_target):
        ledger_path.parent.mkdir(parents=True, exist_ok=True)
        with ledger_path.open("a", encoding="utf-8", newline="\n") as f:
            for ev in events:
                f.write(json.dumps(ev, separators=(",", ":"), ensure_ascii=False) + "\n")
            f.flush()
    return len(events)


def import_hub_jobs(
    ledger_path: Path,
    hub_jobs_dir: Path,
    *,
    host_name: str,
    lanes_data: Mapping[str, Any] | None = None,
    state_dir: Path | None = None,
    dry_run: bool = False,
) -> dict[str, int]:
    """Import worker-hub job.json records idempotently."""
    if not hub_jobs_dir.is_dir():
        return {"imported": 0, "skipped": 0}
    existing_keys, existing_attempts = _existing_import_index(ledger_path)
    now_iso = format_utc_iso(utc_now())
    lanes_cfg = (lanes_data or {}).get("lanes", {})
    to_write: list[dict[str, Any]] = []
    skipped = 0

    for job_file in sorted(hub_jobs_dir.glob("*/job.json")):
        try:
            rec = json.loads(job_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(rec, dict):
            continue
        job_id = str(rec.get("id") or job_file.parent.name)
        if ("worker_hub", job_id) in existing_keys:
            skipped += 1
            continue
        did = rec.get("dispatch_id")
        if isinstance(did, str) and did in existing_attempts:
            skipped += 1
            continue

        lane = rec.get("lane")
        provider = str(rec.get("provider") or "").lower()
        pool = lanes_cfg[lane].get("pool") if isinstance(lane, str) and lane in lanes_cfg else _PROVIDER_POOL_MAP.get(provider)
        ts = _safe_iso(rec.get("finished_at") or rec.get("started_at") or rec.get("created_at"), now_iso)
        resolved = rec.get("resolved_models")
        resolved_list = [str(m) for m in resolved] if isinstance(resolved, list) else None
        elapsed = rec.get("elapsed_seconds")
        seconds = float(elapsed) if isinstance(elapsed, (int, float)) and elapsed >= 0 else None

        reviews = rec.get("reviews") if isinstance(rec.get("reviews"), list) else []
        latest_rev = reviews[-1] if reviews and isinstance(reviews[-1], dict) else None
        outcome = normalize_outcome(latest_rev.get("outcome")) if latest_rev else "unverified"
        outcome_note = None
        if latest_rev:
            ver = str(latest_rev.get("verification") or "").strip()
            nts = str(latest_rev.get("notes") or "").strip()
            outcome_note = f"{ver}; {nts}".strip("; ") if (ver or nts) else None

        attempt_id = f"hub:{job_id}"
        ev: dict[str, Any] = {
            "schema": "ledger.v1",
            "time": ts,
            "host": host_name,
            "packet_id": attempt_id,
            "attempt_id": attempt_id,
            "event": "finished",
            "lane": str(lane) if lane else None,
            "model": str(rec.get("requested_model")) if rec.get("requested_model") else None,
            "resolved_models": resolved_list,
            "pool": pool,
            "kind": "work",
            "workspace": str(rec.get("workspace")) if rec.get("workspace") else None,
            "hub_job": job_id,
            "status": str(rec.get("status")) if rec.get("status") else None,
            "seconds": seconds,
            "tokens_in": None,
            "tokens_out": None,
            "usd": None,
            "outcome": outcome or "unverified",
            "outcome_note": outcome_note,
            "imported": True,
            "source": "worker_hub",
            "source_id": job_id,
        }
        to_write.append(ev)
        existing_keys.add(("worker_hub", job_id))

    count = _append_imported_batch(ledger_path, to_write, state_dir=state_dir, dry_run=dry_run)
    return {"imported": count, "skipped": skipped}


def _map_terra_lane(model: str | None, effort: str | None) -> str:
    m = (model or "").lower()
    e = (effort or "").lower()
    if "luna" in m:
        return "luna"
    if e == "medium":
        return "terra-medium"
    if e in ("xhigh", "max"):
        return "terra-xhigh"
    return "terra"


def _map_terra_mode(tool: str | None) -> str | None:
    t = (tool or "").lower()
    if "review" in t:
        return "review"
    if "patch" in t:
        return "patch"
    if "implement" in t:
        return "implement"
    if "analyze" in t or t == "smoke":
        return "analyze"
    return None


def import_terra_audit(
    ledger_path: Path,
    audit_path: Path,
    *,
    host_name: str,
    state_dir: Path | None = None,
    dry_run: bool = False,
) -> dict[str, int]:
    """Import .terra-worker/audit.jsonl call and note rows idempotently."""
    if not audit_path.is_file():
        return {"imported": 0, "skipped": 0}
    existing_keys, _ = _existing_import_index(ledger_path)
    now_iso = format_utc_iso(utc_now())
    to_write: list[dict[str, Any]] = []
    skipped = 0

    for idx, raw in enumerate(audit_path.read_text(encoding="utf-8", errors="replace").splitlines(), start=1):
        s = raw.strip()
        if not s:
            continue
        try:
            rec = json.loads(s)
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue
        rtype = rec.get("type")
        call_id = str(rec.get("call_id") or f"line-{idx}")
        attempt_id = f"terra:{call_id}"
        ts = _safe_iso(rec.get("ts"), now_iso)

        if rtype == "call":
            sid = call_id
            if ("terra_audit", sid) in existing_keys:
                skipped += 1
                continue
            usage = rec.get("usage") if isinstance(rec.get("usage"), dict) else {}
            tin = usage.get("input_tokens")
            tout = usage.get("output_tokens")
            dur_ms = rec.get("duration_ms")
            seconds = round(float(dur_ms) / 1000.0, 3) if isinstance(dur_ms, (int, float)) and dur_ms >= 0 else None
            ret_model = rec.get("model_returned")
            resolved = [str(ret_model)] if isinstance(ret_model, str) and ret_model else None
            ev: dict[str, Any] = {
                "schema": "ledger.v1",
                "time": ts,
                "host": host_name,
                "packet_id": attempt_id,
                "attempt_id": attempt_id,
                "event": "finished",
                "mode": _map_terra_mode(rec.get("tool")),
                "lane": _map_terra_lane(rec.get("model"), rec.get("effort")),
                "model": str(rec.get("model")) if rec.get("model") else None,
                "resolved_models": resolved,
                "pool": "chatgpt",
                "kind": "work",
                "status": str(rec.get("status")) if rec.get("status") else None,
                "error_code": str(rec.get("error_code")) if rec.get("error_code") else None,
                "seconds": seconds,
                "tokens_in": tin if isinstance(tin, int) and not isinstance(tin, bool) else None,
                "tokens_out": tout if isinstance(tout, int) and not isinstance(tout, bool) else None,
                "usd": None,
                "outcome": "unverified",
                "imported": True,
                "source": "terra_audit",
                "source_id": sid,
            }
            to_write.append(ev)
            existing_keys.add(("terra_audit", sid))
        elif rtype == "note":
            sid = f"{call_id}:note:{idx}"
            if ("terra_audit_note", sid) in existing_keys:
                skipped += 1
                continue
            ev = {
                "schema": "ledger.v1",
                "time": ts,
                "host": host_name,
                "packet_id": attempt_id,
                "attempt_id": attempt_id,
                "event": "noted",
                "outcome": normalize_outcome(rec.get("outcome")) or "unverified",
                "outcome_note": str(rec.get("text")) if rec.get("text") else None,
                "imported": True,
                "source": "terra_audit_note",
                "source_id": sid,
            }
            to_write.append(ev)
            existing_keys.add(("terra_audit_note", sid))

    count = _append_imported_batch(ledger_path, to_write, state_dir=state_dir, dry_run=dry_run)
    return {"imported": count, "skipped": skipped}


def _map_agy_mode(mode: str | None) -> str | None:
    m = (mode or "").lower()
    if m == "edit":
        return "implement"
    if m in ("analyze", "review", "patch", "implement", "extract", "plan", "compress"):
        return m
    return None


def import_agy_ledger(
    ledger_path: Path,
    agy_ledger_path: Path,
    *,
    host_name: str,
    state_dir: Path | None = None,
    dry_run: bool = False,
) -> dict[str, int]:
    """Import .agy-worker/ledger.jsonl entries idempotently."""
    if not agy_ledger_path.is_file():
        return {"imported": 0, "skipped": 0}
    existing_keys, _ = _existing_import_index(ledger_path)
    now_iso = format_utc_iso(utc_now())
    to_write: list[dict[str, Any]] = []
    skipped = 0

    for idx, raw in enumerate(agy_ledger_path.read_text(encoding="utf-8", errors="replace").splitlines(), start=1):
        s = raw.strip()
        if not s:
            continue
        try:
            rec = json.loads(s)
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue
        job_id = str(rec.get("job") or f"line-{idx}")
        attempt_id = f"agyw:{job_id}"
        ts = _safe_iso(rec.get("date"), now_iso)
        is_note_only = "mode" not in rec and "lane" not in rec and ("parent_outcome" in rec or "text" in rec)

        if is_note_only:
            sid = f"{job_id}:note:{idx}"
            if ("agy_worker_note", sid) in existing_keys:
                skipped += 1
                continue
            ev: dict[str, Any] = {
                "schema": "ledger.v1",
                "time": ts,
                "host": host_name,
                "packet_id": attempt_id,
                "attempt_id": attempt_id,
                "event": "noted",
                "outcome": normalize_outcome(rec.get("parent_outcome")) or "unverified",
                "outcome_note": str(rec.get("text")) if rec.get("text") else None,
                "imported": True,
                "source": "agy_worker_note",
                "source_id": sid,
            }
            to_write.append(ev)
            existing_keys.add(("agy_worker_note", sid))
            continue

        sid = f"{job_id}:{idx}"
        if ("agy_worker", sid) in existing_keys:
            skipped += 1
            continue
        tot_tok = rec.get("total_tokens")
        tin = tot_tok if isinstance(tot_tok, int) and not isinstance(tot_tok, bool) and tot_tok >= 0 else None
        dur = rec.get("duration_s")
        seconds = float(dur) if isinstance(dur, (int, float)) and dur >= 0 else None
        m_res = rec.get("model_resolved")
        resolved = [str(m_res)] if isinstance(m_res, str) and m_res else None
        ev = {
            "schema": "ledger.v1",
            "time": ts,
            "host": host_name,
            "packet_id": attempt_id,
            "attempt_id": attempt_id,
            "event": "finished",
            "mode": _map_agy_mode(rec.get("mode")),
            "lane": str(rec.get("lane")) if rec.get("lane") else None,
            "model": str(rec.get("model_requested")) if rec.get("model_requested") else None,
            "resolved_models": resolved,
            "pool": "google",
            "kind": "work",
            "status": str(rec.get("status")) if rec.get("status") else None,
            "seconds": seconds,
            "tokens_in": tin,
            "tokens_out": None,
            "usd": None,
            "outcome": normalize_outcome(rec.get("parent_outcome")) or "unverified",
            "outcome_note": str(rec.get("text")) if rec.get("text") else None,
            "imported": True,
            "source": "agy_worker",
            "source_id": sid,
        }
        to_write.append(ev)
        existing_keys.add(("agy_worker", sid))

    count = _append_imported_batch(ledger_path, to_write, state_dir=state_dir, dry_run=dry_run)
    return {"imported": count, "skipped": skipped}


def import_vibe_ledger(
    ledger_path: Path,
    vibe_ledger_path: Path,
    *,
    host_name: str,
    state_dir: Path | None = None,
    dry_run: bool = False,
) -> dict[str, int]:
    """Import .vibe-worker/ledger.jsonl entries idempotently."""
    if not vibe_ledger_path.is_file():
        return {"imported": 0, "skipped": 0}
    existing_keys, _ = _existing_import_index(ledger_path)
    now_iso = format_utc_iso(utc_now())
    to_write: list[dict[str, Any]] = []
    skipped = 0

    for idx, raw in enumerate(vibe_ledger_path.read_text(encoding="utf-8", errors="replace").splitlines(), start=1):
        s = raw.strip()
        if not s:
            continue
        try:
            rec = json.loads(s)
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue
        job_id = str(rec.get("job_id") or f"line-{idx}")
        if ("vibe_worker", job_id) in existing_keys:
            skipped += 1
            continue
        raw_mode = str(rec.get("mode") or "").lower()
        mode_map = {
            "edit_snapshot": "implement",
            "analyze": "analyze",
            "review": "review",
            "extract": "extract",
        }
        lane_map = {
            "edit_snapshot": "mistral.analyze",
            "analyze": "mistral.analyze",
            "review": "mistral.review",
            "extract": "mistral.extract",
        }
        tin = rec.get("prompt_tokens")
        tout = rec.get("completion_tokens")
        cost = rec.get("cost_usd")
        attempt_id = f"vibe:{job_id}"
        ev: dict[str, Any] = {
            "schema": "ledger.v1",
            "time": _safe_iso(rec.get("timestamp_utc"), now_iso),
            "host": host_name,
            "packet_id": attempt_id,
            "attempt_id": attempt_id,
            "event": "finished",
            "mode": mode_map.get(raw_mode),
            "lane": lane_map.get(raw_mode, "mistral.analyze"),
            "pool": "mistral",
            "kind": "work",
            "status": str(rec.get("status")) if rec.get("status") else None,
            "tokens_in": tin if isinstance(tin, int) and not isinstance(tin, bool) and tin >= 0 else None,
            "tokens_out": tout if isinstance(tout, int) and not isinstance(tout, bool) and tout >= 0 else None,
            "usd": float(cost) if isinstance(cost, (int, float)) and not isinstance(cost, bool) and cost >= 0 else None,
            "outcome": "unverified",
            "imported": True,
            "source": "vibe_worker",
            "source_id": job_id,
        }
        to_write.append(ev)
        existing_keys.add(("vibe_worker", job_id))

    count = _append_imported_batch(ledger_path, to_write, state_dir=state_dir, dry_run=dry_run)
    return {"imported": count, "skipped": skipped}


def import_localscout_calls(
    ledger_path: Path,
    model_calls_path: Path,
    *,
    host_name: str,
    state_dir: Path | None = None,
    dry_run: bool = False,
) -> dict[str, int]:
    """Import LocalScout runtime/model-calls.jsonl summarized per (day, lane) idempotently."""
    if not model_calls_path.is_file():
        return {"imported": 0, "skipped": 0}
    existing_keys, _ = _existing_import_index(ledger_path)

    class_to_lane = {
        "compress": ("local.compress", "compress"),
        "plan": ("local.plan", "plan"),
        "review": ("local.review", "review"),
        "generate": ("local.forth", "forth_define"),
    }
    buckets: dict[tuple[str, str], dict[str, Any]] = {}
    for raw in model_calls_path.read_text(encoding="utf-8", errors="replace").splitlines():
        s = raw.strip()
        if not s:
            continue
        try:
            rec = json.loads(s)
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue
        utc_str = str(rec.get("utc") or "")
        try:
            day_str = parse_iso_datetime(utc_str).date().isoformat()
        except ValueError:
            continue
        tclass = str(rec.get("task_class") or "compress").lower()
        lane, mode = class_to_lane.get(tclass, (f"local.{tclass}", None))
        b = buckets.setdefault(
            (day_str, lane),
            {
                "mode": mode,
                "calls": 0,
                "ok": 0,
                "errors": 0,
                "tokens_in": 0,
                "has_tin": False,
                "tokens_out": 0,
                "has_tout": False,
                "wall_s": 0.0,
                "models": set(),
            },
        )
        b["calls"] += 1
        if rec.get("ok") is True:
            b["ok"] += 1
        else:
            b["errors"] += 1
        pt = rec.get("prompt_tokens")
        if isinstance(pt, int) and not isinstance(pt, bool) and pt >= 0:
            b["tokens_in"] += pt
            b["has_tin"] = True
        ot = rec.get("output_tokens")
        if isinstance(ot, int) and not isinstance(ot, bool) and ot >= 0:
            b["tokens_out"] += ot
            b["has_tout"] = True
        ws = rec.get("wall_s")
        if isinstance(ws, (int, float)) and not isinstance(ws, bool) and ws >= 0:
            b["wall_s"] += float(ws)
        if rec.get("model"):
            b["models"].add(str(rec["model"]))

    to_write: list[dict[str, Any]] = []
    skipped = 0
    for (day_str, lane), b in sorted(buckets.items()):
        sid = f"{day_str}:{lane}"
        if ("localscout_daily", sid) in existing_keys:
            skipped += 1
            continue
        attempt_id = f"localscout-daily:{sid}"
        to_write.append(
            {
                "schema": "ledger.v1",
                "time": f"{day_str}T23:59:59Z",
                "host": host_name,
                "packet_id": attempt_id,
                "attempt_id": attempt_id,
                "event": "finished",
                "mode": b["mode"],
                "lane": lane,
                "resolved_models": sorted(b["models"]) or None,
                "pool": "local",
                "kind": "work",
                "status": "completed",
                "seconds": round(b["wall_s"], 3),
                "tokens_in": b["tokens_in"] if b["has_tin"] else None,
                "tokens_out": b["tokens_out"] if b["has_tout"] else None,
                "usd": None,
                "outcome": "unverified",
                "outcome_note": f"daily_summary: calls={b['calls']} ok={b['ok']} errors={b['errors']}",
                "imported": True,
                "source": "localscout_daily",
                "source_id": sid,
            }
        )
        existing_keys.add(("localscout_daily", sid))

    count = _append_imported_batch(ledger_path, to_write, state_dir=state_dir, dry_run=dry_run)
    return {"imported": count, "skipped": skipped}


def import_all_sources(
    ledger_path: Path,
    *,
    host_name: str,
    lanes_data: Mapping[str, Any] | None = None,
    state_dir: Path | None = None,
    hub_jobs_dir: Path | None = None,
    terra_audit_path: Path | None = None,
    agy_ledger_path: Path | None = None,
    vibe_ledger_path: Path | None = None,
    localscout_calls_path: Path | None = None,
    dry_run: bool = False,
) -> dict[str, dict[str, int]]:
    """Run all configured legacy importers and return per-source imported/skipped counts."""
    summary: dict[str, dict[str, int]] = {}
    if hub_jobs_dir is not None:
        summary["worker_hub"] = import_hub_jobs(
            ledger_path,
            hub_jobs_dir,
            host_name=host_name,
            lanes_data=lanes_data,
            state_dir=state_dir,
            dry_run=dry_run,
        )
    if terra_audit_path is not None:
        summary["terra_audit"] = import_terra_audit(
            ledger_path, terra_audit_path, host_name=host_name, state_dir=state_dir, dry_run=dry_run
        )
    if agy_ledger_path is not None:
        summary["agy_worker"] = import_agy_ledger(
            ledger_path, agy_ledger_path, host_name=host_name, state_dir=state_dir, dry_run=dry_run
        )
    if vibe_ledger_path is not None:
        summary["vibe_worker"] = import_vibe_ledger(
            ledger_path, vibe_ledger_path, host_name=host_name, state_dir=state_dir, dry_run=dry_run
        )
    if localscout_calls_path is not None:
        summary["localscout_daily"] = import_localscout_calls(
            ledger_path, localscout_calls_path, host_name=host_name, state_dir=state_dir, dry_run=dry_run
        )
    return summary


def _summarize_group(
    records: Sequence[Mapping[str, Any]],
    *,
    pool_totals: Mapping[str, int],
    total_calls: int,
) -> dict[str, Any]:
    calls = len(records)
    reviewed_recs = [r for r in records if r.get("outcome") not in (None, "unverified")]
    reviewed = len(reviewed_recs)
    clean_count = sum(1 for r in reviewed_recs if r.get("outcome") == "pass")
    clean_rate = round(clean_count / reviewed, 4) if reviewed > 0 else None
    unreviewed = calls - reviewed

    secs = [
        float(r["seconds"])
        for r in records
        if isinstance(r.get("seconds"), (int, float)) and not isinstance(r.get("seconds"), bool)
    ]
    median_s = round(statistics.median(secs), 3) if secs else None

    usd_vals = [
        float(r["usd"])
        for r in records
        if isinstance(r.get("usd"), (int, float)) and not isinstance(r.get("usd"), bool)
    ]
    total_usd = round(sum(usd_vals), 6)

    error_codes: collections.Counter[str] = collections.Counter()
    pools_seen: collections.Counter[str] = collections.Counter()
    for r in records:
        ec = r.get("error_code")
        if isinstance(ec, str) and ec:
            error_codes[ec] += 1
        pool = r.get("pool")
        if isinstance(pool, str) and pool:
            pools_seen[pool] += 1

    pool_share: dict[str, float] = {}
    for pool_name, cnt in sorted(pools_seen.items()):
        denom = pool_totals.get(pool_name, 0)
        if denom > 0:
            pool_share[pool_name] = round(cnt / denom, 4)

    return {
        "calls": calls,
        "reviewed": reviewed,
        "clean_count": clean_count,
        "clean_rate": clean_rate,
        "unreviewed": unreviewed,
        "median_seconds": median_s,
        "total_usd": total_usd,
        "overall_share": round(calls / total_calls, 4) if total_calls > 0 else 0.0,
        "pool_share": pool_share,
        "error_codes": dict(sorted(error_codes.items())),
    }


def generate_report(
    ledger_path: Path,
    *,
    peer_ledgers: Sequence[str | Path] = (),
) -> dict[str, Any]:
    """Fold local and reachable peer ledgers into per-lane and per-shape report metrics."""
    all_events: list[dict[str, Any]] = []
    local_events = read_events(ledger_path)
    all_events.extend(local_events)

    peer_status: list[dict[str, Any]] = []
    for raw_peer in peer_ledgers:
        peer_path = Path(raw_peer)
        if not peer_path.is_file():
            peer_status.append({"path": str(peer_path), "reachable": False, "reason": "missing_or_unreachable"})
            continue
        try:
            peer_events = read_events(peer_path)
        except OSError as exc:
            peer_status.append({"path": str(peer_path), "reachable": False, "reason": str(exc)})
            continue
        all_events.extend(peer_events)
        peer_status.append({"path": str(peer_path), "reachable": True, "events": len(peer_events)})

    attempts = fold_events(all_events, key_by_host=True)
    total_calls = len(attempts)
    pool_totals: collections.Counter[str] = collections.Counter()
    by_lane_groups: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    by_shape_groups: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)

    for rec in attempts:
        pool = rec.get("pool")
        if isinstance(pool, str) and pool:
            pool_totals[pool] += 1
        lane_key = str(rec.get("lane") or "unknown")
        by_lane_groups[lane_key].append(rec)
        shape_val = rec.get("shape")
        shape_key = str(shape_val) if isinstance(shape_val, int) else "unknown"
        by_shape_groups[shape_key].append(rec)

    by_lane = {
        lane: _summarize_group(recs, pool_totals=pool_totals, total_calls=total_calls)
        for lane, recs in sorted(by_lane_groups.items())
    }
    by_shape = {
        shape: _summarize_group(recs, pool_totals=pool_totals, total_calls=total_calls)
        for shape, recs in sorted(
            by_shape_groups.items(),
            key=lambda kv: (0, int(kv[0])) if kv[0].isdigit() else (1, 0),
        )
    }

    unreviewed = sum(1 for r in attempts if r.get("outcome") in (None, "unverified"))
    hosts = sorted({str(r.get("host") or "unknown") for r in attempts})

    return {
        "local_ledger": str(ledger_path),
        "local_events": len(local_events),
        "peer_ledgers": peer_status,
        "hosts": hosts,
        "total_attempts": total_calls,
        "unreviewed": unreviewed,
        "pool_totals": dict(sorted(pool_totals.items())),
        "by_lane": by_lane,
        "by_shape": by_shape,
    }
