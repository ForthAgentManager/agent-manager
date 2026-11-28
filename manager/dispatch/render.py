"""Deterministic renderer from lanes.json to dispatch/rendered/."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping, Sequence

from . import RENDERED_DIR
from .registry import is_pseudo_lane, normalize_route_entry

BEGIN_CLAUDE_LANES = "<!-- BEGIN DISPATCH LANES -->"
END_CLAUDE_LANES = "<!-- END DISPATCH LANES -->"
BEGIN_AGENTS = "<!-- BEGIN DISPATCH AGENTS -->"
END_AGENTS = "<!-- END DISPATCH AGENTS -->"
BEGIN_ROUTING = "<!-- BEGIN DISPATCH ROUTING -->"
END_ROUTING = "<!-- END DISPATCH ROUTING -->"


def _format_state(spec: dict[str, Any]) -> str:
    if is_pseudo_lane(spec):
        return f"pseudo ({spec['pseudo']})"
    state = spec["state"]
    if state == "paused":
        return f"paused ({spec.get('paused_reason', 'unspecified')})"
    if state == "experimental":
        allowed = ", ".join(spec.get("allowed_when_experimental", ()))
        return f"experimental ({allowed})"
    return state


def _format_model(spec: dict[str, Any]) -> str:
    if is_pseudo_lane(spec):
        return "-"
    parts: list[str] = []
    if spec.get("expect_model"):
        parts.append(spec["expect_model"])
    elif spec.get("model"):
        parts.append(spec["model"])
    if spec.get("effort"):
        parts.append(f"effort={spec['effort']}")
    if spec.get("model_locked"):
        parts.append("locked")
    return ", ".join(parts) if parts else "-"


def _format_hosts(spec: dict[str, Any]) -> str:
    hosts = spec.get("hosts")
    if not hosts:
        return "all"
    return ", ".join(hosts)


def _format_route_entry(entry: str | dict[str, Any]) -> str:
    lane_id, gate = normalize_route_entry(entry)
    if gate:
        return f"`{lane_id}` (gate: `{gate}`)"
    return f"`{lane_id}`"


def _escape_cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ").strip()


def _render_lane_table_lines(lanes_data: dict[str, Any]) -> list[str]:
    lines = [
        "| Lane | Pool | State | Launcher | Hosts | Model | Modes | Max Conc | Timeout (s) |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for lane_id, spec in lanes_data["lanes"].items():
        if is_pseudo_lane(spec):
            pool = "-"
            launcher = "-"
            modes = "-"
            conc = "-"
            timeout = "-"
        else:
            pool = spec["pool"]
            launcher = spec["launcher"]
            modes = ", ".join(spec.get("modes", ()))
            conc = str(spec.get("max_concurrency", "-"))
            timeout = str(spec.get("timeout_s", "-"))
        row = [
            f"`{lane_id}`",
            _escape_cell(pool),
            _escape_cell(_format_state(spec)),
            _escape_cell(launcher),
            _escape_cell(_format_hosts(spec)),
            _escape_cell(_format_model(spec)),
            _escape_cell(modes),
            _escape_cell(conc),
            _escape_cell(timeout),
        ]
        lines.append("| " + " | ".join(row) + " |")
    return lines


def _render_route_table_lines(lanes_data: dict[str, Any]) -> list[str]:
    lines = [
        "| # | Task shape | Route (cheapest first) | Requires | Notes |",
        "|---|---|---|---|---|",
    ]
    for route in sorted(lanes_data["routes"], key=lambda r: r["shape"]):
        lane_chain = " -> ".join(_format_route_entry(e) for e in route["lanes"])
        requires = ", ".join(f"`{r}`" for r in route.get("requires", ())) or "-"
        notes = route.get("notes") or "-"
        lines.append(
            "| "
            + " | ".join(
                [
                    str(route["shape"]),
                    _escape_cell(route["name"]),
                    _escape_cell(lane_chain),
                    _escape_cell(requires),
                    _escape_cell(notes),
                ]
            )
            + " |"
        )
    return lines


def render_claude_lanes(lanes_data: dict[str, Any]) -> str:
    """Render the lane table block for CLAUDE.md."""
    lines = [
        BEGIN_CLAUDE_LANES,
        "<!-- Generated from lanes.json (dispatch.lanes.v1); do not edit by hand. -->",
        "",
        "## Worker Lanes",
        "",
        *_render_lane_table_lines(lanes_data),
        "",
        "Route order in `lanes.json` is the only lane ordering (cheapest first). "
        "`hydrogen-high` is model-locked to `gemini-4-hydrogen-high` and `neon-high` to `gemini-4-neon-high`; "
        "no other Antigravity model is allowed for those lanes.",
        END_CLAUDE_LANES,
        "",
    ]
    return "\n".join(lines)


def render_agents_lanes(lanes_data: dict[str, Any]) -> str:
    """Render the lane and route tables block for AGENTS.md."""
    lines = [
        BEGIN_AGENTS,
        "<!-- Generated from lanes.json (dispatch.lanes.v1); do not edit by hand. -->",
        "",
        "## Worker Lanes",
        "",
        *_render_lane_table_lines(lanes_data),
        "",
        "## Task Shape Routes (1-22)",
        "",
        *_render_route_table_lines(lanes_data),
        "",
        END_AGENTS,
        "",
    ]
    return "\n".join(lines)


def render_worker_routing(lanes_data: dict[str, Any]) -> str:
    """Render the complete pool, lane, and 22-shape routing table for worker-routing skill."""
    pool_lines = [
        "| Pool | Kind | Policy |",
        "|---|---|---|",
    ]
    for pool_name, pool_spec in lanes_data["pools"].items():
        details = ", ".join(
            f"{k}={v}" for k, v in pool_spec.items() if k != "kind"
        ) or "-"
        pool_lines.append(f"| `{pool_name}` | {pool_spec['kind']} | {_escape_cell(details)} |")

    lines = [
        BEGIN_ROUTING,
        "<!-- Generated from lanes.json (dispatch.lanes.v1); do not edit by hand. -->",
        "",
        "## Pools",
        "",
        *pool_lines,
        "",
        "## Lanes",
        "",
        *_render_lane_table_lines(lanes_data),
        "",
        "## Skills Routing Table (Shapes 1-22)",
        "",
        *_render_route_table_lines(lanes_data),
        "",
        END_ROUTING,
        "",
    ]
    return "\n".join(lines)


def render_worker_registry_json(lanes_data: dict[str, Any]) -> str:
    """Render the routing matrix JSON fragment for LocalScout worker-registry.json."""
    matrix: list[dict[str, Any]] = []
    for route in sorted(lanes_data["routes"], key=lambda r: r["shape"]):
        entries: list[dict[str, Any]] = []
        for entry in route["lanes"]:
            lane_id, gate = normalize_route_entry(entry)
            item: dict[str, Any] = {"lane": lane_id}
            if gate:
                item["gate"] = gate
            entries.append(item)
        primary = entries[0]["lane"]
        fallback = [e["lane"] for e in entries[1:]]
        matrix.append(
            {
                "shape": route["shape"],
                "task_type": route["name"],
                "primary": primary,
                "fallback": fallback,
                "route": entries,
                "requires": route.get("requires", []),
                "notes": route.get("notes", ""),
            }
        )

    lanes_summary: dict[str, Any] = {}
    for lane_id, spec in lanes_data["lanes"].items():
        if is_pseudo_lane(spec):
            lanes_summary[lane_id] = dict(spec)
        else:
            lanes_summary[lane_id] = {
                "pool": spec["pool"],
                "state": spec["state"],
                **({"paused_reason": spec["paused_reason"]} if "paused_reason" in spec else {}),
                "launcher": spec["launcher"],
                "family": spec["family"],
                "modes": spec["modes"],
                "hosts": spec.get("hosts", "all"),
                **({"expect_model": spec["expect_model"]} if "expect_model" in spec else {}),
                **({"model": spec["model"]} if "model" in spec else {}),
                **({"model_locked": spec["model_locked"]} if "model_locked" in spec else {}),
            }

    payload = {
        "schema": "dispatch.rendered.worker_registry.v1",
        "source_schema": lanes_data["schema"],
        "lanes": lanes_summary,
        "routing": {
            "default": "coordinator",
            "matrix": matrix,
        },
    }
    return json.dumps(payload, indent=2) + "\n"


def render_all(lanes_data: dict[str, Any]) -> dict[str, str]:
    """Return mapping of output filename -> rendered text for all P1 targets."""
    return {
        "claude_lanes.md": render_claude_lanes(lanes_data),
        "agents_lanes.md": render_agents_lanes(lanes_data),
        "worker_routing.md": render_worker_routing(lanes_data),
        "worker_registry_routing.json": render_worker_registry_json(lanes_data),
    }


def write_rendered(
    lanes_data: dict[str, Any],
    out_dir: Path = RENDERED_DIR,
) -> list[Path]:
    """Write all rendered files atomically to out_dir."""
    out_dir.mkdir(parents=True, exist_ok=True)
    rendered = render_all(lanes_data)
    written: list[Path] = []
    for filename, content in rendered.items():
        target = out_dir / filename
        tmp = target.with_suffix(target.suffix + ".tmp")
        tmp.write_text(content, encoding="utf-8", newline="\n")
        tmp.replace(target)
        written.append(target)
    return written


def check_rendered(
    lanes_data: dict[str, Any],
    out_dir: Path = RENDERED_DIR,
) -> list[str]:
    """Return list of mismatch/missing descriptions for rendered files in out_dir."""
    expected = render_all(lanes_data)
    problems: list[str] = []
    for filename, expected_content in expected.items():
        target = out_dir / filename
        if not target.is_file():
            problems.append(f"missing rendered file: {target}")
            continue
        actual_content = target.read_text(encoding="utf-8")
        if actual_content != expected_content:
            problems.append(f"stale or mismatched rendered file: {target}")
    return problems


def _format_chart_seconds(seconds: float | int | None) -> str:
    if seconds is None:
        return "-"
    return f"{float(seconds):.2f}s"


def _format_chart_failures(failures: Mapping[str, Any] | None) -> str:
    if not failures:
        return "0"
    parts = [
        f"{bucket}={int(failures.get(bucket, 0))}"
        for bucket in ("reasoning", "scope", "incomplete", "infrastructure", "quota")
        if int(failures.get(bucket, 0)) > 0
    ]
    return ", ".join(parts) if parts else "0"


def _format_real_work_cell(row: Mapping[str, Any], *, include_real_work: bool) -> str:
    if not include_real_work:
        return "omitted"
    rw = row.get("real_work")
    if not isinstance(rw, Mapping):
        return "0/0"
    fraction = str(rw.get("fraction") or "0/0")
    calls = int(rw.get("calls") or 0)
    trials = int(rw.get("trials") or 0)
    if calls == 0 and trials == 0:
        return "0/0"
    med = _format_chart_seconds(rw.get("median_seconds"))
    usd = float(rw.get("total_usd") or 0.0)
    if calls > trials:
        return f"{fraction} ({calls} calls, {med}, ${usd:.4f})"
    return f"{fraction} ({med}, ${usd:.4f})"


def render_model_usage_chart_markdown(chart: Mapping[str, Any]) -> str:
    """Render 'Which model for what' chart data into a Markdown report."""
    include_real_work = bool(chart.get("include_real_work", True))
    rows = chart.get("rows") or ()
    proposals = chart.get("route_diff_proposals") or ()

    lines = [
        "# Which Model for What",
        "",
        "| Shape | Lane | Bench Result | Evidence | Median Time | Cost ($) | Failures | Real Work |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
    ]

    for row in rows:
        shape = row.get("shape")
        shape_name = str(row.get("shape_name") or "").strip()
        shape_label = f"{shape} ({shape_name})" if shape_name and shape_name != f"shape {shape}" else str(shape)
        lane_id = str(row.get("lane") or "")
        fraction = str(row.get("fraction") or "0/0")
        evidence = str(row.get("evidence") or "prior")
        med_str = _format_chart_seconds(row.get("median_seconds"))
        usd_str = f"${float(row.get('total_usd') or 0.0):.4f}"
        failures_str = _format_chart_failures(row.get("failures"))
        real_work_str = _format_real_work_cell(row, include_real_work=include_real_work)

        lines.append(
            f"| {_escape_cell(shape_label)} "
            f"| {_escape_cell(lane_id)} "
            f"| {_escape_cell(fraction)} "
            f"| {_escape_cell(evidence)} "
            f"| {_escape_cell(med_str)} "
            f"| {_escape_cell(usd_str)} "
            f"| {_escape_cell(failures_str)} "
            f"| {_escape_cell(real_work_str)} |"
        )

    lines.extend([
        "",
        "## Proposed Route Reorders (review only; lanes.json unchanged)",
        "",
    ])
    if proposals:
        lines.extend([
            "| Shape | Current Order | Proposed Order | Reason |",
            "| --- | --- | --- | --- |",
        ])
        for prop in proposals:
            p_shape = prop.get("shape")
            p_name = str(prop.get("name") or "").strip()
            p_label = f"{p_shape} ({p_name})" if p_name and p_name != f"shape {p_shape}" else str(p_shape)
            cur_order = " -> ".join(str(x) for x in (prop.get("current_order") or ()))
            new_order = " -> ".join(str(x) for x in (prop.get("proposed_order") or ()))
            reason = str(prop.get("reason") or "")
            lines.append(
                f"| {_escape_cell(p_label)} "
                f"| {_escape_cell(cur_order)} "
                f"| {_escape_cell(new_order)} "
                f"| {_escape_cell(reason)} |"
            )
    else:
        lines.append("_No proposed route reorders._")

    return "\n".join(lines) + "\n"


def build_model_usage_chart(
    ledger_events: Sequence[Mapping[str, Any]],
    registry: Mapping[str, Any] | None = None,
    *,
    include_real_work: bool = True,
) -> dict[str, Any]:
    """Re-export build_model_usage_chart from dispatch.bench without circular import."""
    from .bench import build_model_usage_chart as _build_chart

    return _build_chart(ledger_events, registry, include_real_work=include_real_work)
