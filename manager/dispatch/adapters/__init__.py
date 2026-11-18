"""Launcher adapters for hub, localscout, and vibe backends (Phase P4)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ..pools import ParsedError


@dataclass
class AdapterResult:
    """Normalized execution result returned by every launcher adapter."""

    status: str
    worker_status: str | None = None
    resolved_models: tuple[str, ...] = ()
    tokens_in: int | None = None
    tokens_out: int | None = None
    usd: float | None = None
    seconds: float = 0.0
    hub_job_id: str | None = None
    error_code: str | None = None
    parsed_error: ParsedError | None = None
    last_message: str = ""
    stdout: str = ""
    stderr: str = ""
    accepted: bool | None = None
    word_source: str | None = None
    validation: dict[str, Any] | None = None
    rate_limits: dict[str, Any] | None = None
    raw_record: dict[str, Any] | None = None
