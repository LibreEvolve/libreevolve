"""Bounded, SDK-free schema validation and strict JSON response parsing.

Supported schema keywords are ``type``, ``properties``, ``required``,
``additionalProperties`` (only false), ``items`` and scalar ``enum``.
Objects are always closed; omitted properties are optional unless required.
All limits apply independently of any provider. Errors never include input.
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Literal

MAX_DEPTH = 8  # schema/value nodes, including the root
MAX_COLLECTION_ITEMS = 128
MAX_SCHEMA_NODES = 256
MAX_SCHEMA_TEXT = 32000
MAX_RESPONSE_CHARS = 32000

ErrorCategory = Literal["invalid_schema", "invalid_json", "response_limit", "schema_mismatch"]


class ResponseSchemaError(ValueError):
    """A classified error whose message does not contain input data."""

    def __init__(self, category: ErrorCategory) -> None:
        self.category = category
        super().__init__(category)


@dataclass(frozen=True)
class ResponseSchema:
    """Immutable validated schema; construct via :func:`validate_schema`."""

    kind: str
    properties: tuple[tuple[str, ResponseSchema], ...] = ()
    required: frozenset[str] = frozenset()
    items: ResponseSchema | None = None
    enum: tuple[object, ...] | None = None


def _matches(value: object, kind: str) -> bool:
    if kind == "null":
        return value is None
    if kind == "boolean":
        return type(value) is bool
    if kind == "integer":
        return type(value) is int
    if kind == "number":
        return type(value) is int or (type(value) in (float, _ParsedFloat) and math.isfinite(value))
    if kind == "string":
        return type(value) is str
    if kind == "object":
        return type(value) is dict
    if kind == "array":
        return type(value) is list
    return False


def validate_schema(schema: object) -> ResponseSchema:
    """Validate and snapshot a bounded schema, raising ``invalid_schema`` on failure."""
    nodes = 0
    text_size = 0
    active: set[int] = set()

    def visit(raw: object, depth: int) -> ResponseSchema:
        nonlocal nodes, text_size
        nodes += 1
        if nodes > MAX_SCHEMA_NODES or depth > MAX_DEPTH or type(raw) is not dict:
            raise ResponseSchemaError("invalid_schema")
        if id(raw) in active or len(raw) > 4:
            raise ResponseSchemaError("invalid_schema")
        active.add(id(raw))
        try:
            kind = raw.get("type")
            if type(kind) is not str or kind not in {"object", "array", "string", "number", "integer", "boolean", "null"}:
                raise ResponseSchemaError("invalid_schema")
            allowed = {"type"}
            if kind == "object":
                allowed |= {"properties", "required", "additionalProperties"}
            elif kind == "array":
                allowed.add("items")
            else:
                allowed.add("enum")
            if any(type(k) is not str or k not in allowed for k in raw):
                raise ResponseSchemaError("invalid_schema")
            if kind == "object":
                props = raw.get("properties")
                req = raw.get("required", [])
                if (type(props) is not dict or len(props) > MAX_COLLECTION_ITEMS
                        or type(req) is not list or len(req) > MAX_COLLECTION_ITEMS
                        or raw.get("additionalProperties", False) is not False):
                    raise ResponseSchemaError("invalid_schema")
                for key in props:
                    if type(key) is not str:
                        raise ResponseSchemaError("invalid_schema")
                    text_size += len(key)
                    if text_size > MAX_SCHEMA_TEXT:
                        raise ResponseSchemaError("invalid_schema")
                if any(type(key) is not str or key not in props for key in req) or len(set(req)) != len(req):
                    raise ResponseSchemaError("invalid_schema")
                return ResponseSchema(kind, tuple((k, visit(v, depth + 1)) for k, v in props.items()), frozenset(req))
            if kind == "array":
                if "items" not in raw:
                    raise ResponseSchemaError("invalid_schema")
                return ResponseSchema(kind, items=visit(raw["items"], depth + 1))
            enum = raw.get("enum")
            if "enum" in raw:
                if type(enum) is not list or not enum or len(enum) > MAX_COLLECTION_ITEMS:
                    raise ResponseSchemaError("invalid_schema")
                for value in enum:
                    if not _matches(value, kind):
                        raise ResponseSchemaError("invalid_schema")
                    if type(value) is str:
                        text_size += len(value)
                    elif type(value) is int and value.bit_length() > 1024:
                        raise ResponseSchemaError("invalid_schema")
                    if text_size > MAX_SCHEMA_TEXT:
                        raise ResponseSchemaError("invalid_schema")
                enum_keys = [Decimal(str(value)) for value in enum] if kind == "number" else enum
                if len(set(enum_keys)) != len(enum):
                    raise ResponseSchemaError("invalid_schema")
                return ResponseSchema(kind, enum=tuple(enum))
            return ResponseSchema(kind)
        finally:
            active.remove(id(raw))

    return visit(schema, 1)


def _preflight(text: str) -> None:
    depth = 0
    quoted = False
    escaped = False
    for char in text:
        if quoted:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                quoted = False
        elif char == '"':
            quoted = True
        elif char in "[{":
            depth += 1
            if depth > MAX_DEPTH:
                raise ResponseSchemaError("response_limit")
        elif char in "]}":
            depth -= 1


def _pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    if len(pairs) > MAX_COLLECTION_ITEMS:
        raise ResponseSchemaError("response_limit")
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ResponseSchemaError("invalid_json")
        result[key] = value
    return result


def _nonfinite(_: str) -> object:
    raise ResponseSchemaError("invalid_json")


class _ParsedFloat(float):
    """Keep the JSON decimal for enum checks until validation is complete."""

    def __new__(cls, token: str) -> _ParsedFloat:
        value = super().__new__(cls, token)
        if not math.isfinite(value):
            raise ResponseSchemaError("invalid_json")
        try:
            value.decimal = Decimal(token)
        except InvalidOperation:
            raise ResponseSchemaError("invalid_json") from None
        return value


def parse_response(text: object, schema: ResponseSchema) -> object:
    """Parse exactly one JSON value and enforce a validated schema.

    Raises :class:`ResponseSchemaError` with a content-free category. No
    provider request or retry is performed. JSON whitespace is permitted.
    Number enums compare exact JSON decimals against integer schema values or
    the shortest round-trippable decimal representation of float schema values.
    Parsed decimal numbers are returned as floats after validation. For number
    enums, conversion must preserve the value in the float's JSON representation.
    """
    if type(text) is not str:
        raise ResponseSchemaError("invalid_json")
    if len(text) > MAX_RESPONSE_CHARS:
        raise ResponseSchemaError("response_limit")
    _preflight(text)
    try:
        value = json.loads(text, object_pairs_hook=_pairs, parse_constant=_nonfinite, parse_float=_ParsedFloat)
    except ResponseSchemaError:
        raise
    except (ValueError, RecursionError):
        raise ResponseSchemaError("invalid_json") from None

    def check(item: object, node: ResponseSchema, depth: int) -> None:
        if depth > MAX_DEPTH:
            raise ResponseSchemaError("response_limit")
        if type(item) is float and not math.isfinite(item):
            raise ResponseSchemaError("invalid_json")
        if type(item) in (dict, list) and len(item) > MAX_COLLECTION_ITEMS:
            raise ResponseSchemaError("response_limit")
        if not _matches(item, node.kind):
            raise ResponseSchemaError("schema_mismatch")
        if node.enum is not None:
            if node.kind == "number":
                # Float schema values use their shortest round-trippable decimal,
                # as when they are serialized to JSON.
                number = item.decimal if type(item) is _ParsedFloat else Decimal(item)
                matches = any(number == Decimal(str(option)) for option in node.enum)
                if matches and type(item) is _ParsedFloat:
                    matches = Decimal(str(float(item))) == number
            else:
                matches = item in node.enum
            if not matches:
                raise ResponseSchemaError("schema_mismatch")
        if node.kind == "object":
            properties = dict(node.properties)
            if not node.required.issubset(item) or any(k not in properties for k in item):
                raise ResponseSchemaError("schema_mismatch")
            for key, child in item.items():
                check(child, properties[key], depth + 1)
        elif node.kind == "array":
            assert node.items is not None
            for child in item:
                check(child, node.items, depth + 1)

    check(value, schema, 1)

    def plain(item: object) -> object:
        if type(item) is _ParsedFloat:
            return float(item)
        if type(item) is list:
            return [plain(child) for child in item]
        if type(item) is dict:
            return {key: plain(child) for key, child in item.items()}
        return item

    return plain(value)
