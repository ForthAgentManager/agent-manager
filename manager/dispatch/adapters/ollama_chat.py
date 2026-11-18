"""Ollama loopback `/api/chat` adapter (Coordinator Spec §5, §9 X2)."""

from __future__ import annotations

import datetime as dt
import ipaddress
import json
import socket
import time
from typing import Any, Mapping
import urllib.error
import urllib.parse
import urllib.request

from ..pools import ParsedError
from . import AdapterResult

DEFAULT_OLLAMA_ENDPOINT = "http://127.0.0.1:11434"


def is_loopback_host(hostname: str | None) -> bool:
    """Return True only when hostname is localhost or a loopback IP address."""
    if not hostname:
        return False
    host = hostname.strip().lower().rstrip(".")
    if not host:
        return False
    if host == "localhost":
        return True
    try:
        ip_obj = ipaddress.ip_address(host.split("%", 1)[0])
        return ip_obj.is_loopback
    except ValueError:
        return False


def _resolve_ollama_url(
    lane_spec: Mapping[str, Any],
    provider_meta: Mapping[str, Any] | None = None,
) -> tuple[str | None, str | None]:
    """Resolve and validate the Ollama `/api/chat` URL against loopback rules."""
    meta: dict[str, Any] = {}
    if isinstance(provider_meta, Mapping):
        meta.update(provider_meta)
    if isinstance(lane_spec.get("provider_meta"), Mapping):
        meta.update(lane_spec["provider_meta"])

    raw_endpoint = (
        lane_spec.get("endpoint")
        or lane_spec.get("base_url")
        or meta.get("endpoint")
        or meta.get("base_url")
        or DEFAULT_OLLAMA_ENDPOINT
    )
    endpoint = str(raw_endpoint).strip()
    if not endpoint:
        endpoint = DEFAULT_OLLAMA_ENDPOINT

    parsed = urllib.parse.urlparse(endpoint)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return None, f"Invalid Ollama endpoint URL: {endpoint!r}"
    if not is_loopback_host(parsed.hostname):
        return None, f"Refused non-loopback Ollama endpoint: {endpoint!r}"

    base = endpoint.rstrip("/")
    if base.endswith("/api/chat"):
        return base, None
    return f"{base}/api/chat", None


