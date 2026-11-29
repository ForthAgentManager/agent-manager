"""Auto-review tiers: which lanes review a finished job's diff (lanes.json "auto_review").

A job's diff is reviewed when it changes more than ``min_diff_lines`` lines (or the packet
sets ``auto_review: true``). The review goes to the **big** tier when the diff changes at
least ``big.min_diff_lines`` lines or the job's shape is in ``big.shapes``; otherwise to the
**standard** tier. Each tier is an ordered lane list used as the review packet's
route_override, so the usual routing rules still apply, including the rule that a reviewer
never shares the implementer's model family.
"""
from __future__ import annotations

from typing import Any, Mapping

DEFAULT_AUTO_REVIEW: dict[str, Any] = {
    "min_diff_lines": 30,
    "big": {"min_diff_lines": 400, "shapes": [9], "lanes": ["neon-high", "opus-xhigh", "coordinator"]},
    "standard": {"lanes": ["opus-high", "sol-high", "coordinator"]},
}


def auto_review_config(registry: Mapping[str, Any]) -> dict[str, Any]:
    """The registry's auto_review block over the defaults (each tier replaced as a whole)."""
    raw = registry.get("auto_review") if isinstance(registry, Mapping) else None
    raw = raw if isinstance(raw, Mapping) else {}
    config = {
        "min_diff_lines": DEFAULT_AUTO_REVIEW["min_diff_lines"],
        "big": dict(DEFAULT_AUTO_REVIEW["big"]),
        "standard": dict(DEFAULT_AUTO_REVIEW["standard"]),
    }
    if isinstance(raw.get("min_diff_lines"), int):
        config["min_diff_lines"] = raw["min_diff_lines"]
    for tier in ("big", "standard"):
        if isinstance(raw.get(tier), Mapping):
            config[tier].update(raw[tier])
    return config


def review_tier(config: Mapping[str, Any], *, diff_lines: int, shape: int | None) -> tuple[str, list[str]]:
    """Return (tier name, review lanes) for a job with this diff size and shape."""
    big = config["big"]
    threshold = big.get("min_diff_lines")
    is_big = (isinstance(threshold, int) and diff_lines >= threshold) or (
        shape is not None and shape in (big.get("shapes") or ())
    )
    tier = "big" if is_big else "standard"
    return tier, [str(lane) for lane in config[tier]["lanes"]]


def auto_review_lane_errors(registry: Mapping[str, Any]) -> list[str]:
    """Names of auto_review lanes that the registry does not define."""
    lanes = registry.get("lanes") or {}
    config = auto_review_config(registry)
    return [f"{tier}: {lane}" for tier in ("big", "standard")
            for lane in config[tier]["lanes"] if lane not in lanes]
