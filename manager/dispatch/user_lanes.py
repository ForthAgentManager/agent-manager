"""User lanes overlay (`lanes.user.json`), protection checks, and route helpers (Spec §5, §6, §9 X1)."""

from __future__ import annotations

import copy
from pathlib import Path
import re
from typing import Any, Mapping

from .registry import EXPECTED_SHAPES, RegistryError, is_pseudo_lane, normalize_route_entry

USER_LANES_SCHEMA = "dispatch.lanes.user.v1"
USER_LANES_FILENAME = "lanes.user.json"

USER_CHAT_LAUNCHERS = frozenset({"ollama_chat", "openai_compat"})
USER_CHAT_ALLOWED_MODES = frozenset({"compress", "extract", "analyze", "plan", "review", "patch"})

_ALLOWED_TOP_KEYS = frozenset({"schema", "pools", "lanes", "route_edits", "routes", "provider_meta", "roles"})
_LIST_ROLE_NAMES = frozenset({"design", "coordinator", "spec", "planner", "reviewer", "prompt"})
_KNOWN_ROLE_NAMES = _LIST_ROLE_NAMES | frozenset({"usual_subagent"})

_FORBIDDEN_KEY_NAMES = frozenset(
    {
        "key",
        "api_key",
        "apikey",
        "secret",
        "secret_key",
        "token",
        "access_token",
        "auth_token",
        "bearer_token",
        "refresh_token",
        "password",
        "passwd",
        "private_key",
        "client_secret",
        "credentials",
        "credential",
        "authorization",
        "auth_header",
        "x_api_key",
    }
)
_FORBIDDEN_KEY_SUFFIXES = (
    "_api_key",
    "_apikey",
    "_secret",
    "_token",
    "_password",
    "_credential",
    "_credentials",
)

# Canonical primary mode per skills-table shape (1..22); None for non-delegated shapes.
SHAPE_PRIMARY_MODE: dict[int, str | None] = {
    1: None,
    2: None,
    3: "compress",
    4: "extract",
    5: "plan",
    6: "analyze",
    7: "review",
    8: "review",
    9: "analyze",
    10: "patch",
    11: "implement",
    12: "implement",
    13: "analyze",
    14: "implement",
    15: "analyze",
    16: "implement",
    17: "implement",
    18: "implement",
    19: "forth_define",
    20: None,
    21: None,
    22: None,
}


def resolve_user_lanes_path(
    lanes_path: Path,
    user_lanes_path: Path | None = None,
    *,
    use_user_lanes: bool = True,
) -> tuple[Path | None, bool]:
    """Return (resolved_path, is_explicit) for the lanes.user.json overlay."""
    if user_lanes_path is not None:
        return user_lanes_path, True
    if not use_user_lanes:
        return None, False
    candidate = lanes_path.with_name(USER_LANES_FILENAME)
    if candidate.exists() or candidate.is_symlink():
        return candidate, False
    return None, False


def _normalize_key_name(key: str) -> str:
    snake = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", key.strip())
    return re.sub(r"[-\s]+", "_", snake).lower()


def _is_forbidden_key_name(key: str) -> bool:
    norm = _normalize_key_name(key)
    if norm in _FORBIDDEN_KEY_NAMES:
        return True
    if any(norm.endswith(sfx) for sfx in _FORBIDDEN_KEY_SUFFIXES):
        return True
    return any(tok in norm for tok in ("api_key", "apikey", "secret", "password"))


def find_forbidden_api_key_fields(data: Any, path: str = "$") -> list[RegistryError]:
    """Recursively reject any API-key or secret-like field in lanes.user.json."""
    errors: list[RegistryError] = []
    if isinstance(data, dict):
        for key, value in data.items():
            child_path = f"{path}.{key}"
            if isinstance(key, str) and _is_forbidden_key_name(key):
                errors.append(
                    RegistryError(
                        "api_key_forbidden",
                        f"API key or secret field {key!r} must not be stored in lanes.user.json",
                        child_path,
                    )
                )
            errors.extend(find_forbidden_api_key_fields(value, child_path))
    elif isinstance(data, list):
        for idx, item in enumerate(data):
            errors.extend(find_forbidden_api_key_fields(item, f"{path}[{idx}]"))
    return errors


