"""End-to-end scheduler parity, safety gates, approval, recovery and timing."""

import asyncio
import json
import time
from dataclasses import replace
from pathlib import Path

import pytest

from dynamic_graph import (
    CancellationToken,
    DynamicGraphEngine,
    EngineConfig,
    ExecutionPolicy,
    FakeModelClient,
    GoalSpec,
    GraphSpec,
    ModelBindings,
    ModelResponse,
    ToolDefinition,
    ToolDispatch,
)
from dynamic_graph.execution.errors import ToolCallError

TEXT = {"type": "string"}
RESULT = {
    "type": "object",
    "properties": {"value": TEXT},
    "required": ["value"],
    "additionalProperties": False,
}
JOIN = {
    "type": "object",
    "properties": {"fast": TEXT, "slow": TEXT},
    "required": ["fast", "slow"],
    "additionalProperties": False,
}


def fixture():
    names = ["fast_root", "slow_root", "fast_child", "slow_child", "final"]
    fields = {
        f"{name}_value": {
            "value_schema": TEXT,
            "update_schema": TEXT,
            "initial": {"literal": ""},
            "reducer": {"name": "builtin.replace", "version": "1.0.0", "config": {}},
        }
        for name in names
    }
    nodes = []
    for name in names:
        final = name == "final"
        deps = {
            "fast_root": [],
            "slow_root": [],
            "fast_child": ["fast_root"],
            "slow_child": ["slow_root"],
            "final": ["fast_child", "slow_child"],
        }[name]
        if final:
            bindings = {
                key: {"source": "state", "field": f"{key}_child_value", "pointer": ""}
                for key in ("fast", "slow")
            }
        elif deps:
            bindings = {"value": {"source": "state", "field": f"{deps[0]}_value", "pointer": ""}}
        else:
            bindings = {"value": {"literal": name}}
        node = {
            "id": name,
            "kind": "llm" if final else "tool",
            "depends_on": deps,
            "input_schema": JOIN if final else RESULT,
            "input_bindings": bindings,
            "output_schema": RESULT,
            "writes": [{"field": f"{name}_value", "output_pointer": "/value"}],
        }
        if final:
            node.update(instruction="Join all evidence", model_role="worker")
        else:
            node["capability"] = {"name": f"demo.{name}", "version": "1.0.0"}
        nodes.append(node)
    spec = GraphSpec.model_validate(
        {
            "dsl_version": "1.0",
            "state_fields": fields,
            "nodes": nodes,
            "outputs": {"value": {"source": "state", "field": "final_value", "pointer": ""}},
        }
    )
    goal = GoalSpec(objective="Gather both synthetic branches", inputs={}, output_schema=RESULT)
    policy = ExecutionPolicy(
        allowed_tools=[f"demo.{name}@1.0.0" for name in names[:-1]],
        max_parallelism=4,
    )
    return spec, goal, policy


class JoinModel:
    def __init__(self):
        self.requests = []

    async def generate(self, request):
        self.requests.append(request)
        assert request.role == "worker"
        return ModelResponse(
            {"value": request.input_data["fast"] + "|" + request.input_data["slow"]},
            {"input_tokens": 23, "output_tokens": 9},
        )


def engine_for(tmp_path, handler, *, ready=True, change_tool=None, parallel=8):
    spec, goal, policy = fixture()
    model = JoinModel()
    engine = DynamicGraphEngine(
        config=EngineConfig(
            runs_dir=tmp_path,
            dependency_ready_scheduling=ready,
            max_parallelism=parallel,
        ),
        models=ModelBindings(FakeModelClient(), model),
    )
    for node in spec.nodes[:-1]:
        tool = ToolDefinition(
            node.capability.name,
            node.capability.version,
            "Synthetic independent input",
            RESULT,
            RESULT,
            handler,
        )
        if change_tool:
            tool = change_tool(tool)
        engine.register_tool(tool)
    return engine, spec, goal, policy, model


def read_mode(result):
    return json.loads((Path(result.recording["path"]) / "scheduling.json").read_text())


