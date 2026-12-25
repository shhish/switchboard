"""Small JSON Schema subset used by this catalog; no implicit type coercion.

Supported: type, properties, required, additionalProperties, enum, oneOf, not,
items, pattern, length/item bounds, numeric bounds, and x-maxLengthHint for rewrite guidance.
Unsupported keywords fail at registration.
"""

import difflib
import math
import re

from .errors import CapabilityError
from .secretscan import looks_secret

KEYWORDS = {
    "type",
    "properties",
    "required",
    "additionalProperties",
    "enum",
    "oneOf",
    "not",
    "items",
    "minLength",
    "maxLength",
    "x-maxLengthHint",
    "pattern",
    "minItems",
    "maxItems",
    "minimum",
    "maximum",
    "description",
    "title",
}


def obj(properties=None, required=()):
    return {
        "type": "object",
        "properties": properties or {},
        "required": list(required),
        "additionalProperties": False,
    }


def string(max_length=256):
    return {"type": "string", "minLength": 1, "maxLength": max_length}


def check_schema(schema):
    if set(schema) - KEYWORDS:
        raise ValueError("Unsupported schema keyword")
    if "x-maxLengthHint" in schema and (
        "maxLength" not in schema or not isinstance(schema["x-maxLengthHint"], str)
    ):
        raise ValueError("Schema x-maxLengthHint requires a string hint and maxLength")
    if "pattern" in schema:
        if not isinstance(schema["pattern"], str):
            raise ValueError("Schema pattern must be a string")
        try:
            re.compile(schema["pattern"])
        except re.error:
            raise ValueError("Invalid schema pattern") from None
    for child in schema.get("properties", {}).values():
        check_schema(child)
    if "items" in schema:
        check_schema(schema["items"])
    for child in schema.get("oneOf", []):
        check_schema(child)
    if "not" in schema:
        check_schema(schema["not"])


def field_name(key):
    """A field name safe to repeat in an error; anything unusual could be a value."""
    plain = isinstance(key, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]{0,39}", key)
    return key if plain and not looks_secret(key) else "(unprintable name)"


def listed(names, limit=12):
    names = [str(name) for name in names]
    return ", ".join(names[:limit]) + (f" and {len(names) - limit} more" if names[limit:] else "")


def drop_undeclared(value, schema, path="result"):
    """Remove fields a closed output schema does not declare, and return their paths.

    One forgotten field must not cost the caller the whole answer. The field itself
    still never leaves: outputs stay a positive list."""
    dropped = []
    if isinstance(value, dict):
        props = schema.get("properties", {})
        if schema.get("additionalProperties") is False:
            for key in [key for key in value if key not in props]:
                del value[key]
                dropped.append(f"{path}.{field_name(key)}")
        for key, item in value.items():
            if key in props:
                dropped += drop_undeclared(item, props[key], f"{path}.{key}")
    elif isinstance(value, list):
        for item in value:
            dropped += drop_undeclared(item, schema.get("items", {}), path + "[]")
    return dropped


def validate(value, schema, path="arguments"):
    """Raise naming the field and the rule it broke, never the offending value."""

    def fail(why):
        raise CapabilityError("invalid_arguments", f"Invalid {path}: {why}")

    types = {
        "object": dict,
        "array": list,
        "string": str,
        "integer": int,
        "number": (int, float),
        "boolean": bool,
        "null": type(None),
    }
    if "type" in schema:
        expected = schema["type"]
        choices = expected if isinstance(expected, list) else [expected]
        if not any(
            isinstance(value, types[t])
            and not (t in ("integer", "number") and isinstance(value, bool))
            for t in choices
        ):
            fail(f"must be {' or '.join(choices)}")
    if isinstance(value, float) and not math.isfinite(value):
        fail("must be a finite number")
    if "enum" in schema and value not in schema["enum"]:
        fail(f"must be one of {listed(schema['enum'])}")
    if "not" in schema:
        try:
            validate(value, schema["not"], path)
        except CapabilityError:
            pass
        else:
            fail("matches an excluded form")
    if "oneOf" in schema:
        matches = 0
        for choice in schema["oneOf"]:
            try:
                validate(value, choice, path)
                matches += 1
            except CapabilityError:
                pass
        if matches != 1:
            fail("must match exactly one allowed form")
    if isinstance(value, dict):
        props = schema.get("properties", {})
        if schema.get("additionalProperties") is False and (unknown := value.keys() - props):
            name = min(unknown, key=str)
            close = difflib.get_close_matches(str(name), props, n=1)
            fail(
                f"unknown field {field_name(name)}; "
                + (f"did you mean {close[0]}? " if close else "")
                + (f"Allowed: {listed(props, 30)}" if props else "No fields are allowed")
            )
        if missing := [key for key in schema.get("required", []) if key not in value]:
            fail(f"missing required {listed(missing)}")
        for key, item in value.items():
            if key in props:
                validate(item, props[key], f"{path}.{key}")
    if isinstance(value, list):
        low, high = schema.get("minItems", 0), schema.get("maxItems", math.inf)
        if not low <= len(value) <= high:
            fail(f"has {len(value)} items, allowed {low} to {high}")
        for item in value:
            validate(item, schema.get("items", {}), path + "[]")
    if isinstance(value, str):
        limit = schema.get("maxLength", math.inf)
        if len(value) > limit:
            if hint := schema.get("x-maxLengthHint"):
                raise CapabilityError(
                    "invalid_arguments",
                    f"{path} is {len(value)} characters, limit {limit}; rewrite it shorter; {hint}",
                )
            fail(f"is {len(value)} characters, limit {limit}")
        if "pattern" in schema and re.search(schema["pattern"], value) is None:
            fail(f"must match the pattern {schema['pattern']}")
        if len(value) < schema.get("minLength", 0):
            fail("must not be empty" if not value else f"needs {schema['minLength']} characters")
    if type(value) in (int, float):
        low, high = schema.get("minimum", -math.inf), schema.get("maximum", math.inf)
        if not low <= value <= high:
            fail(
                f"must be at least {low}"
                if high == math.inf
                else f"must be at most {high}"
                if low == -math.inf
                else f"must be from {low} to {high}"
            )
