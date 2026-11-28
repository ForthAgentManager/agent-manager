"""Configurable role resolution over lanes.json + lanes.user.json (Spec §6, §9 X3)."""

from __future__ import annotations

import datetime as dt
from typing import Any, Mapping, Sequence

from .pools import (
    check_dollar_budget,
    evaluate_pool,
    parse_iso_datetime,
    utc_now,
)
from .registry import USER_CHAT_LAUNCHERS, is_pseudo_lane

ROLE_NAMES: tuple[str, ...] = (
    "design",
    "coordinator",
    "spec",
    "planner",
    "reviewer",
    "prompt",
    "usual_subagent",
)

DEFAULT_ROLES: dict[str, list[str]] = {
    "design": ["neon-high", "opus", "sol"],
    "coordinator": ["sonnet", "opus"],
    "spec": ["opus", "neon-high", "sol"],
    "planner": ["opus", "neon-high", "sol"],
    "reviewer": ["terra", "sonnet", "hydrogen-high"],
    "prompt": ["sonnet", "sol", "hydrogen-high"],
}

LOGICAL_CANDIDATES: dict[str, dict[str, Any]] = {
    "opus": {
        "pool": "anthropic",
        "provider_family": "anthropic",
        "kind": "cli_planner",
        "model": "opus",
        "lane": "planner.opus",
        "launcher": "claude_cli",
    },
    "planner.opus": {
        "pool": "anthropic",
        "provider_family": "anthropic",
        "kind": "cli_planner",
        "model": "opus",
        "lane": "planner.opus",
        "launcher": "claude_cli",
    },
    "sol": {
        "pool": "chatgpt",
        "provider_family": "openai",
        "kind": "cli_planner",
        "model": "gpt-6.1-sol",
        "lane": "planner.sol",
        "launcher": "codex_cli",
    },
    "planner.sol": {
        "pool": "chatgpt",
        "provider_family": "openai",
        "kind": "cli_planner",
        "model": "gpt-6.1-sol",
        "lane": "planner.sol",
        "launcher": "codex_cli",
    },
}

_KNOWN_ALIAS_HINTS: dict[str, dict[str, str]] = {
    "sonnet": {"lane": "sonnet", "family": "anthropic", "pool": "anthropic"},
    "terra": {"lane": "terra", "family": "openai", "pool": "chatgpt"},
    "terra-medium": {"lane": "terra-medium", "family": "openai", "pool": "chatgpt"},
    "terra-xhigh": {"lane": "terra-xhigh", "family": "openai", "pool": "chatgpt"},
    "luna": {"lane": "luna", "family": "openai", "pool": "chatgpt"},
    "hydrogen-high": {"lane": "hydrogen-high", "family": "google", "pool": "google"},
    "neon": {"lane": "neon-high", "family": "google", "pool": "google"},
    "neon-high": {"lane": "neon-high", "family": "google", "pool": "google"},
    "astra": {"model_sub": "astra", "family": "openai", "pool": "chatgpt"},
    "fable": {"model_sub": "fable", "family": "anthropic", "pool": "anthropic"},
    "argon": {"model_sub": "argon", "family": "google", "pool": "google"},
    "carbon": {"model_sub": "carbon", "family": "google", "pool": "google"},
}


def today_pool_spend_usd(
    pool_name: str,
    ledger_events: Sequence[Mapping[str, Any]] = (),
    *,
    now: dt.datetime | None = None,
) -> float:
    """Sum today's UTC USD spend for pool_name across raw or folded ledger events."""
    if not ledger_events:
        return 0.0
    ref_date = (now or utc_now()).astimezone(dt.timezone.utc).date()

    folded: dict[str, dict[str, Any]] = {}
    standalone: list[Mapping[str, Any]] = []
    for ev in ledger_events:
        if not isinstance(ev, Mapping):
            continue
        aid = ev.get("attempt_id")
        if isinstance(aid, str) and aid:
            rec = folded.setdefault(aid, {})
            for key, value in ev.items():
                if value is not None or key not in rec:
                    rec[key] = value
        else:
            standalone.append(ev)

    total = 0.0
    for rec in [*folded.values(), *standalone]:
        if rec.get("pool") != pool_name:
            continue
        usd = rec.get("usd")
        if not isinstance(usd, (int, float)) or isinstance(usd, bool):
            continue
        ts_str = rec.get("time")
        if isinstance(ts_str, str) and ts_str.strip():
            try:
                ts_date = parse_iso_datetime(ts_str).date()
            except ValueError:
                continue
            if ts_date != ref_date:
                continue
        total += float(usd)
    return round(total, 6)


