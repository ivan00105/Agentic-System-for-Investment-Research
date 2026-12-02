"""A generic Chat Completions tool-calling loop over tools/registry.py (PROJECT_GUIDE §2, REFERENCE §2).

The model picks a tool and fills in its arguments; the host runs it and records every step in the trace.
The loop ends when the model calls the finish tool with valid arguments. Reaching the step guard asks the
model once for its best answer and returns it marked "stopped_at_limit"; a cancelled run returns "stopped" before
its next model call. Nothing here raises. A step's calls to different tools run at once (config.AGENT_WORKERS), so
analysts the coordinator asks together work in parallel.
"""
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import partial
from typing import Callable, Literal

from openai import OpenAIError
from pydantic import BaseModel, ValidationError

from .. import config
from ..model_access import safe_model_error
from ..tools import registry
from ..tools.result import Tool, ToolContext, ToolResult
from .trace import Trace, operation_timing

_MODEL_SLOTS = threading.BoundedSemaphore(config.AGENT_MODEL_WORKERS)


@dataclass(frozen=True)
class Finish:
    """The tool the model calls to hand in its answer; the arguments are validated against `model`."""

    name: str
    description: str
    model: type[BaseModel]

    def schema(self) -> dict:
        parameters = _model_schema_for_tool(self.model)
        return {"type": "function", "function": {
            "name": self.name, "description": self.description, "parameters": parameters}}


@dataclass
class LoopResult:
    status: Literal["finished", "stopped_at_limit", "stopped", "failed"]
    output: BaseModel | None  # the validated finish arguments, if the model handed any in
    steps: int  # model calls used
    error: str | None = None


class BadReply(OpenAIError):
    """A model reply whose body isn't JSON, even after retries."""


def _model_schema_for_tool(model: type[BaseModel]) -> dict:
    """Make nullable Pydantic fields acceptable to providers with limited tool-schema support.

    Validation still uses the original model, so omitted or null optional values retain their normal semantics.
    """
    schema = model.model_json_schema()

    def normalize(value):
        if isinstance(value, dict):
            branches = value.get("anyOf")
            if isinstance(branches, list) and len(branches) == 2:
                non_null = [branch for branch in branches if branch.get("type") != "null"]
                if len(non_null) == 1:
                    return normalize(non_null[0])
            return {key: normalize(item) for key, item in value.items()}
        if isinstance(value, list):
            return [normalize(item) for item in value]
        return value

    return normalize(schema)


class ModelCallCancelled(Exception):
    """The run stopped before a queued provider request could start."""


def create(client, *, stop: threading.Event | None = None, **kwargs):
    """Share model slots across nested pools and retry malformed 200 responses the SDK does not retry."""
    for _ in range(config.AGENT_BAD_REPLY_RETRIES + 1):
        try:
            with _MODEL_SLOTS:
                if stop is not None and stop.is_set():
                    raise ModelCallCancelled
                return client.chat.completions.create(**kwargs)
        except json.JSONDecodeError as exc:
            problem = exc
    raise BadReply(f"The model's reply was not JSON in {config.AGENT_BAD_REPLY_RETRIES + 1} tries: {problem}")


def toolset(tool_names: list[str] | tuple[str, ...] | None = None, extra_tools: tuple[Tool, ...] = ()) -> dict[str, Tool]:
    """A role's tools: registry tools by name (None: all of them) plus tools the host adds, e.g. analysts."""
    return {name: registry.TOOLS[name] for name in (registry.TOOLS if tool_names is None else tool_names)} | {
        tool.name: tool for tool in extra_tools}


