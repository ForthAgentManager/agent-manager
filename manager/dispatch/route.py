"""Deterministic packet router and dry-run I/O shell (Phase P3)."""

from __future__ import annotations

from dataclasses import dataclass
import datetime as dt
import functools
import json
import os
from pathlib import Path
import re
import subprocess
from typing import Any, Collection, Mapping, Sequence

from . import DEFAULT_HOSTS_DIR, DEFAULT_HUB_CONFIG_PATH, DEFAULT_LANES_PATH, HUB_ROOT, PACKAGE_ROOT, SCHEMAS_DIR
from .pools import (
    check_dollar_budget,
    evaluate_all_pools,
    evaluate_pool,
    format_utc_iso,
    load_pools,
    load_runtime_context,
    parse_iso_datetime,
    requires_probe,
    to_decision_snapshot,
    utc_now,
)
from .registry import USER_CHAT_LAUNCHERS, is_pseudo_lane, normalize_route_entry
from .schema import load_schema, validate_against_schema
from .state import apply_lane_pauses, is_pid_alive, reap_stale_runs

READ_ONLY_MODES = frozenset({"compress", "extract", "analyze", "plan", "review"})
EDIT_MODES = frozenset({"patch", "implement"})
DEFAULT_CHECKS_DIR = PACKAGE_ROOT / "checks"
DEFAULT_HUB_JOBS_DIR = Path(os.environ.get("FORTH_AGENT_JOBS_ROOT", str(HUB_ROOT.parent / ".worker-hub" / "jobs")))


@dataclass(frozen=True)
class ConsideredEntry:
    """Single lane evaluation entry in a decision's considered list."""

    lane: str
    status: str
    reason: str | None
    gate: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "lane": self.lane,
            "status": self.status,
            "reason": self.reason,
            "gate": self.gate,
        }


@dataclass(frozen=True)
class Decision:
    """Deterministic routing outcome conforming to decision.v1."""

    action: str
    chosen: str | None
    overridden: bool
    shape: int | None
    host: str
    wake_at: str | None
    reasons: tuple[str, ...]
    considered: tuple[ConsideredEntry, ...]
    pools: dict[str, dict[str, Any]]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": "decision.v1",
            "action": self.action,
            "chosen": self.chosen,
            "overridden": self.overridden,
            "shape": self.shape,
            "host": self.host,
            "wake_at": self.wake_at,
            "reasons": list(self.reasons),
            "considered": [entry.to_dict() for entry in self.considered],
            "pools": self.pools,
        }


@dataclass(frozen=True)
class _Rejection:
    lane: str
    category: str  # structural | waitable | queueable | hard
    reason: str
    wake_at: str | None = None


@functools.lru_cache(maxsize=4)
def _packet_schema(schemas_dir: Path = SCHEMAS_DIR) -> dict[str, Any]:
    return load_schema("packet.v1.json", schemas_dir=schemas_dir)