def _lane_model_strings(lane_id: str, lane_spec: Mapping[str, Any], registry: Mapping[str, Any]) -> list[str]:
    vals: list[str] = [lane_id]
    for key in ("expect_model", "model"):
        val = lane_spec.get(key)
        if isinstance(val, str) and val.strip():
            vals.append(val.strip())
    for meta_src in (
        lane_spec.get("provider_meta"),
        (registry.get("provider_meta") or {}).get(lane_id)
        if isinstance(registry.get("provider_meta"), Mapping)
        else None,
    ):
        if isinstance(meta_src, Mapping):
            mid = meta_src.get("model_id")
            if isinstance(mid, str) and mid.strip():
                vals.append(mid.strip())
    return vals


def resolve_candidate_spec(
    candidate: str,
    registry: Mapping[str, Any],
) -> dict[str, Any] | None:
    """Resolve a role entry (logical name, lane ID, or model display alias) into candidate metadata."""
    key = candidate.strip()
    if not key:
        return None
    low = key.lower()

    if low in LOGICAL_CANDIDATES:
        info = dict(LOGICAL_CANDIDATES[low])
        info["candidate"] = candidate
        info["hosts"] = None
        info["state"] = "active"
        info["per_call_usd_cap"] = 0.0
        return info

    lanes_cfg = registry.get("lanes", {})
    if isinstance(lanes_cfg, Mapping):
        matched_lane_id: str | None = None
        if key in lanes_cfg:
            matched_lane_id = key
        else:
            for lid in lanes_cfg:
                if lid.lower() == low:
                    matched_lane_id = lid
                    break
            if matched_lane_id is None:
                hint = _KNOWN_ALIAS_HINTS.get(low)
                sub = hint.get("model_sub") if hint else low
                for lid, spec in lanes_cfg.items():
                    if not isinstance(spec, Mapping) or is_pseudo_lane(dict(spec)):
                        continue
                    for m_str in _lane_model_strings(lid, spec, registry):
                        m_low = m_str.lower()
                        if m_low == low or (sub and sub in m_low):
                            matched_lane_id = lid
                            break
                    if matched_lane_id is not None:
                        break

        if matched_lane_id is not None:
            spec = lanes_cfg[matched_lane_id]
            if is_pseudo_lane(dict(spec)):
                return {
                    "candidate": candidate,
                    "lane": matched_lane_id,
                    "pseudo": spec.get("pseudo"),
                    "pool": None,
                    "provider_family": None,
                    "kind": "pseudo",
                    "model": None,
                    "state": "pseudo",
                    "hosts": None,
                    "launcher": None,
                    "per_call_usd_cap": 0.0,
                }
            top_meta = (
                (registry.get("provider_meta") or {}).get(matched_lane_id)
                if isinstance(registry.get("provider_meta"), Mapping)
                else None
            )
            inline_meta = spec.get("provider_meta") if isinstance(spec.get("provider_meta"), Mapping) else {}
            model = (
                spec.get("model")
                or inline_meta.get("model_id")
                or (top_meta.get("model_id") if isinstance(top_meta, Mapping) else None)
                or spec.get("expect_model")
            )
            return {
                "candidate": candidate,
                "lane": matched_lane_id,
                "pool": spec.get("pool"),
                "provider_family": spec.get("family"),
                "kind": spec.get("launcher") or "worker",
                "model": model,
                "state": spec.get("state", "active"),
                "paused_reason": spec.get("paused_reason"),
                "hosts": spec.get("hosts"),
                "launcher": spec.get("launcher"),
                "per_call_usd_cap": float(spec.get("per_call_usd_cap") or 0.0),
            }

    return None


