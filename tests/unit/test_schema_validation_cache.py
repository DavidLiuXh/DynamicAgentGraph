"""Only proven schema shapes can be reused; values are always validated."""
import asyncio

import pytest
from jsonschema import Draft202012Validator
from pydantic import ValidationError

from dynamic_graph.graph import schemas as s


@pytest.fixture
def spy(monkeypatch):
    calls = []
    original = Draft202012Validator.check_schema
    def check(document):
        calls.append(document)
        return original(document)
    monkeypatch.setattr(Draft202012Validator, "check_schema", check)
    return calls


def test_identical_success_shared_inside_scope_and_not_outside(spy):
    a = {"type": "string", "maxLength": 12}
    b = {"maxLength": 12, "type": "string"}
    with s.schema_validation_scope():
        assert s.validate_schema(a) is a
        with s.schema_validation_scope():
            assert s.validate_schema(b) is b
        assert s.expand(a) == a
        assert len(spy) == 1
    s.validate_schema(a)
    assert len(spy) == 2
    with s.schema_validation_scope():
        s.validate_schema(a)
    assert len(spy) == 3


def test_changed_schema_and_depth_never_use_stale_proof(spy):
    schema = {"type": "array", "items": {"type": "string"}}
    with s.schema_validation_scope():
        s.validate_schema(schema, 8)
        with pytest.raises(s.SchemaError, match="depth limit"):
            s.validate_schema(schema, 0)
        assert len(spy) == 2
        schema["items"]["type"] = "integer"
        s.validate_schema(schema, 8)
        assert len(spy) == 3
        schema["items"]["type"] = "object"
        with pytest.raises(s.SchemaError):
            s.validate_schema(schema, 8)


def test_failure_never_cached_and_strict_parsing_runs_on_hit(spy):
    with s.schema_validation_scope():
        illegal = {"type": "object", "additionalProperties": True}
        for _ in range(2):
            with pytest.raises(s.SchemaError, match="Objects require"):
                s.validate_schema(illegal)
        assert len(spy) == 2
        obj = {"type": "object", "properties": {"x": {"type": "integer"}},
               "required": ["x"], "additionalProperties": False}
        s.validate_schema(obj)
        # Tuple and list serialize to the same JSON, but strict DSL accepts only a list.
        obj["required"] = ("x",)
        with pytest.raises(ValidationError):
            s.validate_schema(obj)
        assert len(spy) == 3


def test_distinct_enum_types_refs_and_mutated_expanded_values(spy):
    with s.schema_validation_scope():
        s.validate_schema({"type": ["integer", "null"], "enum": [1]})
        with pytest.raises(s.SchemaError):
            s.validate_schema({"type": ["integer", "null"], "enum": [True]})
        a = {"$ref": "#/$defs/x", "$defs": {"x": {"type": "string"}}}
        b = {"$ref": "#/$defs/x", "$defs": {"x": {"type": "integer"}}}
        assert s.expand(a) == {"type": "string"}
        assert s.expand(b) == {"type": "integer"}
        expanded = s.expand(a)
        expanded["type"] = "integer"
        assert s.expand(a) == {"type": "string"}


def test_value_validation_still_rejects_bad_data(spy):
    schema = {"type": "integer", "minimum": 2}
    with s.schema_validation_scope():
        s.validate_schema(schema)
        s.validate_schema(schema)
        for value in (1, "2", True):
            with pytest.raises(s.SchemaError, match="Value violates"):
                s.validate_value(schema, value)
        s.validate_value(schema, 2)
        assert len(spy) == 1


def test_cache_capacity_is_bounded_and_does_not_change_result(spy, monkeypatch):
    monkeypatch.setattr(s, "_SCHEMA_CACHE_ENTRIES", 1)
    monkeypatch.setattr(s, "_SCHEMA_CACHE_BYTES", 24)
    a, b = {"type": "string"}, {"type": "integer"}
    with s.schema_validation_scope():
        s.validate_schema(a)
        s.validate_schema(b)
        s.validate_schema(b)
        s.validate_schema(a)
        assert len(spy) == 3
        assert len(s._SCHEMA_VALIDATIONS.get()["keys"]) == 1
        assert s._SCHEMA_VALIDATIONS.get()["bytes"] <= 24


@pytest.mark.asyncio
async def test_independent_async_operations_and_cancelled_scope(spy):
    gate = asyncio.Event()
    schema = {"type": "string"}
    async def work():
        with s.schema_validation_scope():
            s.validate_schema(schema)
            gate.set()
            await asyncio.sleep(10)
    task = asyncio.create_task(work())
    await gate.wait()
    with s.schema_validation_scope():
        s.validate_schema(schema)
        s.validate_schema(schema)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert len(spy) == 2
    assert s._SCHEMA_VALIDATIONS.get() is None


@pytest.mark.asyncio
async def test_outliving_child_cannot_keep_parent_cache(spy):
    ready = asyncio.Event()
    schema = {"type": "string"}
    async def child():
        await ready.wait()
        # It inherited the parent's ContextVar, but the operation has ended.
        cache = s._SCHEMA_VALIDATIONS.get()
        assert not cache["active"] and not cache["keys"]
        s.validate_schema(schema)
        with s.schema_validation_scope():
            s.validate_schema(schema)
            s.validate_schema(schema)
    with s.schema_validation_scope():
        s.validate_schema(schema)
        task = asyncio.create_task(child())
    ready.set()
    await task
    assert len(spy) == 3
