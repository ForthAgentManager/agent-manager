"""Registry loader, validator, and host configuration resolver."""

from __future__ import annotations

from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
from typing import Any, Collection

from . import DEFAULT_HOSTS_DIR, DEFAULT_HUB_CONFIG_PATH, DEFAULT_LANES_PATH, SCHEMAS_DIR
from .schema import load_schema, validate_against_schema

EXPECTED_SHAPES = tuple(range(1, 23))
USER_CHAT_LAUNCHERS = frozenset({"ollama_chat", "openai_compat"})
USER_CHAT_ALLOWED_MODES = frozenset({"compress", "extract", "analyze", "plan", "review", "patch"})


@dataclass(frozen=True)
class RegistryError:
    """Structured validation error with a stable machine-readable code."""

    code: str
    message: str
    path: str = "$"

    def to_dict(self) -> dict[str, str]:
        return asdict(self)

    def format(self) -> str:
        return f"[{self.code}] {self.path}: {self.message}"


@dataclass(frozen=True)
class ValidationResult:
    """Outcome of validating lanes.json, hub config, and host configs."""

    ok: bool
    errors: tuple[RegistryError, ...]
    lanes_data: dict[str, Any] | None = None
    hub_config: dict[str, Any] | None = None
    hosts: dict[str, dict[str, Any]] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "error_count": len(self.errors),
            "errors": [e.to_dict() for e in self.errors],
        }


def normalize_route_entry(entry: str | dict[str, Any]) -> tuple[str, str | None]:
    """Return (lane_id, gate_name) for either a plain lane string or a gated entry dict."""
    if isinstance(entry, str):
        return entry, None
    return entry["lane"], entry.get("gate")


def is_pseudo_lane(lane_spec: dict[str, Any]) -> bool:
    return "pseudo" in lane_spec


def is_always_answerable(
    lane_id: str,
    lane_spec: dict[str, Any],
    gate: str | None,
    known_hosts: set[str],
) -> bool:
    """Return True if this route entry is coordinator or an active, ungated, all-host lane."""
    if lane_spec.get("pseudo") == "handback":
        return True
    if lane_spec.get("pseudo") == "reject":
        return False
    if gate or lane_spec.get("gate"):
        return False
    if lane_spec.get("state") != "active":
        return False
    lane_hosts = lane_spec.get("hosts")
    if lane_hosts is not None:
        if not known_hosts or not known_hosts.issubset(set(lane_hosts)):
            return False
    return True


def _load_json_file(path: Path, label: str) -> tuple[dict[str, Any] | None, RegistryError | None]:
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        return None, RegistryError("invalid_json", f"Cannot read {label} ({path}): {exc}", str(path))
    try:
        data = json.loads(raw)
    except ValueError as exc:
        return None, RegistryError("invalid_json", f"Invalid JSON in {label} ({path}): {exc}", str(path))
    if not isinstance(data, dict):
        return None, RegistryError("invalid_json", f"{label} root must be a JSON object", str(path))
    return data, None


