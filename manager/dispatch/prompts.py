"""Per-mode prompt builder from dispatch/prompts/ templates (Phase P4)."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping

from . import PACKAGE_ROOT
from .route import READ_ONLY_MODES

PROMPTS_DIR = PACKAGE_ROOT / "prompts"


def _format_list(items: list[str] | tuple[str, ...] | None, empty_label: str) -> str:
    if not items:
        return empty_label
    return "\n".join(f"- {item}" for item in items)


def build_worker_prompt(
    packet: Mapping[str, Any],
    brief_text: str,
    *,
    effective_workspace: str | Path | None = None,
    prompts_dir: Path = PROMPTS_DIR,
) -> str:
    """Assemble the worker prompt from the mode's template in dispatch/prompts/."""
    mode = str(packet["mode"])
    template_path = prompts_dir / f"{mode}.txt"
    if not template_path.is_file():
        raise FileNotFoundError(f"Missing prompt template for mode {mode!r}: {template_path}")

    template = template_path.read_text(encoding="utf-8")
    ws = str(effective_workspace or packet["workspace"])
    write_scope = list(packet.get("write_scope") or ())
    read_scope = list(packet.get("read_scope") or ())
    checks = [str(c["name"]) for c in (packet.get("checks") or ())]
    is_ro = mode in READ_ONLY_MODES

    write_scope_str = (
        "(none - READ-ONLY MODE: change no files)"
        if is_ro
        else _format_list(write_scope, "(none specified)")
    )
    read_scope_str = _format_list(read_scope, "(entire workspace readable as needed)")
    checks_str = _format_list(checks, "(none declared)")
    ro_rule = (
        "CRITICAL CONSTRAINT: This is a read-only assignment. Change no files in the workspace."
        if is_ro
        else "CRITICAL CONSTRAINT: Only modify files within the declared Write Scope above. Do not edit files outside Write Scope."
    )

    return template.format(
        title=str(packet.get("title") or packet["id"]),
        packet_id=str(packet["id"]),
        mode=mode,
        workspace=ws,
        write_scope=write_scope_str,
        read_scope=read_scope_str,
        checks=checks_str,
        read_only_rule=ro_rule,
        brief=brief_text.strip(),
    )
