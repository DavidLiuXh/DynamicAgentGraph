# Execution recovery

On POSIX, pass a synchronous `on_run_started(run_id)` callback to `run` or `run_graph` to opt into recovery. The engine calls it once, after validation and after saving the initial checkpoint and before dispatching any execution node. The caller can commit the run ID to its own durable task record. An exception from the callback stops execution.

Use `await engine.resume(run_id=run_id, policy=current_policy)` to recover the same run. A run lock excludes concurrent recovery. The engine revalidates the saved graph against the current capability registry and the intersection of the original and current permissions. Capability snapshot changes block recovery. Limits can be tightened, and previously dispatched calls and node attempts still count. Active time is sampled each second and at durable execution boundaries. Downtime is excluded. Abrupt exit can leave an unsampled interval since the last saved time.

The engine commits checkpoints after complete LangGraph supersteps, or after validated atomic node updates in the dependency-ready path. The latter is selected only for independently replaceable state and read-only, idempotent, reentrant capabilities with sufficient remaining budgets and one final delivery node. The same checkpoint format supports either execution mode; mode selection is recorded in `scheduling.json`. Committed nodes reuse their saved outputs. Interrupted read-only and model calls may run again under the remaining budget. A side-effecting dispatch is durably marked before the handler is called. Recovery raises `RESUME_SIDE_EFFECT_UNCERTAIN` if any such dispatch lacks a committed result. This includes tools marked idempotent. This version has no automatic reconciliation for those operations.

Private checkpoint files retain validated execution values in the protected run directory, separate from redacted public run records. Restricted values fail checkpoint writes. Keep the run directory available for recovery. Existing runs created without the callback retain the normal recording behavior. Recovery preflight failures raise `RunFailure` and leave the checkpoint available for inspection or another authorized attempt.

## Tool approval

A caller that opts into recovery can pass a synchronous `tool_approval` callback to
`run`, `run_graph` and `resume`. The callback runs after binding and validating
inputs, after acquiring dispatch resources, and before reserving the call or
marking a side effect as dispatched. It receives keyword arguments `run_id`,
`node_id`, `attempt`, `tool` (the capability key), `read_only` and `inputs`
(a copy). Returning `None` allows the call with its bound inputs.
`ToolDispatch(inputs=...)` allows it with canonicalized inputs that satisfy the
node's input schema. Handlers receive `CallContext.bound_dispatch=True` for these
calls and can revalidate canonical targets after awaiting their own resources.
Returning a dictionary requests approval. The dictionary must contain only
JSON-safe display and correlation metadata.

After a request, the engine stops dispatching new calls and lets in-flight
read-only siblings settle (or fail) before committing their validated results; in the superstep path the existing wave boundary is preserved. It returns `AWAITING_APPROVAL` with one
entry in `approval_requests` and keeps the checkpoint resumable. A paused
attempt has not consumed a call. The caller owns approval persistence, identity,
scope and one-time-use rules. It resumes the same run with a callback that
checks its current decision against the newly bound inputs and attempt. A
checkpoint created under a callback cannot resume without one. Waiting outside
the engine does not consume active run time.