def load_hosts(
    hosts_dir: Path = DEFAULT_HOSTS_DIR,
    schemas_dir: Path = SCHEMAS_DIR,
) -> tuple[dict[str, dict[str, Any]], list[RegistryError]]:
    """Load and validate all host JSON files under hosts_dir."""
    errors: list[RegistryError] = []
    hosts: dict[str, dict[str, Any]] = {}
    if not hosts_dir.is_dir():
        errors.append(RegistryError("invalid_host_config", f"Hosts directory missing: {hosts_dir}", str(hosts_dir)))
        return hosts, errors

    host_files = sorted(hosts_dir.glob("*.json"))
    if not host_files:
        errors.append(RegistryError("invalid_host_config", f"No host config files in {hosts_dir}", str(hosts_dir)))
        return hosts, errors

    host_schema = load_schema("host.v1.json", schemas_dir=schemas_dir)
    seen_computer_names: dict[str, str] = {}

    for path in host_files:
        data, load_err = _load_json_file(path, f"host config {path.name}")
        if load_err is not None:
            errors.append(load_err)
            continue
        assert data is not None
        schema_errs = validate_against_schema(data, host_schema, path=f"hosts/{path.name}")
        if schema_errs:
            for msg in schema_errs:
                errors.append(RegistryError("invalid_host_config", msg, f"hosts/{path.name}"))
            continue
        name = data["name"]
        if name in hosts:
            errors.append(RegistryError("invalid_host_config", f"Duplicate host name {name!r}", f"hosts/{path.name}"))
            continue
        for cname in data.get("computer_names", ()):
            upper = cname.upper()
            if upper in seen_computer_names:
                errors.append(
                    RegistryError(
                        "invalid_host_config",
                        f"Duplicate computer_name {cname!r} (also in {seen_computer_names[upper]!r})",
                        f"hosts/{path.name}.computer_names",
                    )
                )
            else:
                seen_computer_names[upper] = name
        hosts[name] = data
    return hosts, errors


def resolve_host(
    host_override: str | None = None,
    *,
    hosts_dir: Path = DEFAULT_HOSTS_DIR,
    schemas_dir: Path = SCHEMAS_DIR,
    computer_name: str | None = None,
) -> dict[str, Any]:
    """Resolve the active host config from --host override or COMPUTERNAME."""
    hosts, errors = load_hosts(hosts_dir=hosts_dir, schemas_dir=schemas_dir)
    if errors:
        raise ValueError("; ".join(e.format() for e in errors))

    if host_override:
        key = host_override.strip().lower()
        if key in hosts:
            return hosts[key]
        for host_cfg in hosts.values():
            if key == host_cfg["name"].lower() or any(key == c.lower() for c in host_cfg.get("computer_names", ())):
                return host_cfg
        raise ValueError(f"Unknown host {host_override!r}; available: {', '.join(sorted(hosts))}")

    cname = (computer_name if computer_name is not None else os.environ.get("COMPUTERNAME", "")).strip()
    if cname:
        upper = cname.upper()
        for host_cfg in hosts.values():
            if upper == host_cfg["name"].upper() or any(upper == c.upper() for c in host_cfg.get("computer_names", ())):
                return host_cfg
    raise ValueError(
        f"Cannot match COMPUTERNAME={cname!r} to any host in {hosts_dir}; available: {', '.join(sorted(hosts))}"
    )


