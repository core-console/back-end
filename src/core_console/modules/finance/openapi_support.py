"""Shared helpers for deterministic inline OpenAPI request schemas."""

from typing import Any, cast


def inline_schema_refs(schema: dict[str, Any], *, drop_mapping: bool = False) -> dict[str, object]:
    """Resolve local $defs references into one self-contained request schema."""
    definitions = schema.pop("$defs", {})

    def inline(value: Any) -> Any:
        if isinstance(value, dict):
            if "$ref" in value:
                return inline(definitions[value["$ref"].rsplit("/", 1)[1]])
            return {
                key: inline(item)
                for key, item in value.items()
                if not (drop_mapping and key == "mapping")
            }
        if isinstance(value, list):
            return [inline(item) for item in value]
        return value

    return cast(dict[str, object], inline(schema))


def header_parameter(name: str, *, format: str | None = None) -> dict[str, object]:
    """Describe one required string header parameter for a submission request."""
    schema: dict[str, object] = {"type": "string"}
    if format is not None:
        schema["format"] = format
    return {"name": name, "in": "header", "required": True, "schema": schema}