def run_loop(client, model: str, request_kwargs: dict, messages: list[dict], context: ToolContext, finish: Finish,
             trace: Trace, *, tool_names: list[str] | tuple[str, ...] | None = None, extra_tools: tuple[Tool, ...] = (),
             max_steps: int = config.AGENT_MAX_STEPS, force_finish_after_nudges: int = 0) -> LoopResult:
    """Ask, run the requested tools, repeat. `messages` grows in place, so a caller can continue the
    same conversation later (e.g. to send checker flags back). The role's tools are `tool_names` (None: every
    registry tool) plus `extra_tools`; the loop runs no other tool, whatever the model asks for."""
    allowed = toolset(tool_names, extra_tools)
    tools = [tool.schema() for tool in allowed.values()] + [finish.schema()]
    seen: dict[str, tuple[int, ToolResult]] = {}
    steps, text_nudges = 0, 0
    try:
        while steps < max_steps:
            if context.stop.is_set():
                return _cancelled(trace, steps)
            steps += 1
            message = _ask(client, model, request_kwargs, messages, tools, trace, steps, stop=context.stop)
            if message is None or not message.tool_calls:
                text_nudges += 1
                messages.append({"role": "user", "content": f"Call a tool, or call {finish.name} to hand in your answer."})
                trace.write("nudge", step=steps)
                if force_finish_after_nudges and text_nudges >= force_finish_after_nudges:
                    messages.append({"role": "user", "content": (
                        f"Stop returning prose. Call {finish.name} now with the complete answer; "
                        "do not answer as plain text.")})
                    steps += 1
                    forced = _ask(client, model, request_kwargs, messages, tools, trace, steps, stop=context.stop,
                                  tool_choice={"type": "function", "function": {"name": finish.name}})
                    output = None
                    for call in (forced.tool_calls if forced else []) or []:
                        if call.function.name == finish.name:
                            output = _finish(call, finish, messages, trace, steps) or output
                        else:
                            messages.append({
                                "role": "tool", "tool_call_id": call.id,
                                "content": "Not run: this call must use the finish tool.",
                            })
                    if output is not None:
                        return LoopResult("finished", output, steps)
                    trace.write("stopped_at_limit", step=steps, max_steps=max_steps,
                                reason="revision returned text instead of the finish tool")
                    return LoopResult("stopped_at_limit", None, steps,
                                      f"The revision returned text instead of calling {finish.name}.")
                continue
            output = _run_step(message.tool_calls, finish, context, messages, trace, steps, seen, allowed)
            if output is not None:
                return LoopResult("finished", output, steps)
    except ModelCallCancelled:
        return _cancelled(trace, steps - 1)
    except (OpenAIError, TimeoutError) as exc:
        return _failed(exc, trace, steps)
    if context.stop.is_set():  # cancelled during the last step: no partial-report call either
        return _cancelled(trace, steps)
    return _finalize(client, model, request_kwargs, messages, tools, finish, trace, steps, max_steps, context.stop)


def _finalize(client, model, request_kwargs, messages, tools, finish, trace, steps, max_steps, stop) -> LoopResult:
    """The step guard was reached: one call that must use the finish tool, for the best partial answer."""
    trace.write("stopped_at_limit", step=steps, max_steps=max_steps)
    messages.append({"role": "user", "content": (
        f"The step limit ({max_steps} model calls) is reached, so no more tools will run. Call {finish.name} now "
        "with the best answer the evidence so far supports, and say what is missing.")})
    steps += 1
    try:
        message = _ask(client, model, request_kwargs, messages, tools, trace, steps, stop=stop,
                       tool_choice={"type": "function", "function": {"name": finish.name}})
    except ModelCallCancelled:
        return _cancelled(trace, steps - 1)
    except (OpenAIError, TimeoutError) as exc:
        result = _failed(exc, trace, steps)
        return LoopResult("stopped_at_limit", None, steps, result.error)
    output = None
    for call in (message.tool_calls if message else None) or []:
        if call.function.name == finish.name:
            output = _finish(call, finish, messages, trace, steps) or output
        else:  # every tool call needs an answer, or the conversation can't continue
            messages.append({"role": "tool", "tool_call_id": call.id, "content": "Not run: the step limit is reached."})
    return LoopResult("stopped_at_limit", output, steps)