@pytest.mark.parametrize("ready", [False, True])
async def test_end_to_end_equivalent_inputs_and_early_start(tmp_path, ready):
    times = {}

    async def work(data, ctx):
        times[ctx.node_id, "start"] = time.monotonic()
        if ctx.node_id == "fast_child":
            checkpoint = json.loads((tmp_path / ctx.run_id / "checkpoint.json").read_text())
            assert "fast_root" in checkpoint["state"]["__committed_nodes"]
            if ready:
                assert "slow_root" not in checkpoint["state"]["__committed_nodes"]
        try:
            await asyncio.sleep(
                {"fast_root": 0.03, "slow_root": 0.22, "fast_child": 0.22, "slow_child": 0.03}[
                    ctx.node_id
                ]
            )
            return {"value": data["value"] + "-checked"}
        finally:
            times[ctx.node_id, "end"] = time.monotonic()

    engine, spec, goal, policy, model = engine_for(tmp_path, work, ready=ready)
    result = await engine.run_graph(
        goal=goal, graph_spec=spec, policy=policy, on_run_started=lambda _: None
    )
    assert result.execution_status == "COMPLETED", result.diagnostics
    assert result.output_complete
    assert result.outputs == {"value": "fast_root-checked-checked|slow_root-checked-checked"}
    assert model.requests[0].input_data == {
        "fast": "fast_root-checked-checked",
        "slow": "slow_root-checked-checked",
    }
    assert result.usage["tool_calls"] == 4 and result.usage["model_calls"] == 1
    checkpoint = json.loads((Path(result.recording["path"]) / "checkpoint.json").read_text())
    assert set(checkpoint["state"]["__committed_nodes"]) == {n.id for n in spec.nodes}
    assert all(r["commit_state"] == "committed" and r["attempts"] == 1 for r in result.node_records)
    assert read_mode(result)["mode"] == ("dependency_ready" if ready else "superstep")
    if ready:
        assert times["fast_child", "start"] < times["slow_root", "end"]
    else:
        assert times["fast_child", "start"] >= times["slow_root", "end"]


async def test_approval_during_overlapping_branch_drains_and_resumes_once(tmp_path):
    requested = asyncio.Event()
    calls = []
    checks = []

    async def work(data, ctx):
        calls.append((ctx.node_id, ctx.attempt, ctx.bound_dispatch))
        if ctx.node_id == "slow_root":
            await asyncio.wait_for(requested.wait(), 2)
        return {"value": data["value"] + "-checked"}

    def gate(**call):
        checks.append(call)
        if call["node_id"] == "fast_child":
            requested.set()
            return {"node": call["node_id"], "attempt": call["attempt"]}
        return None

    engine, spec, goal, policy, model = engine_for(tmp_path, work)
    paused = await engine.run_graph(
        goal=goal,
        graph_spec=spec,
        policy=policy,
        on_run_started=lambda _: None,
        tool_approval=gate,
    )
    assert read_mode(paused)["mode"] == "dependency_ready"
    assert paused.execution_status == "AWAITING_APPROVAL", paused.diagnostics
    assert paused.approval_requests == [{"node": "fast_child", "attempt": 1}]
    assert {name for name, _, _ in calls} == {"fast_root", "slow_root"}
    assert not paused.outputs and not model.requests
    checkpoint = json.loads((Path(paused.recording["path"]) / "checkpoint.json").read_text())
    assert set(checkpoint["state"]["__committed_nodes"]) == {"fast_root", "slow_root"}
    assert not checkpoint["side_effects"]
    approved = next(c for c in checks if c["node_id"] == "fast_child")

    def allow(**call):
        if call["node_id"] == "fast_child":
            assert call == approved
            return ToolDispatch(inputs=call["inputs"])
        return None

    completed = await engine.resume(run_id=paused.run_id, policy=policy, tool_approval=allow)
    assert completed.execution_status == "COMPLETED", completed.diagnostics
    assert completed.run_id == paused.run_id
    assert len(calls) == 4 and ("fast_child", 1, True) in calls
    assert completed.outputs == {"value": "fast_root-checked-checked|slow_root-checked-checked"}


