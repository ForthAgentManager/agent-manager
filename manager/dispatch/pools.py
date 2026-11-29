"""Pool state management, quota/error parsers, and mockable pool probes (Phase P2)."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict, dataclass
import datetime as dt
import json
import os
from pathlib import Path
import re
import tempfile
import time
from typing import Any, Callable, Iterator, Mapping
import zoneinfo

from . import DEFAULT_HOSTS_DIR, DEFAULT_HUB_CONFIG_PATH, DEFAULT_LANES_PATH
from .registry import is_pseudo_lane, load_lanes, resolve_host

POOL_STATES = ("ok", "low", "exhausted", "unknown")

_PROVIDER_ALIASES: dict[str, str] = {
    "google": "agy",
    "antigravity": "agy",
    "agy": "agy",
    "openai": "codex",
    "chatgpt": "codex",
    "codex": "codex",
    "anthropic": "claude",
    "claude": "claude",
    "mistral": "vibe",
    "vibe": "vibe",
    "agyw": "agyw",
    "terra-mcp-worker": "terra-mcp-worker",
}

_DURATION_RE = re.compile(
    r"^(?=.*\d)(?:(?P<days>\d+)d)?(?:(?P<hours>\d+)h)?(?:(?P<minutes>\d+)m)?(?:(?P<seconds>\d+)s)?$",
    re.IGNORECASE,
)

_RESETS_IN_RE = re.compile(
    r"Resets\s+in\s+(?P<dur>(?:\d+d)?(?:\d+h)?(?:\d+m)?(?:\d+s)?)",
    re.IGNORECASE,
)

_CODEX_TRY_AGAIN_RE = re.compile(
    r"try\s+again\s+at\s+(?P<time>\d{1,2}(?::\d{2})?\s*(?:AM|PM))",
    re.IGNORECASE,
)

_CLAUDE_RESETS_RE = re.compile(
    r"resets\s+(?P<time>\d{1,2}(?::\d{2})?\s*(?:am|pm))\s*\((?P<tz>[^)]+)\)",
    re.IGNORECASE,
)

_US_STD_OFFSETS_H: dict[str, tuple[int, bool]] = {
    "America/New_York": (-5, True),
    "US/Eastern": (-5, True),
    "America/Detroit": (-5, True),
    "America/Chicago": (-6, True),
    "US/Central": (-6, True),
    "America/Denver": (-7, True),
    "US/Mountain": (-7, True),
    "America/Phoenix": (-7, False),
    "America/Los_Angeles": (-8, True),
    "US/Pacific": (-8, True),
    "UTC": (0, False),
    "Etc/UTC": (0, False),
    "GMT": (0, False),
}


def utc_now() -> dt.datetime:
    """Return the current timezone-aware UTC datetime."""
    return dt.datetime.now(dt.timezone.utc)


def format_utc_iso(moment: dt.datetime) -> str:
    """Format a datetime as an ISO-8601 UTC string ending in 'Z'."""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=dt.timezone.utc)
    else:
        moment = moment.astimezone(dt.timezone.utc)
    return moment.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse_iso_datetime(value: str) -> dt.datetime:
    """Parse an ISO-8601 timestamp string into a UTC-aware datetime."""
    cleaned = value.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    parsed = dt.datetime.fromisoformat(cleaned)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def parse_duration_seconds(text: str) -> int | None:
    """Parse duration expressions like '4h44m30s' or '109h51m53s' into total seconds."""
    cleaned = text.strip()
    match = _DURATION_RE.fullmatch(cleaned)
    if not match:
        return None
    days = int(match.group("days") or 0)
    hours = int(match.group("hours") or 0)
    minutes = int(match.group("minutes") or 0)
    seconds = int(match.group("seconds") or 0)
    return ((days * 24 + hours) * 60 + minutes) * 60 + seconds


def _nth_weekday_of_month(year: int, month: int, weekday: int, n: int) -> dt.date:
    first = dt.date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + dt.timedelta(days=offset + (n - 1) * 7)


def _is_us_dst(local_naive: dt.datetime) -> bool:
    """Return True when a naive US local wall-clock time falls in DST (2007+ rules)."""
    year = local_naive.year
    dst_start_date = _nth_weekday_of_month(year, 3, 6, 2)  # 2nd Sunday in March
    dst_end_date = _nth_weekday_of_month(year, 11, 6, 1)  # 1st Sunday in November
    start_dt = dt.datetime.combine(dst_start_date, dt.time(2, 0))
    end_dt = dt.datetime.combine(dst_end_date, dt.time(2, 0))
    return start_dt <= local_naive < end_dt


def _us_fixed_tz_for(tz_name: str, local_naive: dt.datetime) -> dt.tzinfo | None:
    spec = _US_STD_OFFSETS_H.get(tz_name)
    if spec is None:
        return None
    std_hours, observes_dst = spec
    offset_hours = std_hours + (1 if observes_dst and _is_us_dst(local_naive) else 0)
    return dt.timezone(dt.timedelta(hours=offset_hours), name=tz_name)


def resolve_tz(
    tz_name: str | None,
    *,
    reference_naive: dt.datetime | None = None,
    fallback_tz: dt.tzinfo | None = None,
) -> dt.tzinfo:
    """Resolve an IANA timezone name with stdlib ZoneInfo and Windows-safe US DST fallback."""
    if tz_name:
        try:
            return zoneinfo.ZoneInfo(tz_name)
        except Exception:
            ref = reference_naive or dt.datetime.now().replace(tzinfo=None)
            us_tz = _us_fixed_tz_for(tz_name, ref)
            if us_tz is not None:
                return us_tz
    if fallback_tz is not None:
        return fallback_tz
    return dt.datetime.now().astimezone().tzinfo or dt.timezone.utc


def _parse_clock_time(time_str: str) -> dt.time | None:
    cleaned = re.sub(r"\s+", "", time_str.strip().lower())
    match = re.fullmatch(r"(\d{1,2})(?::(\d{2}))?(am|pm)?", cleaned)
    if not match:
        return None
    hour = int(match.group(1))
    minute = int(match.group(2) or 0)
    ampm = match.group(3)
    if ampm is not None:
        if not 1 <= hour <= 12 or not 0 <= minute <= 59:
            return None
        if ampm == "am":
            hour = 0 if hour == 12 else hour
        else:
            hour = 12 if hour == 12 else hour + 12
    else:
        if not 0 <= hour <= 23 or not 0 <= minute <= 59:
            return None
    return dt.time(hour=hour, minute=minute)


def resolve_wall_clock_reset(
    time_str: str,
    *,
    tz_name: str | None = None,
    now: dt.datetime | None = None,
    local_tz: dt.tzinfo | None = None,
) -> dt.datetime | None:
    """Resolve a wall-clock reset hint ('4:10 PM', '5pm') into the next future UTC datetime."""
    parsed_time = _parse_clock_time(time_str)
    if parsed_time is None:
        return None
    ref_utc = (now or utc_now()).astimezone(dt.timezone.utc)

    # First resolve timezone around the reference moment to get local date.
    initial_tz = resolve_tz(tz_name, reference_naive=ref_utc.replace(tzinfo=None), fallback_tz=local_tz)
    ref_local = ref_utc.astimezone(initial_tz)
    candidate_naive = dt.datetime.combine(ref_local.date(), parsed_time)
    if candidate_naive <= ref_local.replace(tzinfo=None):
        candidate_naive += dt.timedelta(days=1)

    final_tz = resolve_tz(tz_name, reference_naive=candidate_naive, fallback_tz=local_tz)
    candidate_aware = candidate_naive.replace(tzinfo=final_tz)
    return candidate_aware.astimezone(dt.timezone.utc)


def normalize_provider(provider: str) -> str:
    """Normalize provider or pool names to canonical CLI provider identifiers."""
    key = provider.strip().lower()
    return _PROVIDER_ALIASES.get(key, key)


@dataclass(frozen=True)
class ErrorRule:
    """Table entry mapping provider output patterns to normalized error classifications."""

    rule_id: str
    providers: tuple[str, ...]
    classification: str
    pattern: re.Pattern[str]
    reset_kind: str | None = None
    description: str = ""


@dataclass(frozen=True)
class ParsedError:
    """Normalized classification and reset metadata parsed from provider output."""

    classification: str
    is_quota: bool
    rule_id: str
    provider: str
    message: str
    reset_at: dt.datetime | None = None
    reset_hint: str | None = None
    http_status: int | None = None

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["reset_at"] = format_utc_iso(self.reset_at) if self.reset_at else None
        return data


# Table-driven rules in priority order within each category.
ERROR_RULES: tuple[ErrorRule, ...] = (
    # --- 1. Quota / rate-limit rules ---
    ErrorRule(
        rule_id="agy.quota.resets_in",
        providers=("agy",),
        classification="quota",
        pattern=re.compile(
            r"(?:RESOURCE_EXHAUSTED\s*\(code\s*429\)|Individual\s+quota\s+reached).*?Resets\s+in\s+(?P<dur>(?:\d+d)?(?:\d+h)?(?:\d+m)?(?:\d+s)?)",
            re.IGNORECASE | re.DOTALL,
        ),
        reset_kind="duration",
        description="Antigravity individual quota reached with relative reset duration.",
    ),
    ErrorRule(
        rule_id="agy.quota.generic",
        providers=("agy",),
        classification="quota",
        pattern=re.compile(
            r"RESOURCE_EXHAUSTED\s*\(code\s*429\)|Individual\s+quota\s+reached",
            re.IGNORECASE,
        ),
        description="Antigravity quota error without a parseable reset duration.",
    ),
    ErrorRule(
        rule_id="codex.quota.usage_limit_wall_clock",
        providers=("codex",),
        classification="quota",
        pattern=re.compile(
            r"You[\u2019']ve\s+hit\s+your\s+usage\s+limit\b.*?(?:try\s+again\s+at\s+(?P<time>\d{1,2}(?::\d{2})?\s*(?:AM|PM))|Resets\s+in\s+(?P<dur>(?:\d+d)?(?:\d+h)?(?:\d+m)?(?:\d+s)?))",
            re.IGNORECASE | re.DOTALL,
        ),
        reset_kind="wall_clock_or_duration",
        description="Codex usage limit with wall-clock or duration reset.",
    ),
    ErrorRule(
        rule_id="codex.quota.generic",
        providers=("codex",),
        classification="quota",
        pattern=re.compile(r"You[\u2019']ve\s+hit\s+your\s+usage\s+limit", re.IGNORECASE),
        description="Codex usage limit without reset hint.",
    ),
    ErrorRule(
        rule_id="claude.quota.session_limit_tz",
        providers=("claude",),
        classification="quota",
        pattern=re.compile(
            r"You[\u2019']ve\s+hit\s+your\s+(?:session|usage|weekly)?\s*limit\b.*?resets\s+(?P<time>\d{1,2}(?::\d{2})?\s*(?:am|pm))\s*\((?P<tz>[^)]+)\)",
            re.IGNORECASE | re.DOTALL,
        ),
        reset_kind="wall_clock_tz",
        description="Claude session limit with wall-clock time and IANA timezone.",
    ),
    ErrorRule(
        rule_id="claude.quota.generic",
        providers=("claude",),
        classification="quota",
        pattern=re.compile(
            r"You[\u2019']ve\s+hit\s+your\s+(?:session|usage|weekly)?\s*limit",
            re.IGNORECASE,
        ),
        description="Claude limit message without timezone reset.",
    ),
    # --- 2. Timeout rules ---
    ErrorRule(
        rule_id="agy.timeout.print",
        providers=("agy",),
        classification="timeout",
        pattern=re.compile(r"\[agy\]\s+print\s+timeout\s+after\s+\S+", re.IGNORECASE),
        description="Antigravity headless print timeout.",
    ),
    ErrorRule(
        rule_id="vibe.timeout",
        providers=("vibe",),
        classification="timeout",
        pattern=re.compile(r"Vibe\s+timed\s+out\s+after\s+[0-9.]+s", re.IGNORECASE),
        description="Mistral Vibe worker timeout.",
    ),
    # --- 3. Per-call budget/turn limit rules (NOT account quota) ---
    ErrorRule(
        rule_id="vibe.limit_reached",
        providers=("vibe",),
        classification="limit_reached",
        pattern=re.compile(r"Stopped:\s*(?:turn_limit|price_limit|token_limit)", re.IGNORECASE),
        description="Mistral Vibe stopped by per-call turn/price/token limit.",
    ),
    # --- 4. Explicit infrastructure / auth / config error rules ---
    ErrorRule(
        rule_id="claude.auth.oauth_expired",
        providers=("claude",),
        classification="infrastructure_failure",
        pattern=re.compile(r"Failed\s+to\s+authenticate:\s*OAuth\s+session\s+expired", re.IGNORECASE),
        description="Claude OAuth authentication failure.",
    ),
    ErrorRule(
        rule_id="agy.infra.network_dns",
        providers=("agy",),
        classification="infrastructure_failure",
        pattern=re.compile(r"network\s+issue\s+connecting\s+to\s+the\s+server|no\s+such\s+host", re.IGNORECASE),
        description="Antigravity network/DNS failure.",
    ),
    ErrorRule(
        rule_id="agy.infra.cli_flag",
        providers=("agy",),
        classification="infrastructure_failure",
        pattern=re.compile(r"flag\s+needs\s+an\s+argument:", re.IGNORECASE),
        description="Antigravity CLI flag error.",
    ),
    ErrorRule(
        rule_id="agy.infra.invalid_model",
        providers=("agy",),
        classification="infrastructure_failure",
        pattern=re.compile(r"invalid\s+model\s+selection", re.IGNORECASE),
        description="Antigravity invalid model selection.",
    ),
    ErrorRule(
        rule_id="agy.infra.unknown_tool",
        providers=("agy",),
        classification="infrastructure_failure",
        pattern=re.compile(r"unknown\s+component:\s*tool\b", re.IGNORECASE),
        description="Antigravity missing tool in executor registry.",
    ),
    ErrorRule(
        rule_id="agy.infra.permission_denied",
        providers=("agy",),
        classification="infrastructure_failure",
        pattern=re.compile(r"headless\s+mode\s+cannot\s+prompt\s+for,\s+so\s+it\s+was\s+auto-denied", re.IGNORECASE),
        description="Antigravity headless tool permission denial.",
    ),
    ErrorRule(
        rule_id="codex.infra.tool_or_runner",
        providers=("codex",),
        classification="infrastructure_failure",
        pattern=re.compile(
            r"exec_command\s+failed|apply_patch\s+verification\s+failed|failed\s+to\s+record\s+rollout\s+items|Host\s+PC\s+rebooted|Runner\s+died\s+mid-run",
            re.IGNORECASE,
        ),
        description="Codex tool/session/runner crash error.",
    ),
    ErrorRule(
        rule_id="vibe.infra.charmap",
        providers=("vibe",),
        classification="infrastructure_failure",
        pattern=re.compile(r"'charmap'\s+codec\s+can't\s+encode\s+character", re.IGNORECASE),
        description="Mistral Vibe Windows console charmap encoding failure.",
    ),
    # --- 5. Non-fatal stream/stderr noise rules ---
    ErrorRule(
        rule_id="codex.noise.reconnect_or_fallback",
        providers=("codex",),
        classification="non_fatal",
        pattern=re.compile(
            r"Reconnecting\.\.\.\s*\d+/\d+|Falling\s+back\s+from\s+WebSockets\s+to\s+HTTPS\s+transport",
            re.IGNORECASE,
        ),
        description="Codex transient reconnect or WebSocket fallback event.",
    ),
    ErrorRule(
        rule_id="codex.noise.stderr_rmcp_models",
        providers=("codex",),
        classification="non_fatal",
        pattern=re.compile(
            r"ERROR\s+rmcp::transport::worker:|ERROR\s+codex_models_manager::manager:\s*failed\s+to\s+refresh\s+available\s+models",
            re.IGNORECASE,
        ),
        description="Codex benign stderr noise observed on passing jobs.",
    ),
)


def _extract_reset_from_match(
    rule: ErrorRule,
    match: re.Match[str],
    *,
    now: dt.datetime,
    local_tz: dt.tzinfo | None,
) -> tuple[dt.datetime | None, str | None]:
    groups = match.groupdict()
    if rule.reset_kind == "duration":
        dur_str = groups.get("dur")
        if dur_str:
            secs = parse_duration_seconds(dur_str)
            if secs is not None:
                return (now + dt.timedelta(seconds=secs)).astimezone(dt.timezone.utc), dur_str
    elif rule.reset_kind == "wall_clock_or_duration":
        time_str = groups.get("time")
        if time_str:
            resolved = resolve_wall_clock_reset(time_str, now=now, local_tz=local_tz)
            return resolved, time_str.strip()
        dur_str = groups.get("dur")
        if dur_str:
            secs = parse_duration_seconds(dur_str)
            if secs is not None:
                return (now + dt.timedelta(seconds=secs)).astimezone(dt.timezone.utc), dur_str
    elif rule.reset_kind == "wall_clock_tz":
        time_str = groups.get("time")
        tz_name = groups.get("tz")
        if time_str:
            resolved = resolve_wall_clock_reset(
                time_str,
                tz_name=tz_name.strip() if tz_name else None,
                now=now,
                local_tz=local_tz,
            )
            hint = f"{time_str.strip()} ({tz_name.strip()})" if tz_name else time_str.strip()
            return resolved, hint
    return None, None


def _try_parse_json_lines(text: str) -> list[dict[str, Any]]:
    """Parse JSON object or JSONL lines if text contains structured records."""
    stripped = text.strip()
    if not stripped:
        return []
    try:
        single = json.loads(stripped)
        if isinstance(single, dict):
            return [single]
    except ValueError:
        pass
    records: list[dict[str, Any]] = []
    for line in text.splitlines():
        line_s = line.strip()
        if not line_s.startswith("{"):
            continue
        try:
            obj = json.loads(line_s)
        except ValueError:
            continue
        if isinstance(obj, dict):
            records.append(obj)
    return records


def _first_non_empty_line(text: str) -> str:
    for line in text.splitlines():
        s = line.strip()
        if s:
            return s[:240]
    return ""


def _parse_structured_records(
    provider: str,
    records: list[dict[str, Any]],
    *,
    now: dt.datetime,
    local_tz: dt.tzinfo | None,
) -> ParsedError | None:
    """Inspect structured JSON/JSONL records from CLIs and legacy logs."""
    if not records:
        return None

    # 1. Legacy agyw ledger records
    if provider == "agyw":
        for rec in records:
            status = str(rec.get("status", "")).lower()
            reason = str(rec.get("termination_reason", "")).lower()
            if status == "quota_exhausted" or reason == "quota_exhausted":
                return ParsedError(
                    classification="quota",
                    is_quota=True,
                    rule_id="agyw.ledger.quota_exhausted",
                    provider=provider,
                    message=f"agyw ledger status={status or reason}",
                )
        first_status = records[0].get("status") or records[0].get("termination_reason") or "legacy_error"
        return ParsedError(
            classification="infrastructure_failure",
            is_quota=False,
            rule_id="agyw.ledger.non_quota",
            provider=provider,
            message=f"agyw ledger status={first_status}",
        )

    # 2. Legacy terra-mcp-worker audit records
    if provider == "terra-mcp-worker":
        for rec in records:
            err_code = str(rec.get("error_code", "")).lower()
            if err_code == "quota_exhausted":
                return ParsedError(
                    classification="quota",
                    is_quota=True,
                    rule_id="terra_audit.quota_exhausted",
                    provider=provider,
                    message="terra audit error_code=quota_exhausted",
                )
        for rec in records:
            if str(rec.get("error_code", "")).lower() == "timeout":
                return ParsedError(
                    classification="timeout",
                    is_quota=False,
                    rule_id="terra_audit.timeout",
                    provider=provider,
                    message="terra audit error_code=timeout",
                )
        first_code = records[0].get("error_code") or records[0].get("status") or "legacy_error"
        return ParsedError(
            classification="infrastructure_failure",
            is_quota=False,
            rule_id="terra_audit.non_quota",
            provider=provider,
            message=f"terra audit error_code={first_code}",
        )

    # 3. Claude result / stream-json records
    if provider == "claude":
        for rec in records:
            if rec.get("type") == "rate_limit_event":
                info = rec.get("rate_limit_info") or {}
                if isinstance(info, dict) and info.get("status") == "rejected":
                    resets_at = info.get("resetsAt")
                    reset_dt = (
                        dt.datetime.fromtimestamp(int(resets_at), tz=dt.timezone.utc)
                        if isinstance(resets_at, (int, float))
                        else None
                    )
                    return ParsedError(
                        classification="quota",
                        is_quota=True,
                        rule_id="claude.stream_json.rate_limit_rejected",
                        provider=provider,
                        message=f"Claude rate_limit_event rejected ({info.get('rateLimitType') or 'limit'})",
                        reset_at=reset_dt,
                        reset_hint=str(resets_at) if resets_at is not None else None,
                        http_status=429,
                    )
            if rec.get("is_error") is True:
                msg = str(rec.get("result") or "")
                status_code = rec.get("api_error_status")
                parsed_text = _match_rules("claude", msg, now=now, local_tz=local_tz)
                if parsed_text is not None:
                    return ParsedError(
                        classification=parsed_text.classification,
                        is_quota=parsed_text.is_quota,
                        rule_id=parsed_text.rule_id,
                        provider=provider,
                        message=msg[:240],
                        reset_at=parsed_text.reset_at,
                        reset_hint=parsed_text.reset_hint,
                        http_status=status_code if isinstance(status_code, int) else None,
                    )
                if status_code == 429:
                    return ParsedError(
                        classification="quota",
                        is_quota=True,
                        rule_id="claude.result.http_429",
                        provider=provider,
                        message=msg[:240] or "Claude API HTTP 429",
                        http_status=429,
                    )
                return ParsedError(
                    classification="infrastructure_failure",
                    is_quota=False,
                    rule_id="claude.result.error",
                    provider=provider,
                    message=msg[:240] or "Claude error result",
                    http_status=status_code if isinstance(status_code, int) else None,
                )

    # 4. Codex JSONL records
    if provider == "codex":
        fatal_messages: list[str] = []
        non_fatal_messages: list[str] = []
        for rec in records:
            rtype = rec.get("type")
            if rtype == "error":
                msg = str(rec.get("message") or "")
                if msg.startswith("Reconnecting"):
                    non_fatal_messages.append(msg)
                else:
                    fatal_messages.append(msg)
            elif rtype == "turn.failed":
                err = rec.get("error")
                msg = str(err.get("message") if isinstance(err, dict) else err or "turn.failed")
                fatal_messages.append(msg)
            elif rtype == "item.completed":
                item = rec.get("item")
                if isinstance(item, dict) and item.get("type") == "error":
                    msg = str(item.get("message") or "")
                    if "Falling back from WebSockets to HTTPS transport" in msg:
                        non_fatal_messages.append(msg)
                    else:
                        fatal_messages.append(msg)

        for msg in fatal_messages:
            matched = _match_rules("codex", msg, now=now, local_tz=local_tz)
            if matched is not None and matched.is_quota:
                return ParsedError(
                    classification="quota",
                    is_quota=True,
                    rule_id=matched.rule_id,
                    provider=provider,
                    message=msg[:240],
                    reset_at=matched.reset_at,
                    reset_hint=matched.reset_hint,
                )
        if fatal_messages:
            first = fatal_messages[0]
            matched = _match_rules("codex", first, now=now, local_tz=local_tz)
            return ParsedError(
                classification=matched.classification if matched else "infrastructure_failure",
                is_quota=False,
                rule_id=matched.rule_id if matched else "codex.json.fatal_error",
                provider=provider,
                message=first[:240],
            )
        if non_fatal_messages and all(
            rec.get("type") in ("error", "item.completed", "item.started", "item.updated", "thread.started", "turn.started", "turn.completed")
            for rec in records
        ):
            return ParsedError(
                classification="non_fatal",
                is_quota=False,
                rule_id="codex.noise.reconnect_or_fallback",
                provider=provider,
                message=non_fatal_messages[-1][:240],
            )

    # 5. Antigravity stdout.json
    if provider == "agy":
        for rec in records:
            if rec.get("status") == "ERROR" or rec.get("finished_reason") == "error":
                err_msg = str(rec.get("error") or "")
                matched = _match_rules("agy", err_msg, now=now, local_tz=local_tz)
                if matched is not None:
                    return ParsedError(
                        classification=matched.classification,
                        is_quota=matched.is_quota,
                        rule_id=matched.rule_id,
                        provider=provider,
                        message=err_msg[:240],
                        reset_at=matched.reset_at,
                        reset_hint=matched.reset_hint,
                        http_status=429 if matched.is_quota else None,
                    )
                return ParsedError(
                    classification="infrastructure_failure",
                    is_quota=False,
                    rule_id="agy.stdout.error",
                    provider=provider,
                    message=err_msg[:240] or "agy ERROR result",
                )

    # 6. Mistral Vibe result.json / JSONL
    if provider == "vibe":
        for rec in records:
            err_obj = rec.get("error") if isinstance(rec.get("error"), dict) else {}
            code = str(err_obj.get("code") or rec.get("status") or "").lower()
            msg = str(err_obj.get("message") or rec.get("message") or "")
            if code == "limit_reached":
                return ParsedError(
                    classification="limit_reached",
                    is_quota=False,
                    rule_id="vibe.result.limit_reached",
                    provider=provider,
                    message=msg[:240] or "Vibe limit_reached",
                )
            if code == "timeout":
                return ParsedError(
                    classification="timeout",
                    is_quota=False,
                    rule_id="vibe.result.timeout",
                    provider=provider,
                    message=msg[:240] or "Vibe timeout",
                )
            if code == "budget_exceeded":
                return ParsedError(
                    classification="quota",
                    is_quota=True,
                    rule_id="vibe.result.budget_exceeded",
                    provider=provider,
                    message=msg[:240] or "Vibe daily budget exceeded",
                )
            if code:
                return ParsedError(
                    classification="infrastructure_failure",
                    is_quota=False,
                    rule_id=f"vibe.result.{code}",
                    provider=provider,
                    message=msg[:240] or f"Vibe {code}",
                )

    return None


def _match_rules(
    provider: str,
    text: str,
    *,
    now: dt.datetime,
    local_tz: dt.tzinfo | None,
) -> ParsedError | None:
    if not text.strip():
        return None
    for rule in ERROR_RULES:
        if "*" not in rule.providers and provider not in rule.providers:
            continue
        match = rule.pattern.search(text)
        if not match:
            continue
        reset_at, reset_hint = _extract_reset_from_match(rule, match, now=now, local_tz=local_tz)
        http_status = 429 if rule.classification == "quota" and "429" in text else None
        return ParsedError(
            classification=rule.classification,
            is_quota=(rule.classification == "quota"),
            rule_id=rule.rule_id,
            provider=provider,
            message=_first_non_empty_line(match.group(0)) or _first_non_empty_line(text),
            reset_at=reset_at,
            reset_hint=reset_hint,
            http_status=http_status,
        )
    return None


def parse_error_text(
    provider: str,
    text: str,
    *,
    now: dt.datetime | None = None,
    local_tz: dt.tzinfo | None = None,
) -> ParsedError:
    """Classify raw error/log text for a provider using structured checks then table rules.

    Unknown error text always resolves to 'infrastructure_failure', never guessed as 'quota'.
    """
    canon = normalize_provider(provider)
    ref_now = (now or utc_now()).astimezone(dt.timezone.utc)

    records = _try_parse_json_lines(text)
    if records:
        structured = _parse_structured_records(canon, records, now=ref_now, local_tz=local_tz)
        if structured is not None:
            return structured

    matched = _match_rules(canon, text, now=ref_now, local_tz=local_tz)
    if matched is not None:
        return matched

    return ParsedError(
        classification="infrastructure_failure",
        is_quota=False,
        rule_id="unknown_fallback",
        provider=canon,
        message=_first_non_empty_line(text) or "Unknown error output",
    )


def parse_job_output(
    provider: str,
    *,
    stdout: str = "",
    stderr: str = "",
    exit_code: int | None = None,
    now: dt.datetime | None = None,
    local_tz: dt.tzinfo | None = None,
) -> ParsedError:
    """Classify a full job's stdout, stderr, and exit_code.

    Quota signals in either stream take precedence over stderr noise or exit codes.
    Non-fatal stream/stderr noise with exit_code 0 (or None) returns classification 'non_fatal' (or 'ok').
    """
    canon = normalize_provider(provider)
    ref_now = (now or utc_now()).astimezone(dt.timezone.utc)

    # Check structured stdout first, then stderr, then combined text.
    candidates: list[ParsedError] = []
    for chunk in (stdout, stderr):
        if chunk and chunk.strip():
            candidates.append(parse_error_text(canon, chunk, now=ref_now, local_tz=local_tz))

    for item in candidates:
        if item.classification == "quota":
            return item
    for item in candidates:
        if item.classification in ("timeout", "limit_reached", "infrastructure_failure"):
            # If the rule was unknown_fallback and exit_code == 0, don't override a clean exit unless
            # the other stream or non-zero exit indicates failure.
            if item.rule_id == "unknown_fallback" and exit_code == 0:
                continue
            return item

    if exit_code == 0:
        if candidates and all(c.classification == "non_fatal" for c in candidates):
            return candidates[0]
        return ParsedError(
            classification="ok",
            is_quota=False,
            rule_id="exit_zero",
            provider=canon,
            message="Job exited cleanly",
        )

    if candidates:
        return candidates[0]

    return ParsedError(
        classification="infrastructure_failure",
        is_quota=False,
        rule_id="unknown_fallback",
        provider=canon,
        message=f"Job failed with exit_code={exit_code}" if exit_code is not None else "Empty error output",
    )


def extract_codex_rate_limits(rollout_path: Path) -> dict[str, Any] | None:
    """Read the latest token_count rate_limits snapshot from a Codex rollout JSONL file.

    Returns normalized window percentages and reset timestamps, or None if unavailable.
    """
    if not rollout_path.is_file():
        return None
    latest: dict[str, Any] | None = None
    for line in rollout_path.read_text(encoding="utf-8", errors="replace").splitlines():
        if "rate_limits" not in line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        payload = obj.get("payload")
        if isinstance(payload, dict) and payload.get("type") == "token_count":
            rl = payload.get("rate_limits")
            if isinstance(rl, dict):
                latest = rl
    if latest is None:
        return None

    primary = latest.get("primary") if isinstance(latest.get("primary"), dict) else {}
    secondary = latest.get("secondary") if isinstance(latest.get("secondary"), dict) else {}

    def _epoch_iso(val: Any) -> str | None:
        if isinstance(val, (int, float)):
            return format_utc_iso(dt.datetime.fromtimestamp(float(val), tz=dt.timezone.utc))
        return None

    return {
        "limit_id": latest.get("limit_id"),
        "plan_type": latest.get("plan_type"),
        "primary_used_percent": primary.get("used_percent"),
        "primary_window_minutes": primary.get("window_minutes"),
        "primary_resets_at": _epoch_iso(primary.get("resets_at")),
        "secondary_used_percent": secondary.get("used_percent"),
        "secondary_window_minutes": secondary.get("window_minutes"),
        "secondary_resets_at": _epoch_iso(secondary.get("resets_at")),
        "credits": latest.get("credits"),
    }


def find_codex_rollout(thread_id: str, sessions_dir: Path | None = None) -> Path | None:
    """Locate the Codex session rollout JSONL matching thread_id under sessions_dir."""
    if not thread_id:
        return None
    root = sessions_dir or (Path.home() / ".codex" / "sessions")
    if not root.is_dir():
        return None
    matches = sorted(root.rglob(f"*{thread_id}*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
    return matches[0] if matches else None


def dispatch_state_dir(host_cfg: dict[str, Any], state_dir_override: Path | None = None) -> Path:
    """Return the dispatcher state directory (<state_root>\\.dispatch or override)."""
    if state_dir_override is not None:
        return state_dir_override
    return Path(host_cfg["state_root"]) / ".dispatch"


@contextmanager
def _short_file_lock(lock_path: Path, timeout_s: float = 30.0) -> Iterator[None]:
    """Acquire a short cross-process file lock via dispatch.state.dispatch_lock."""
    from .state import dispatch_lock

    with dispatch_lock(lock_path, timeout_s=timeout_s):
        yield


def _atomic_write_json(path: Path, payload: Any) -> None:
    from .state import atomic_write_json

    atomic_write_json(path, payload)


def default_pools_state(lanes_data: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Build default unknown pool entries for every pool defined in lanes.json."""
    return {
        pool_name: {
            "state": "unknown",
            "until": None,
            "source": None,
            "seen": None,
        }
        for pool_name in lanes_data.get("pools", {})
    }


