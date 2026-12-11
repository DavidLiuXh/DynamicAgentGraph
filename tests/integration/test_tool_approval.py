import asyncio
import json
from pathlib import Path

import pytest

from dynamic_graph import (
    DynamicGraphEngine,
    EngineConfig,
    ExecutionPolicy,
    FakeModelClient,
    GraphSpec,
    ModelBindings,
    ToolDefinition,
    ToolDispatch,
)
from dynamic_graph.execution.errors import RunFailure


@pytest.mark.parametrize("preplanned", [True, False])
async def test_approval_pauses_before_dispatch_and_preserves_parallel_commit(
    setup_run, reference, preplanned,
):
    calls = []
    checked = []
    links = []
    approval_requested = asyncio.Event()

    async def search(data, context):
        calls.append((context.node_id, context.attempt, data["query"], context.bound_dispatch))
        if not context.bound_dispatch:
            await asyncio.wait_for(approval_requested.wait(), 2)
        return {"findings": [{"id": context.node_id, "text": data["query"]}]}

    def gate(**call):
        checked.append(call)
        if len(checked) == 1:
            return None
        approval_requested.set()
        return {"node": call["node_id"], "attempt": call["attempt"]}

    engine, goal, policy, model = setup_run(handler=search)
    arguments = dict(goal=goal, policy=policy, on_run_started=links.append, tool_approval=gate)
    if preplanned:
        paused = await engine.run_graph(graph_spec=GraphSpec.model_validate(reference), **arguments)
        assert not model.requests
    else:
        paused = await engine.run(**arguments)
        assert [request.role for request in model.requests] == ["planner"]

    first_call, pending_call = checked
    assert paused.execution_status == "AWAITING_APPROVAL", paused.diagnostics
    assert paused.approval_requests == [{"node": pending_call["node_id"], "attempt": 1}]
    assert not paused.output_complete
    assert paused.usage["tool_calls"] == 1
    assert calls == [(first_call["node_id"], 1, first_call["inputs"]["query"], False)]
    assert links == [paused.run_id]
    manifest = json.loads((Path(paused.recording["path"]) / "manifest.json").read_bytes())
    assert manifest["terminal"] is False

    with pytest.raises(RunFailure) as no_gate:
        await engine.resume(run_id=paused.run_id, policy=policy)
    assert no_gate.value.code == "APPROVAL_GATE_REQUIRED"

    reopened, _, _, _ = setup_run([{"report": "summary"}], handler=search)
    still_pending = await reopened.resume(
        run_id=paused.run_id, policy=policy, tool_approval=gate,
    )
    assert still_pending.execution_status == "AWAITING_APPROVAL"
    assert checked[-1] == pending_call
    assert len(calls) == 1

    def approve(**call):
        assert call == pending_call
        return ToolDispatch(inputs={"query": "approved canonical input"})

    completed = await reopened.resume(
        run_id=paused.run_id, policy=policy, tool_approval=approve,
    )
    assert completed.execution_status == "COMPLETED", completed.diagnostics
    assert completed.run_id == paused.run_id
    assert completed.usage["tool_calls"] == 2
    assert calls[-1] == (pending_call["node_id"], 1, "approved canonical input", True)
    assert len(calls) == 2
    assert {item["text"] for item in completed.outputs["findings"]} == {
        first_call["inputs"]["query"], "approved canonical input",
    }


async def test_approval_gate_requires_checkpoint_before_tool_calls(setup_run):
    engine, goal, policy, fake = setup_run()
    result = await engine.run(goal=goal, policy=policy, tool_approval=lambda **_: None)
    assert result.execution_status == "FAILED"
    assert result.diagnostics[0].code == "APPROVAL_CHECKPOINT_REQUIRED"
    assert not fake.requests
    assert result.usage["tool_calls"] == 0


async def test_interrupted_approved_side_effect_requires_manual_reconciliation(tmp_path, reference, setup_run):
    spec = GraphSpec.model_validate(reference)
    model = FakeModelClient([])
    engine = DynamicGraphEngine(config=EngineConfig(runs_dir=tmp_path), models=ModelBindings(model, model))
    calls = []
    entered = asyncio.Event()

    async def write(_, context):
        calls.append(context.node_id)
        entered.set()
        await asyncio.Future()

    for node in spec.nodes[:2]:
        engine.register_tool(
            ToolDefinition(
                node.capability.name, node.capability.version, "Synthetic write",
                node.input_schema.document(), node.output_schema.document(), write, read_only=False,
            )
        )
    keys = [node.capability.key for node in spec.nodes[:2]]
    policy = ExecutionPolicy(allowed_tools=keys, allowed_side_effect_tools=keys)
    _, goal, _, _ = setup_run([])

    def request(**call):
        return {"node": call["node_id"], "attempt": call["attempt"]}

    paused = await engine.run_graph(
        goal=goal, graph_spec=spec, policy=policy, on_run_started=lambda _: None, tool_approval=request,
    )
    assert paused.execution_status == "AWAITING_APPROVAL", paused.diagnostics
    assert calls == []
    approved = paused.approval_requests[0]

    def approve(**call):
        return None if request(**call) == approved else request(**call)

    active = asyncio.create_task(engine.resume(run_id=paused.run_id, policy=policy, tool_approval=approve))
    try:
        await asyncio.wait_for(entered.wait(), 2)
    finally:
        active.cancel()
        await asyncio.gather(active, return_exceptions=True)

    with pytest.raises(RunFailure) as interrupted:
        await engine.resume(run_id=paused.run_id, policy=policy, tool_approval=approve)
    assert interrupted.value.code == "RESUME_SIDE_EFFECT_UNCERTAIN"
    assert calls == [approved["node"]]