def validate_cross_checks(
    lanes_data: dict[str, Any],
    hub_config: dict[str, Any],
    hosts: dict[str, dict[str, Any]],
    *,
    packet_schema: dict[str, Any] | None = None,
    user_lane_ids: Collection[str] = (),
) -> list[RegistryError]:
    """Run semantic cross-checks beyond JSON Schema validation."""
    errors: list[RegistryError] = []
    pools: dict[str, Any] = lanes_data.get("pools", {})
    lanes: dict[str, Any] = lanes_data.get("lanes", {})
    routes: list[dict[str, Any]] = lanes_data.get("routes", [])
    hub_lanes: dict[str, Any] = hub_config.get("lanes", {}) if isinstance(hub_config.get("lanes"), dict) else {}
    known_hosts = set(hosts.keys())
    known_packet_fields = set(packet_schema.get("properties", {}).keys()) if packet_schema else set()
    user_lane_set = set(user_lane_ids)

    if "lanes" not in hub_config or not isinstance(hub_config.get("lanes"), dict):
        errors.append(RegistryError("missing_hub_lane", "Hub config.json has no 'lanes' object", "config.json.lanes"))

    # 1. Pool cross-checks
    for pool_name, pool_spec in pools.items():
        probe_lane = pool_spec.get("probe_lane")
        if probe_lane is not None:
            if probe_lane not in lanes or is_pseudo_lane(lanes[probe_lane]):
                errors.append(
                    RegistryError(
                        "unknown_probe_lane",
                        f"Pool {pool_name!r} probe_lane {probe_lane!r} is not a worker lane",
                        f"$.pools.{pool_name}.probe_lane",
                    )
                )
        if pool_spec.get("kind") == "dollars":
            budget = pool_spec.get("daily_budget_usd")
            if budget is None or isinstance(budget, bool) or not isinstance(budget, (int, float)) or budget <= 0:
                errors.append(
                    RegistryError(
                        "missing_daily_budget",
                        f"Dollar-billed pool {pool_name!r} must specify daily_budget_usd > 0",
                        f"$.pools.{pool_name}.daily_budget_usd",
                    )
                )

    # 2. Lane cross-checks
    for lane_id, lane_spec in lanes.items():
        lane_path = f"$.lanes.{lane_id}"
        if is_pseudo_lane(lane_spec):
            continue

        pool_name = lane_spec.get("pool")
        if pool_name not in pools:
            errors.append(
                RegistryError(
                    "unknown_pool",
                    f"Lane {lane_id!r} references unknown pool {pool_name!r}",
                    f"{lane_path}.pool",
                )
            )

        state = lane_spec.get("state")
        if state == "paused" and not lane_spec.get("paused_reason"):
            errors.append(
                RegistryError(
                    "paused_without_reason",
                    f"Paused lane {lane_id!r} must specify paused_reason",
                    f"{lane_path}.paused_reason",
                )
            )

        if state == "experimental":
            allowed = lane_spec.get("allowed_when_experimental")
            modes = set(lane_spec.get("modes", ()))
            is_user_lane = lane_id in user_lane_set
            if allowed is None or (not allowed and not is_user_lane):
                errors.append(
                    RegistryError(
                        "experimental_without_allowed_modes",
                        f"Experimental lane {lane_id!r} must specify allowed_when_experimental",
                        f"{lane_path}.allowed_when_experimental",
                    )
                )
            elif allowed and not set(allowed).issubset(modes):
                extra = sorted(set(allowed) - modes)
                errors.append(
                    RegistryError(
                        "experimental_without_allowed_modes",
                        f"Experimental lane {lane_id!r} allowed_when_experimental includes modes not in modes: {extra}",
                        f"{lane_path}.allowed_when_experimental",
                    )
                )

        launcher = lane_spec.get("launcher")
        if launcher in USER_CHAT_LAUNCHERS:
            bad_modes = sorted(set(lane_spec.get("modes", ())) - USER_CHAT_ALLOWED_MODES)
            if bad_modes:
                errors.append(
                    RegistryError(
                        "unsupported_user_lane_mode",
                        f"Chat launcher {launcher!r} on lane {lane_id!r} supports only read-only/text modes in v1; disallowed: {bad_modes}",
                        f"{lane_path}.modes",
                    )
                )

        if launcher == "hub":
            hub_lane = lane_spec.get("hub_lane")
            if not hub_lane or hub_lane not in hub_lanes:
                errors.append(
                    RegistryError(
                        "missing_hub_lane",
                        f"Hub lane {lane_id!r} references missing hub_lane {hub_lane!r} in config.json",
                        f"{lane_path}.hub_lane",
                    )
                )
            else:
                hub_model = str(hub_lanes[hub_lane].get("model", ""))
                expect_model = lane_spec.get("expect_model")
                if not expect_model or expect_model not in hub_model:
                    errors.append(
                        RegistryError(
                            "expect_model_mismatch",
                            f"Lane {lane_id!r} expect_model {expect_model!r} is not contained in hub lane {hub_lane!r} model {hub_model!r}",
                            f"{lane_path}.expect_model",
                        )
                    )

        for host_name in lane_spec.get("hosts", ()):
            if known_hosts and host_name not in known_hosts:
                errors.append(
                    RegistryError(
                        "unknown_lane_host",
                        f"Lane {lane_id!r} references unknown host {host_name!r}",
                        f"{lane_path}.hosts",
                    )
                )

    # 3. Route cross-checks
    seen_shapes: dict[int, int] = {}
    for idx, route in enumerate(routes):
        route_path = f"$.routes[{idx}]"
        shape = route.get("shape")
        if not isinstance(shape, int) or isinstance(shape, bool) or shape not in EXPECTED_SHAPES:
            errors.append(
                RegistryError(
                    "invalid_shape",
                    f"Route shape {shape!r} is outside skills-table range 1..22",
                    f"{route_path}.shape",
                )
            )
        else:
            if shape in seen_shapes:
                errors.append(
                    RegistryError(
                        "duplicate_shape",
                        f"Duplicate route for shape {shape} (first at routes[{seen_shapes[shape]}])",
                        f"{route_path}.shape",
                    )
                )
            else:
                seen_shapes[shape] = idx

        if known_packet_fields:
            for req_field in route.get("requires", ()):
                if req_field not in known_packet_fields:
                    errors.append(
                        RegistryError(
                            "unknown_requires_field",
                            f"Route shape {shape} requires unknown packet field {req_field!r}",
                            f"{route_path}.requires",
                        )
                    )

        route_lanes = route.get("lanes", [])
        if not route_lanes:
            errors.append(
                RegistryError(
                    "empty_route",
                    f"Route shape {shape} has no lanes",
                    f"{route_path}.lanes",
                )
            )
            continue

        resolved_entries: list[tuple[str, str | None]] = []
        all_lanes_exist = True
        for l_idx, entry in enumerate(route_lanes):
            lane_id, gate = normalize_route_entry(entry)
            if lane_id not in lanes:
                all_lanes_exist = False
                migration = ("; this legacy LocalScout lane was removed: remove it from the route and use forth.exe agent or an explicitly configured lane"
                             if lane_id in {"local.compress", "local.plan", "local.review", "local.forth"} else "")
                errors.append(
                    RegistryError(
                        "unknown_route_lane",
                        f"Route shape {shape} references unknown lane {lane_id!r}{migration}",
                        f"{route_path}.lanes[{l_idx}]",
                    )
                )
            else:
                resolved_entries.append((lane_id, gate))

        if all_lanes_exist and resolved_entries:
            last_id, last_gate = resolved_entries[-1]
            last_spec = lanes[last_id]
            is_pure_deterministic = (
                len(resolved_entries) == 1 and last_spec.get("pseudo") == "reject"
            )
            if not is_pure_deterministic and not is_always_answerable(
                last_id, last_spec, last_gate, known_hosts
            ):
                errors.append(
                    RegistryError(
                        "invalid_route_terminal",
                        f"Route shape {shape} ends in {last_id!r}, which is not an active ungated all-host lane or 'coordinator'",
                        f"{route_path}.lanes[-1]",
                    )
                )

        if shape == 19:
            for l_idx, entry in enumerate(route_lanes):
                lane_id, _gate = normalize_route_entry(entry)
                if lane_id not in lanes:
                    continue
                lane_spec = lanes[lane_id]
                if is_pseudo_lane(lane_spec):
                    continue
                pool_name = lane_spec.get("pool")
                pool_spec = pools.get(pool_name, {})
                if pool_spec.get("kind") == "dollars":
                    errors.append(
                        RegistryError(
                            "dollar_lane_in_forth_route",
                            f"Dollar-billed lane {lane_id!r} (pool {pool_name!r}) cannot appear in shape 19 (forth_define)",
                            f"{route_path}.lanes[{l_idx}]",
                        )
                    )

    missing = [s for s in EXPECTED_SHAPES if s not in seen_shapes]
    if missing:
        errors.append(
            RegistryError(
                "missing_shape",
                f"Missing routes for skills-table shapes: {missing}",
                "$.routes",
            )
        )

    from .review_tiers import auto_review_lane_errors

    for missing in auto_review_lane_errors(lanes_data):
        errors.append(RegistryError("unknown_auto_review_lane", f"auto_review lane is not defined: {missing}", "$.auto_review"))

    return errors