def load_pools(pools_path: Path, lanes_data: dict[str, Any] | None = None) -> dict[str, dict[str, Any]]:
    """Load pools.json if present, backfilling any configured pools as unknown."""
    state = default_pools_state(lanes_data) if lanes_data else {}
    if not pools_path.is_file():
        return state
    raw = pools_path.read_text(encoding="utf-8")
    data = json.loads(raw) if raw.strip() else {}
    if not isinstance(data, dict):
        raise ValueError(f"Invalid pools file {pools_path}: expected JSON object")
    for pool_name, entry in data.items():
        if isinstance(entry, dict):
            merged = {"state": "unknown", "until": None, "source": None, "seen": None}
            merged.update(entry)
            state[pool_name] = merged
    return state


def save_pools(
    pools_path: Path,
    pools_state: dict[str, Any],
    *,
    lock_path: Path | None = None,
) -> None:
    """Persist pools.json atomically under dispatch.lock."""
    target_lock = lock_path or pools_path.with_name("dispatch.lock")
    with _short_file_lock(target_lock):
        _atomic_write_json(pools_path, pools_state)


def compute_daily_spend_usd(
    ledger_path: Path | None,
    *,
    pool: str = "mistral",
    target_date: dt.date | None = None,
    now: dt.datetime | None = None,
) -> float:
    """Fold ledger.jsonl events by attempt_id and sum today's USD spend for a dollar pool."""
    if ledger_path is None or not ledger_path.is_file():
        return 0.0
    ref_date = target_date or (now or utc_now()).astimezone(dt.timezone.utc).date()

    folded: dict[str, dict[str, Any]] = {}
    for line in ledger_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line_s = line.strip()
        if not line_s:
            continue
        try:
            event = json.loads(line_s)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        attempt_id = event.get("attempt_id")
        if not isinstance(attempt_id, str) or not attempt_id:
            continue
        rec = folded.setdefault(attempt_id, {})
        for key, value in event.items():
            if value is not None or key not in rec:
                rec[key] = value

    total = 0.0
    for rec in folded.values():
        if rec.get("pool") != pool:
            continue
        usd = rec.get("usd")
        if not isinstance(usd, (int, float)) or isinstance(usd, bool):
            continue
        ts_str = rec.get("time")
        if not isinstance(ts_str, str) or not ts_str:
            continue
        try:
            ts_date = parse_iso_datetime(ts_str).date()
        except ValueError:
            continue
        if ts_date == ref_date:
            total += float(usd)
    return round(total, 6)