@pytest.mark.parametrize("resume_ready", [False, True])
async def test_cancellation_cleans_inflight_and_resumes_committed_dependency(
    tmp_path, resume_ready
):
    calls = []
    entered = asyncio.Event()
    active = set()
    resumed = False

    async def work(data, ctx):
        calls.append((ctx.node_id, ctx.attempt))
        active.add(ctx.node_id)
        try:
            if not resumed and ctx.node_id in {"fast_child", "slow_root"}:
                if ctx.node_id == "fast_child":
                    entered.set()
                await asyncio.Future()
            return {"value": data["value"] + "-checked"}
        finally:
            active.remove(ctx.node_id)

    engine, spec, goal, policy, model = engine_for(tmp_path, work)
    token = CancellationToken()
    run = asyncio.create_task(
        engine.run_graph(
            goal=goal,
            graph_spec=spec,
            policy=policy,
            on_run_started=lambda _: None,
            cancellation_token=token,
        )
    )
    try:
        await asyncio.wait_for(entered.wait(), 2)
    finally:
        token.cancel()
    cancelled = await run
    assert cancelled.execution_status == "CANCELLED"
    assert not active and not model.requests and not cancelled.outputs
    checkpoint = json.loads((Path(cancelled.recording["path"]) / "checkpoint.json").read_text())
    assert set(checkpoint["state"]["__committed_nodes"]) == {"fast_root"}
    resumed = True
    reopened, _, _, _, _ = engine_for(tmp_path, work, ready=resume_ready)
    completed = await reopened.resume(run_id=cancelled.run_id, policy=policy)
    assert completed.execution_status == "COMPLETED", completed.diagnostics
    assert calls.count(("fast_root", 1)) == 1
    assert ("fast_child", 2) in calls and ("slow_root", 2) in calls
    assert not active


async def test_failure_never_publishes_partial_delivery(tmp_path):
    entered = asyncio.Event()
    active = set()

    async def work(data, ctx):
        active.add(ctx.node_id)
        try:
            if ctx.node_id == "fast_child":
                entered.set()
                await asyncio.Future()
            if ctx.node_id == "slow_root":
                await asyncio.wait_for(entered.wait(), 2)
                raise ToolCallError(retryable=False)
            return {"value": data["value"] + "-checked"}
        finally:
            active.remove(ctx.node_id)

    engine, spec, goal, policy, model = engine_for(tmp_path, work)
    result = await engine.run_graph(goal=goal, graph_spec=spec, policy=policy)
    assert result.execution_status == "FAILED"
    assert not result.outputs and not result.output_complete
    assert not model.requests and not active
    assert any(d.code == "TOOL_FAILED" for d in result.diagnostics)


@pytest.mark.parametrize(
    "reason",
    [
        "disabled",
        "serial_budget",
        "state_size_not_monotone",
        "capability_not_independent",
        "call_budget_not_proven",
        "partial_output_possible",
    ],
)
async def test_ineligible_graph_keeps_supersteps(tmp_path, reason):
    async def work(data, ctx):
        return {"value": data["value"] + "-checked"}

    def change(tool):
        return replace(tool, idempotent=False) if reason == "capability_not_independent" else tool

    engine, spec, goal, policy, _ = engine_for(
        tmp_path,
        work,
        ready=reason != "disabled",
        change_tool=change,
    )
    if reason == "serial_budget":
        policy.max_parallelism = 1
    elif reason == "state_size_not_monotone":
        spec.state_fields["fast_root_value"].initial.literal = "larger than minimum"
    elif reason == "call_budget_not_proven":
        policy.max_tool_calls = 4
    elif reason == "partial_output_possible":
        spec.outputs["value"].field = "fast_root_value"
    result = await engine.run_graph(goal=goal, graph_spec=spec, policy=policy)
    assert result.execution_status == "COMPLETED", result.diagnostics
    assert read_mode(result) == {"mode": "superstep", "reason": reason}


