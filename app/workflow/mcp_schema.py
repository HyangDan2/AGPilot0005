"""Validate MCP's declared JSON Schema dialects without fetching remote references."""
from jsonschema import Draft7Validator, Draft201909Validator, Draft202012Validator
from jsonschema.exceptions import SchemaError
from referencing import Registry
from referencing.exceptions import Unresolvable


_DIALECTS = {
    cls.META_SCHEMA.get("$id", "").rstrip("#"): cls
    for cls in (Draft7Validator, Draft201909Validator, Draft202012Validator)
}


def schema_validator(schema: dict):
    if not isinstance(schema, dict):
        raise ValueError("MCP schemas must be JSON objects")
    dialect = schema.get("$schema", Draft202012Validator.META_SCHEMA["$id"])
    cls = _DIALECTS.get(dialect.rstrip("#")) if isinstance(dialect, str) else None
    if cls is None:
        raise ValueError("Unsupported MCP JSON Schema dialect")
    try:
        cls.check_schema(schema)
    except SchemaError as exc:
        raise ValueError("Invalid MCP JSON Schema") from exc
    return cls(schema, registry=Registry())


def schema_error(value: dict, schema: dict) -> str | None:
    try:
        violation = next(schema_validator(schema).iter_errors(value), None)
    except (Unresolvable, ValueError, RecursionError):
        return "Schema could not be validated locally"
    if violation is None:
        return None
    path = "/".join(str(key) for key in violation.absolute_path)
    return f"Schema constraint {violation.validator} failed at /{path}"