def _non_bool_int(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def run_ollama_chat_adapter(
    packet: Mapping[str, Any],
    *,
    lane_id: str,
    lane_spec: Mapping[str, Any],
    prompt_text: str,
    timeout_s: float = 300.0,
    provider_meta: Mapping[str, Any] | None = None,
    now: dt.datetime | None = None,
) -> AdapterResult:
    """Call a loopback Ollama `/api/chat` endpoint with `stream: false`."""
    del packet, now  # Unused for local loopback chat; accepted for adapter signature symmetry.

    url, url_err = _resolve_ollama_url(lane_spec, provider_meta=provider_meta)
    if url is None:
        return AdapterResult(
            status="infrastructure_failure",
            worker_status="unknown",
            usd=0.0,
            seconds=0.0,
            error_code="non_loopback_endpoint",
            parsed_error=ParsedError(
                classification="infrastructure_failure",
                is_quota=False,
                rule_id="ollama_chat.non_loopback",
                provider="ollama",
                message=url_err or "Refused non-loopback Ollama endpoint",
            ),
            stderr=url_err or "Refused non-loopback Ollama endpoint",
        )

    meta: dict[str, Any] = {}
    if isinstance(provider_meta, Mapping):
        meta.update(provider_meta)
    if isinstance(lane_spec.get("provider_meta"), Mapping):
        meta.update(lane_spec["provider_meta"])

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
            stderr=f"Ollama lane {lane_id!r} has no model configured",
        )

    payload_bytes = json.dumps(
        {
            "model": model,
            "messages": [{"role": "user", "content": prompt_text}],
            "stream": False,
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload_bytes,
        headers={"Content-Type": "application/json"},
        method="POST",
    )

    started = time.monotonic()
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=max(1.0, float(timeout_s))) as resp:
            raw_body = resp.read().decode("utf-8", errors="replace")
    except (TimeoutError, socket.timeout) as exc:
        elapsed = round(time.monotonic() - started, 3)
        msg = f"Ollama request timed out: {exc}"
        return AdapterResult(
            status="timeout",
            worker_status="unknown",
            usd=0.0,
            seconds=elapsed,
            error_code="timeout",
            parsed_error=ParsedError(
                classification="timeout",
                is_quota=False,
                rule_id="ollama_chat.timeout",
                provider="ollama",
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
        err_msg = f"Ollama HTTP {exc.code}: {body or exc.reason}"
        return AdapterResult(
            status="infrastructure_failure",
            worker_status="unknown",
            usd=0.0,
            seconds=elapsed,
            error_code=f"http_{exc.code}",
            parsed_error=ParsedError(
                classification="infrastructure_failure",
                is_quota=False,
                rule_id=f"ollama_chat.http_{exc.code}",
                provider="ollama",
                message=err_msg[:240],
                http_status=int(exc.code),
            ),
            stderr=err_msg,
        )
    except urllib.error.URLError as exc:
        elapsed = round(time.monotonic() - started, 3)
        is_to = isinstance(exc.reason, (TimeoutError, socket.timeout))
        status = "timeout" if is_to else "infrastructure_failure"
        err_code = "timeout" if is_to else "connection_error"
        err_msg = f"Ollama connection error: {exc.reason}"
        return AdapterResult(
            status=status,
            worker_status="unknown",
            usd=0.0,
            seconds=elapsed,
            error_code=err_code,
            parsed_error=ParsedError(
                classification=status,
                is_quota=False,
                rule_id=f"ollama_chat.{err_code}",
                provider="ollama",
                message=err_msg[:240],
            ),
            stderr=err_msg,
        )
    except OSError as exc:
        elapsed = round(time.monotonic() - started, 3)
        err_msg = f"Ollama OS error: {type(exc).__name__}: {exc}"
        return AdapterResult(
            status="infrastructure_failure",
            worker_status="unknown",
            usd=0.0,
            seconds=elapsed,
            error_code="connection_error",
            stderr=err_msg,
        )

    elapsed = round(time.monotonic() - started, 3)
    try:
        data = json.loads(raw_body)
    except ValueError as exc:
        return AdapterResult(
            status="infrastructure_failure",
            worker_status="unknown",
            usd=0.0,
            seconds=elapsed,
            error_code="invalid_response",
            stdout=raw_body,
            stderr=f"Invalid JSON from Ollama: {exc}",
        )

    if not isinstance(data, dict):
        return AdapterResult(
            status="infrastructure_failure",
            worker_status="unknown",
            usd=0.0,
            seconds=elapsed,
            error_code="invalid_response",
            stdout=raw_body,
            stderr="Ollama response JSON was not an object",
        )

    message = data.get("message")
    content = message.get("content") if isinstance(message, Mapping) else None
    if not isinstance(content, str):
        return AdapterResult(
            status="infrastructure_failure",
            worker_status="unknown",
            usd=0.0,
            seconds=elapsed,
            error_code="invalid_response",
            stdout=raw_body,
            stderr="Ollama response missing message.content string",
        )

    resp_model = data.get("model")
    resolved_models: tuple[str, ...] = (
        (str(resp_model).strip(),)
        if isinstance(resp_model, str) and resp_model.strip()
        else ()
    )
    tokens_in = _non_bool_int(data.get("prompt_eval_count"))
    tokens_out = _non_bool_int(data.get("eval_count"))
    worker_status = "complete" if content.strip() else "incomplete"

    return AdapterResult(
        status="completed",
        worker_status=worker_status,
        resolved_models=resolved_models,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        usd=0.0,
        seconds=elapsed,
        last_message=content,
        stdout=raw_body,
        raw_record=data,
    )