async def test_retry_and_concurrency_budget_remain_enforced(tmp_path):
    attempts = []
    active = peak = 0

    async def work(data, ctx):
        nonlocal active, peak
        attempts.append((ctx.node_id, ctx.attempt))
        active += 1
        peak = max(active, peak)
        try:
            await asyncio.sleep(0.03)
            if ctx.node_id == "fast_child" and ctx.attempt == 1:
                raise ToolCallError(retryable=True)
            return {"value": data["value"] + "-checked"}
        finally:
            active -= 1

    engine, spec, goal, policy, model = engine_for(tmp_path, work, parallel=2)
    result = await engine.run_graph(goal=goal, graph_spec=spec, policy=policy)
    assert result.execution_status == "COMPLETED", result.diagnostics
    assert read_mode(result)["mode"] == "dependency_ready"
    assert result.usage["tool_calls"] == 5
    assert attempts.count(("fast_child", 1)) == attempts.count(("fast_child", 2)) == 1
    assert peak == 2 and active == 0
    assert model.requests[0].input_data == {
        "fast": "fast_root-checked-checked",
        "slow": "slow_root-checked-checked",
    }


async def test_deadline_cancels_running_and_pending_work(tmp_path):
    started, active = [], set()

    async def work(data, ctx):
        started.append(ctx.node_id)
        active.add(ctx.node_id)
        try:
            if ctx.node_id == "fast_root":
                return {"value": data["value"]}
            await asyncio.Future()
        finally:
            active.remove(ctx.node_id)

    engine, spec, goal, policy, model = engine_for(tmp_path, work, parallel=2)
    policy.run_timeout_seconds = 1
    policy.node_timeout_seconds = 0.15
    result = await engine.run_graph(goal=goal, graph_spec=spec, policy=policy)
    assert read_mode(result)["mode"] == "dependency_ready"
    assert result.execution_status == "FAILED"
    assert any(d.code == "DEADLINE_EXCEEDED" for d in result.diagnostics)
    assert not active and not model.requests and not result.outputs
    assert "fast_child" in started and "slow_child" not in started


async def test_state_size_limit_prevents_descendant_and_delivery(tmp_path):
    started = []

    async def work(data, ctx):
        started.append(ctx.node_id)
        return {"value": "x" * 1500}

    engine, spec, goal, policy, model = engine_for(tmp_path, work)
    policy.max_state_bytes = 1000
    result = await engine.run_graph(goal=goal, graph_spec=spec, policy=policy)
    assert read_mode(result)["mode"] == "dependency_ready"
    assert result.execution_status == "FAILED"
    assert any(d.code == "STATE_TOO_LARGE" for d in result.diagnostics)
    assert not result.outputs and not model.requests
    assert set(started).issubset({"fast_root", "slow_root"})


async def test_side_effecting_graph_keeps_original_approval_barrier(tmp_path):
    checked, calls = [], []

    def change(tool):
        return replace(tool, read_only=False) if tool.name == "demo.fast_child" else tool

    async def work(data, ctx):
        calls.append(ctx.node_id)
        return {"value": data["value"] + "-checked"}

    def gate(**call):
        checked.append(call)
        return {"node": call["node_id"]} if not call["read_only"] else None

    engine, spec, goal, policy, _ = engine_for(tmp_path, work, change_tool=change)
    policy.allowed_side_effect_tools = ["demo.fast_child@1.0.0"]
    result = await engine.run_graph(
        goal=goal,
        graph_spec=spec,
        policy=policy,
        on_run_started=lambda _: None,
        tool_approval=gate,
    )
    assert result.execution_status == "AWAITING_APPROVAL", result.diagnostics
    assert read_mode(result) == {"mode": "superstep", "reason": "capability_not_independent"}
    assert "fast_child" not in calls
    assert {"fast_root", "slow_root"}.issubset(calls)
    assert result.approval_requests == [{"node": "fast_child"}]