def _resolve_worker_family(
    identifier: str | None,
    registry: Mapping[str, Any],
) -> tuple[str | None, str | None]:
    """Return (provider_family, pool) for a worker lane/model name."""
    if not identifier or not str(identifier).strip():
        return None, None
    ident = str(identifier).strip()
    low = ident.lower()

    cand = resolve_candidate_spec(ident, registry)
    if cand is not None:
        fam = cand.get("provider_family")
        pool = cand.get("pool")
        return (
            str(fam).lower() if isinstance(fam, str) and fam else None,
            str(pool).lower() if isinstance(pool, str) and pool else None,
        )

    hint = _KNOWN_ALIAS_HINTS.get(low)
    if hint:
        return hint.get("family"), hint.get("pool")

    if low in ("openai", "chatgpt"):
        return "openai", "chatgpt"
    if low in ("anthropic", "claude"):
        return "anthropic", "anthropic"
    if low in ("google", "agy", "gemini"):
        return "google", "google"
    if low in ("mistral", "vibe"):
        return "mistral", "mistral"
    return None, None


def _evaluate_pools_for_roles(
    registry: Mapping[str, Any],
    pools_state: Mapping[str, Any],
    ledger_events: Sequence[Mapping[str, Any]],
    ref_now: dt.datetime,
) -> dict[str, dict[str, Any]]:
    evaluated: dict[str, dict[str, Any]] = {}
    pools_cfg = registry.get("pools", {})
    if not isinstance(pools_cfg, Mapping):
        return evaluated

    for pool_name, pool_cfg in pools_cfg.items():
        if not isinstance(pool_cfg, Mapping):
            continue
        raw = pools_state.get(pool_name) if isinstance(pools_state, Mapping) else None
        raw_dict = dict(raw) if isinstance(raw, Mapping) else None

        ledger_spent: float | None = None
        if pool_cfg.get("kind") == "dollars" and ledger_events:
            has_pool_events = any(
                isinstance(ev, Mapping) and ev.get("pool") == pool_name
                for ev in ledger_events
            )
            if has_pool_events:
                ledger_spent = today_pool_spend_usd(pool_name, ledger_events, now=ref_now)

        if (
            raw_dict is not None
            and "effective_max_concurrency" in raw_dict
            and ledger_spent is None
        ):
            entry = dict(raw_dict)
            if entry.get("state") == "exhausted" and isinstance(entry.get("until"), str) and entry["until"].strip():
                try:
                    if ref_now >= parse_iso_datetime(entry["until"]):
                        entry = evaluate_pool(pool_name, dict(pool_cfg), entry, now=ref_now)
                except ValueError:
                    pass
            evaluated[pool_name] = entry
        else:
            evaluated[pool_name] = evaluate_pool(
                pool_name,
                dict(pool_cfg),
                raw_dict,
                now=ref_now,
                ledger_spent_usd=ledger_spent,
            )
    return evaluated


def get_role_candidates(
    role_name: str,
    registry: Mapping[str, Any],
) -> list[str]:
    """Return the configured candidate list for role_name, falling back to DEFAULT_ROLES."""
    roles_cfg = registry.get("roles")
    if isinstance(roles_cfg, Mapping) and role_name in roles_cfg:
        val = roles_cfg[role_name]
        if isinstance(val, list):
            return [str(x) for x in val if isinstance(x, str) and x.strip()]
        if isinstance(val, str) and val.strip():
            return [val.strip()]
        return []
    return list(DEFAULT_ROLES.get(role_name, ()))