def _validate_route_entry(entry: Any, path: str) -> RegistryError | None:
    if isinstance(entry, str):
        if not entry.strip():
            return RegistryError("schema_error", "Route lane name must be non-empty", path)
        return None
    if isinstance(entry, dict):
        expected = {"lane", "gate"}
        if set(entry.keys()) != expected:
            return RegistryError(
                "schema_error",
                f"Gated route entry must have exact keys ['lane', 'gate'], got {sorted(entry.keys())}",
                path,
            )
        if not isinstance(entry.get("lane"), str) or not entry["lane"].strip():
            return RegistryError("schema_error", "Gated route entry 'lane' must be a non-empty string", f"{path}.lane")
        if not isinstance(entry.get("gate"), str) or not entry["gate"].strip():
            return RegistryError("schema_error", "Gated route entry 'gate' must be a non-empty string", f"{path}.gate")
        return None
    return RegistryError("schema_error", f"Route entry must be a string or {{lane, gate}} object, got {type(entry).__name__}", path)


def _parse_shape_number(raw: Any, path: str) -> tuple[int | None, RegistryError | None]:
    if isinstance(raw, bool):
        return None, RegistryError("invalid_shape", f"Invalid route shape {raw!r}", path)
    if isinstance(raw, int):
        shape = raw
    elif isinstance(raw, str) and raw.strip().isdigit():
        shape = int(raw.strip())
    else:
        return None, RegistryError("invalid_shape", f"Invalid route shape {raw!r}", path)
    if shape not in EXPECTED_SHAPES:
        return None, RegistryError("invalid_shape", f"Route shape {shape!r} is outside skills-table range 1..22", path)
    return shape, None