def check_dollar_budget(
    pool_cfg: dict[str, Any],
    spent_today_usd: float,
    next_call_cap_usd: float,
    *,
    pool_name: str = "mistral",
) -> tuple[bool, float, str | None]:
    """Check whether a call with next_call_cap_usd fits inside a dollar pool's daily_budget_usd."""
    budget = float(pool_cfg.get("daily_budget_usd", 0.0))
    remaining = max(0.0, round(budget - spent_today_usd, 6))
    if next_call_cap_usd < 0:
        raise ValueError("next_call_cap_usd must be non-negative")
    if spent_today_usd + next_call_cap_usd > budget + 1e-9:
        return (
            False,
            remaining,
            f"{pool_name} daily budget exceeded: spent ${spent_today_usd:.2f} + cap ${next_call_cap_usd:.2f} > ${budget:.2f}",
        )
    return True, remaining, None


def check_mistral_budget(
    pool_cfg: dict[str, Any],
    spent_today_usd: float,
    next_call_cap_usd: float,
) -> tuple[bool, float, str | None]:
    """Backwards-compatible alias for check_dollar_budget on the mistral pool."""
    return check_dollar_budget(pool_cfg, spent_today_usd, next_call_cap_usd, pool_name="mistral")


def evaluate_pool(
    pool_name: str,
    pool_cfg: dict[str, Any],
    raw_entry: dict[str, Any] | None,
    *,
    now: dt.datetime | None = None,
    ledger_spent_usd: float | None = None,
) -> dict[str, Any]:
    """Evaluate a pool's live effective state considering reset expiry, thresholds, staleness, and budget."""
    ref_now = (now or utc_now()).astimezone(dt.timezone.utc)
    entry = dict(raw_entry) if raw_entry else {}
    state = entry.get("state") or "unknown"
    until = entry.get("until")
    source = entry.get("source")
    seen = entry.get("seen")
    reason: str | None = entry.get("note")
    stale = False
    needs_probe = False
    expired_from_exhausted = False

    # 1. Exhausted pool transitions to unknown once 'until' has passed; first job must probe.
    if state == "exhausted" and isinstance(until, str) and until.strip():
        try:
            until_dt = parse_iso_datetime(until)
        except ValueError:
            until_dt = None
        if until_dt is not None and ref_now >= until_dt:
            state = "unknown"
            until = None
            source = "reset_expired"
            needs_probe = True
            expired_from_exhausted = True
            reason = "reset window passed; probe before normal use"

    # 2. Anthropic window thresholds & staleness (unless actively exhausted by a 429 reset window).
    pct_5h = entry.get("pct_5h")
    pct_week = entry.get("pct_week")
    effective_pct: float | None = None
    if pct_5h is not None or pct_week is not None:
        vals = [float(v) for v in (pct_5h, pct_week) if v is not None]
        effective_pct = max(vals) if vals else None

    if pool_cfg.get("kind") == "window" and (
        "low_pct" in pool_cfg or "stop_pct" in pool_cfg or "stale_after_min" in pool_cfg
    ):
        if not (state == "exhausted" and source == "quota_error"):
            stale_min = pool_cfg.get("stale_after_min")
            if stale_min is not None and effective_pct is not None and not expired_from_exhausted:
                is_stale = True
                if isinstance(seen, str) and seen.strip():
                    try:
                        seen_dt = parse_iso_datetime(seen)
                        age_s = (ref_now - seen_dt).total_seconds()
                        is_stale = age_s > float(stale_min) * 60.0
                    except ValueError:
                        is_stale = True
                if is_stale:
                    state = "unknown"
                    stale = True
                    reason = f"stale (>{stale_min:g}m)"
                else:
                    stop_pct = pool_cfg.get("stop_pct")
                    low_pct = pool_cfg.get("low_pct")
                    if stop_pct is not None and effective_pct >= float(stop_pct):
                        state = "exhausted"
                        reason = f"pct {effective_pct:g}% >= stop_pct {stop_pct:g}%"
                    elif low_pct is not None and effective_pct >= float(low_pct):
                        state = "low"
                        reason = f"pct {effective_pct:g}% >= low_pct {low_pct:g}%"
                    else:
                        state = "ok"
                        reason = None

    # 3. Dollar-billed pool (mistral) daily budget.
    daily_budget = pool_cfg.get("daily_budget_usd")
    daily_spent: float | None = None
    remaining_usd: float | None = None
    if pool_cfg.get("kind") == "dollars":
        today_str = ref_now.date().isoformat()
        manual_today = (
            entry.get("daily_spent_usd") is not None
            and entry.get("spent_date") == today_str
            and entry.get("source") == "manual_set"
        )
        if ledger_spent_usd is not None and not (manual_today and ledger_spent_usd == 0.0):
            daily_spent = round(float(ledger_spent_usd), 6)
        elif entry.get("daily_spent_usd") is not None and entry.get("spent_date") == today_str:
            daily_spent = round(float(entry["daily_spent_usd"]), 6)
        else:
            daily_spent = 0.0

        budget_f = float(daily_budget or 0.0)
        remaining_usd = max(0.0, round(budget_f - daily_spent, 6))
        if state != "exhausted":
            if budget_f <= 0 or daily_spent >= budget_f - 1e-9:
                state = "exhausted"
                source = source or "daily_budget"
                reason = f"daily budget exhausted (${daily_spent:.2f}/${budget_f:.2f})"
            else:
                state = "ok"
                source = source or "daily_budget"
                reason = None

    # 4. Google / unknown probe guidance.
    if state == "unknown" and pool_name == "google":
        needs_probe = True

    effective_max_concurrency = pool_cfg.get("max_concurrency")
    if pool_name == "anthropic" and state == "unknown":
        effective_max_concurrency = 1

    result: dict[str, Any] = {
        "pool": pool_name,
        "kind": pool_cfg.get("kind"),
        "state": state,
        "until": until,
        "source": source,
        "seen": seen,
        "job": entry.get("job"),
        "reason": reason,
        "stale": stale,
        "needs_probe": needs_probe,
        "effective_max_concurrency": effective_max_concurrency,
    }
    if effective_pct is not None or pool_name == "anthropic":
        result["pct_5h"] = pct_5h
        result["pct_week"] = pct_week
        result["pct"] = effective_pct
        result["planner_opus_allowed"] = (
            state == "ok"
            and effective_pct is not None
            and (pool_cfg.get("low_pct") is None or effective_pct < float(pool_cfg["low_pct"]))
        )
    if pool_cfg.get("kind") == "dollars":
        result["daily_budget_usd"] = daily_budget
        result["daily_spent_usd"] = daily_spent
        result["remaining_usd"] = remaining_usd
    if "mocked" in entry:
        result["mocked"] = entry["mocked"]
    return result


