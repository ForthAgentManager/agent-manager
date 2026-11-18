"""Stdlib-only JSON Schema validator for dispatcher schemas."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from . import SCHEMAS_DIR


class SchemaValidationError(ValueError):
    """Raised when a JSON instance fails schema validation."""

    def __init__(self, errors: list[str]) -> None:
        self.errors = errors
        super().__init__("; ".join(errors))


def load_schema(name: str, schemas_dir: Path = SCHEMAS_DIR) -> dict[str, Any]:
    """Load a named schema file (with or without .json suffix) from schemas_dir."""
    filename = name if name.endswith(".json") else f"{name}.json"
    path = schemas_dir / filename
    return json.loads(path.read_text(encoding="utf-8"))


def _matches_type(value: Any, expected: str) -> bool:
    if expected == "null":
        return value is None
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == "string":
        return isinstance(value, str)
    if expected == "array":
        return isinstance(value, list)
    if expected == "object":
        return isinstance(value, dict)
    raise ValueError(f"Unsupported schema type: {expected!r}")


def _resolve_ref(ref: str, root: dict[str, Any]) -> dict[str, Any]:
    if not ref.startswith("#/"):
        raise ValueError(f"Unsupported $ref (only local #/... supported): {ref!r}")
    node: Any = root
    for part in ref[2:].split("/"):
        node = node[part]
    if not isinstance(node, dict):
        raise ValueError(f"$ref target is not an object: {ref!r}")
    return node


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=True)


def validate_against_schema(
    instance: Any,
    schema: dict[str, Any],
    *,
    root: dict[str, Any] | None = None,
    path: str = "$",
) -> list[str]:
    """Return a list of schema validation errors (empty if valid)."""
    if root is None:
        root = schema
    if "$ref" in schema:
        target = _resolve_ref(schema["$ref"], root)
        return validate_against_schema(instance, target, root=root, path=path)

    errors: list[str] = []

    if "const" in schema and (
        instance != schema["const"] or type(instance) is not type(schema["const"])
    ):
        errors.append(f"{path}: expected const {schema['const']!r}, got {instance!r}")
        return errors

    if "enum" in schema:
        if not any(instance == item and type(instance) is type(item) for item in schema["enum"]):
            errors.append(f"{path}: value {instance!r} not in enum {schema['enum']!r}")
            return errors

    if "type" in schema:
        expected_types = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
        if not any(_matches_type(instance, t) for t in expected_types):
            errors.append(
                f"{path}: expected type {'|'.join(expected_types)}, got {type(instance).__name__}"
            )
            return errors

    if "oneOf" in schema:
        branch_errors: list[list[str]] = []
        matches = 0
        for sub in schema["oneOf"]:
            sub_errs = validate_against_schema(instance, sub, root=root, path=path)
            if not sub_errs:
                matches += 1
            else:
                branch_errors.append(sub_errs)
        if matches != 1:
            detail = "; ".join(errs[0] for errs in branch_errors[:2]) if branch_errors else "multiple"
            errors.append(f"{path}: expected exactly 1 oneOf match (got {matches}): {detail}")
            return errors

    if "anyOf" in schema:
        if not any(not validate_against_schema(instance, sub, root=root, path=path) for sub in schema["anyOf"]):
            errors.append(f"{path}: did not match anyOf branches")
            return errors

    if isinstance(instance, str):
        min_len = schema.get("minLength")
        if min_len is not None and len(instance) < min_len:
            errors.append(f"{path}: string length {len(instance)} < minLength {min_len}")

    if isinstance(instance, (int, float)) and not isinstance(instance, bool):
        if "minimum" in schema and instance < schema["minimum"]:
            errors.append(f"{path}: value {instance} < minimum {schema['minimum']}")
        if "maximum" in schema and instance > schema["maximum"]:
            errors.append(f"{path}: value {instance} > maximum {schema['maximum']}")
        if "exclusiveMinimum" in schema and instance <= schema["exclusiveMinimum"]:
            errors.append(f"{path}: value {instance} <= exclusiveMinimum {schema['exclusiveMinimum']}")

    if isinstance(instance, list):
        if "minItems" in schema and len(instance) < schema["minItems"]:
            errors.append(f"{path}: array length {len(instance)} < minItems {schema['minItems']}")
        if schema.get("uniqueItems"):
            seen: set[str] = set()
            for idx, item in enumerate(instance):
                key = _canonical_json(item)
                if key in seen:
                    errors.append(f"{path}[{idx}]: duplicate item {item!r}")
                seen.add(key)
        item_schema = schema.get("items")
        if isinstance(item_schema, dict):
            for idx, item in enumerate(instance):
                errors.extend(
                    validate_against_schema(item, item_schema, root=root, path=f"{path}[{idx}]")
                )

    if isinstance(instance, dict):
        if "minProperties" in schema and len(instance) < schema["minProperties"]:
            errors.append(
                f"{path}: object property count {len(instance)} < minProperties {schema['minProperties']}"
            )
        for req in schema.get("required", ()):
            if req not in instance:
                errors.append(f"{path}: missing required property {req!r}")
        props = schema.get("properties", {})
        add_props = schema.get("additionalProperties", True)
        for key, value in instance.items():
            child_path = f"{path}.{key}"
            if key in props:
                errors.extend(
                    validate_against_schema(value, props[key], root=root, path=child_path)
                )
            elif add_props is False:
                errors.append(f"{path}: unexpected property {key!r}")
            elif isinstance(add_props, dict):
                errors.extend(
                    validate_against_schema(value, add_props, root=root, path=child_path)
                )

    return errors


def validate_json(
    instance: Any,
    schema_name: str,
    *,
    schemas_dir: Path = SCHEMAS_DIR,
    raise_on_error: bool = True,
) -> list[str]:
    """Validate an instance against a named schema in schemas_dir."""
    schema = load_schema(schema_name, schemas_dir=schemas_dir)
    errors = validate_against_schema(instance, schema)
    if errors and raise_on_error:
        raise SchemaValidationError(errors)
    return errors