def _check_candidate_usability(
    role_name: str,
    cand_raw: str,
    spec: dict[str, Any] | None,
    *,
    registry: Mapping[str, Any],
    evaluated_pools: Mapping[str, Mapping[str, Any]],
    host_name: str,
    host_launchers: set[str] | None,
    worker_family: str | None,
    worker_pool: str | None,
) -> tuple[str, str | None]:
    """Return ('usable' | 'low_anthropic' | 'rejected', reason)."""
    if spec is None:
        return "rejected", "unknown_lane_or_model"
    if spec.get("kind") == "pseudo":
        return "rejected", "pseudo_lane_not_allowed"

    allowed_hosts = spec.get("hosts")
    if allowed_hosts is not None and host_name not in allowed_hosts:
        return "rejected", f"not_on_host: host={host_name}"
    launcher = spec.get("launcher")
    if (
        host_launchers is not None
        and spec.get("kind") != "cli_planner"
        and launcher not in host_launchers
        and launcher not in USER_CHAT_LAUNCHERS
    ):
        return "rejected", f"not_on_host: host={host_name} launcher={launcher}"

    state = spec.get("state")
    if state == "paused":
        return "rejected", f"paused: {spec.get('paused_reason') or 'unspecified'}"
    if state == "retired":
        return "rejected", "retired"

    cand_family = (
        str(spec["provider_family"]).lower()
        if isinstance(spec.get("provider_family"), str) and spec["provider_family"]
        else None
    )
    cand_pool = (
        str(spec["pool"]).lower()
        if isinstance(spec.get("pool"), str) and spec["pool"]
        else None
    )

    if role_name == "reviewer" and (worker_family or worker_pool):
        if worker_family and cand_family and cand_family == worker_family:
            return "rejected", f"same_family_as_worker: {cand_family}"
        if not worker_family and not cand_family and worker_pool and cand_pool == worker_pool:
            return "rejected", f"same_family_as_worker: pool={cand_pool}"

    pool_name = spec.get("pool")
    pools_cfg = registry.get("pools", {})
    if not isinstance(pool_name, str) or pool_name not in pools_cfg:
        return "rejected", f"unknown_pool: {pool_name!r}"

    pool_cfg = pools_cfg[pool_name]
    eval_pool = evaluated_pools.get(pool_name, {"state": "unknown"})
    pool_state = eval_pool.get("state", "unknown")
    pool_kind = pool_cfg.get("kind")

    if pool_name == "anthropic" or cand_family == "anthropic":
        stop_pct = pool_cfg.get("stop_pct")
        eff_pct = eval_pool.get("pct")
        reason_str = str(eval_pool.get("reason") or "")
        if pool_state == "exhausted":
            if (
                stop_pct is not None
                and eff_pct is not None
                and float(eff_pct) >= float(stop_pct)
            ) or "stop_pct" in reason_str:
                return "rejected", "anthropic_above_stop_pct"
            return "rejected", "pool_exhausted"
        if pool_state == "unknown":
            is_opus = (
                spec.get("lane") == "planner.opus"
                or cand_raw.strip().lower() in ("opus", "planner.opus")
                or "opus" in str(spec.get("model") or "").lower()
            )
            if is_opus:
                return "rejected", "anthropic_unknown_no_opus"
        if pool_state == "low":
            return "low_anthropic", "anthropic_low_pct_prefer_other"

    if pool_kind == "dollars":
        if pool_state == "exhausted":
            return "rejected", "daily_budget_exceeded"
        spent = float(eval_pool.get("daily_spent_usd") or 0.0)
        call_cap = float(spec.get("per_call_usd_cap") or 0.0)
        allowed, _rem, _msg = check_dollar_budget(
            dict(pool_cfg),
            spent,
            call_cap,
            pool_name=pool_name,
        )
        if not allowed:
            return "rejected", "daily_budget_exceeded"
    elif pool_state == "exhausted":
        return "rejected", "pool_exhausted"

    return "usable", None


