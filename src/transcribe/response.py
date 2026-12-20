"""Schemas for the fields consumed from Groq responses."""
import math

STRING = {"type": "string"}
NUMBER = {"type": "number"}


def object_schema(required, optional=None):
    return {
        "type": "object",
        "required": list(required),
        "properties": {**required, **(optional or {})},
    }


def array_schema(items):
    return {"type": "array", "items": items}


SCHEMAS = {
    "transcribe": object_schema({"text": STRING}),
    "transcribe --timestamps": object_schema(
        {"segments": array_schema(object_schema({"start": NUMBER, "end": NUMBER, "text": STRING}))},
        {"text": STRING},
    ),
    "doctor --live": object_schema(
        {"data": array_schema(object_schema({"id": STRING}, {"owned_by": STRING}))}
    ),
}


def _fields(value, schema, path):
    """Yield (path, required) for violations in this subset of JSON Schema."""
    kind = schema["type"]
    if kind == "object" and isinstance(value, dict):
        for key, child in schema["properties"].items():
            field = f"{path}.{key}"
            required = key in schema["required"]
            if key in value:
                for name, child_required in _fields(value[key], child, field):
                    yield name, required and child_required
            elif required:
                yield field, True
    elif kind == "array" and isinstance(value, list):
        for index, item in enumerate(value):
            yield from _fields(item, schema["items"], f"{path}[{index}]")
    elif kind == "string" and isinstance(value, str):
        return
    elif kind == "number" and type(value) in (int, float) and math.isfinite(value):
        return
    else:
        yield path, True


def violations(command, value):
    return _fields(value, SCHEMAS[command], "$")
