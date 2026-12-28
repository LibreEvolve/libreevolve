import json

import pytest

from libreevolve.llm.response_schema import (
    MAX_COLLECTION_ITEMS,
    MAX_DEPTH,
    MAX_RESPONSE_CHARS,
    ResponseSchemaError,
    parse_response,
    validate_schema,
)


SCHEMA = {
    "type": "object",
    "properties": {
        "score": {"type": "number"},
        "feedback": {"type": "string"},
        "findings": {"type": "array", "items": {
            "type": "object", "properties": {
                "kind": {"type": "string", "enum": ["good", "bad"]},
                "ok": {"type": "boolean"},
            }, "required": ["kind", "ok"],
        }},
    },
    "required": ["score", "feedback", "findings"],
}


def test_nested_feedback_and_schema_snapshot():
    compiled = validate_schema(SCHEMA)
    data = {"score": 1.5, "feedback": "fine", "findings": [{"kind": "good", "ok": True}]}
    assert parse_response(json.dumps(data), compiled) == data


@pytest.mark.parametrize("data", [
    {"score": 1, "feedback": "x"},
    {"score": 1, "feedback": "x", "findings": [], "extra": 1},
    {"score": True, "feedback": "x", "findings": []},
    {"score": 1, "feedback": 4, "findings": []},
    {"score": 1, "feedback": "x", "findings": [{"kind": "other", "ok": True}]},
])
def test_invalid_response(data):
    with pytest.raises(ResponseSchemaError) as err:
        parse_response(json.dumps(data), validate_schema(SCHEMA))
    assert err.value.category == "schema_mismatch"


@pytest.mark.parametrize("text", [
    '{"secret": 1, "secret": 2}', 'NaN', '1e9999', '{} trailing secret',
    '{"x": Infinity}', '[' * 1000 + '0' + ']' * 1000,
])
def test_bad_json_is_classified_without_content(text):
    with pytest.raises(ResponseSchemaError) as err:
        parse_response(text, validate_schema(SCHEMA))
    assert err.value.category in {"invalid_json", "response_limit"}
    assert "secret" not in str(err.value)


def test_bounds():
    array = validate_schema({"type": "array", "items": {"type": "integer"}})
    assert len(parse_response(json.dumps([0] * MAX_COLLECTION_ITEMS), array)) == MAX_COLLECTION_ITEMS
    with pytest.raises(ResponseSchemaError) as err:
        parse_response(json.dumps([0] * (MAX_COLLECTION_ITEMS + 1)), array)
    assert err.value.category == "response_limit"
    string = validate_schema({"type": "string"})
    assert parse_response('"' + 'x' * (MAX_RESPONSE_CHARS - 2) + '"', string)
    with pytest.raises(ResponseSchemaError) as err:
        parse_response('"' + 'x' * (MAX_RESPONSE_CHARS - 1) + '"', string)
    assert err.value.category == "response_limit"


@pytest.mark.parametrize("schema", [
    {}, {"type": "object", "properties": {}, "$ref": "https://example.com/schema"},
    {"type": "array"}, {"type": "string", "minLength": 1},
    {"type": "object", "properties": {}, "required": ["missing"]},
    {"type": "string", "enum": [1]}, {"type": "integer", "enum": [True]},
    {"type": "object", "properties": {}, "additionalProperties": True},
])
def test_reject_bad_schemas(schema):
    with pytest.raises(ResponseSchemaError) as err:
        validate_schema(schema)
    assert err.value.category == "invalid_schema"


def test_cycle_and_depth():
    cycle = {"type": "array"}
    cycle["items"] = cycle
    with pytest.raises(ResponseSchemaError):
        validate_schema(cycle)
    schema = {"type": "string"}
    for _ in range(MAX_DEPTH):
        schema = {"type": "array", "items": schema}
    with pytest.raises(ResponseSchemaError):
        validate_schema(schema)