def resolve_role(
    role_name: str,
    registry: Mapping[str, Any],
    pools_state: Mapping[str, Any],
    host_id: str | Mapping[str, Any],
    *,
    ledger_events: Sequence[Mapping[str, Any]] = (),
    cross_family_of: str | None = None,
    now: dt.datetime | None = None,
    allow_low_fallback: bool = False,
) -> dict[str, Any]:
    """Resolve the first usable model/lane in roles[role_name] following pool and family rules."""
    ref_now = (now or utc_now()).astimezone(dt.timezone.utc)
    if isinstance(host_id, Mapping):
        host_name = str(host_id.get("name") or "unknown")
        raw_launchers = host_id.get("launchers")
        host_launchers = set(raw_launchers) if isinstance(raw_launchers, (list, tuple, set)) else None
    else:
        host_name = str(host_id or "unknown")
        host_launchers = None

    candidates = get_role_candidates(role_name, registry)
    evaluated_pools = _evaluate_pools_for_roles(registry, pools_state, ledger_events, ref_now)
    worker_family, worker_pool = _resolve_worker_family(cross_family_of, registry)

    evaluated_items: list[tuple[str, dict[str, Any] | None, str, str | None]] = []
    has_non_anthropic_usable = False
    for cand_raw in candidates:
        spec = resolve_candidate_spec(cand_raw, registry)
        status, reason = _check_candidate_usability(
            role_name,
            cand_raw,
            spec,
            registry=registry,
            evaluated_pools=evaluated_pools,
            host_name=host_name,
            host_launchers=host_launchers,
            worker_family=worker_family,
            worker_pool=worker_pool,
        )
        evaluated_items.append((cand_raw, spec, status, reason))
        if status == "usable" and spec is not None:
            if spec.get("pool") != "anthropic" and spec.get("provider_family") != "anthropic":
                has_non_anthropic_usable = True

    can_use_low_anthropic = (
        (role_name in ("coordinator", "design") or allow_low_fallback)
        and not has_non_anthropic_usable
    )

    considered: list[dict[str, Any]] = []
    chosen_raw: str | None = None
    chosen_spec: dict[str, Any] | None = None

    for cand_raw, spec, status, reason in evaluated_items:
        lane_val = spec.get("lane") if spec else None
        if chosen_raw is not None:
            break
        if status == "usable":
            chosen_raw = cand_raw
            chosen_spec = spec
            considered.append(
                {
                    "candidate": cand_raw,
                    "lane": lane_val,
                    "status": "chosen",
                    "reason": None,
                }
            )
        elif status == "low_anthropic" and can_use_low_anthropic:
            chosen_raw = cand_raw
            chosen_spec = spec
            considered.append(
                {
                    "candidate": cand_raw,
                    "lane": lane_val,
                    "status": "chosen",
                    "reason": "anthropic_low_pct_coordinator_reserve",
                }
            )
        else:
            considered.append(
                {
                    "candidate": cand_raw,
                    "lane": lane_val,
                    "status": "rejected",
                    "reason": reason,
                }
            )

    warning: str | None = None
    if chosen_spec is not None:
        pool_name = chosen_spec.get("pool")
        pools_cfg = registry.get("pools", {})
        pool_kind = (
            pools_cfg.get(pool_name, {}).get("kind")
            if isinstance(pool_name, str) and isinstance(pools_cfg, Mapping)
            else None
        )
        if role_name in ("spec", "planner") and (pool_name == "local" or pool_kind == "hardware"):
            warning = "free, not measured for planning"

    no_model = chosen_raw is None
    return {
        "role": role_name,
        "host": host_name,
        "chosen": chosen_raw,
        "lane": chosen_spec.get("lane") if chosen_spec else None,
        "pool": chosen_spec.get("pool") if chosen_spec else None,
        "family": chosen_spec.get("provider_family") if chosen_spec else None,
        "model": chosen_spec.get("model") if chosen_spec else None,
        "kind": chosen_spec.get("kind") if chosen_spec else None,
        "warning": warning,
        "considered": considered,
        "no_thinking_model_available": no_model,
        "offer_write_steps_myself": no_model,
    }


def show_roles_status(
    registry: Mapping[str, Any],
    pools_state: Mapping[str, Any],
    host_id: str | Mapping[str, Any],
    *,
    ledger_events: Sequence[Mapping[str, Any]] = (),
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Return configured roles and live resolved winners + considered trace for each role."""
    configured: dict[str, Any] = {}
    roles_cfg = registry.get("roles") if isinstance(registry.get("roles"), Mapping) else {}
    for rname in ("design", "coordinator", "spec", "planner", "reviewer", "prompt"):
        configured[rname] = get_role_candidates(rname, registry)
    if "usual_subagent" in roles_cfg:
        configured["usual_subagent"] = roles_cfg["usual_subagent"]

    resolved: dict[str, dict[str, Any]] = {}
    for rname in ("design", "coordinator", "spec", "planner", "reviewer", "prompt"):
        resolved[rname] = resolve_role(
            rname,
            registry,
            pools_state,
            host_id,
            ledger_events=ledger_events,
            now=now,
        )

    host_name = str(host_id.get("name") if isinstance(host_id, Mapping) else host_id)
    return {
        "host": host_name,
        "roles": configured,
        "resolved": resolved,
    }