def evaluate_all_pools(
    lanes_data: dict[str, Any],
    pools_state: dict[str, Any],
    *,
    now: dt.datetime | None = None,
    ledger_path: Path | None = None,
) -> dict[str, dict[str, Any]]:
    """Evaluate every pool configured in lanes.json."""
    ref_now = (now or utc_now()).astimezone(dt.timezone.utc)
    evaluated: dict[str, dict[str, Any]] = {}
    for pool_name, pool_cfg in lanes_data.get("pools", {}).items():
        spent = None
        if pool_cfg.get("kind") == "dollars" and ledger_path is not None and ledger_path.is_file():
            spent = compute_daily_spend_usd(ledger_path, pool=pool_name, now=ref_now)
        evaluated[pool_name] = evaluate_pool(
            pool_name,
            pool_cfg,
            pools_state.get(pool_name),
            now=ref_now,
            ledger_spent_usd=spent,
        )
    return evaluated


def requires_probe(
    pool_name: str,
    evaluated_pool: dict[str, Any],
    *,
    wave_size: int = 1,
) -> tuple[bool, str | None]:
    """Return (must_probe, reason) before dispatching to pool_name."""
    state = evaluated_pool.get("state", "unknown")
    if state == "exhausted":
        return False, None
    if state == "unknown":
        if evaluated_pool.get("needs_probe"):
            return True, evaluated_pool.get("reason") or f"{pool_name} pool requires probe before use"
        if wave_size >= 5:
            return True, f"wave of {wave_size} jobs requires probing unknown pool {pool_name!r} first"
    return False, None


