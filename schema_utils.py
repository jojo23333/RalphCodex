from __future__ import annotations

import json
from pathlib import Path
from typing import Any


try:
    import jsonschema
except ImportError:  # pragma: no cover
    jsonschema = None


class SchemaValidationError(ValueError):
    pass


def load_schema(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def validate_payload(payload: dict[str, Any], schema_path: Path) -> None:
    schema = load_schema(schema_path)
    if jsonschema is not None:
        jsonschema.validate(instance=payload, schema=schema)
        return

    # Fallback for minimal dependency mode: checks required keys and enum for child result.
    required = schema.get("required", [])
    for key in required:
        if key not in payload:
            raise SchemaValidationError(f"Missing required key: {key}")

    if schema_path.name == "child_result.schema.json":
        allowed = {"done", "blocked", "failed"}
        status = payload.get("status")
        if status not in allowed:
            raise SchemaValidationError(f"Invalid status: {status}")
