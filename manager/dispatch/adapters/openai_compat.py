"""OpenAI-compatible `/chat/completions` adapter (Coordinator Spec §5, §9 X2)."""

from __future__ import annotations

import datetime as dt
import email.utils
import json
from pathlib import Path
import socket
import time
from typing import Any, Mapping
import urllib.error
import urllib.parse
import urllib.request

from ..keys import KeyStoreError, get_key, is_valid_provider_id, redact_secrets
from ..pools import ParsedError, utc_now
from . import AdapterResult
from .ollama_chat import is_loopback_host


def _merged_meta(
    lane_spec: Mapping[str, Any],
    provider_meta: Mapping[str, Any] | None,
) -> dict[str, Any]:
    meta: dict[str, Any] = {}
    if isinstance(provider_meta, Mapping):
        meta.update(provider_meta)
    if isinstance(lane_spec.get("provider_meta"), Mapping):
        meta.update(lane_spec["provider_meta"])
    return meta


def _build_chat_completions_url(raw_endpoint: str) -> str | None:
    endpoint = raw_endpoint.strip()
    if not endpoint:
        return None
    parsed = urllib.parse.urlparse(endpoint)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return None
    base = endpoint.rstrip("/")
    if base.endswith("/chat/completions"):
        return base
    return f"{base}/chat/completions"


