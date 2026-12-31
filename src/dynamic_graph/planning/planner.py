import asyncio
import json
import time
from collections import defaultdict
from datetime import UTC, datetime

from pydantic import ValidationError

from ..execution.errors import RunFailure
from ..execution.privacy import contains_sensitive, redact_sensitive
from ..graph.schemas import (
    SchemaError,
    SchemaSpec,
    canonical,
    compatible,
    pointer_schema,
    schema_validation_scope,
    validate_value,
)
from ..graph.spec import LiteralBinding
from ..graph.validation import validate_graph
from ..models.client import ModelCallError, ModelRequest, expanded_output_budget
from .prompts import planning_data, prompt_language, resources
from .responses import PlanningResponse


def _inherit_tool_state_contracts(graph, diagnostics, snapshot, policy):
    """Tighten failed whole-field bindings from a single tool's registered output."""
    sources = {
        d.details["source"]["path"]
        for d in diagnostics
        if d.code == "TYPE_COMPATIBILITY_UNPROVEN" and d.severity == "error"
    }
    writers = defaultdict(list)
    for node in graph.nodes:
        for write in node.writes:
            writers[write.field].append((node, write))

    updated = {}
    for name, state in graph.state_fields.items():
        if f"/state_fields/{name}/value_schema" not in sources or len(writers[name]) != 1:
            continue
        reducer = state.reducer
        if (
            reducer.key != "builtin.replace@1.0.0"
            or reducer.config
            or not isinstance(state.initial, LiteralBinding)
        ):
            continue
        node, write = writers[name][0]
        if node.kind != "tool" or node.capability.key not in policy.allowed_tools:
            continue
        entry = snapshot.entries.get(node.capability.key)
        if entry is None or entry.kind != "tool":
            continue
        try:
            inherited = pointer_schema(entry.output_schema, write.output_pointer)
            if not all(
                compatible(inherited, schema) for schema in (state.value_schema, state.update_schema)
            ):
                continue
            validate_value(inherited, state.initial.literal)
            schema = SchemaSpec.model_validate(inherited)
        except (SchemaError, ValidationError):
            continue
        if inherited == state.value_schema.document() == state.update_schema.document():
            continue
        updated[name] = state.model_copy(update={"value_schema": schema, "update_schema": schema})

    if not updated:
        return graph
    return graph.model_copy(update={"state_fields": {**graph.state_fields, **updated}})


def _restore_registered_optional_output_fields(graph, diagnostics, snapshot, policy):
    """Only restore omitted optional fields from an exact whole-tool contract."""
    errors = {(d.node_id, d.path) for d in diagnostics
              if d.code == "TYPE_MISMATCH" and d.severity == "error"}
    writes = defaultdict(int)
    for node in graph.nodes:
        for write in node.writes:
            writes[write.field] += 1
    updated = {}
    for index, node in enumerate(graph.nodes):
        if (
            (node.id, f"/nodes/{index}/writes") not in errors
            or node.kind != "tool"
            or node.capability.key not in policy.allowed_tools
        ):
            continue
        entry = snapshot.entries.get(node.capability.key)
        if entry is None or entry.kind != "tool":
            continue
        for write in node.writes:
            state = graph.state_fields.get(write.field)
            if (
                state is None or writes[write.field] != 1 or write.output_pointer != ""
                or state.reducer.key != "builtin.replace@1.0.0" or state.reducer.config
                or not isinstance(state.initial, LiteralBinding)
            ):
                continue
            source = entry.output_schema
            if not all(_only_optional_fields_omitted(schema.document(), source)
                       for schema in (state.value_schema, state.update_schema)):
                continue
            try:
                validate_value(source, state.initial.literal)
                restored = SchemaSpec.model_validate(source)
            except (SchemaError, ValidationError):
                continue
            updated[write.field] = state.model_copy(update={"value_schema": restored, "update_schema": restored})
    if not updated:
        return graph
    return graph.model_copy(update={"state_fields": {**graph.state_fields, **updated}})


def _only_optional_fields_omitted(declared, registered):
    for schema in (declared, registered):
        if (schema.get("type") != "object" or schema.get("additionalProperties") is not False
                or set(schema) - {"type", "properties", "required", "additionalProperties"}):
            return False
    old, new = declared.get("properties", {}), registered.get("properties", {})
    required = set(registered.get("required", []))
    return (
        old.keys() <= new.keys() and not (new.keys() - old.keys()) & required
        and set(declared.get("required", [])) == required
        and all(old[key] == new[key] for key in old)
    )


