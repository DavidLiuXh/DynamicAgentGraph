"""Test deterministic recovery of omitted optional fields from registered tool output."""

import json
from copy import deepcopy
from pathlib import Path

import pytest
from test_parallel_search_results import search_pipeline


@pytest.mark.parametrize("changed", [None, "reader", "required", "constraint"])
async def test_registered_whole_output_restores_only_missing_optional_fields(tmp_path, changed):
    from dataclasses import replace

    engine, goal, policy, worker, expected, _, releases, _ = search_pipeline(tmp_path)
    planner = engine.models.planner
    original = deepcopy(next(planner.responses))
    first = original["graph"]["nodes"][0]
    # Add a registered optional field to the first tool version, not to any values.
    existing = engine._registry._entries["tavily.search@1.0.0"]
    output = deepcopy(first["output_schema"])
    output["properties"]["receipt"] = {"type": "string"}
    engine.register_tool(replace(existing, version="9.0.0", output_schema=output))
    policy.allowed_tools.append("tavily.search@9.0.0")
    first["capability"]["version"] = "9.0.0"
    first["output_schema"] = output
    first["writes"][0]["output_pointer"] = ""
    name = first["writes"][0]["field"]
    state = original["graph"]["state_fields"][name]
    state["value_schema"] = state["update_schema"] = output
    state["initial"] = {"literal": {"query": "", "results": []}}
    reader = original["graph"]["nodes"][-1]
    reader["input_bindings"][name]["pointer"] = "/results"
    candidate = deepcopy(original)
    candidate_state = candidate["graph"]["state_fields"][name]
    for key in ("value_schema", "update_schema"):
        candidate_state[key] = deepcopy(candidate_state[key])
        candidate_state[key]["properties"].pop("receipt")
        if changed == "required":
            candidate_state[key]["required"].remove("query")
        elif changed == "constraint":
            candidate_state[key]["properties"]["query"]["maxLength"] = 50
    if changed == "reader":
        node = candidate["graph"]["nodes"][-1]
        node["input_bindings"][name]["pointer"] = ""
        node["input_schema"]["properties"][name] = candidate_state["value_schema"]
    planner.responses = iter([candidate, original])
    policy.max_planning_rounds = 2
    for release in releases.values():
        release.set()
    result = await engine.run(goal=goal, policy=policy)
    assert result.execution_status == "COMPLETED", result.diagnostics
    assert result.outputs == {"groups": expected}
    assert len(planner.requests) == (1 if changed is None else 2)
    record = Path(result.recording["path"]) / "planning" / "validation-01.json"
    report = json.loads(record.read_text())
    assert report["valid"] is (changed is None)
