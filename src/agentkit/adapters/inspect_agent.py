"""The `inspect-tools` adapter: the tool-using agent run by Inspect's own agent loop (`docs/design.md`, section 5, "The Inspect adapter").

Hypotrail's ADR 0001 gives Inspect the agent loop, its tool calls and its native log. This adapter does that for the kit, as an option: each (Case, Repeat) is one Inspect sample, solved by `use_tools` and `generate`, with the kit's read-only SQL tools (`sql_tool`) and under Inspect's own limits, set as Hypotrail sets them (`turn_limit`, `time_limit`, an output `TokenLimit`, `max_tokens`, no parallel tool calls, no retry). The model is Inspect's `mockllm` playing an authored script of model turns, the format of `scripted-tools`; there is no live model here. Each line is projected from Inspect's native log, read through its public log API (`read_eval_log`), in the step vocabulary and with the status rules of Hypotrail's projection (`src/hypotrail/agentic/projection.py`); the log is kept under `ledger/inspect/`.

Inspect is the optional `inspect` extra: the standard-library adapters never import this module, and the command refuses `inspect-tools` without it (exit 2)."""

import json
import os
from importlib.metadata import version
from pathlib import Path

import anyio
from inspect_ai import Task, eval as inspect_eval
from inspect_ai.dataset import MemoryDataset, Sample
from inspect_ai.log import read_eval_log
from inspect_ai.model import ChatCompletionChoice, ChatMessageAssistant, ChatMessageUser, ModelOutput, ModelUsage, get_model
from inspect_ai.solver import generate, use_tools
from inspect_ai.tool import Tool, ToolCall, tool
from inspect_ai.util import TokenLimit

from agentkit import ledger, trace
from agentkit.adapters import agent, live, sql_tool
from agentkit.adapters.scripted import Answer
from agentkit.cases import SCRIPTED, Case, check_declared_history

NAME = agent.INSPECT_NAME
MODEL = "mockllm/model"
# The installed Inspect, the extra's pin: Hypotrail's at hypotrail.pin.
INSPECT_VERSION = version("inspect-ai")
LOG_DIR = ledger.LEDGER_DIR / "inspect"
# The Episode limits, Hypotrail's `EpisodeLimits` defaults; the kit's `tool_call_cap` has no Inspect counterpart and is not applied.
LIMITS = agent.Limits()
PRODUCER_TOOL_USE = f"Inspect's loop (inspect_ai {INSPECT_VERSION}, {MODEL} playing an authored script): {agent.TOOLS}"
EXECUTION_FAILED = "execution_failed"


class ScriptExhausted(Exception):
    """The script holds no further model turn for the Episode."""


def _settings(limits: agent.Limits) -> dict:
    settings = limits.settings()
    del settings["tool_call_cap"]
    return {"loop": "inspect", "inspect_version": INSPECT_VERSION, "model": MODEL} | settings


def _tools(database: Path, case: Case, repeat: int) -> list[Tool]:
    """The two tools, for one Episode: each `query_readonly` result carries the id the kit mints, `agentkit-<case_id>-<repeat>-<n>`, n counting the Episode's calls of the two tools."""
    calls = {"n": 0}

    def mint() -> str:
        minted = f"agentkit-{case.case_id}-{repeat}-{calls['n']}"
        calls["n"] += 1
        return minted

    @tool(name=sql_tool.DESCRIBE_SCHEMA)
    def describe_schema() -> Tool:
        async def execute() -> str:
            """Describe the database: its tables, their columns and types, and their foreign-key relations."""
            mint()
            return json.dumps(sql_tool.schema_description(database), default=str)

        return execute

    @tool(name=sql_tool.QUERY_READONLY)
    def query_readonly() -> Tool:
        async def execute(sql: str) -> str:
            """Run one read-only SQL SELECT statement on the Chinook database.

            Args:
                sql: A single SQL SELECT statement.
            """
            tool_call_id = mint()
            # In a worker thread, abandoned when Inspect cancels the sample at its time limit; the query stops at its own 1 s cap.
            result = await anyio.to_thread.run_sync(lambda: sql_tool.run_query(database, sql, tool_call_id), abandon_on_cancel=True)
            return json.dumps(result, default=str)

        return execute

    return [describe_schema(), query_readonly()]