def _parse_route_edits(
    user_data: Mapping[str, Any],
    shipped_routes_by_shape: Mapping[int, Mapping[str, Any]],
) -> tuple[dict[int, dict[str, Any]], list[RegistryError]]:
    """Parse both `route_edits` and `routes` from lanes.user.json into per-shape route overrides."""
    errors: list[RegistryError] = []
    updates: dict[int, dict[str, Any]] = {}

    def _record_full_route(
        shape: int,
        raw_lanes: Any,
        path: str,
        *,
        extra_route: Mapping[str, Any] | None = None,
    ) -> None:
        if shape in updates:
            errors.append(RegistryError("duplicate_shape", f"Duplicate user route edit for shape {shape}", path))
            return
        if not isinstance(raw_lanes, list):
            errors.append(RegistryError("schema_error", f"Route shape {shape} 'lanes' must be an array", f"{path}.lanes"))
            return
        if not raw_lanes:
            errors.append(RegistryError("empty_route", f"Route shape {shape} has no lanes", f"{path}.lanes"))
            return
        for idx, item in enumerate(raw_lanes):
            err = _validate_route_entry(item, f"{path}.lanes[{idx}]")
            if err is not None:
                errors.append(err)
                return
        if extra_route and shape in shipped_routes_by_shape and "requires" in extra_route:
            shipped_req = list(shipped_routes_by_shape[shape].get("requires", ()))
            user_req = extra_route.get("requires")
            if not isinstance(user_req, list) or list(user_req) != shipped_req:
                errors.append(
                    RegistryError(
                        "shipped_lane_modified",
                        f"Cannot change required fields on shipped route shape {shape}",
                        f"{path}.requires",
                    )
                )
                return
        update: dict[str, Any] = {"lanes": copy.deepcopy(raw_lanes)}
        if extra_route:
            for opt_key in ("name", "requires", "notes"):
                if opt_key in extra_route and shape not in shipped_routes_by_shape:
                    update[opt_key] = copy.deepcopy(extra_route[opt_key])
        updates[shape] = update

    raw_edits = user_data.get("route_edits")
    if raw_edits is not None:
        if isinstance(raw_edits, dict):
            for raw_shape, spec in raw_edits.items():
                epath = f"$.route_edits.{raw_shape}"
                shape, shape_err = _parse_shape_number(raw_shape, epath)
                if shape_err is not None or shape is None:
                    errors.append(shape_err)  # type: ignore[arg-type]
                    continue
                if isinstance(spec, list):
                    _record_full_route(shape, spec, epath)
                elif isinstance(spec, dict) and "lanes" in spec:
                    _record_full_route(shape, spec["lanes"], epath, extra_route=spec)
                else:
                    errors.append(RegistryError("schema_error", "route_edits dict values must be a lane list or {lanes: [...]}", epath))
        elif isinstance(raw_edits, list):
            for idx, item in enumerate(raw_edits):
                epath = f"$.route_edits[{idx}]"
                if not isinstance(item, dict):
                    errors.append(RegistryError("schema_error", "Each route_edits item must be an object", epath))
                    continue
                shape, shape_err = _parse_shape_number(item.get("shape"), f"{epath}.shape")
                if shape_err is not None or shape is None:
                    errors.append(shape_err)  # type: ignore[arg-type]
                    continue
                op = item.get("op")
                if op in (None, "replace", "reorder") or "lanes" in item:
                    if "lanes" not in item:
                        errors.append(RegistryError("schema_error", f"Route edit for shape {shape} missing 'lanes'", epath))
                        continue
                    _record_full_route(shape, item["lanes"], epath, extra_route=item)
                elif op in ("prepend", "append", "insert"):
                    entry = item.get("entry", item.get("lane"))
                    entry_err = _validate_route_entry(entry, f"{epath}.lane")
                    if entry_err is not None:
                        errors.append(entry_err)
                        continue
                    base_lanes = (
                        copy.deepcopy(updates[shape]["lanes"])
                        if shape in updates
                        else copy.deepcopy(list(shipped_routes_by_shape.get(shape, {}).get("lanes", ())))
                    )
                    if not base_lanes:
                        errors.append(RegistryError("invalid_shape", f"Cannot apply '{op}' to missing route shape {shape}", epath))
                        continue
                    if op == "prepend":
                        new_lanes = [copy.deepcopy(entry), *base_lanes]
                    elif op == "append":
                        new_lanes = [*base_lanes, copy.deepcopy(entry)]
                    else:
                        ins_idx = item.get("index", 0)
                        if not isinstance(ins_idx, int) or isinstance(ins_idx, bool) or ins_idx < 0:
                            errors.append(RegistryError("schema_error", "insert 'index' must be a non-negative integer", f"{epath}.index"))
                            continue
                        new_lanes = list(base_lanes)
                        new_lanes.insert(min(ins_idx, len(new_lanes)), copy.deepcopy(entry))
                    updates[shape] = {"lanes": new_lanes}
                else:
                    errors.append(RegistryError("schema_error", f"Unsupported route_edits op {op!r}", f"{epath}.op"))
        else:
            errors.append(RegistryError("schema_error", "'route_edits' must be an array or object", "$.route_edits"))

    raw_routes = user_data.get("routes")
    if raw_routes is not None:
        if not isinstance(raw_routes, list):
            errors.append(RegistryError("schema_error", "'routes' must be an array", "$.routes"))
        else:
            for idx, item in enumerate(raw_routes):
                rpath = f"$.routes[{idx}]"
                if not isinstance(item, dict):
                    errors.append(RegistryError("schema_error", "Each routes item must be an object", rpath))
                    continue
                shape, shape_err = _parse_shape_number(item.get("shape"), f"{rpath}.shape")
                if shape_err is not None or shape is None:
                    errors.append(shape_err)  # type: ignore[arg-type]
                    continue
                if "lanes" not in item:
                    errors.append(RegistryError("schema_error", f"Route shape {shape} missing 'lanes'", rpath))
                    continue
                _record_full_route(shape, item["lanes"], rpath, extra_route=item)

    return updates, errors