def format_age_label(age_seconds: float | None) -> str:
    """Format an age in seconds into a concise human-readable label."""
    if age_seconds is None:
        return "never"
    secs = max(0, int(age_seconds))
    if secs < 10:
        return "just now"
    if secs < 60:
        return f"{secs}s ago"
    if secs < 3600:
        return f"{secs // 60}m ago"
    if secs < 86400:
        return f"{secs // 3600}h ago"
    return f"{secs // 86400}d ago"


def compute_pool_age(
    seen: str | None,
    *,
    now: dt.datetime | None = None,
) -> tuple[float | None, str]:
    """Return (age_seconds, age_label) for a pool's 'seen' ISO timestamp."""
    if not isinstance(seen, str) or not seen.strip():
        return None, "never"
    try:
        seen_dt = parse_iso_datetime(seen)
    except ValueError:
        return None, "never"
    ref_now = (now or utc_now()).astimezone(dt.timezone.utc)
    age_s = round(max(0.0, (ref_now - seen_dt).total_seconds()), 1)
    return age_s, format_age_label(age_s)


def enrich_pool_snapshot(
    evaluated_pool: dict[str, Any],
    pool_cfg: dict[str, Any] | None = None,
    *,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Return a copy of an evaluated pool enriched with X5 status display fields."""
    info = dict(evaluated_pool)
    cfg = pool_cfg or {}
    age_seconds, age_label = compute_pool_age(info.get("seen"), now=now)
    info["age_seconds"] = age_seconds
    info["age_label"] = age_label
    info["stale"] = bool(info.get("stale", False))
    info["reset_at"] = info.get("until")

    kind = info.get("kind") or cfg.get("kind")
    used_pct: float | None = None
    remaining_pct: float | None = None

    if kind == "window":
        info.setdefault("pct_5h", None)
        info.setdefault("pct_week", None)
        info.setdefault("pct", None)
        pct_val = info.get("pct")
        if isinstance(pct_val, (int, float)) and not isinstance(pct_val, bool):
            used_pct = round(min(100.0, max(0.0, float(pct_val))), 2)
            remaining_pct = round(max(0.0, 100.0 - used_pct), 2)
    elif kind == "dollars":
        budget = info.get("daily_budget_usd")
        spent = info.get("daily_spent_usd")
        if (
            isinstance(budget, (int, float))
            and not isinstance(budget, bool)
            and float(budget) > 0
            and isinstance(spent, (int, float))
            and not isinstance(spent, bool)
        ):
            used_pct = round(min(100.0, max(0.0, (float(spent) / float(budget)) * 100.0)), 2)
            remaining_pct = round(max(0.0, 100.0 - used_pct), 2)

    info["used_pct"] = used_pct
    info["remaining_pct"] = remaining_pct
    return info


def to_decision_snapshot(evaluated_pools: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Convert evaluated pool states into the compact dict expected by decision.v1.json."""
    return {
        name: {
            "state": info["state"],
            "until": info.get("until"),
            "source": info.get("source"),
            "seen": info.get("seen"),
        }
        for name, info in evaluated_pools.items()
    }


def _validate_pct(name: str, value: float | None) -> float | None:
    if value is None:
        return None
    val = float(value)
    if not 0.0 <= val <= 100.0:
        raise ValueError(f"{name} must be between 0 and 100 (got {value})")
    return val


def set_pool_manual(
    pools_state: dict[str, dict[str, Any]],
    lanes_data: dict[str, Any],
    pool_name: str,
    *,
    state: str | None = None,
    pct_5h: float | None = None,
    pct_week: float | None = None,
    until: str | None = None,
    reset_in: str | None = None,
    spent_usd: float | None = None,
    source: str = "manual_set",
    job: str | None = None,
    note: str | None = None,
    clear: bool = False,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Update a pool entry manually (e.g. `dispatch pools set anthropic --pct-5h 62 --pct-week 40`)."""
    pools_cfg = lanes_data.get("pools", {})
    if pool_name not in pools_cfg:
        raise ValueError(f"Unknown pool {pool_name!r}; configured: {', '.join(sorted(pools_cfg))}")

    ref_now = (now or utc_now()).astimezone(dt.timezone.utc)
    now_iso = format_utc_iso(ref_now)
    pool_cfg = pools_cfg[pool_name]

    if clear:
        entry: dict[str, Any] = {
            "state": "unknown",
            "until": None,
            "source": "manual_clear",
            "seen": now_iso,
        }
        pools_state[pool_name] = entry
        return evaluate_pool(pool_name, pool_cfg, entry, now=ref_now)

    pct_5h_v = _validate_pct("pct_5h", pct_5h)
    pct_week_v = _validate_pct("pct_week", pct_week)

    if state is not None and state not in POOL_STATES:
        raise ValueError(f"Invalid pool state {state!r}; expected one of {POOL_STATES}")

    if until is not None and reset_in is not None:
        raise ValueError("Specify at most one of --until and --reset-in")

    resolved_until: str | None = None
    if until is not None:
        resolved_until = format_utc_iso(parse_iso_datetime(until))
    elif reset_in is not None:
        secs = parse_duration_seconds(reset_in)
        if secs is None:
            raise ValueError(f"Invalid duration {reset_in!r} (expected e.g. '4h44m30s' or '90m')")
        resolved_until = format_utc_iso(ref_now + dt.timedelta(seconds=secs))

    prev = dict(pools_state.get(pool_name, {}))
    entry = {
        "state": state or prev.get("state") or "unknown",
        "until": resolved_until if (until is not None or reset_in is not None) else (None if state in ("ok", "low", "unknown") else prev.get("until")),
        "source": source,
        "seen": now_iso,
    }
    if job is not None:
        entry["job"] = job
    if note is not None:
        entry["note"] = note

    if pct_5h_v is not None or pct_week_v is not None:
        if pct_5h_v is not None:
            entry["pct_5h"] = pct_5h_v
        elif "pct_5h" in prev and prev.get("pct_5h") is not None:
            entry["pct_5h"] = prev["pct_5h"]
        if pct_week_v is not None:
            entry["pct_week"] = pct_week_v
        elif "pct_week" in prev and prev.get("pct_week") is not None:
            entry["pct_week"] = prev["pct_week"]
        vals = [float(v) for v in (entry.get("pct_5h"), entry.get("pct_week")) if v is not None]
        effective_pct = max(vals)
        stop_pct = pool_cfg.get("stop_pct")
        low_pct = pool_cfg.get("low_pct")
        if state is None:
            if stop_pct is not None and effective_pct >= float(stop_pct):
                entry["state"] = "exhausted"
            elif low_pct is not None and effective_pct >= float(low_pct):
                entry["state"] = "low"
            else:
                entry["state"] = "ok"

    if spent_usd is not None:
        if float(spent_usd) < 0:
            raise ValueError("spent_usd must be non-negative")
        entry["daily_spent_usd"] = round(float(spent_usd), 6)
        entry["spent_date"] = ref_now.date().isoformat()

    pools_state[pool_name] = entry
    return evaluate_pool(pool_name, pool_cfg, entry, now=ref_now)


def record_quota_exhaustion(
    pools_state: dict[str, dict[str, Any]],
    pool_name: str,
    parsed_error: ParsedError,
    *,
    job_id: str | None = None,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Mark a pool exhausted from a parsed quota error."""
    ref_now = (now or utc_now()).astimezone(dt.timezone.utc)
    entry = {
        "state": "exhausted",
        "until": format_utc_iso(parsed_error.reset_at) if parsed_error.reset_at else None,
        "source": "quota_error",
        "seen": format_utc_iso(ref_now),
        "job": job_id,
        "note": parsed_error.message,
    }
    pools_state[pool_name] = entry
    return entry


def record_rate_limits(
    pools_state: dict[str, dict[str, Any]],
    lanes_data: dict[str, Any],
    pool_name: str,
    rate_limits: Mapping[str, Any],
    *,
    job_id: str | None = None,
    now: dt.datetime | None = None,
) -> dict[str, Any] | None:
    """Update a window pool from a CLI's reported usage windows (extract_codex_rate_limits).

    The window of at most a day fills pct_5h and the longer one pct_week. A window at 100%
    marks the pool exhausted until that window resets. Returns the evaluated pool, or None
    when the snapshot has no usable percentages or the pool is not a window pool.
    """
    pool_cfg = (lanes_data.get("pools") or {}).get(pool_name)
    if not isinstance(pool_cfg, Mapping) or pool_cfg.get("kind") != "window":
        return None
    short_pct = week_pct = None
    full_reset: str | None = None
    for prefix in ("primary", "secondary"):
        pct = rate_limits.get(f"{prefix}_used_percent")
        if not isinstance(pct, (int, float)) or isinstance(pct, bool):
            continue
        pct = min(100.0, max(0.0, float(pct)))
        minutes = rate_limits.get(f"{prefix}_window_minutes")
        is_short = (minutes <= 1440) if isinstance(minutes, (int, float)) else prefix == "primary"
        if is_short:
            short_pct = pct
        else:
            week_pct = pct
        if pct >= 100.0 and isinstance(rate_limits.get(f"{prefix}_resets_at"), str):
            full_reset = max(full_reset or "", rate_limits[f"{prefix}_resets_at"])
    if short_pct is None and week_pct is None:
        return None
    return set_pool_manual(
        pools_state,
        lanes_data,
        pool_name,
        state="exhausted" if full_reset else None,
        pct_5h=short_pct,
        pct_week=week_pct,
        until=full_reset,
        source="cli_rate_limits",
        job=job_id,
        now=now,
    )


def resolve_probe_lane(
    lanes_data: dict[str, Any],
    pool_name: str,
    lane_override: str | None = None,
) -> tuple[str, dict[str, Any]]:
    """Determine which worker lane should probe a pool."""
    pools_cfg = lanes_data.get("pools", {})
    lanes_cfg = lanes_data.get("lanes", {})
    if pool_name not in pools_cfg:
        raise ValueError(f"Unknown pool {pool_name!r}; configured: {', '.join(sorted(pools_cfg))}")

    if lane_override:
        if lane_override not in lanes_cfg or is_pseudo_lane(lanes_cfg[lane_override]):
            raise ValueError(f"Probe lane {lane_override!r} is not a worker lane")
        spec = lanes_cfg[lane_override]
        if spec.get("pool") != pool_name:
            raise ValueError(f"Lane {lane_override!r} belongs to pool {spec.get('pool')!r}, not {pool_name!r}")
        return lane_override, spec

    configured_probe = pools_cfg[pool_name].get("probe_lane")
    if configured_probe:
        return configured_probe, lanes_cfg[configured_probe]

    for lane_id, spec in lanes_cfg.items():
        if is_pseudo_lane(spec):
            continue
        if spec.get("pool") == pool_name and spec.get("state") == "active":
            return lane_id, spec

    for lane_id, spec in lanes_cfg.items():
        if is_pseudo_lane(spec):
            continue
        if spec.get("pool") == pool_name:
            return lane_id, spec

    raise ValueError(f"No probe lane found for pool {pool_name!r}")


def _lane_provider(lane_spec: dict[str, Any]) -> str:
    family = str(lane_spec.get("family", "")).lower()
    launcher = str(lane_spec.get("launcher", "")).lower()
    if launcher == "vibe" or family == "mistral":
        return "vibe"
    if launcher == "localscout" or family == "qwen":
        return "localscout"
    if family == "openai":
        return "codex"
    if family == "anthropic":
        return "claude"
    if family == "google":
        return "agy"
    return family or launcher


ProbeRunner = Callable[[str, dict[str, Any]], tuple[int, str, str]]


def probe_pool(
    pools_state: dict[str, dict[str, Any]],
    lanes_data: dict[str, Any],
    pool_name: str,
    *,
    lane: str | None = None,
    runner: ProbeRunner | None = None,
    mock_outcome: str = "ok",
    mock_stdout: str = "",
    mock_stderr: str = "",
    mock_exit_code: int | None = None,
    dry_run: bool = False,
    now: dt.datetime | None = None,
    local_tz: dt.tzinfo | None = None,
) -> dict[str, Any]:
    """Probe a pool (mocked by default until P5) and update pools_state unless dry_run."""
    ref_now = (now or utc_now()).astimezone(dt.timezone.utc)
    probe_lane, lane_spec = resolve_probe_lane(lanes_data, pool_name, lane_override=lane)
    provider = _lane_provider(lane_spec)
    pool_cfg = lanes_data["pools"][pool_name]

    mocked = runner is None
    if runner is not None:
        exit_code, stdout, stderr = runner(probe_lane, lane_spec)
    else:
        if mock_outcome == "ok":
            exit_code = 0 if mock_exit_code is None else mock_exit_code
            stdout = mock_stdout or json.dumps({"status": "ok", "probe": probe_lane})
            stderr = mock_stderr
        elif mock_outcome == "quota":
            exit_code = 1 if mock_exit_code is None else mock_exit_code
            stdout = mock_stdout
            stderr = mock_stderr
            if not stdout and not stderr:
                if provider == "agy":
                    stderr = "error: Individual quota reached. Please upgrade your subscription to increase your limits. Resets in 1h0m0s."
                elif provider == "codex":
                    stdout = json.dumps({"type": "error", "message": "You\u2019ve hit your usage limit. try again at 5:00 PM."})
                elif provider == "claude":
                    stdout = json.dumps({"type": "result", "subtype": "success", "is_error": True, "api_error_status": 429, "result": "You've hit your session limit \u00b7 resets 5pm (America/New_York)"})
                else:
                    stdout = json.dumps({"status": "error", "error": {"code": "budget_exceeded", "message": "Daily budget exceeded"}})
        elif mock_outcome == "infrastructure_failure":
            exit_code = 1 if mock_exit_code is None else mock_exit_code
            stdout = mock_stdout
            stderr = mock_stderr or "mock infrastructure failure during probe"
        else:
            raise ValueError(f"Unsupported mock_outcome {mock_outcome!r}")

    parsed = parse_job_output(
        provider,
        stdout=stdout,
        stderr=stderr,
        exit_code=exit_code,
        now=ref_now,
        local_tz=local_tz,
    )

    if not dry_run:
        if parsed.classification == "ok" or parsed.classification == "non_fatal":
            pools_state[pool_name] = {
                "state": "ok",
                "until": None,
                "source": "probe_mock" if mocked else "probe",
                "seen": format_utc_iso(ref_now),
                "mocked": mocked,
                "note": f"probe ok via {probe_lane}",
            }
        elif parsed.classification == "quota":
            entry = record_quota_exhaustion(pools_state, pool_name, parsed, job_id=None, now=ref_now)
            entry["source"] = "quota_error"
            entry["mocked"] = mocked
        else:
            # Infrastructure or per-call failure does not mark the pool exhausted, but records unknown/error.
            pools_state[pool_name] = {
                "state": "unknown",
                "until": None,
                "source": "probe_failed",
                "seen": format_utc_iso(ref_now),
                "mocked": mocked,
                "note": parsed.message,
            }

    evaluated = evaluate_pool(pool_name, pool_cfg, pools_state.get(pool_name), now=ref_now)
    return {
        "pool": pool_name,
        "lane": probe_lane,
        "provider": provider,
        "mocked": mocked,
        "dry_run": dry_run,
        "exit_code": exit_code,
        "parsed": parsed.to_dict(),
        "pool_state": evaluated,
    }


def load_runtime_context(
    *,
    lanes_path: Path = DEFAULT_LANES_PATH,
    hub_config_path: Path = DEFAULT_HUB_CONFIG_PATH,
    hosts_dir: Path = DEFAULT_HOSTS_DIR,
    host_override: str | None = None,
    state_dir_override: Path | None = None,
    ledger_override: Path | None = None,
    user_lanes_path: Path | None = None,
    use_user_lanes: bool = True,
) -> tuple[dict[str, Any], dict[str, Any], Path, Path]:
    """Load lanes registry, active host config, pools.json path, and ledger.jsonl path."""
    lanes_data = load_lanes(
        lanes_path=lanes_path,
        hub_config_path=hub_config_path,
        hosts_dir=hosts_dir,
        user_lanes_path=user_lanes_path,
        use_user_lanes=use_user_lanes,
    )
    host_cfg = resolve_host(host_override, hosts_dir=hosts_dir)
    state_dir = dispatch_state_dir(host_cfg, state_dir_override=state_dir_override)
    pools_path = state_dir / "pools.json"
    ledger_path = ledger_override if ledger_override is not None else (state_dir / "ledger.jsonl")
    return lanes_data, host_cfg, pools_path, ledger_path