def _estimate(text: str) -> int:
    """The mock model's tokens: about four characters per token, never zero, as Hypotrail's mock model counts them."""
    return max(1, len(text) // 4)


class InspectToolAgent:
    """Runs each (Case, Repeat) the script holds as one Inspect sample, then projects its log. A pair the script holds no line for is `missing` (`no_answer`)."""

    name = NAME
    is_live = False

    def __init__(self, script: Path, database: Path, dataset_id: str, limits: agent.Limits, traces: trace.Options = trace.Options()):
        self._database, self._limits, self._traces = Path(database).resolve(), limits, traces
        self._turns, declared = agent.read_script(script)
        # As `scripted-tools`: the sample's input holds a follow-up Case's history before its question, unless the script declares otherwise and is held to it (`check_cases`).
        self.settings = {"history_source": SCRIPTED} | (declared or {}) | {"data_snapshot": dataset_id, "tools": agent.TOOLS} | _settings(limits) | traces.settings()
        self._script = script

    def check_cases(self, cases: list[Case]) -> None:
        check_declared_history(self.settings.get("history_source"), cases, lambda case_id: any(key[0] == case_id for key in self._turns), str(self._script))

    def _model(self, turns: list[dict], exhausted: dict, history_turns: int = 0):
        def play(messages, tools, tool_choice, config) -> ModelOutput:
            # The assistant turns of the Case's history are input, not turns the script played.
            played = sum(message.role == "assistant" for message in messages) - history_turns
            if played >= len(turns):
                exhausted["yes"] = True
                raise ScriptExhausted("the script holds no further model turn")
            turn = turns[played]
            text = turn.get("text", "")
            calls = [ToolCall(id=f"toolu_scripted_{played + 1}_{index}", function=call["name"], arguments=call["input"]) for index, call in enumerate(turn.get("tool_calls", []), start=1)]
            stop_reason = agent.STOP_REASONS.get(turn.get("stop_reason", "tool_use" if calls else "end_turn"), "unknown")
            message = ChatMessageAssistant(content=text, tool_calls=calls or None, model=MODEL)
            output_tokens = _estimate(text + json.dumps([call["input"] for call in turn.get("tool_calls", [])]))
            input_tokens = _estimate(json.dumps([item.text for item in messages]))
            usage = ModelUsage(input_tokens=input_tokens, output_tokens=output_tokens, total_tokens=input_tokens + output_tokens)
            return ModelOutput(model=MODEL, choices=[ChatCompletionChoice(message=message, stop_reason=stop_reason)], usage=usage)

        return get_model(MODEL, custom_outputs=play)

    def answer(self, case: Case, repeat: int) -> Answer | None:
        turns = self._turns.get((case.case_id, repeat))
        if turns is None:
            return None
        exhausted = {"yes": False}
        limits = self._limits
        # The Case's frozen history, in order, then its question: Inspect's sample input is a list of messages.
        history = [ChatMessageUser(content=turn.text) if turn.role == "user" else ChatMessageAssistant(content=turn.text) for turn in case.history]
        task = Task(
            dataset=MemoryDataset([Sample(id=case.case_id, input=[*history, ChatMessageUser(content=case.question)])], name=NAME),
            solver=[use_tools(_tools(self._database, case, repeat)), generate()],
            name=f"agentkit_{NAME.replace('-', '_')}",
            metadata={"case_id": case.case_id, "repeat": repeat},
            fail_on_error=False,
        )
        log_dir = Path.cwd() / LOG_DIR
        [log] = inspect_eval(
            task, model=self._model(turns, exhausted, sum(turn.role == "assistant" for turn in case.history)), log_dir=str(log_dir), display="none",
            turn_limit=limits.model_turns, time_limit=limits.time_seconds,
            token_limit=TokenLimit(tokens=limits.output_token_budget, type="output"),
            max_tokens=limits.max_output_tokens, parallel_tool_calls=False,
            max_samples=1, max_tasks=1, max_connections=1, retry_on_error=0, task_retry_attempts=0, max_retries=0, cache=False,
        )
        return Answer(fields=live.with_history(project(log.location, exhausted["yes"], self._traces, len(case.history)), case))


def project(location: str, exhausted: bool = False, traces: trace.Options = trace.Options(), history_turns: int = 0) -> dict:
    """The answer's fields from the Inspect log at `location`, read through Inspect's log API: its one sample's steps, status and reason as Hypotrail's projection gives them; `script_exhausted` for a sample that errored because the script had no further turn. The first `history_turns` messages, the Case's history, are input and give no step."""
    log = read_eval_log(location)
    [sample] = log.samples
    stop_reasons = [event.output.choices[0].stop_reason for event in sample.events or [] if event.event == "model" and event.output is not None and event.output.choices]
    durations = {event.id: None if event.working_time is None else round(event.working_time * 1000, 3) for event in sample.events or [] if event.event == "tool"}
    steps = _steps(sample.messages[history_turns:], stop_reasons, durations, traces)
    final = next((step["text"] for step in steps if step["kind"] == "final_answer"), None)
    status, reason = "produced", None
    if sample.error is not None:
        status, reason = "failed", "script_exhausted" if exhausted else EXECUTION_FAILED
    elif final is not None and _final_stop_reason(steps) == "max_tokens":
        status, reason = "failed", "output_cap"
    elif sample.limit is not None and final is None:
        status, reason = "failed", f"{sample.limit.type}_limit"
    metadata = {
        "turns": sum(step["kind"] == "model_turn" for step in steps),
        "tool_calls": sum(step["kind"] == "tool_call" for step in steps),
        "elapsed_seconds": sample.total_time,
        "limit": None if sample.limit is None else {"type": sample.limit.type, "limit": sample.limit.limit},
        "inspect_log": os.path.relpath(location),
    }
    fields = {"observation_status": status, "producer": {"tool_use": PRODUCER_TOOL_USE}, "trace": steps}
    if status == "produced":
        fields["raw_answer"] = final
    else:
        metadata = {"reason": reason} | metadata
    fields["metadata"] = metadata
    return fields


def _steps(messages, stop_reasons, durations: dict | None = None, traces: trace.Options = trace.Options()) -> list[dict]:
    """The steps of Hypotrail's projection: a `model_turn` per assistant message, then its `tool_call`s or its `final_answer`; a `tool_result` per tool message. Each call with its result is also a generic entry (`agentkit.trace`), its `step` the model turn and its `duration_ms` Inspect's working time of the tool event, cut or hashed as `traces` says."""
    steps, turn, calls = [], 0, {}
    for message in messages:
        if message.role == "assistant":
            turn += 1
            steps.append({"kind": "model_turn", "turn": turn, "stop_reason": stop_reasons[turn - 1] if turn <= len(stop_reasons) else None})
            if message.tool_calls:
                for call in message.tool_calls:
                    calls[call.id] = (turn, {"kind": "tool_call", "native_tool_call_id": call.id, "function": call.function, "arguments": call.arguments})
                    steps.append(calls[call.id][1])
            else:
                steps.append({"kind": "final_answer", "text": message.text})
        elif message.role == "tool":
            try:
                result = json.loads(message.text)
            except json.JSONDecodeError:
                result = None
            tool_error = None if message.error is None else {"type": message.error.type}
            app_tool_call_id = result.get("tool_call_id") if isinstance(result, dict) else None
            if message.tool_call_id not in calls:
                steps.append({"kind": "tool_result", "native_tool_call_id": message.tool_call_id, "app_tool_call_id": app_tool_call_id, "result": result, "tool_error": tool_error})
                continue
            step, call_step = calls[message.tool_call_id]
            entry = trace.record({
                "step": step, "tool": call_step["function"], "arguments": call_step["arguments"], "status": agent.call_status(result, tool_error),
                "duration_ms": (durations or {}).get(message.tool_call_id), "result": result,
            }, traces)
            call, result_step = trace.pair(entry, message.tool_call_id, app_tool_call_id, tool_error)
            call_step.clear()
            call_step.update(call)
            steps.append(result_step)
    return steps


def _final_stop_reason(steps: list[dict]) -> str | None:
    for before, step in zip(steps, steps[1:]):
        if step["kind"] == "final_answer":
            return before["stop_reason"]
    return None


def build(script: Path, workload_dir: Path, database: Path, traces: trace.Options = trace.Options()) -> InspectToolAgent:
    return InspectToolAgent(script, database, agent.check_database(workload_dir, database), LIMITS, traces)