def _non_bool_int(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def _non_bool_float(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return None


def _compute_usd_cost(
    usage: Mapping[str, Any],
    meta: Mapping[str, Any],
    lane_spec: Mapping[str, Any],
    *,
    tokens_in: int | None,
    tokens_out: int | None,
) -> float:
    for cost_key in ("cost", "total_cost"):
        direct = _non_bool_float(usage.get(cost_key))
        if direct is not None and direct >= 0.0:
            return round(direct, 6)

    pricing = meta.get("pricing") if isinstance(meta.get("pricing"), Mapping) else lane_spec.get("pricing")
    if isinstance(pricing, Mapping) and (tokens_in is not None or tokens_out is not None):
        in_rate = _non_bool_float(
            pricing.get("input_per_1m_usd")
            if pricing.get("input_per_1m_usd") is not None
            else pricing.get("input_usd_per_1m")
        )
        out_rate = _non_bool_float(
            pricing.get("output_per_1m_usd")
            if pricing.get("output_per_1m_usd") is not None
            else pricing.get("output_usd_per_1m")
        )
        if in_rate is not None or out_rate is not None:
            total = (
                float(tokens_in or 0) * float(in_rate or 0.0)
                + float(tokens_out or 0) * float(out_rate or 0.0)
            ) / 1_000_000.0
            return round(max(0.0, total), 6)

    # Return 0.0 when neither upstream usage cost nor per-1M pricing metadata is present.
    return 0.0


def _parse_retry_after(header_val: str | None, *, now: dt.datetime) -> tuple[dt.datetime | None, str | None]:
    if not header_val or not header_val.strip():
        return None, None
    cleaned = header_val.strip()
    try:
        secs = float(cleaned)
        if secs >= 0:
            return (now + dt.timedelta(seconds=secs)).astimezone(dt.timezone.utc), f"{secs:g}s"
    except ValueError:
        pass
    try:
        parsed_dt = email.utils.parsedate_to_datetime(cleaned)
        if parsed_dt.tzinfo is None:
            parsed_dt = parsed_dt.replace(tzinfo=dt.timezone.utc)
        return parsed_dt.astimezone(dt.timezone.utc), cleaned
    except (TypeError, ValueError):
        return None, cleaned


def _resolve_api_key(
    lane_id: str,
    lane_spec: Mapping[str, Any],
    meta: Mapping[str, Any],
    *,
    keys_dir: Path | str | None,
) -> tuple[str, str | None]:
    explicit = (
        meta.get("key_provider")
        or lane_spec.get("key_provider")
        or meta.get("provider")
        or lane_spec.get("provider")
    )
    if explicit is not None:
        provider_id = str(explicit).strip()
        return provider_id, get_key(provider_id, keys_dir=keys_dir)

    candidates: list[str] = [lane_id]
    family = lane_spec.get("family")
    if isinstance(family, str) and family.strip() and family.strip() not in candidates:
        candidates.append(family.strip())

    for cand in candidates:
        if is_valid_provider_id(cand):
            val = get_key(cand, keys_dir=keys_dir)
            if val is not None:
                return cand, val
    return candidates[0], None


def _redact_obj(obj: Any, secrets: tuple[str, ...]) -> Any:
    if isinstance(obj, str):
        return redact_secrets(obj, secrets)
    if isinstance(obj, list):
        return [_redact_obj(item, secrets) for item in obj]
    if isinstance(obj, dict):
        return {k: _redact_obj(v, secrets) for k, v in obj.items()}
    return obj


def run_openai_compat_adapter(
    packet: Mapping[str, Any],
    *,
    lane_id: str,
    lane_spec: Mapping[str, Any],
    prompt_text: str,
    timeout_s: float = 300.0,
    keys_dir: Path | str | None = None,
    provider_meta: Mapping[str, Any] | None = None,
    now: dt.datetime | None = None,
) -> AdapterResult:
    """Call an OpenAI-compatible `/chat/completions` endpoint using DPAPI-stored bearer key."""
    del packet  # Budget gating happens in route(); adapter receives resolved prompt_text.
    ref_now = (now or utc_now()).astimezone(dt.timezone.utc)
    meta = _merged_meta(lane_spec, provider_meta)

    raw_endpoint = (
        lane_spec.get("endpoint")
        or lane_spec.get("base_url")
        or meta.get("endpoint")
        or meta.get("base_url")
        or ""
    )
    url = _build_chat_completions_url(str(raw_endpoint))
    if url is None:
        return AdapterResult(
            status="infrastructure_failure",
            worker_status="unknown",
            usd=0.0,
            seconds=0.0,
            error_code="invalid_endpoint",
            stderr=f"OpenAI-compatible lane {lane_id!r} has invalid or missing endpoint",
        )

    model = str(
        lane_spec.get("model")
        or meta.get("model_id")
        or lane_spec.get("expect_model")
        or ""
    ).strip()
    if not model:
        return AdapterResult(
            status="infrastructure_failure",
            worker_status="unknown",
            usd=0.0,
            seconds=0.0,
            error_code="missing_model",
            stderr=f"OpenAI-compatible lane {lane_id!r} has no model configured",
        )

    try:
        provider_id, api_key = _resolve_api_key(lane_id, lane_spec, meta, keys_dir=keys_dir)
    except KeyStoreError as exc:
        err_msg = redact_secrets(str(exc))
        return AdapterResult(
            status="infrastructure_failure",
            worker_status="unknown",
            usd=0.0,
            seconds=0.0,
            error_code="keystore_error",
            parsed_error=ParsedError(
                classification="infrastructure_failure",
                is_quota=False,
                rule_id="openai_compat.keystore_error",
                provider=lane_id,
                message=err_msg[:240],
            ),
            stderr=err_msg,
        )

    if not api_key:
        err_msg = f"Missing API key in DPAPI keystore for provider {provider_id!r}"
        return AdapterResult(
            status="infrastructure_failure",
            worker_status="unknown",
            usd=0.0,
            seconds=0.0,
            error_code="missing_api_key",
            parsed_error=ParsedError(
                classification="infrastructure_failure",
                is_quota=False,
                rule_id="openai_compat.missing_api_key",
                provider=provider_id,
                message=err_msg[:240],
            ),
            stderr=err_msg,
        )

    secrets = (api_key,)
    headers: dict[str, str] = {}
    raw_extra = meta.get("extra_headers") if isinstance(meta.get("extra_headers"), Mapping) else lane_spec.get("extra_headers")
    if isinstance(raw_extra, Mapping):
        for hk, hv in raw_extra.items():
            if isinstance(hk, str) and isinstance(hv, str) and hk.strip().lower() != "authorization":
                headers[hk] = hv
    headers["Content-Type"] = "application/json"
    headers["Authorization"] = f"Bearer {api_key}"

    payload_bytes = json.dumps(
        {
            "model": model,
            "messages": [{"role": "user", "content": prompt_text}],
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload_bytes,
        headers=headers,
        method="POST",
    )

    hostname = urllib.parse.urlparse(url).hostname
    timeout_val = max(1.0, float(timeout_s))
    started = time.monotonic()
    try:
        if is_loopback_host(hostname):
            resp_ctx = urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=timeout_val)
        else:
            resp_ctx = urllib.request.urlopen(req, timeout=timeout_val)
        with resp_ctx as resp:
            raw_body = resp.read().decode("utf-8", errors="replace")
    except (TimeoutError, socket.timeout) as exc:
        elapsed = round(time.monotonic() - started, 3)
        msg = redact_secrets(f"OpenAI-compatible request timed out: {exc}", secrets)
        return AdapterResult(
            status="timeout",
            worker_status="unknown",
            usd=0.0,
            seconds=elapsed,
            error_code="timeout",
            parsed_error=ParsedError(
                classification="timeout",
                is_quota=False,
                rule_id="openai_compat.timeout",
                provider=provider_id,
                message=msg[:240],
            ),
            stderr=msg,
        )
    except urllib.error.HTTPError as exc:
        elapsed = round(time.monotonic() - started, 3)
        body = ""
        try:
            body = exc.read().decode("utf-8", errors="replace")
        except Exception:
            body = ""
        safe_body = redact_secrets(body, secrets)
        safe_reason = redact_secrets(str(exc.reason or ""), secrets)
        code = int(exc.code)
        detail = safe_body or safe_reason or f"HTTP {code}"

        if code == 429:
            retry_hdr = exc.headers.get("Retry-After") if exc.headers else None
            reset_at, reset_hint = _parse_retry_after(retry_hdr, now=ref_now)
            note = redact_secrets(f"HTTP 429 rate limited: {detail}", secrets)
            return AdapterResult(
                status="quota",
                worker_status="unknown",
                usd=0.0,
                seconds=elapsed,
                error_code="rate_limited",
                parsed_error=ParsedError(
                    classification="quota",
                    is_quota=True,
                    rule_id="openai_compat.http_429",
                    provider=provider_id,
                    message=note[:240],
                    reset_at=reset_at,
                    reset_hint=reset_hint,
                    http_status=429,
                ),
                stderr=note,
            )

        if code in (401, 403):
            note = redact_secrets(f"HTTP {code} authentication failed: {detail}", secrets)
            return AdapterResult(
                status="infrastructure_failure",
                worker_status="unknown",
                usd=0.0,
                seconds=elapsed,
                error_code="auth_failed",
                parsed_error=ParsedError(
                    classification="infrastructure_failure",
                    is_quota=False,
                    rule_id=f"openai_compat.http_{code}",
                    provider=provider_id,
                    message=note[:240],
                    http_status=code,
                ),
                stderr=note,
            )

        note = redact_secrets(f"HTTP {code} error: {detail}", secrets)
        return AdapterResult(
            status="infrastructure_failure",
            worker_status="unknown",
            usd=0.0,
            seconds=elapsed,
            error_code=f"http_{code}",
            parsed_error=ParsedError(
                classification="infrastructure_failure",
                is_quota=False,
                rule_id=f"openai_compat.http_{code}",
                provider=provider_id,
                message=note[:240],
                http_status=code,
            ),
            stderr=note,
        )
    except urllib.error.URLError as exc:
        elapsed = round(time.monotonic() - started, 3)
        is_to = isinstance(exc.reason, (TimeoutError, socket.timeout))
        status = "timeout" if is_to else "infrastructure_failure"
        err_code = "timeout" if is_to else "connection_error"
        msg = redact_secrets(f"OpenAI-compatible connection error: {exc.reason}", secrets)
        return AdapterResult(
            status=status,
            worker_status="unknown",
            usd=0.0,
            seconds=elapsed,
            error_code=err_code,
            parsed_error=ParsedError(
                classification=status,
                is_quota=False,
                rule_id=f"openai_compat.{err_code}",
                provider=provider_id,
                message=msg[:240],
            ),
            stderr=msg,
        )
    except OSError as exc:
        elapsed = round(time.monotonic() - started, 3)
        msg = redact_secrets(f"OpenAI-compatible OS error: {type(exc).__name__}: {exc}", secrets)
        return AdapterResult(
            status="infrastructure_failure",
            worker_status="unknown",
            usd=0.0,
            seconds=elapsed,
            error_code="connection_error",
            stderr=msg,
        )

    elapsed = round(time.monotonic() - started, 3)
    safe_raw = redact_secrets(raw_body, secrets)
    try:
        data = json.loads(raw_body)
    except ValueError as exc:
        return AdapterResult(
            status="infrastructure_failure",
            worker_status="unknown",
            usd=0.0,
            seconds=elapsed,
            error_code="invalid_response",
            stdout=safe_raw,
            stderr=redact_secrets(f"Invalid JSON from OpenAI-compatible endpoint: {exc}", secrets),
        )

    if not isinstance(data, dict):
        return AdapterResult(
            status="infrastructure_failure",
            worker_status="unknown",
            usd=0.0,
            seconds=elapsed,
            error_code="invalid_response",
            stdout=safe_raw,
            stderr="OpenAI-compatible response JSON was not an object",
        )

    choices = data.get("choices")
    content: str | None = None
    if isinstance(choices, list) and choices:
        first = choices[0]
        if isinstance(first, Mapping):
            msg_obj = first.get("message")
            if isinstance(msg_obj, Mapping) and isinstance(msg_obj.get("content"), str):
                content = msg_obj["content"]

    if content is None:
        return AdapterResult(
            status="infrastructure_failure",
            worker_status="unknown",
            usd=0.0,
            seconds=elapsed,
            error_code="invalid_response",
            stdout=safe_raw,
            stderr="OpenAI-compatible response missing choices[0].message.content",
        )

    safe_content = redact_secrets(content, secrets)
    resp_model = data.get("model")
    resolved_models: tuple[str, ...] = (
        (redact_secrets(str(resp_model).strip(), secrets),)
        if isinstance(resp_model, str) and resp_model.strip()
        else ()
    )
    usage = data.get("usage") if isinstance(data.get("usage"), Mapping) else {}
    tokens_in = _non_bool_int(
        usage.get("prompt_tokens") if usage.get("prompt_tokens") is not None else usage.get("input_tokens")
    )
    tokens_out = _non_bool_int(
        usage.get("completion_tokens") if usage.get("completion_tokens") is not None else usage.get("output_tokens")
    )
    usd_val = _compute_usd_cost(usage, meta, lane_spec, tokens_in=tokens_in, tokens_out=tokens_out)
    worker_status = "complete" if safe_content.strip() else "incomplete"

    return AdapterResult(
        status="completed",
        worker_status=worker_status,
        resolved_models=resolved_models,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        usd=usd_val,
        seconds=elapsed,
        last_message=safe_content,
        stdout=safe_raw,
        raw_record=_redact_obj(data, secrets),
    )