def validate_registry(
    lanes_path: Path = DEFAULT_LANES_PATH,
    hub_config_path: Path = DEFAULT_HUB_CONFIG_PATH,
    hosts_dir: Path = DEFAULT_HOSTS_DIR,
    schemas_dir: Path = SCHEMAS_DIR,
    user_lanes_path: Path | None = None,
    *,
    use_user_lanes: bool = True,
) -> ValidationResult:
    """Load and validate lanes.json (with optional lanes.user.json overlay), hub config.json, and host configs."""
    from .user_lanes import merge_user_lanes, resolve_user_lanes_path

    errors: list[RegistryError] = []

    lanes_data, lanes_err = _load_json_file(lanes_path, "lanes registry")
    if lanes_err is not None:
        errors.append(lanes_err)

    hub_config, hub_err = _load_json_file(hub_config_path, "hub config")
    if hub_err is not None:
        errors.append(hub_err)

    hosts, host_errors = load_hosts(hosts_dir=hosts_dir, schemas_dir=schemas_dir)
    errors.extend(host_errors)

    resolved_user_path, _is_explicit = resolve_user_lanes_path(
        lanes_path,
        user_lanes_path=user_lanes_path,
        use_user_lanes=use_user_lanes,
    )
    user_data: dict[str, Any] | None = None
    user_err: RegistryError | None = None
    if resolved_user_path is not None:
        user_data, user_err = _load_json_file(resolved_user_path, "user lanes overlay")
        if user_err is not None:
            errors.append(user_err)

    user_lane_ids: set[str] = set()
    if lanes_data is not None:
        lanes_schema = load_schema("lanes.v1.json", schemas_dir=schemas_dir)
        schema_errs = validate_against_schema(lanes_data, lanes_schema, path="$")
        for msg in schema_errs:
            errors.append(RegistryError("schema_error", msg, msg.split(":", 1)[0]))

        if not schema_errs and user_data is not None:
            lanes_data, user_lane_ids, merge_errors = merge_user_lanes(lanes_data, user_data)
            errors.extend(merge_errors)
            schema_errs = validate_against_schema(lanes_data, lanes_schema, path="$")
            for msg in schema_errs:
                errors.append(RegistryError("schema_error", msg, msg.split(":", 1)[0]))

        if not schema_errs and user_err is None and hub_config is not None:
            packet_schema = load_schema("packet.v1.json", schemas_dir=schemas_dir)
            errors.extend(
                validate_cross_checks(
                    lanes_data,
                    hub_config,
                    hosts,
                    packet_schema=packet_schema,
                    user_lane_ids=user_lane_ids,
                )
            )

    return ValidationResult(
        ok=len(errors) == 0,
        errors=tuple(errors),
        lanes_data=lanes_data,
        hub_config=hub_config,
        hosts=hosts,
    )


def load_lanes(
    lanes_path: Path = DEFAULT_LANES_PATH,
    hub_config_path: Path = DEFAULT_HUB_CONFIG_PATH,
    hosts_dir: Path = DEFAULT_HOSTS_DIR,
    schemas_dir: Path = SCHEMAS_DIR,
    user_lanes_path: Path | None = None,
    *,
    use_user_lanes: bool = True,
) -> dict[str, Any]:
    """Load and validate lanes.json (with optional lanes.user.json overlay), raising ValueError if invalid."""
    result = validate_registry(
        lanes_path=lanes_path,
        hub_config_path=hub_config_path,
        hosts_dir=hosts_dir,
        schemas_dir=schemas_dir,
        user_lanes_path=user_lanes_path,
        use_user_lanes=use_user_lanes,
    )
    if not result.ok or result.lanes_data is None:
        raise ValueError("; ".join(e.format() for e in result.errors))
    return result.lanes_data
