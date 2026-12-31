"""New default outputs are flat; explicitly saved output contracts stay strict."""
import json

import pytest
from dynamic_graph import DynamicGraphEngine, EngineConfig, ExecutionPolicy, FakeModelClient, GoalSpec, GraphSpec, ModelBindings
from dynamic_graph.graph.schemas import SchemaError, validate_value


LEGACY = {
    "type": "array",
    "items": {
        "type": "object",
        "properties": {"description": {"type": "string"}},
        "required": ["description"],
        "additionalProperties": False,
    },
}
FLAT = {"type": "array", "items": {"type": "string"}}
LIMITS = ["The appendix was not available.", "The sample size is unknown."]


def test_new_default_only_flattens_limitations_and_remains_strict():
    goal = GoalSpec(objective="Review supplied sources")
    schema = goal.output_schema.document()
    assert schema["properties"]["limitations"] == FLAT
    assert set(schema["required"]) == {"answer", "evidence", "limitations"}
    output = {"answer": "Review", "evidence": [{"source": "document", "text": "excerpt"}],
              "limitations": LIMITS}
    validate_value(goal.output_schema, output)
    for invalid in ([{"description": LIMITS[0]}], [LIMITS[0], 42], [None]):
        with pytest.raises(SchemaError):
            validate_value(goal.output_schema, {**output, "limitations": invalid})
    with pytest.raises(SchemaError):
        validate_value(goal.output_schema, {**output, "evidence": [{"source": "document"}]})
    with pytest.raises(SchemaError):
        validate_value(goal.output_schema, {"answer": "Review", "evidence": []})


@pytest.mark.parametrize("legacy", [False, True])
async def test_saved_goal_and_graph_execute_their_exact_declared_contract(tmp_path, legacy):
    goal = GoalSpec(objective="Review supplied sources")
    schema = goal.output_schema.document()
    if legacy:
        schema["properties"]["limitations"] = LEGACY
        goal = GoalSpec(objective=goal.objective, output_schema=schema)
    goal = GoalSpec.model_validate_json(goal.model_dump_json())
    schema = goal.output_schema.document()
    fields = {
        name: {"value_schema": property_schema, "update_schema": property_schema,
               "initial": {"literal": "" if name == "answer" else []},
               "reducer": {"name": "builtin.replace", "version": "1.0.0"}}
        for name, property_schema in schema["properties"].items()
    }
    graph = GraphSpec.model_validate({
        "dsl_version": "1.0", "state_fields": fields,
        "nodes": [{
            "id": "deliver", "kind": "llm", "model_role": "worker",
            "instruction": "Return the provided report",
            "input_schema": goal.input_schema.document(), "output_schema": schema,
            "input_bindings": {}, "depends_on": [],
            "writes": [{"field": name, "output_pointer": "/" + name} for name in fields],
        }],
        "outputs": {name: {"source": "state", "field": name, "pointer": ""} for name in fields},
    })
    graph = GraphSpec.model_validate_json(graph.model_dump_json())
    before = graph.model_dump_json()
    expected = {"answer": "Review", "evidence": [],
                "limitations": [{"description": text} for text in LIMITS] if legacy else LIMITS}
    fake = FakeModelClient([expected])
    engine = DynamicGraphEngine(config=EngineConfig(runs_dir=tmp_path),
                                models=ModelBindings(FakeModelClient(), fake))
    result = await engine.run_graph(goal=goal, graph_spec=graph, policy=ExecutionPolicy())
    assert result.execution_status == "COMPLETED", result.diagnostics
    assert result.output_complete
    assert result.outputs == expected
    assert len(fake.requests) == 1
    assert fake.requests[0].output_schema == schema
    assert graph.model_dump_json() == before
    assert json.loads((tmp_path / result.run_id / "result.json").read_text())["outputs"] == expected