async def plan(goal, snapshot, policy, model, config, budget, recorder, semaphore):
    # The adapter's contract normalization, graph validation and deterministic
    # repairs share exact schema proofs for this planning operation only.
    with schema_validation_scope():
        return await _plan(goal, snapshot, policy, model, config, budget, recorder, semaphore)


async def _plan(goal, snapshot, policy, model, config, budget, recorder, semaphore):
    language = prompt_language(goal.objective)
    system, repair_template, schema, versions = resources(language)
    initial_instruction = (
        "生成 PlanningResponse。" if language == "zh" else "Generate PlanningResponse."
    )
    recorder.manifest.update(versions)
    planning_time = datetime.now(UTC).isoformat()
    recorder.manifest["planning_started_at_utc"] = planning_time
    previous, errors = None, []
    last_code = "GRAPH_GENERATION_FAILED"
    output_budget = config.max_output_tokens
    budget_expanded = False
    for attempt in range(1, policy.max_planning_rounds + 1):
        budget.check()
        data = planning_data(goal, snapshot, policy, previous, errors, attempt)
        data["current_time_utc"] = planning_time
        if len(canonical([system, schema, data])) > config.max_planner_input_bytes:
            raise RunFailure(
                "PLANNER_CONTEXT_TOO_LARGE",
                "Planner input exceeds configured context bound",
                phase="planning",
            )
        recorder.write(
            f"planning/request-{attempt:02d}.json",
            {
                **versions,
                "model": getattr(model, "metadata", {"model": "unknown"}),
                "attempt": attempt,
                "current_time_utc": planning_time,
                "role": "planner",
                "max_output_tokens": output_budget,
                "remaining_model_calls": policy.max_model_calls - budget.model_calls,
                "remaining_seconds": max(0.0, budget.deadline - time.monotonic()),
                "reconstruction_complete": config.recording_mode == "debug",
                "messages": {
                    "system": system,
                    "task_instruction": repair_template if errors else initial_instruction,
                    "input_data": data,
                }
                if config.recording_mode == "debug"
                else None,
            },
        )
        recorder.event("planning_attempt", attempt=attempt)
        response = None
        try:
            async with semaphore:
                await budget.reserve("model")
                response = await model.generate(
                    ModelRequest(
                        role="planner",
                        system_instruction=system,
                        task_instruction=repair_template if errors else initial_instruction,
                        input_data=data,
                        output_schema=schema,
                        max_output_tokens=output_budget,
                        timeout_seconds=min(
                            policy.node_timeout_seconds, budget.deadline - time.monotonic()
                        ),
                    )
                )
            budget.usage.append(response.usage)
            recorder.write(
                f"planning/response-{attempt:02d}.json",
                {
                    "usage": response.usage,
                    "provider_request_id": response.provider_request_id,
                    "metadata": response.response_metadata,
                    "status": "returned",
                },
            )
            payload = response.payload
            recorder.write(
                f"planning/attempt-{attempt:02d}.json",
                payload
                if (config.recording_mode == "debug")
                else {"raw_omitted": True, "reconstruction_complete": False},
            )
            if len(canonical(payload)) > policy.max_graph_bytes:
                errors = [
                    {
                        "code": "PLAN_LIMIT_EXCEEDED",
                        "path": "",
                        "message": "Candidate exceeds byte limit",
                    }
                ]
                previous = None
                recorder.write(f"planning/validation-{attempt:02d}.json", errors)
                continue
            previous = redact_sensitive(payload, config.sensitive_values)
            parsed = PlanningResponse.model_validate(payload)
            if parsed.outcome == "blocked":
                recorder.write(
                    f"planning/validation-{attempt:02d}.json", {"valid": True, "outcome": "blocked"}
                )
                raise RunFailure(
                    "PLANNING_BLOCKED",
                    "Planner reported missing information or capability",
                    phase="planning",
                    details={
                        "diagnostics": [d.model_dump(mode="json") for d in parsed.diagnostics]
                    },
                )
            graph = parsed.graph
            report = validate_graph(graph, goal, snapshot, policy)
            sensitive = contains_sensitive(graph.document(), config.sensitive_values)
            inherited_fields = []
            if not report.valid and not sensitive:
                inherited = _inherit_tool_state_contracts(graph, report.diagnostics, snapshot, policy)
                if inherited is not graph:
                    inherited_fields = [
                        name for name, state in inherited.state_fields.items()
                        if state is not graph.state_fields[name]
                    ]
                    graph = inherited
                    sensitive = contains_sensitive(graph.document(), config.sensitive_values)
                    report = validate_graph(graph, goal, snapshot, policy)
                    previous = redact_sensitive(
                        {**payload, "graph": graph.document()}, config.sensitive_values,
                    )
            restored_fields = []
            if not report.valid and not sensitive:
                restored = _restore_registered_optional_output_fields(
                    graph, report.diagnostics, snapshot, policy,
                )
                if restored is not graph:
                    trial = validate_graph(restored, goal, snapshot, policy)
                    if trial.valid and not contains_sensitive(restored.document(), config.sensitive_values):
                        restored_fields = [
                            name for name, state in restored.state_fields.items()
                            if state is not graph.state_fields[name]
                        ]
                        graph, report = restored, trial
            errors = [
                d.model_dump(mode="json") for d in report.diagnostics if d.severity == "error"
            ]
            if sensitive:
                errors.append(
                    {
                        "code": "GRAPH_SENSITIVE_LITERAL",
                        "path": "",
                        "message": "Use input references instead of restricted literals",
                    }
                )
            recorder.write(
                f"planning/validation-{attempt:02d}.json",
                {
                    "valid": not errors,
                    **({"inherited_state_contracts": inherited_fields} if inherited_fields else {}),
                    **({"restored_optional_output_fields": restored_fields} if restored_fields else {}),
                    "diagnostics": [
                        d.model_dump(mode="json") for d in report.diagnostics if d.severity != "error"
                    ] + errors,
                },
            )
            recorder.event("validation_finished", attempt=attempt)
            if not errors:
                return graph, report, attempt
            last_code = "GRAPH_VALIDATION_FAILED"
        except ValidationError as exc:
            errors = [
                {
                    "code": "INVALID_GRAPH_SPEC",
                    "path": "/" + "/".join(map(str, e["loc"])),
                    "message": e["msg"],
                }
                for e in exc.errors(include_input=False, include_context=False)
            ]
            recorder.write(f"planning/validation-{attempt:02d}.json", errors)
        except ModelCallError as exc:
            budget.usage.append(exc.usage)
            raw_saved = False
            if exc.raw_response is not None:
                if len(exc.raw_response.encode("utf-8")) <= policy.max_graph_bytes:
                    previous = redact_sensitive(exc.raw_response, config.sensitive_values)
                    if config.recording_mode == "debug":
                        recorder.write_text(f"planning/attempt-{attempt:02d}.txt", exc.raw_response)
                        raw_saved = True
                if not raw_saved:
                    recorder.write(
                        f"planning/attempt-{attempt:02d}.json",
                        {"raw_omitted": True, "reconstruction_complete": False},
                    )
            recorder.write(
                f"planning/response-{attempt:02d}.json",
                {
                    "error_code": exc.code,
                    "usage": exc.usage,
                    "provider_request_id": exc.provider_request_id,
                    "raw_omitted": not raw_saved,
                },
            )
            if exc.code == "MODEL_RESPONSE_TRUNCATED":
                expanded = expanded_output_budget(output_budget, model)
                if budget_expanded or expanded <= output_budget or attempt >= policy.max_planning_rounds:
                    raise RunFailure(exc.code, str(exc), phase="planning", details=exc.details) from exc
                recovery_ref = f"planning/output-budget-{attempt + 1:02d}.json"
                recorder.write(recovery_ref, {
                    "role": "planner", "previous_budget": output_budget,
                    "max_output_tokens": expanded,
                })
                recorder.event("model_output_budget_expanded", attempt=attempt + 1,
                               payload_ref=recovery_ref)
                output_budget = expanded
                budget_expanded = True
            elif not exc.retryable:
                raise RunFailure(exc.code, str(exc), phase="planning", details=exc.details) from exc
            if exc.code == "MODEL_TIMEOUT" and attempt == policy.max_planning_rounds:
                raise RunFailure(
                    "MODEL_TIMEOUT", "Planner model request timed out", phase="planning",
                    details={"planning_attempts": attempt},
                ) from exc
            if exc.code in {"MODEL_RESPONSE_INVALID", "MODEL_RESPONSE_TRUNCATED"}:
                message = "Return a complete valid response"
                syntax = exc.details.get("json_syntax")
                if isinstance(syntax, dict):
                    message += ": " + json.dumps(syntax, ensure_ascii=False)
                errors = [{"code": exc.code, "path": "", "message": message}]
            else:
                if attempt < policy.max_planning_rounds:
                    await asyncio.sleep(min(0.1 * 2 ** (attempt - 1), 1.0))
            last_code = "GRAPH_GENERATION_FAILED"
    raise RunFailure(
        last_code,
        "Planner exhausted allowed rounds",
        phase="planning",
        details={"validation_errors": errors},
    )