def merge_user_lanes(
    shipped_lanes_data: Mapping[str, Any],
    user_data: Mapping[str, Any],
) -> tuple[dict[str, Any], set[str], list[RegistryError]]:
    """Validate lanes.user.json and merge it onto shipped lanes.json without mutating shipped items."""
    errors: list[RegistryError] = []
    merged = copy.deepcopy(dict(shipped_lanes_data))
    user_lane_ids: set[str] = set()

    if not isinstance(user_data, dict):
        errors.append(RegistryError("invalid_json", "lanes.user.json root must be a JSON object", "$"))
        return merged, user_lane_ids, errors

    key_errors = find_forbidden_api_key_fields(user_data)
    errors.extend(key_errors)
    flagged_key_paths = {err.path for err in key_errors}

    if user_data.get("schema") != USER_LANES_SCHEMA:
        errors.append(
            RegistryError(
                "schema_error",
                f"Expected lanes.user.json schema {USER_LANES_SCHEMA!r}, got {user_data.get('schema')!r}",
                "$.schema",
            )
        )

    for top_key in user_data:
        if top_key not in _ALLOWED_TOP_KEYS and f"$.{top_key}" not in flagged_key_paths:
            errors.append(
                RegistryError(
                    "schema_error",
                    f"Unexpected top-level property {top_key!r} in lanes.user.json",
                    f"$.{top_key}",
                )
            )

    shipped_pools: dict[str, Any] = merged.get("pools", {})
    shipped_lanes: dict[str, Any] = merged.get("lanes", {})
    shipped_routes_by_shape: dict[int, dict[str, Any]] = {
        r["shape"]: r for r in merged.get("routes", ()) if isinstance(r, dict) and isinstance(r.get("shape"), int)
    }

    # Validate provider_meta (non-secret endpoint metadata such as base_url and model_id)
    provider_meta = user_data.get("provider_meta")
    if provider_meta is not None:
        if not isinstance(provider_meta, dict):
            errors.append(RegistryError("schema_error", "'provider_meta' must be an object", "$.provider_meta"))
        else:
            for meta_key, meta_val in provider_meta.items():
                mpath = f"$.provider_meta.{meta_key}"
                if not isinstance(meta_val, dict):
                    errors.append(RegistryError("schema_error", f"provider_meta[{meta_key!r}] must be an object", mpath))
                    continue
                shipped_target = shipped_lanes.get(meta_key)
                if isinstance(shipped_target, dict) and (meta_key == "hydrogen-high" or shipped_target.get("model_locked")):
                    errors.append(
                        RegistryError(
                            "agy_model_lock_violation",
                            f"Cannot alter locked lane {meta_key!r} via provider_meta",
                            mpath,
                        )
                    )
                    continue
                for url_key in ("base_url", "endpoint", "model_id"):
                    if url_key in meta_val:
                        val = meta_val[url_key]
                        if not isinstance(val, str) or not val.strip():
                            errors.append(
                                RegistryError(
                                    "schema_error",
                                    f"provider_meta[{meta_key!r}].{url_key} must be a non-empty string",
                                    f"{mpath}.{url_key}",
                                )
                            )
            merged["provider_meta"] = copy.deepcopy(provider_meta)

    # Merge user pools (strictly additive)
    user_pools = user_data.get("pools")
    if user_pools is not None:
        if not isinstance(user_pools, dict):
            errors.append(RegistryError("schema_error", "'pools' must be an object", "$.pools"))
        else:
            for pool_name, pool_spec in user_pools.items():
                ppath = f"$.pools.{pool_name}"
                if pool_name in shipped_pools:
                    errors.append(
                        RegistryError(
                            "shipped_pool_modified",
                            f"Cannot modify or override shipped pool {pool_name!r} in lanes.user.json",
                            ppath,
                        )
                    )
                    continue
                if not isinstance(pool_spec, dict):
                    errors.append(RegistryError("schema_error", f"Pool {pool_name!r} must be an object", ppath))
                    continue
                shipped_pools[pool_name] = copy.deepcopy(pool_spec)

    # Merge user lanes (strictly additive; default experimental + allowed_when_experimental=[])
    user_lanes = user_data.get("lanes")
    if user_lanes is not None:
        if not isinstance(user_lanes, dict):
            errors.append(RegistryError("schema_error", "'lanes' must be an object", "$.lanes"))
        else:
            for lane_id, lane_spec in user_lanes.items():
                lpath = f"$.lanes.{lane_id}"
                if lane_id in shipped_lanes:
                    shipped_spec = shipped_lanes[lane_id]
                    if lane_id == "hydrogen-high" or shipped_spec.get("model_locked"):
                        if not isinstance(lane_spec, dict) or (
                            lane_spec.get("expect_model") != shipped_spec.get("expect_model")
                            or lane_spec.get("model_locked") is not True
                            or "model" in lane_spec
                            or lane_spec.get("hub_lane") != shipped_spec.get("hub_lane")
                        ):
                            errors.append(
                                RegistryError(
                                    "agy_model_lock_violation",
                                    f"Cannot modify Antigravity model lock on shipped lane {lane_id!r}",
                                    lpath,
                                )
                            )
                    errors.append(
                        RegistryError(
                            "shipped_lane_modified",
                            f"Cannot modify or override shipped lane {lane_id!r} in lanes.user.json",
                            lpath,
                        )
                    )
                    continue
                if not isinstance(lane_spec, dict):
                    errors.append(RegistryError("schema_error", f"Lane {lane_id!r} must be an object", lpath))
                    continue
                if "pseudo" in lane_spec:
                    errors.append(
                        RegistryError(
                            "schema_error",
                            f"User lanes cannot define pseudo lane {lane_id!r}",
                            lpath,
                        )
                    )
                    continue
                spec_copy = copy.deepcopy(lane_spec)
                spec_copy.setdefault("state", "experimental")
                if spec_copy.get("state") == "experimental":
                    spec_copy.setdefault("allowed_when_experimental", [])
                if isinstance(provider_meta, dict) and isinstance(provider_meta.get(lane_id), dict):
                    merged_meta = copy.deepcopy(provider_meta[lane_id])
                    if isinstance(spec_copy.get("provider_meta"), dict):
                        merged_meta.update(spec_copy["provider_meta"])
                    spec_copy["provider_meta"] = merged_meta
                shipped_lanes[lane_id] = spec_copy
                user_lane_ids.add(lane_id)

    # Parse and apply route edits while preserving all shipped lanes and shipped gates
    route_updates, route_parse_errors = _parse_route_edits(user_data, shipped_routes_by_shape)
    errors.extend(route_parse_errors)

    for shape, update in sorted(route_updates.items()):
        new_lanes = update["lanes"]
        if shape not in shipped_routes_by_shape:
            new_route = {
                "shape": shape,
                "name": update.get("name") or f"shape {shape}",
                "lanes": copy.deepcopy(new_lanes),
            }
            if "requires" in update:
                new_route["requires"] = copy.deepcopy(update["requires"])
            if "notes" in update:
                new_route["notes"] = update["notes"]
            merged.setdefault("routes", []).append(new_route)
            continue

        shipped_route = shipped_routes_by_shape[shape]
        shipped_entries = [normalize_route_entry(e) for e in shipped_route.get("lanes", ())]
        new_entries = [normalize_route_entry(e) for e in new_lanes]
        new_entry_set = set(new_entries)
        new_lane_ids = {lid for lid, _gate in new_entries}

        for s_lane, s_gate in shipped_entries:
            if s_gate is not None and (s_lane, s_gate) not in new_entry_set:
                errors.append(
                    RegistryError(
                        "shipped_gate_removed",
                        f"Route shape {shape} must preserve shipped gate ({s_lane!r}, gate={s_gate!r})",
                        f"$.routes[{shape}].lanes",
                    )
                )
            if s_lane not in new_lane_ids:
                errors.append(
                    RegistryError(
                        "shipped_lane_removed",
                        f"User route edit for shape {shape} removed shipped lane {s_lane!r}",
                        f"$.routes[{shape}].lanes",
                    )
                )

        shipped_route["lanes"] = copy.deepcopy(new_lanes)

    # Merge user roles per role key while preserving non-overridden shipped roles
    user_roles = user_data.get("roles")
    if user_roles is not None:
        if not isinstance(user_roles, dict):
            errors.append(RegistryError("schema_error", "'roles' must be an object", "$.roles"))
        else:
            merged_roles = copy.deepcopy(merged.get("roles") or {})
            if not isinstance(merged_roles, dict):
                merged_roles = {}
            for role_name, role_val in user_roles.items():
                rpath = f"$.roles.{role_name}"
                if rpath in flagged_key_paths:
                    continue
                if role_name not in _KNOWN_ROLE_NAMES:
                    errors.append(
                        RegistryError(
                            "schema_error",
                            f"Unknown role {role_name!r} in roles (allowed: {sorted(_KNOWN_ROLE_NAMES)})",
                            rpath,
                        )
                    )
                    continue
                if role_name == "usual_subagent":
                    valid_usual = (
                        role_val is None
                        or (isinstance(role_val, str) and bool(role_val.strip()))
                        or (
                            isinstance(role_val, list)
                            and len(role_val) >= 1
                            and all(isinstance(item, str) and bool(item.strip()) for item in role_val)
                        )
                    )
                    if not valid_usual:
                        errors.append(
                            RegistryError(
                                "schema_error",
                                "roles.usual_subagent must be null, a non-empty string, or a non-empty array of non-empty strings",
                                rpath,
                            )
                        )
                        continue
                    merged_roles["usual_subagent"] = copy.deepcopy(role_val)
                else:
                    if (
                        not isinstance(role_val, list)
                        or not role_val
                        or not all(isinstance(item, str) and bool(item.strip()) for item in role_val)
                    ):
                        errors.append(
                            RegistryError(
                                "schema_error",
                                f"roles.{role_name} must be a non-empty array of non-empty strings",
                                rpath,
                            )
                        )
                        continue
                    merged_roles[role_name] = copy.deepcopy(role_val)
            merged["roles"] = merged_roles

    return merged, user_lane_ids, errors