def test_schema_snapshot_and_nested_extra_field():
    schema = {"type": "object", "properties": {"x": {"type": "integer"}}, "required": ["x"]}
    compiled = validate_schema(schema)
    schema["properties"]["x"]["type"] = "string"
    assert parse_response('{"x": 3}', compiled) == {"x": 3}
    with pytest.raises(ResponseSchemaError):
        parse_response('{"x": 3, "unexpected": 4}', compiled)


def test_limits_for_schema_collections_and_nesting():
    properties = {str(i): {"type": "string"} for i in range(MAX_COLLECTION_ITEMS)}
    validate_schema({"type": "object", "properties": properties})
    properties["extra"] = {"type": "string"}
    with pytest.raises(ResponseSchemaError):
        validate_schema({"type": "object", "properties": properties})
    schema = {"type": "string"}
    for _ in range(MAX_DEPTH - 1):
        schema = {"type": "array", "items": schema}
    compiled = validate_schema(schema)
    assert parse_response('[' * (MAX_DEPTH - 1) + '"ok"' + ']' * (MAX_DEPTH - 1), compiled)


def test_numeric_types_and_nonfinite_in_extra_field():
    integer = validate_schema({"type": "integer"})
    assert parse_response('1', integer) == 1
    for text in ('true', '1.0'):
        with pytest.raises(ResponseSchemaError):
            parse_response(text, integer)
    with pytest.raises(ResponseSchemaError) as err:
        parse_response('{"unexpected": 1e9999}', validate_schema({"type": "object", "properties": {}}))
    assert err.value.category == "invalid_json"


@pytest.mark.parametrize(("allowed", "text"), [
    (0, '1e-9999'),
    (9007199254740992, '9007199254740993.0'),
    (0.1, '0.10000000000000001'),
])
def test_number_enum_rejects_values_rounded_to_an_allowed_value(allowed, text):
    schema = validate_schema({"type": "array", "items": {"type": "number", "enum": [allowed]}})
    with pytest.raises(ResponseSchemaError) as err:
        parse_response('[' + text + ']', schema)
    assert err.value.category == "schema_mismatch"


def test_number_enum_accepts_equivalent_decimal_and_returns_builtin_floats():
    schema = validate_schema({"type": "object", "properties": {
        "x": {"type": "number", "enum": [0.1]},
        "y": {"type": "number", "enum": [2]},
    }})
    result = parse_response('{"x": 0.10, "y": 2e0}', schema)
    assert result == {"x": 0.1, "y": 2.0}
    assert type(result["x"]) is float
    assert type(result["y"]) is float


@pytest.mark.parametrize(("allowed", "token"), [
    (9007199254740993, '9007199254740993.0'),
    (100000000000000000001, '100000000000000000001.0'),
])
def test_number_enum_rejects_conversion_that_changes_validated_value(allowed, token):
    schema = validate_schema({"type": "array", "items": {"type": "number", "enum": [allowed]}})
    assert parse_response('[' + str(allowed) + ']', schema) == [allowed]
    with pytest.raises(ResponseSchemaError) as err:
        parse_response('[' + token + ']', schema)
    assert err.value.category == "schema_mismatch"


def test_number_enum_compares_integer_and_decimal_tokens_consistently():
    schema = validate_schema({"type": "number", "enum": [1.0000000000000001e18]})
    assert parse_response('1000000000000000100', schema) == 1000000000000000100
    assert parse_response('1000000000000000100.0', schema) == 1.0000000000000001e18
    with pytest.raises(ResponseSchemaError) as err:
        parse_response('1000000000000000128', schema)
    assert err.value.category == "schema_mismatch"


def test_number_enum_rejects_duplicate_serialized_numeric_values():
    with pytest.raises(ResponseSchemaError) as err:
        validate_schema({"type": "number", "enum": [1.0000000000000001e18, 1000000000000000100]})
    assert err.value.category == "invalid_schema"