def _ask(client, model, request_kwargs, messages, tools, trace, step, *, stop, **extra):
    # No max_tokens: output-token caps cut reasoning models off mid-answer (PROJECT_GUIDE §5).
    with operation_timing() as timing:
        response = create(client, stop=stop, model=model, messages=messages, tools=tools, **request_kwargs, **extra)
    usage = response.usage.model_dump() if response.usage else None
    provider = (response.model_extra or {}).get("provider")  # the host that served it (OpenRouter)
    if not response.choices:
        trace.write("model_call", step=step, content=None, tool_calls=[], finish_reason=None, model=response.model,
                    provider=provider, usage=usage, problem="The provider returned no message.", **timing)
        return None
    choice = response.choices[0]
    message = choice.message
    entry = {"role": "assistant", "content": message.content}
    if message.tool_calls:
        entry["tool_calls"] = [{"id": c.id, "type": "function",
                                "function": {"name": c.function.name, "arguments": c.function.arguments}}
                               for c in message.tool_calls]
    if details := (message.model_extra or {}).get("reasoning_details"):
        entry["reasoning_details"] = details  # sent back so reasoning models can continue; not traced
    messages.append(entry)
    trace.write("model_call", step=step, content=message.content, tool_calls=entry.get("tool_calls", []),
                finish_reason=choice.finish_reason, model=response.model, provider=provider, usage=usage, **timing)
    return message


def at_once(jobs: list[Callable], stop: threading.Event) -> list:
    """Run the jobs at most config.AGENT_WORKERS at a time, in a pool made for them; their results, in order. A
    Ctrl+C while waiting sets `stop`, so agent loops still running end at their next step instead of running on."""
    with ThreadPoolExecutor(min(config.AGENT_WORKERS, len(jobs))) as pool:
        futures = [pool.submit(job) for job in jobs]
        try:
            return [future.result() for future in futures]
        except KeyboardInterrupt:
            stop.set()
            raise


def _run_step(calls, finish, context, messages, trace, step, seen, allowed):
    """Run one step's tool calls and answer each in the order the model asked; returns the valid finish output, if any.
    Calls to the same tool run in order, as one group: a tool may keep state (an analyst's conversation) and a repeat
    must see the call it repeats. With more than one group and worker, the groups run at once in a pool made for this
    step, so the analysts' own steps get their own pools and can't starve each other."""
    groups: dict[str, list[int]] = {}
    for i, call in enumerate(calls):
        if call.function.name != finish.name:
            groups.setdefault(call.function.name, []).append(i)
    done: dict[int, tuple] = {}
    if config.AGENT_WORKERS > 1 and len(groups) > 1:
        role = trace.agent  # a new thread has no role, and its events belong to the caller's

        def run_group(indexes: list[int]) -> list[tuple[int, tuple]]:
            with trace.acting_as(role):
                return [(i, _result(calls[i], context, step, seen, allowed)) for i in indexes]

        for results in at_once([partial(run_group, indexes) for indexes in groups.values()], context.stop):
            done.update(results)
    output = None
    for i, call in enumerate(calls):
        if call.function.name == finish.name:
            output = _finish(call, finish, messages, trace, step) or output
        else:  # with one worker or one group nothing ran above, so the call runs here, exactly as before
            _record(call, *(done[i] if i in done else _result(call, context, step, seen, allowed)),
                    context, messages, trace, step)
    return output


def _result(call, context, step, seen, allowed) -> tuple:
    with operation_timing() as timing:
        arguments, result, repeat_of = _execute(call, context, step, seen, allowed)
    return arguments, result, repeat_of, timing