async def test_aggregate_reducer_retains_atomic_superstep(setup_run):
    engine, goal, policy, _ = setup_run()
    result = await engine.run(goal=goal, policy=policy)
    assert result.execution_status == "COMPLETED", result.diagnostics
    assert read_mode(result) == {"mode": "superstep", "reason": "shared_or_custom_state"}


@pytest.mark.parametrize("seed", range(16))
async def test_many_uneven_dags_preserve_all_bound_inputs_and_output(tmp_path, seed):
    """Vary topology, registration order, completion order, and fan-out/fan-in."""
    import hashlib
    import random

    from dynamic_graph.graph.schemas import canonical

    rng = random.Random(seed)
    size = rng.randint(5, 10)
    names = [f"node{i}" for i in range(size)] + ["final"]
    delays = {name: rng.random() / 100 for name in names}
    fields, nodes = {}, []
    for i, name in enumerate(names):
        if i == size:
            deps = names[:size]
        elif i == 2:
            deps = [names[0]]
        elif i < 2:
            deps = []
        else:
            deps = [n for n in names[:i] if rng.random() < 0.35]
        properties = {f"arg{j}": TEXT for j, _ in enumerate(deps)} if deps else {"arg0": TEXT}
        input_schema = {
            "type": "object",
            "properties": properties,
            "required": list(properties),
            "additionalProperties": False,
        }
        bindings = (
            {
                f"arg{j}": {"source": "state", "field": f"{dep}_value", "pointer": ""}
                for j, dep in enumerate(deps)
            }
            if deps
            else {"arg0": {"literal": name}}
        )
        nodes.append(
            {
                "id": name,
                "kind": "tool",
                "depends_on": deps,
                "capability": {"name": f"demo.{name}", "version": "1.0.0"},
                "input_schema": input_schema,
                "input_bindings": bindings,
                "output_schema": RESULT,
                "writes": [{"field": f"{name}_value", "output_pointer": "/value"}],
            }
        )
        fields[f"{name}_value"] = {
            "value_schema": TEXT,
            "update_schema": TEXT,
            "initial": {"literal": ""},
            "reducer": {"name": "builtin.replace", "version": "1.0.0", "config": {}},
        }
    rng.shuffle(nodes)
    spec = GraphSpec.model_validate(
        {
            "dsl_version": "1.0",
            "state_fields": fields,
            "nodes": nodes,
            "outputs": {"value": {"source": "state", "field": "final_value", "pointer": ""}},
        }
    )
    goal = GoalSpec(
        objective="Combine deterministic synthetic observations", inputs={}, output_schema=RESULT
    )
    policy = ExecutionPolicy(
        allowed_tools=[f"demo.{name}@1.0.0" for name in names],
        max_parallelism=3,
    )

    async def execute(ready):
        active = peak = 0
        seen = {}

        async def handler(data, context):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            try:
                assert context.node_id not in seen
                seen[context.node_id] = canonical(data)
                await asyncio.sleep(delays[context.node_id])
                return {"value": hashlib.sha256(canonical(data)).hexdigest()}
            finally:
                active -= 1

        fake = FakeModelClient()
        engine = DynamicGraphEngine(
            config=EngineConfig(runs_dir=tmp_path, dependency_ready_scheduling=ready),
            models=ModelBindings(fake, fake),
        )
        for node in spec.nodes:
            engine.register_tool(
                ToolDefinition(
                    node.capability.name,
                    node.capability.version,
                    "Synthetic observation",
                    node.input_schema.document(),
                    RESULT,
                    handler,
                )
            )
        result = await engine.run_graph(goal=goal, graph_spec=spec, policy=policy)
        assert result.execution_status == "COMPLETED", result.diagnostics
        assert result.usage["tool_calls"] == len(names)
        assert peak <= 3 and active == 0 and not fake.requests
        assert read_mode(result)["mode"] == ("dependency_ready" if ready else "superstep")
        return seen, result.outputs

    assert await execute(False) == await execute(True)