def _is_always_answerable_any_host(lane_spec: Mapping[str, Any], gate: str | None) -> bool:
    if lane_spec.get("pseudo") == "handback":
        return True
    if lane_spec.get("pseudo") == "reject":
        return False
    if gate or lane_spec.get("gate"):
        return False
    if lane_spec.get("state") != "active":
        return False
    if lane_spec.get("hosts") is not None:
        return False
    return True


def _infer_route_mode(route: Mapping[str, Any], lanes_data: Mapping[str, Any]) -> str | None:
    shape = route.get("shape")
    if isinstance(shape, int) and shape in SHAPE_PRIMARY_MODE:
        return SHAPE_PRIMARY_MODE[shape]
    lanes_cfg = lanes_data.get("lanes", {})
    mode_counts: dict[str, int] = {}
    for entry in route.get("lanes", ()):
        lane_id, _gate = normalize_route_entry(entry)
        spec = lanes_cfg.get(lane_id, {})
        if is_pseudo_lane(spec):
            continue
        for mode in spec.get("modes", ()):
            mode_counts[mode] = mode_counts.get(mode, 0) + 1
    if not mode_counts:
        return None
    return max(mode_counts.items(), key=lambda item: item[1])[0]


def build_usual_subagent_override(
    lanes_data: Mapping[str, Any],
    subagent_lane: str,
) -> dict[str, Any]:
    """Build a lanes.user.json overlay moving subagent_lane to the head of eligible routes (Spec §6)."""
    lanes_cfg = lanes_data.get("lanes", {})
    if subagent_lane not in lanes_cfg or is_pseudo_lane(lanes_cfg[subagent_lane]):
        raise ValueError(f"Unknown or pseudo subagent lane: {subagent_lane!r}")

    lane_spec = lanes_cfg[subagent_lane]
    lane_modes = set(lane_spec.get("modes", ()))
    edits: list[dict[str, Any]] = []

    for route in sorted(lanes_data.get("routes", ()), key=lambda r: r["shape"]):
        shape = route["shape"]
        raw_lanes = list(route.get("lanes", ()))
        entries = [normalize_route_entry(e) for e in raw_lanes]
        if not entries:
            continue

        # Leave deterministic-only (shapes 1/2) and coordinator-only (shapes 20-22) untouched
        if all(is_pseudo_lane(lanes_cfg.get(lid, {})) for lid, _gate in entries):
            continue

        # Leave shape 19 / local.forth check untouched
        if (
            shape == 19
            or "acceptance_cases" in route.get("requires", ())
            or entries[0][0] == "local.forth"
        ):
            continue

        route_mode = _infer_route_mode(route, lanes_data)
        already_present = any(lid == subagent_lane for lid, _gate in entries)
        if not ((route_mode is not None and route_mode in lane_modes) or already_present):
            continue

        if entries[0][0] == subagent_lane:
            continue

        if already_present:
            head_entry: Any = None
            rest: list[Any] = []
            for item in raw_lanes:
                lid, _gate = normalize_route_entry(item)
                if lid == subagent_lane and head_entry is None:
                    head_entry = copy.deepcopy(item)
                else:
                    rest.append(copy.deepcopy(item))
            new_lanes = [head_entry, *rest]
        else:
            new_lanes = [subagent_lane, *(copy.deepcopy(item) for item in raw_lanes)]

        # Guarantee an always-answerable terminal after reordering
        last_id, last_gate = normalize_route_entry(new_lanes[-1])
        last_spec = lanes_cfg.get(last_id, {})
        if not _is_always_answerable_any_host(last_spec, last_gate):
            if "coordinator" in lanes_cfg:
                new_lanes.append("coordinator")

        if [normalize_route_entry(e) for e in new_lanes] != entries:
            edits.append({"shape": shape, "lanes": new_lanes})

    return {
        "schema": USER_LANES_SCHEMA,
        "route_edits": edits,
    }