def _execute(call, context, step, seen, allowed) -> tuple:
    """Run one tool call, or say why it wasn't run: (arguments, result, the step it repeats)."""
    name, raw = call.function.name, call.function.arguments or "{}"
    repeat_of = None
    try:
        arguments = json.loads(raw)
        if not isinstance(arguments, dict):
            raise ValueError
    except ValueError:
        arguments = raw
        result = ToolResult(status="invalid", source="agent loop", warnings=[f"Arguments are not a JSON object: {raw}"])
    else:
        key = name + json.dumps(arguments, sort_keys=True)
        if name not in allowed:  # REFERENCE §2: a role runs only its own tools; hiding the others isn't enough
            result = ToolResult(status="invalid", source="agent loop", warnings=[
                f"{name!r} is not one of this role's tools ({', '.join(allowed) or 'none'}), so it was not run."])
        elif context.stop.is_set():  # cancelled: skip the rest of this step's tools, e.g. the other analysts
            result = ToolResult(status="unavailable", source="agent loop", warnings=["Not run: the run was cancelled."])
        elif key in seen:  # REFERENCE §2: a repeated action with no new inputs is skipped
            repeat_of, earlier = seen[key]
            result = earlier.model_copy(update={"warnings": [
                *earlier.warnings, f"Repeated call: same arguments as step {repeat_of}, so it was not run again."]})
        else:
            result = registry.call(name, arguments, context, allowed)
            if result.status not in ("unavailable", "partial"):  # a later call can recover missing data
                seen[key] = (step, result)
    return arguments, result, repeat_of


def _record(call, arguments, result, repeat_of, timing, context, messages, trace, step):
    if len(call.function.arguments or "") > config.AGENT_MAX_RESENT_ARGUMENT_CHARS:
        result = result.model_copy(update={"warnings": [
            *result.warnings, _not_resent(messages, call.id, len(call.function.arguments))]})
    messages.append({"role": "tool", "tool_call_id": call.id, "content": result.model_dump_json()})
    # `records` holds every record this call added in full (e.g. all daily prices behind a series ID), so a
    # saved run can be rechecked offline (evidence.py).
    trace.write("tool_call", step=step, name=call.function.name, arguments=arguments, repeat_of=repeat_of,
                result=result.model_dump(mode="json"), records=trace.new_records(context.records), **timing)


def _not_resent(messages, call_id, size) -> str:
    """Swap a call's runaway arguments for a short note in the conversation, so the model neither pays for them on
    every later step nor copies them (config.AGENT_MAX_RESENT_ARGUMENT_CHARS). The trace keeps them in full."""
    note = (f"These arguments were {size:,} characters long, far longer than any real call, so they are not sent "
            "again. If the call is still needed, make it again with short arguments.")
    entry = next(m for m in reversed(messages) if m["role"] == "assistant")
    for sent in entry["tool_calls"]:
        if sent["id"] == call_id:
            sent["function"]["arguments"] = json.dumps({"not_resent": note})
    return note


def _finish(call, finish, messages, trace, step):
    try:
        output = finish.model.model_validate_json(call.function.arguments or "{}")
    except ValidationError as exc:
        problems = [f"{'.'.join(str(p) for p in e['loc']) or 'arguments'}: {e['msg']}" for e in exc.errors()]
        # A retry once sent only the fixed fields and lost the rest (Discover, 30 Nov 2026).
        hint = f"Call {finish.name} again with all of its arguments, not only the ones fixed."
        messages.append({"role": "tool", "tool_call_id": call.id,
                         "content": json.dumps({"status": "invalid", "warnings": [*problems, hint]})})
        trace.write("finish", step=step, valid=False, problems=problems, arguments=call.function.arguments)
        return None
    messages.append({"role": "tool", "tool_call_id": call.id, "content": "Submitted."})
    trace.write("finish", step=step, valid=True, output=output.model_dump(mode="json"))
    return output


def _cancelled(trace, steps) -> LoopResult:
    trace.write("cancelled", step=steps)
    return LoopResult("stopped", None, steps)


def _failed(exc, trace, steps) -> LoopResult:
    error = str(safe_model_error(exc))
    trace.write("error", step=steps, error=error, type=type(exc).__name__)
    return LoopResult("failed", None, steps, error)