def _normalize_pools(
    registry: Mapping[str, Any],
    pools: Mapping[str, Any],
    now: dt.datetime,
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    evaluated: dict[str, dict[str, Any]] = {}
    for pool_name, pool_cfg in registry.get("pools", {}).items():
        raw = pools.get(pool_name)
        if isinstance(raw, dict) and "effective_max_concurrency" in raw:
            entry = dict(raw)
            if entry.get("state") == "exhausted" and isinstance(entry.get("until"), str) and entry["until"].strip():
                until_dt = parse_iso_datetime(entry["until"])
                if now >= until_dt:
                    entry = evaluate_pool(pool_name, pool_cfg, entry, now=now)
            evaluated[pool_name] = entry
        else:
            evaluated[pool_name] = evaluate_pool(pool_name, pool_cfg, raw, now=now)
    return evaluated, to_decision_snapshot(evaluated)


def _route_for_shape(registry: Mapping[str, Any], shape: int | None) -> dict[str, Any] | None:
    if shape is None:
        return None
    for item in registry.get("routes", ()):
        if item.get("shape") == shape:
            return item
    return None


def _validate_packet(
    packet: Mapping[str, Any],
    registry: Mapping[str, Any],
    *,
    known_checks: Collection[str] | Mapping[str, Any] | None,
    is_git_repo: bool | None,
) -> list[str]:
    errors = validate_against_schema(dict(packet), _packet_schema(), path="$")
    if errors:
        return errors

    if packet.get("isolation") == "worktree" and is_git_repo is False:
        errors.append("worktree_requires_git: workspace is not a git repository")

    requested_checks = packet.get("checks") or ()
    if requested_checks:
        available = set(known_checks) if known_checks is not None else set()
        for chk in requested_checks:
            name = chk["name"]
            if name not in available:
                errors.append(f"unknown_check: {name}")

    mode = packet["mode"]
    if mode in EDIT_MODES and not packet.get("write_scope"):
        errors.append(f"missing_write_scope: mode {mode!r} requires non-empty write_scope")

    shape = packet.get("shape")
    override = packet.get("route_override")
    if shape is None and not override:
        errors.append("missing_shape: packet has no shape and no route_override")

    if shape is not None:
        route_entry = _route_for_shape(registry, shape)
        if route_entry is None:
            errors.append(f"unknown_shape: {shape}")
        else:
            for req in route_entry.get("requires", ()):
                if not packet.get(req):
                    errors.append(f"missing_required_field: {req}")

    lanes_cfg = registry.get("lanes", {})
    if override is not None:
        override_list = [override] if isinstance(override, str) else list(override)
        for lane_id in override_list:
            if lane_id not in lanes_cfg:
                errors.append(f"unknown_lane_in_route_override: {lane_id}")

    max_rung = packet.get("max_rung")
    if max_rung is not None and max_rung not in lanes_cfg:
        errors.append(f"unknown_max_rung: {max_rung}")

    return errors


def _build_candidates(
    packet: Mapping[str, Any],
    route_entry: Mapping[str, Any] | None,
    lanes_cfg: Mapping[str, Any],
) -> tuple[list[tuple[str, str | None]], list[ConsideredEntry]]:
    override = packet.get("route_override")
    if override is not None:
        raw_entries: Sequence[str | dict[str, Any]] = [override] if isinstance(override, str) else list(override)
    else:
        raw_entries = list(route_entry["lanes"])  # type: ignore[index]

    normalized = [normalize_route_entry(e) for e in raw_entries]
    max_rung = packet.get("max_rung")
    cutoff_idx: int | None = None
    if max_rung is not None:
        for idx, (lane_id, _gate) in enumerate(normalized):
            if lane_id == max_rung:
                cutoff_idx = idx
                break

    candidates: list[tuple[str, str | None]] = []
    skipped: list[ConsideredEntry] = []
    mode = packet["mode"]

    for idx, (lane_id, gate) in enumerate(normalized):
        if cutoff_idx is not None and idx > cutoff_idx:
            skipped.append(ConsideredEntry(lane_id, "skipped", f"beyond_max_rung: {max_rung}", gate))
            continue
        spec = lanes_cfg[lane_id]
        if is_pseudo_lane(spec) or mode in spec.get("modes", ()):
            candidates.append((lane_id, gate))
        else:
            skipped.append(ConsideredEntry(lane_id, "skipped", f"mode_unsupported: {mode}", gate))

    return candidates, skipped


def _is_quota_or_infra_failure(entry: Mapping[str, Any]) -> bool:
    outcome = entry.get("outcome")
    error_code = entry.get("error_code")
    status = entry.get("status")
    return (
        outcome in ("quota", "infrastructure_failure")
        or error_code in ("quota", "quota_exhausted", "infrastructure_failure", "timeout")
        or status in ("quota", "infrastructure_failure", "timeout", "cli_failed")
    )


def _apply_history(
    candidates: list[tuple[str, str | None]],
    history: Sequence[Mapping[str, Any]],
    lanes_cfg: Mapping[str, Any],
) -> tuple[list[tuple[str, str | None]], list[ConsideredEntry], str | None]:
    failed_lanes: set[str] = set()

    for entry in history:
        lane_x = entry.get("lane")
        lane_name = lane_x if isinstance(lane_x, str) and lane_x else ""
        if entry.get("outcome") == "scope_failure" or entry.get("error_code") == "scope_violation":
            return [], [], f"scope_failure_in_history: lane={lane_name or 'unknown'}"

        same_submit = bool(entry.get("same_submit"))
        if same_submit and _is_quota_or_infra_failure(entry):
            changed = entry.get("changed_files")
            if entry.get("workspace_untouched") is False or bool(changed):
                return (
                    [],
                    [],
                    f"workspace_changed_on_failed_attempt: lane={lane_name or 'unknown'}",
                )
            if lane_name:
                failed_lanes.add(lane_name)
            continue

        if entry.get("outcome") == "reasoning_failure":
            if lane_name:
                failed_lanes.add(lane_name)
            continue

        is_self_verifying = bool(
            (lane_name and lanes_cfg.get(lane_name, {}).get("self_verifying"))
            or entry.get("self_verifying")
        )
        if is_self_verifying and (
            entry.get("accepted") is False
            or entry.get("status") in ("not_accepted", "rejected")
            or entry.get("error_code") in ("not_accepted", "acceptance_failed")
        ):
            if lane_name:
                failed_lanes.add(lane_name)

    if not failed_lanes:
        return candidates, [], None

    cutoff = -1
    for idx, (lane_id, _gate) in enumerate(candidates):
        if lane_id in failed_lanes:
            cutoff = idx

    if cutoff < 0:
        return candidates, [], None

    trigger_lane = candidates[cutoff][0]
    skipped: list[ConsideredEntry] = []
    for lane_id, gate in candidates[: cutoff + 1]:
        reason = "history_failed" if lane_id in failed_lanes else f"history_escalated_past: {trigger_lane}"
        skipped.append(ConsideredEntry(lane_id, "skipped", reason, gate))

    return candidates[cutoff + 1 :], skipped, None


def _norm_workspace(path: str) -> str:
    return os.path.normcase(os.path.normpath(path.strip()))


def _norm_rel_scope(pattern: str) -> str:
    cleaned = pattern.replace("\\", "/").strip()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.strip("/").lower()


def _has_glob(pattern: str) -> bool:
    return any(ch in pattern for ch in "*?[")


@functools.lru_cache(maxsize=256)
def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    parts: list[str] = ["^"]
    i = 0
    n = len(pattern)
    while True:
        ch = pattern[i]
        if ch == "*":
            if i + 1 < n and pattern[i + 1] == "*":
                if i + 2 < n and pattern[i + 2] == "/":
                    parts.append("(?:.+/)?")
                    i += 3
                else:
                    parts.append(".*")
                    i += 2
            else:
                parts.append("[^/]*")
                i += 1
        elif ch == "?":
            parts.append("[^/]")
            i += 1
        elif ch == "[":
            end = pattern.find("]", i + 1)
            if end != -1:
                parts.append(pattern[i : end + 1])
                i = end + 1
            else:
                parts.append(re.escape(ch))
                i += 1
        else:
            parts.append(re.escape(ch))
            i += 1
        if i >= n:
            break
    parts.append("$")
    return re.compile("".join(parts))


def _dir_prefix(pattern: str) -> list[str]:
    segs = pattern.split("/")
    prefix: list[str] = []
    for seg in segs[:-1]:
        if _has_glob(seg):
            break
        prefix.append(seg)
    return prefix


def _literal_ext(pattern: str) -> str | None:
    last = pattern.rsplit("/", 1)[-1]
    if "." not in last:
        return None
    ext = last.rsplit(".", 1)[-1]
    if _has_glob(ext) or not ext:
        return None
    return ext


def _scopes_overlap(raw_a: str, raw_b: str) -> bool:
    a = _norm_rel_scope(raw_a)
    b = _norm_rel_scope(raw_b)
    if not a or not b:
        return False
    if a == b:
        return True

    if not _has_glob(a) and b.startswith(a + "/"):
        return True
    if not _has_glob(b) and a.startswith(b + "/"):
        return True

    if _glob_to_regex(a).fullmatch(b) or _glob_to_regex(b).fullmatch(a):
        return True

    if _has_glob(a) and _has_glob(b):
        pref_a = _dir_prefix(a)
        pref_b = _dir_prefix(b)
        common_len = min(len(pref_a), len(pref_b))
        if pref_a[:common_len] != pref_b[:common_len]:
            return False
        ext_a = _literal_ext(a)
        ext_b = _literal_ext(b)
        if ext_a is not None and ext_b is not None and ext_a != ext_b:
            return False
        return True

    return False


def _job_overlaps_packet(packet: Mapping[str, Any], job: Mapping[str, Any]) -> bool:
    if packet["mode"] in READ_ONLY_MODES or packet.get("isolation") == "worktree":
        return False
    if job.get("mode") in READ_ONLY_MODES or job.get("isolation") == "worktree":
        return False
    pkt_scope = packet.get("write_scope") or ()
    if not pkt_scope:
        return False
    job_ws = job.get("workspace")
    if not isinstance(job_ws, str) or not job_ws.strip():
        return False
    if _norm_workspace(packet["workspace"]) != _norm_workspace(job_ws):
        return False
    job_scope = job.get("write_scope")
    if job.get("direct_hub") or job_scope is None:
        return True
    return any(_scopes_overlap(p, j) for p in pkt_scope for j in job_scope)


def _job_pool(job: Mapping[str, Any], lanes_cfg: Mapping[str, Any]) -> str | None:
    if isinstance(job.get("pool"), str):
        return job["pool"]
    lane = job.get("lane")
    if isinstance(lane, str) and lane in lanes_cfg:
        return lanes_cfg[lane].get("pool")
    return None


def _evaluate_candidate(
    lane_id: str,
    route_gate: str | None,
    *,
    packet: Mapping[str, Any],
    registry: Mapping[str, Any],
    evaluated_pools: Mapping[str, Mapping[str, Any]],
    running_jobs: Sequence[Mapping[str, Any]],
    host_cfg: Mapping[str, Any],
    passed_gates: Collection[str],
    workspace_dirty: bool,
    local_selector_results: Mapping[str, Mapping[str, Any]] | None,
    wave_size: int,
    exclude_families: Collection[str],
) -> tuple[bool, _Rejection | None]:
    lanes_cfg = registry["lanes"]
    pools_cfg = registry["pools"]
    spec = lanes_cfg[lane_id]
    mode = packet["mode"]
    eff_gate = route_gate or spec.get("gate")

    if exclude_families and spec.get("family") in exclude_families:
        return False, _Rejection(lane_id, "structural", f"excluded_family: {spec['family']}")

    allowed_hosts = spec.get("hosts")
    host_name = host_cfg["name"]
    host_launchers = set(host_cfg.get("launchers", ()))
    launcher = spec.get("launcher")
    launcher_ok = launcher in host_launchers or launcher in USER_CHAT_LAUNCHERS
    if (allowed_hosts is not None and host_name not in allowed_hosts) or not launcher_ok:
        return False, _Rejection(
            lane_id,
            "structural",
            f"not_on_host: host={host_name} launcher={launcher}",
        )

    state = spec.get("state")
    if state == "paused":
        return False, _Rejection(lane_id, "structural", f"paused: {spec.get('paused_reason') or 'unspecified'}")
    if state == "retired":
        return False, _Rejection(lane_id, "structural", "retired")
    if state == "experimental" and mode not in set(spec.get("allowed_when_experimental") or ()):
        return False, _Rejection(lane_id, "structural", f"experimental_mode_disallowed: {mode}")

    if eff_gate and eff_gate not in passed_gates:
        return False, _Rejection(lane_id, "structural", f"gate_not_passed: {eff_gate}")

    pool_name = spec["pool"]
    pool_cfg = pools_cfg[pool_name]
    eval_pool = evaluated_pools[pool_name]
    pool_state = eval_pool["state"]

    if pool_state == "exhausted":
        until = eval_pool.get("until")
        if isinstance(until, str) and until.strip():
            return False, _Rejection(lane_id, "queueable", f"pool_exhausted: {pool_name} (until {until})", wake_at=until)
        return False, _Rejection(lane_id, "hard", f"pool_exhausted: {pool_name} ({eval_pool.get('reason') or 'no_reset'})")

    if pool_state == "low":
        return False, _Rejection(lane_id, "hard", f"pool_low: {pool_name} ({eval_pool.get('reason') or 'over_low_pct'})")

    must_probe, probe_reason = requires_probe(pool_name, dict(eval_pool), wave_size=wave_size)
    if must_probe:
        return False, _Rejection(lane_id, "hard", f"pool_needs_probe: {probe_reason}")

    lane_running = sum(1 for j in running_jobs if j.get("lane") == lane_id)
    lane_max = spec.get("max_concurrency")
    if lane_max is not None and lane_running >= int(lane_max):
        return False, _Rejection(lane_id, "waitable", f"lane_concurrency_full: {lane_id} ({lane_running}/{lane_max})")

    pool_running = sum(1 for j in running_jobs if _job_pool(j, lanes_cfg) == pool_name)
    pool_max = eval_pool.get("effective_max_concurrency") or pool_cfg.get("max_concurrency")
    if pool_max is not None and pool_running >= int(pool_max):
        return False, _Rejection(lane_id, "waitable", f"pool_concurrency_full: {pool_name} ({pool_running}/{pool_max})")

    for job in running_jobs:
        if _job_overlaps_packet(packet, job):
            jid = job.get("id") or job.get("packet_id") or job.get("job_id") or "running_job"
            kind = "direct hub job " if (job.get("direct_hub") or job.get("write_scope") is None) else ""
            return False, _Rejection(lane_id, "waitable", f"write_scope_overlap: conflicts with {kind}{jid}")

    if spec.get("needs_clean_tree") and workspace_dirty and packet.get("isolation", "none") != "worktree":
        return False, _Rejection(lane_id, "hard", f"dirty_tree: {lane_id} requires clean tree")

    if pool_cfg.get("kind") == "dollars":
        pkt_usd = float(packet["budget"]["usd"])
        call_cap = float(spec.get("per_call_usd_cap") or 0.0)
        if pkt_usd <= 0:
            return False, _Rejection(lane_id, "hard", f"budget_exceeded: budget.usd=0 for dollar pool {pool_name}")
        if call_cap > pkt_usd + 1e-9:
            return False, _Rejection(
                lane_id,
                "hard",
                f"budget_exceeded: lane cap ${call_cap:.2f} > packet budget.usd ${pkt_usd:.2f}",
            )
        spent_today = float(eval_pool.get("daily_spent_usd") or 0.0)
        allowed, _rem, msg = check_dollar_budget(pool_cfg, spent_today, call_cap, pool_name=pool_name)
        if not allowed:
            return False, _Rejection(lane_id, "hard", f"budget_exceeded: {msg}")

    if spec.get("launcher") == "localscout" and local_selector_results is not None:
        sel = local_selector_results.get(lane_id) or local_selector_results.get(spec.get("task_class", ""))
        if not sel or sel.get("action") != "run":
            sel_action = sel.get("action") if sel else "unavailable"
            hints = sel.get("hints") if sel else None
            hint_txt = f" ({'; '.join(str(h) for h in hints)})" if hints else ""
            return False, _Rejection(lane_id, "hard", f"local_selector_refused: action={sel_action}{hint_txt}")

    return True, None


def _classify_no_survivor(
    rejections: Sequence[_Rejection],
    skipped_reasons: Sequence[str],
) -> tuple[str, str | None, tuple[str, ...]]:
    viable = [r for r in rejections if r.category != "structural"]
    if viable and all(r.category == "waitable" for r in viable):
        return "wait", None, tuple(r.reason for r in viable)

    queueable = [r for r in viable if r.category == "queueable"]
    if queueable:
        earliest_dt = min(parse_iso_datetime(str(r.wake_at)) for r in queueable)
        return "queue", format_utc_iso(earliest_dt), tuple(r.reason for r in rejections)

    reasons = tuple(r.reason for r in rejections) or tuple(skipped_reasons) or ("no_eligible_lane",)
    return "handback_to_coordinator", None, reasons


def route(
    packet: Mapping[str, Any],
    registry: Mapping[str, Any],
    pools: Mapping[str, Any],
    running_jobs: Sequence[Mapping[str, Any]],
    host: Mapping[str, Any],
    history: Sequence[Mapping[str, Any]] | None = None,
    *,
    known_checks: Collection[str] | Mapping[str, Any] | None = None,
    workspace_dirty: bool = False,
    is_git_repo: bool | None = None,
    passed_gates: Collection[str] = (),
    local_selector_results: Mapping[str, Mapping[str, Any]] | None = None,
    wave_size: int = 1,
    exclude_families: Collection[str] = (),
    now: dt.datetime | None = None,
) -> Decision:
    """Deterministically route a packet.v1 work packet to a Decision."""
    ref_now = (now or utc_now()).astimezone(dt.timezone.utc)
    host_name = str(host.get("name") or "unknown")
    overridden = bool(packet.get("route_override"))
    raw_shape = packet.get("shape")
    shape = raw_shape if isinstance(raw_shape, int) and not isinstance(raw_shape, bool) and 1 <= raw_shape <= 22 else None

    evaluated_pools, pool_snapshot = _normalize_pools(registry, pools, ref_now)

    # Step 1: validate packet
    val_errors = _validate_packet(packet, registry, known_checks=known_checks, is_git_repo=is_git_repo)
    if val_errors:
        return Decision(
            action="reject",
            chosen=None,
            overridden=overridden,
            shape=shape,
            host=host_name,
            wake_at=None,
            reasons=tuple(val_errors),
            considered=(),
            pools=pool_snapshot,
        )

    # Step 2: build candidate list (route_override or shape route, mode filter, max_rung cut)
    lanes_cfg = registry["lanes"]
    route_entry = _route_for_shape(registry, shape)
    candidates, step2_skipped = _build_candidates(packet, route_entry, lanes_cfg)

    # Do not let historical escalation or unavailable legacy local lanes silently
    # activate a different provider. A route override is an explicit selection.
    for lane_id, gate in candidates:
        if lanes_cfg[lane_id].get("launcher") == "localscout":
            message = "Legacy LocalScout lane: remove it from the lane configuration and route; use forth.exe agent or explicitly configure an enabled lane"
            return Decision(action="handback_to_coordinator", chosen=None, overridden=overridden,
                            shape=shape, host=host_name, wake_at=None, reasons=(message,),
                            considered=tuple([*step2_skipped, ConsideredEntry(lane_id, "rejected", message, gate)]),
                            pools=pool_snapshot)

    # Step 3: apply history escalation / scope-violation handback
    candidates, step3_skipped, history_handback = _apply_history(candidates, history or (), lanes_cfg)
    if history_handback is not None:
        return Decision(
            action="handback_to_coordinator",
            chosen=None,
            overridden=overridden,
            shape=shape,
            host=host_name,
            wake_at=None,
            reasons=(history_handback,),
            considered=tuple(step2_skipped),
            pools=pool_snapshot,
        )

    # Step 4 & 5: evaluate candidates in route order
    considered: list[ConsideredEntry] = [*step2_skipped, *step3_skipped]
    rejections: list[_Rejection] = []
    gates_set = set(passed_gates)
    excluded_set = set(exclude_families)

    for lane_id, route_gate in candidates:
        spec = lanes_cfg[lane_id]
        eff_gate = route_gate or spec.get("gate")
        pseudo = spec.get("pseudo")

        if pseudo == "reject":
            msg = str(spec.get("message") or "no model: use deterministic tools")
            considered.append(ConsideredEntry(lane_id, "rejected", msg, eff_gate))
            return Decision(
                action="reject",
                chosen=None,
                overridden=overridden,
                shape=shape,
                host=host_name,
                wake_at=None,
                reasons=(msg,),
                considered=tuple(considered),
                pools=pool_snapshot,
            )

        if pseudo == "handback":
            skipped_msgs = [str(c.reason) for c in considered]
            action, wake_at, reasons = _classify_no_survivor(rejections, skipped_msgs)
            if action in ("wait", "queue"):
                considered.append(ConsideredEntry(lane_id, "skipped", f"deferred_for_{action}", eff_gate))
                return Decision(
                    action=action,
                    chosen=None,
                    overridden=overridden,
                    shape=shape,
                    host=host_name,
                    wake_at=wake_at,
                    reasons=reasons,
                    considered=tuple(considered),
                    pools=pool_snapshot,
                )
            considered.append(ConsideredEntry(lane_id, "chosen", "handback_to_coordinator", eff_gate))
            hb_reasons = (
                tuple(r.reason for r in rejections)
                or tuple(c.reason for c in considered if c.status == "skipped")  # type: ignore[misc]
                or ("coordinator_handback",)
            )
            return Decision(
                action="handback_to_coordinator",
                chosen=None,
                overridden=overridden,
                shape=shape,
                host=host_name,
                wake_at=None,
                reasons=hb_reasons,
                considered=tuple(considered),
                pools=pool_snapshot,
            )

        ok, rejection = _evaluate_candidate(
            lane_id,
            route_gate,
            packet=packet,
            registry=registry,
            evaluated_pools=evaluated_pools,
            running_jobs=running_jobs,
            host_cfg=host,
            passed_gates=gates_set,
            workspace_dirty=workspace_dirty,
            local_selector_results=local_selector_results,
            wave_size=wave_size,
            exclude_families=excluded_set,
        )
        if ok:
            considered.append(ConsideredEntry(lane_id, "chosen", None, eff_gate))
            return Decision(
                action="launch",
                chosen=lane_id,
                overridden=overridden,
                shape=shape,
                host=host_name,
                wake_at=None,
                reasons=(),
                considered=tuple(considered),
                pools=pool_snapshot,
            )
        considered.append(ConsideredEntry(lane_id, "rejected", rejection.reason, eff_gate))  # type: ignore[union-attr]
        rejections.append(rejection)  # type: ignore[arg-type]

    # Step 6: no survivor
    action, wake_at, reasons = _classify_no_survivor(
        rejections,
        [c.reason for c in considered if c.status == "skipped"],  # type: ignore[misc]
    )
    return Decision(
        action=action,
        chosen=None,
        overridden=overridden,
        shape=shape,
        host=host_name,
        wake_at=wake_at,
        reasons=reasons,
        considered=tuple(considered),
        pools=pool_snapshot,
    )


# --- Thin I/O shell helpers ---


def load_running_jobs(
    state_dir: Path,
    hub_jobs_dir: Path | None = DEFAULT_HUB_JOBS_DIR,
) -> list[dict[str, Any]]:
    """Collect active dispatcher reservations and live direct worker_hub jobs."""
    jobs: list[dict[str, Any]] = []
    tracked_dispatch_ids: set[str] = set()

    running_dir = state_dir / "running"
    if running_dir.is_dir():
        for path in sorted(running_dir.glob("*.json")):
            try:
                rec = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(rec, dict):
                continue
            pid = rec.get("runner_pid") or rec.get("pid")
            if isinstance(pid, int) and not isinstance(pid, bool) and is_pid_alive(pid):
                jobs.append(rec)
                did = rec.get("dispatch_id") or rec.get("attempt_id") or rec.get("packet_id")
                if isinstance(did, str) and did:
                    tracked_dispatch_ids.add(did)

    if hub_jobs_dir is not None and hub_jobs_dir.is_dir():
        for job_file in sorted(hub_jobs_dir.glob("*/job.json")):
            try:
                rec = json.loads(job_file.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(rec, dict) or rec.get("status") != "running":
                continue
            pid = rec.get("runner_pid")
            if not isinstance(pid, int) or isinstance(pid, bool) or not is_pid_alive(pid):
                continue
            did = rec.get("dispatch_id")
            if isinstance(did, str) and did in tracked_dispatch_ids:
                continue
            jobs.append(
                {
                    "id": rec.get("id") or job_file.parent.name,
                    "lane": rec.get("lane"),
                    "workspace": rec.get("workspace"),
                    "write_scope": None,
                    "direct_hub": True,
                    "runner_pid": pid,
                }
            )

    return jobs


def load_workspace_checks(
    workspace: str | Path,
    checks_dir: Path = DEFAULT_CHECKS_DIR,
) -> dict[str, Any]:
    """Load named checks table for workspace from dispatch/checks/<workspace-key>.json."""
    if not checks_dir.is_dir():
        return {}
    ws_path = Path(workspace)
    slug = re.sub(r"[^a-z0-9]+", "_", str(ws_path).lower()).strip("_")
    candidates = [checks_dir / f"{slug}.json", checks_dir / f"{ws_path.name.lower()}.json"]
    for path in candidates:
        if path.is_file():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return {}
            return data if isinstance(data, dict) else {}
    return {}


def inspect_git_workspace(workspace: str | Path) -> tuple[bool | None, bool]:
    """Return (is_git_repo, is_dirty) for a workspace directory."""
    ws = Path(workspace)
    if not ws.is_dir():
        return None, False
    try:
        top = subprocess.run(
            ["git", "-C", str(ws), "rev-parse", "--is-inside-work-tree"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None, False
    if top.returncode != 0 or top.stdout.strip().lower() != "true":
        return False, False
    status = subprocess.run(
        ["git", "-C", str(ws), "status", "--porcelain"],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    if status.returncode != 0:
        return True, False
    return True, bool(status.stdout.strip())


def dry_run_route(
    packet: Mapping[str, Any],
    *,
    lanes_path: Path = DEFAULT_LANES_PATH,
    hub_config_path: Path = DEFAULT_HUB_CONFIG_PATH,
    hosts_dir: Path = DEFAULT_HOSTS_DIR,
    host_override: str | None = None,
    state_dir_override: Path | None = None,
    ledger_override: Path | None = None,
    user_lanes_path: Path | None = None,
    hub_jobs_dir: Path | None = DEFAULT_HUB_JOBS_DIR,
    checks_dir: Path = DEFAULT_CHECKS_DIR,
    history: Sequence[Mapping[str, Any]] = (),
    passed_gates: Collection[str] = (),
    wave_size: int = 1,
    dirty_override: bool | None = None,
    now: dt.datetime | None = None,
) -> Decision:
    """Load runtime state from disk and compute a dry-run routing Decision."""
    lanes_data, host_cfg, pools_path, ledger_path = load_runtime_context(
        lanes_path=lanes_path,
        hub_config_path=hub_config_path,
        hosts_dir=hosts_dir,
        host_override=host_override,
        state_dir_override=state_dir_override,
        ledger_override=ledger_override,
        user_lanes_path=user_lanes_path,
    )
    state_dir = pools_path.parent
    ref_now = (now or utc_now()).astimezone(dt.timezone.utc)
    reap_stale_runs(
        state_dir,
        hub_jobs_dir=hub_jobs_dir,
        host_name=str(host_cfg.get("name") or "unknown"),
        now=ref_now,
    )
    lanes_data = apply_lane_pauses(lanes_data, state_dir)
    pools_state = load_pools(pools_path, lanes_data)
    evaluated_pools = evaluate_all_pools(lanes_data, pools_state, now=ref_now, ledger_path=ledger_path)
    running_jobs = load_running_jobs(state_dir, hub_jobs_dir=hub_jobs_dir)

    workspace = str(packet.get("workspace") or "")
    known_checks = load_workspace_checks(workspace, checks_dir=checks_dir) if workspace else {}
    if dirty_override is not None:
        is_git_repo, workspace_dirty = (True if packet.get("isolation") == "worktree" else None), dirty_override
    elif workspace:
        is_git_repo, workspace_dirty = inspect_git_workspace(workspace)
    else:
        is_git_repo, workspace_dirty = None, False

    return route(
        packet,
        lanes_data,
        evaluated_pools,
        running_jobs,
        host_cfg,
        history,
        known_checks=known_checks,
        workspace_dirty=workspace_dirty,
        is_git_repo=is_git_repo,
        passed_gates=passed_gates,
        wave_size=wave_size,
        now=ref_now,
    )