def _format_entry_md(entry: str | Mapping[str, Any]) -> str:
    lane_id, gate = normalize_route_entry(dict(entry) if isinstance(entry, Mapping) else entry)
    if gate:
        return f"`{lane_id}` (gate: `{gate}`)"
    return f"`{lane_id}`"


def diff_routes(
    shipped_lanes_data: Mapping[str, Any],
    merged_lanes_data: Mapping[str, Any],
) -> dict[str, Any]:
    """Return a machine-readable diff and Markdown summary of route changes."""
    before_by_shape = {
        r["shape"]: r for r in shipped_lanes_data.get("routes", ()) if isinstance(r, dict) and "shape" in r
    }
    after_by_shape = {
        r["shape"]: r for r in merged_lanes_data.get("routes", ()) if isinstance(r, dict) and "shape" in r
    }

    changes: list[dict[str, Any]] = []
    unchanged_shapes: list[int] = []

    for shape in sorted(set(before_by_shape) | set(after_by_shape)):
        before_route = before_by_shape.get(shape)
        after_route = after_by_shape.get(shape)
        before_lanes = list(before_route.get("lanes", ())) if before_route else []
        after_lanes = list(after_route.get("lanes", ())) if after_route else []
        before_norm = [normalize_route_entry(e) for e in before_lanes]
        after_norm = [normalize_route_entry(e) for e in after_lanes]
        if before_norm == after_norm:
            unchanged_shapes.append(shape)
            continue
        name = (after_route or before_route or {}).get("name", f"shape {shape}")
        changes.append(
            {
                "shape": shape,
                "name": name,
                "before": copy.deepcopy(before_lanes),
                "after": copy.deepcopy(after_lanes),
                "before_lanes": [lid for lid, _gate in before_norm],
                "after_lanes": [lid for lid, _gate in after_norm],
            }
        )

    if not changes:
        markdown = "No route changes."
    else:
        lines = [
            f"### Route Changes ({len(changes)} shape(s))",
            "",
            "| Shape | Task | Before | After |",
            "|---|---|---|---|",
        ]
        for ch in changes:
            before_str = " -> ".join(_format_entry_md(e) for e in ch["before"]) or "-"
            after_str = " -> ".join(_format_entry_md(e) for e in ch["after"]) or "-"
            task = str(ch["name"]).replace("|", "\\|")
            lines.append(f"| {ch['shape']} | {task} | {before_str} | {after_str} |")
        markdown = "\n".join(lines)

    return {
        "changed_count": len(changes),
        "changes": changes,
        "unchanged_shapes": unchanged_shapes,
        "markdown": markdown,
    }
