"""Dependency-ready execution for independently replaceable read-only state.

The existing LangGraph superstep executor remains the conservative path for
graphs whose mutation, output, size, or budget semantics cannot be proven safe.
"""

import asyncio

from ..execution.errors import RunFailure
from .schemas import canonical
from .state import make_cell_reducer


def _minimum_size(schema):
    """A lower bound on canonical JSON bytes, ignoring restrictive bounds."""
    kind = schema.get("type")
    if kind == "object":
        keys = schema.get("required", [])
        return (
            2
            + max(0, len(keys) - 1)
            + sum(
                len(canonical(key)) + 1 + _minimum_size(schema.get("properties", {}).get(key, {}))
                for key in keys
            )
        )
    if kind in ("array", "string"):
        return 2
    if kind == "null":
        return 4
    if kind == "boolean":
        return 4
    return 1


def scheduling_mode(spec, runtime, state):
    """Select before any business dispatch; never replay a partially run graph."""
    if not runtime.config.dependency_ready_scheduling:
        return "superstep", "disabled"
    if min(runtime.config.max_parallelism, runtime.policy.max_parallelism) < 2:
        return "superstep", "serial_budget"
    report = runtime.report
    # All writers are independent single replacements. Aggregate reducers retain
    # their original atomic wave, deterministic ordering and conflict handling.
    for field, writers in report.writers.items():
        if not writers:
            continue
        if len(writers) != 1 or spec.state_fields[field].reducer.key != "builtin.replace@1.0.0":
            return "superstep", "shared_or_custom_state"
        if len(canonical(report.initial_values[field])) > _minimum_size(
            report.reducers[field].value_schema
        ):
            return "superstep", "state_size_not_monotone"
    nodes = {node.id: node for node in spec.nodes}
    for node in nodes.values():
        if node.kind == "llm":
            continue
        entry = runtime.snapshot.entries[node.capability.key]
        if not (entry.read_only and entry.idempotent and entry.reentrant):
            return "superstep", "capability_not_independent"
    # A failed or paused branch must never produce a partial user delivery.
    # Every public output comes from one final node, after every other node.
    outputs = set()
    for binding in spec.outputs.values():
        writers = report.writers.get(binding.field, set())
        if len(writers) != 1:
            return "superstep", "partial_output_possible"
        outputs.update(writers)
    if len(outputs) != 1:
        return "superstep", "partial_output_possible"
    final = next(iter(outputs))
    if report.ancestors[final] != set(nodes) - {final}:
        return "superstep", "partial_output_possible"
    committed = set(state.get("__committed_nodes", {}))
    if not committed.issubset(nodes) or any(
        not report.ancestors[name].issubset(committed) for name in committed
    ):
        return "superstep", "checkpoint_dependencies"
    # No early branch can starve another of its permitted attempts. Existing
    # planner consumption and restored attempts count against the same budget.
    models = tools = 0
    for name, node in nodes.items():
        if name in committed:
            continue
        remaining = max(0, runtime.policy.max_node_attempts - runtime.records[name]["attempts"])
        if node.kind == "llm":
            models += remaining
        else:
            tools += remaining
    if (
        runtime.budget.model_calls + models > runtime.policy.max_model_calls
        or runtime.budget.tool_calls + tools > runtime.policy.max_tool_calls
    ):
        return "superstep", "call_budget_not_proven"
    # If every wave is already an all-parent join, there is nothing to optimize.
    level = {}
    for name in report.order:
        level[name] = 1 + max((level[p] for p in nodes[name].depends_on), default=-1)
    if not any(
        level[name] > 0
        and any(
            level[peer] == level[name] - 1 and peer not in report.ancestors[name] for peer in nodes
        )
        for name in nodes
    ):
        return "superstep", "no_independent_progress"
    return "dependency_ready", "proved_independent"


async def stream_ready(spec, runtime, seed, node_calls, finalize):
    """Yield validated, atomic per-node state after all explicit dependencies commit.

    With recovery enabled, the caller durably checkpoints each yielded snapshot
    before resuming this generator. No task can observe an uncommitted predecessor. Existing adapters
    remain responsible for approval, retry, deadlines, semaphores and recording.
    """
    report = runtime.report
    nodes = {node.id: node for node in spec.nodes}
    reducers = {name: make_cell_reducer(bound, name) for name, bound in report.reducers.items()}
    state = {name: reducers[name]({}, seed[name]) for name in reducers}
    state["__committed_nodes"] = dict(seed.get("__committed_nodes", {}))
    order = {name: i for i, name in enumerate(report.order)}
    pending = set(nodes) - set(state["__committed_nodes"])
    running = {}
    try:
        yield state
        while pending or running:
            runtime.budget.check()
            if runtime.approval_request is None:
                committed = state["__committed_nodes"]
                ready = [
                    name
                    for name in report.order
                    if name in pending and all(p in committed for p in nodes[name].depends_on)
                ]
                for name in ready:
                    pending.remove(name)
                    running[name] = asyncio.create_task(node_calls[name](state))
            if not running:
                if runtime.approval_request is not None:
                    return
                raise RunFailure("INTERNAL_ERROR", "No executable node in ready scheduler")
            done, _ = await asyncio.wait(running.values(), return_when=asyncio.FIRST_COMPLETED)
            # Observe all failures in a completed batch before publishing any
            # updates, with a stable order when multiple tasks complete together.
            completed = sorted(
                (name for name, task in running.items() if task in done or task.done()),
                key=order.__getitem__,
            )
            batch = [(name, running[name].result()) for name in completed]
            candidate = dict(state)
            commits = dict(state["__committed_nodes"])
            for name, updates in batch:
                if not updates.get("__committed_nodes", {}).get(name):
                    if runtime.approval_request is None:
                        raise RunFailure("INTERNAL_ERROR", "Node returned without commit")
                    continue
                # A node update remains atomic across all its written fields.
                for field, cell in updates.items():
                    if field != "__committed_nodes":
                        candidate[field] = reducers[field](candidate[field], cell)
                commits[name] = True
            candidate["__committed_nodes"] = commits
            for name in completed:
                del running[name]
            if commits != state["__committed_nodes"]:
                state = candidate
                yield state
            # Approval pauses only after already dispatched read-only calls settle;
            # never schedule more nodes once the gate has requested a decision.
            if runtime.approval_request is not None and not running:
                return
        await finalize(state)
    finally:
        for task in running.values():
            if not task.done():
                task.cancel()
        if running:
            await asyncio.gather(*running.values(), return_exceptions=True)
