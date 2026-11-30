"""The tool-using agent (`docs/design.md`, section 5, "The tool-using agent"): a model answers each Case in a loop of turns, with the read-only SQL tools of `sql_tool` on the Workload's database, bounded by its Episode limits and, live, by the live ceiling.

Two adapters share the loop. `scripted-tools` plays the model turns an authored script holds for a Case, with no model: its tool calls run for real on the database. `live-tools` asks an Anthropic model, opt-in, as the `live` adapter does, through the same `live.Meter` (timeouts, retries, the ceiling over every attempt). Each answer records every model turn, tool call and tool result in `trace`, written by this loop in the step vocabulary of Hypotrail's projection of an Inspect log (`src/hypotrail/agentic/projection.py`), so that `import agent` keeps them. Each tool call is also a generic entry of `tool-trace/1` (`agentkit.trace`): its `tool_result` step holds the entry's `step` (the model turn), `tool`, `status` and `duration_ms`, and the run's trace options cut or hash it. No step comes from Inspect: the trace is the kit's own record, and its `producer.tool_use` says so.

The loop is written here, with the standard library: Inspect, which runs Hypotrail's own Chinook agent, is not a dependency of these two adapters (`docs/design.md`, "Why the kit's loop is not Inspect's"). The optional `inspect-tools` adapter (`inspect_agent`) plays the same script in Inspect's loop instead."""

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from time import monotonic

from agentkit import trace
from agentkit.adapters import RunStopped, live, sql_tool
from agentkit.adapters.scripted import Answer, FixtureError
from agentkit.budget import CeilingReached, Terms
from agentkit.cases import SCRIPTED, Case, WorkloadError, check_declared_history, read_cases, read_json_lines

__all__ = ["Limits", "build_live", "build_scripted", "check_database", "read_cases"]

SCRIPTED_NAME = "scripted-tools"
LIVE_NAME = "live-tools"
# The same tools and script in Inspect's loop (`inspect_agent`, the optional `inspect` extra).
INSPECT_NAME = "inspect-tools"
NAMES = (SCRIPTED_NAME, LIVE_NAME, INSPECT_NAME)
ORIGINS = {SCRIPTED_NAME: "authored_fixture", LIVE_NAME: live.ORIGIN, INSPECT_NAME: "authored_fixture"}
MANIFEST = "data-manifest.json"
CONFIGURATION = "external"
# The live tool-using run's Configuration: the Workload's `external` system text and `TOOL_INSTRUCTION`.
LIVE_CONFIGURATION = "external+sql_tools"
TOOLS = f"{sql_tool.DESCRIBE_SCHEMA},{sql_tool.QUERY_READONLY}"
# What every line declares in `producer.tool_use`, which Hypotrail records as declared: the tools, and the loop that called them.
PRODUCER_TOOL_USE = f"agentkit's own loop, not Inspect: {TOOLS}"
# The reason of an Episode stopped by the kit's cap on tool calls. Hypotrail has no such limit (Inspect cannot enforce one), so the name avoids its `{limit.type}_limit` stop reasons: its import reads the Episode as failed for a reason of the producer, never scored false.
TOOL_CALL_CAP = "tool_call_cap"
# Appended to the Workload's `external` system text: the Workload's assistant answers in prose without seeing the data; this one may look it up.
TOOL_INSTRUCTION = (
    "\n\nYou can look the data up with two tools: describe_schema returns the tables, columns, types and foreign-key relations of the database, "
    "and query_readonly runs one SQL SELECT statement and returns columns, rows, row_count, truncated, error and a tool_call_id. "
    "Look the data up with the tools; do not guess. The person asking sees only your final prose answer.\n"
)
# Inspect's names for why a model call stopped, which Hypotrail's projection records in a `model_turn` step.
STOP_REASONS = {"end_turn": "stop", "stop_sequence": "stop", "tool_use": "tool_calls", "max_tokens": "max_tokens", "refusal": "content_filter"}
UNKNOWN_TOOL = "UNKNOWN_TOOL"
INVALID_ARGUMENTS = "INVALID_ARGUMENTS"
# Inspect's `ToolCallError.type` for a call of an unknown tool or with arguments its schema refuses, which Hypotrail's projection copies.
PARSING = "parsing"
SCRIPT_KEYS = ("case_id", "repeat", "turns", "settings")
TURN_KEYS = ("text", "tool_calls", "stop_reason")


@dataclass(frozen=True)
class Limits:
    """The Episode limits: Hypotrail's `EpisodeLimits` defaults (AG-11, and #50 for the output token budget), and the kit's own cap on tool calls."""

    model_turns: int = 6
    # The kit's own cap: Hypotrail's `tool_calls` is not enforceable under Inspect and bounds nothing there.
    tool_call_cap: int = 8
    # Wall-clock time of the Episode, as Inspect's `time_limit` that Hypotrail sets: it bounds every model call in flight, its retries and backoffs included, and is checked before each model turn and each tool call.
    time_seconds: float = 60
    output_token_budget: int = 4_000
    max_output_tokens: int = live.MAX_OUTPUT_TOKENS

    def settings(self) -> dict:
        """Under the names of Hypotrail's `requested_limits` where they overlap; `tool_call_cap` is the kit's own."""
        return {
            "model_turns": self.model_turns,
            "time_seconds": self.time_seconds,
            "output_token_budget": self.output_token_budget,
            "token_budget_metering": "output",
            "max_output_tokens": self.max_output_tokens,
            "parallel_tool_calls": False,
            "tool_call_cap": self.tool_call_cap,
        }


def check_database(workload_dir: Path, database: Path) -> str:
    """The `dataset_id` the Workload's `data-manifest.json` declares for `database`, whose SHA-256 must be the declared one; `WorkloadError` otherwise."""
    try:
        manifest = json.loads((workload_dir / MANIFEST).read_text(encoding="utf-8"))
        sources = manifest["sources"]
    except (OSError, UnicodeDecodeError, ValueError, KeyError, TypeError) as error:
        raise WorkloadError(f"{workload_dir / MANIFEST}: the tool-using agent needs the Workload's data manifest ({error})") from error
    try:
        digest = sql_tool.sha256(Path(database))
    except OSError as error:
        raise WorkloadError(f"{database}: {error}") from error
    for source in sources if isinstance(sources, list) else []:
        if isinstance(source, dict) and source.get("sha256") == digest and isinstance(source.get("dataset_id"), str):
            return source["dataset_id"]
    raise WorkloadError(f"{database}: its SHA-256 {digest} is not a source of {workload_dir / MANIFEST}")


def system_text(workload_dir: Path) -> str:
    try:
        workload = json.loads((workload_dir / "workload.json").read_text(encoding="utf-8"))
        text = workload["configurations"][CONFIGURATION]["system_text"]
    except (OSError, UnicodeDecodeError, ValueError, KeyError, TypeError) as error:
        raise WorkloadError(f"{workload_dir}: no configurations.{CONFIGURATION}.system_text in workload.json ({error})") from error
    if not isinstance(text, str):
        raise WorkloadError(f"{workload_dir}: configurations.{CONFIGURATION}.system_text is not text")
    return text + TOOL_INSTRUCTION


class Stop(Exception):
    """The Episode ends without an answer, for `reason`."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


@dataclass
class Turn:
    completion: live.Completion
    call: live.Call | None


class Episode:
    """One (Case, Repeat): the conversation, its trace and what it spent."""

    def __init__(self, case: Case, repeat: int, limits: Limits):
        self.case, self.repeat, self.limits = case, repeat, limits
        # The Case's frozen history, in order, then its question (`docs/design.md`, section 2.5).
        self.messages: list[dict] = [*live.history_messages(case), {"role": "user", "content": case.question}]
        self.steps: list[dict] = []
        self.turns = 0
        self.tool_calls = 0
        self.started = monotonic()
        self.output_tokens = 0
        self.calls: list[live.Call] = []

    def elapsed(self) -> float:
        return monotonic() - self.started

    def time_left(self) -> float:
        return self.limits.time_seconds - self.elapsed()

    def summary(self) -> dict:
        metadata = {"turns": self.turns, "tool_calls": self.tool_calls, "elapsed_seconds": self.elapsed()}
        if self.calls:
            metadata |= {
                "attempts": sum(call.attempts for call in self.calls),
                "charged_tokens": sum(call.charged_tokens for call in self.calls),
                "charged_usd": sum(call.charged_usd for call in self.calls),
            }
        return metadata


def call_status(result, tool_error: dict | None) -> str:
    """A SQL tool call's generic status: `error` for a call Inspect would fail (`tool_error`) or a result that names an error, `ok` otherwise."""
    return trace.ERROR if tool_error is not None or (isinstance(result, dict) and result.get("error") is not None) else trace.OK


class ToolAgent:
    """The loop of both tool-using adapters; `_ask` gives the next model turn."""

    is_live = False

    def __init__(self, database: Path, dataset_id: str, limits: Limits, caps: sql_tool.QueryCaps = sql_tool.QueryCaps(), traces: trace.Options = trace.Options()):
        self._database, self._limits, self._caps, self._traces = Path(database), limits, caps, traces
        self.settings: dict = {"data_snapshot": dataset_id, "tools": TOOLS} | limits.settings() | traces.settings()

    # The model side, given by each adapter.
    def _ask(self, episode: Episode, max_tokens: int) -> Turn:
        raise NotImplementedError

    def _usage(self, episode: Episode) -> dict | None:
        return None

    def _execute(self, episode: Episode, use: dict) -> tuple[dict, dict | None]:
        """The tool's result and its `tool_error`: None, or `{"type": "parsing"}`, the type Inspect gives a call of an unknown tool or with invalid arguments, its detail in `result.error.code`. A database that cannot be read is a result with `SQL_ERROR`."""
        name, arguments = use["name"], use["input"]
        if name == sql_tool.DESCRIBE_SCHEMA:
            if arguments:
                return {"error": {"code": INVALID_ARGUMENTS, "message": "describe_schema takes no argument"}}, {"type": PARSING}
            return sql_tool.schema_description(self._database), None
        if name == sql_tool.QUERY_READONLY:
            if set(arguments) != {"sql"} or not isinstance(arguments["sql"], str):
                return {"error": {"code": INVALID_ARGUMENTS, "message": "query_readonly takes one argument, sql, a string"}}, {"type": PARSING}
            tool_call_id = f"agentkit-{episode.case.case_id}-{episode.repeat}-{episode.tool_calls}"
            return sql_tool.run_query(self._database, arguments["sql"], tool_call_id, self._caps), None
        return {"error": {"code": UNKNOWN_TOOL, "message": f"there is no tool {name!r}"}}, {"type": PARSING}

    def _fields(self, episode: Episode, status: str, **extra) -> dict:
        fields = {"observation_status": status, **extra, "producer": {"tool_use": PRODUCER_TOOL_USE}, "trace": episode.steps}
        usage = self._usage(episode)
        if usage is not None:
            fields["usage"] = usage
        fields["metadata"] = fields.get("metadata", {}) | episode.summary()
        return fields

    def _failed(self, episode: Episode, reason: str, **metadata) -> dict:
        return self._fields(episode, "failed", metadata={"reason": reason, **metadata})

    def _turn(self, episode: Episode) -> str | None:
        """One model turn and the tools it calls; the final answer's text, or None when the loop goes on. Raises `Stop` at a limit."""
        limits = episode.limits
        if episode.turns >= limits.model_turns:
            raise Stop("turn_limit")
        if episode.turns and episode.elapsed() >= limits.time_seconds:
            raise Stop("time_limit")
        left = limits.output_token_budget - episode.output_tokens
        if left < live.MIN_OUTPUT_TOKENS:
            raise Stop("token_limit")
        bound = min(limits.max_output_tokens, left)
        turn = self._ask(episode, bound)
        completion = turn.completion
        episode.turns += 1
        if turn.call is not None:
            episode.calls.append(turn.call)
            episode.output_tokens += completion.output_tokens
        episode.steps.append({"kind": "model_turn", "turn": episode.turns, "stop_reason": STOP_REASONS.get(completion.stop_reason, "unknown"), "native_stop_reason": completion.stop_reason})
        uses = [block for block in completion.content if block.get("type") == "tool_use"]
        if completion.stop_reason == "tool_use" and uses:
            episode.messages.append({"role": "assistant", "content": list(completion.content)})
            results = []
            for use in uses:
                if episode.tool_calls >= limits.tool_call_cap:
                    raise Stop(TOOL_CALL_CAP)
                episode.tool_calls += 1
                call_step = {"kind": "tool_call", "native_tool_call_id": use["id"], "function": use["name"], "arguments": use["input"]}
                episode.steps.append(call_step)
                if episode.elapsed() >= limits.time_seconds:
                    raise Stop("time_limit")
                started = monotonic()
                result, tool_error = self._execute(episode, use)
                duration_ms = round((monotonic() - started) * 1000, 3)
                content = json.dumps(result, default=str)
                # The call as a generic entry (`trace`), carried by its two steps with the SQL tool's ids: cut or hashed as the run's trace options say; the model is given the whole result.
                shown = json.loads(content)
                entry = trace.record({"step": episode.turns, "tool": use["name"], "arguments": use["input"], "status": call_status(shown, tool_error), "duration_ms": duration_ms, "result": shown}, self._traces)
                call, result_step = trace.pair(entry, use["id"], result.get("tool_call_id"), tool_error)
                call_step.clear()
                call_step.update(call)
                episode.steps.append(result_step)
                results.append({"type": "tool_result", "tool_use_id": use["id"], "content": content} | ({"is_error": True} if tool_error is not None else {}))
            episode.messages.append({"role": "user", "content": results})
            return None
        if uses:
            # Tool calls the turn did not finish (cut by the output bound, or another stop reason): recorded, not run.
            for use in uses:
                episode.steps.append({"kind": "tool_call", "native_tool_call_id": use["id"], "function": use["name"], "arguments": use["input"]})
            raise Stop(self._cut_reason(completion, bound) or "unexpected_stop_reason")
        episode.steps.append({"kind": "final_answer", "text": completion.text})
        reason = self._cut_reason(completion, bound)
        if reason is not None:
            raise Stop(reason)
        return completion.text

    def _cut_reason(self, completion: live.Completion, bound: int) -> str | None:
        """Why a turn's reply is no answer: `live.unusable`, except that a turn cut at a bound the Episode's token budget shrank below the per-turn cap is `token_limit`, the budget's stop (Inspect's, which Hypotrail scores false), not `output_cap`."""
        reason = live.unusable(completion)
        if reason == "output_cap" and bound < self._limits.max_output_tokens:
            return "token_limit"
        return reason

    def answer(self, case: Case, repeat: int) -> Answer | None:
        """The Episode's answer, each line's metadata saying what history its Case was sent (`live.with_history`)."""
        try:
            answer = self._episode(case, repeat)
        except RunStopped as stopped:
            stopped.fields = live.with_history(stopped.fields, case)
            raise
        return None if answer is None else Answer(fields=live.with_history(answer.fields, case))

    def _episode(self, case: Case, repeat: int) -> Answer | None:
        episode = Episode(case, repeat, self._limits)
        while True:
            try:
                text = self._turn(episode)
            except Stop as stop:
                return Answer(fields=self._failed(episode, stop.reason))
            except live.TimeUp as up:
                # The Episode's time ran out during a model call: a `time_limit` line, as Inspect's `time_limit` ends a sample, and the run goes on.
                return Answer(fields=self._timed_out(episode, up))
            except CeilingReached as reached:
                if episode.turns == 0:
                    raise  # never sent: the pair is `missing`
                # The ceiling refuses a later turn of an Episode under way: the pair was attempted.
                raise RunStopped(reached.reason, str(reached), self._failed(episode, reached.reason)) from reached
            except RunStopped as stopped:
                # A turn's call failed: its line keeps the Episode's trace, and what all its calls spent.
                failed = (stopped.fields or {}).get("metadata") or {"reason": stopped.reason}
                prior = episode.summary()
                metadata = failed | {name: prior[name] for name in ("turns", "tool_calls", "elapsed_seconds")}
                for name in ("attempts", "charged_tokens", "charged_usd"):
                    metadata[name] = prior.get(name, 0) + failed.get(name, 0)
                fields = {"observation_status": "failed", "producer": {"tool_use": PRODUCER_TOOL_USE}, "trace": episode.steps, "metadata": metadata}
                if self.is_live:
                    fields["usage"] = self._usage_with(episode, ((stopped.fields or {}).get("usage") or {}).get(self.settings["model"]))
                raise RunStopped(stopped.reason, str(stopped), fields) from stopped
            if text is not None:
                return Answer(fields=self._fields(episode, "produced", raw_answer=text))


    def _timed_out(self, episode: Episode, up: "live.TimeUp") -> dict:
        fields = self._failed(episode, "time_limit")
        metadata = fields["metadata"]
        for name, value in (("attempts", up.attempts), ("charged_tokens", up.charged_tokens), ("charged_usd", up.charged_usd)):
            metadata[name] = metadata.get(name, 0) + value
        if self.is_live:
            spent = {"tokens": 0, "latency_seconds": 0.0, "cost_usd": 0.0} if up.tokens_known else None
            fields["usage"] = self._usage_with(episode, spent)
        return fields

    def _usage_with(self, episode: Episode, failed: dict | None) -> dict:
        """The Episode's usage with what a failed call spent: unknown (`null`) when that call's tokens are."""
        usage = self._usage(episode)[self.settings["model"]]
        if failed is None or failed.get("tokens") is None:
            return {self.settings["model"]: {"tokens": None, "latency_seconds": None, "cost_usd": None}}
        return {self.settings["model"]: {name: (usage[name] or 0) + (failed.get(name) or 0) for name in ("tokens", "latency_seconds", "cost_usd")}}


class ScriptExhausted(Stop):
    def __init__(self):
        super().__init__("script_exhausted")


def _script_turn(turn, where: str) -> dict:
    if not isinstance(turn, dict) or not set(turn) <= set(TURN_KEYS) or not turn:
        raise FixtureError(f"{where}: a turn is an object of {', '.join(TURN_KEYS)}", "a script turn is malformed")
    calls = turn.get("tool_calls", [])
    if not isinstance(calls, list) or not all(isinstance(call, dict) and isinstance(call.get("name"), str) and isinstance(call.get("input"), dict) and set(call) == {"name", "input"} for call in calls):
        raise FixtureError(f"{where}: tool_calls is a list of {{name, input}}", "a script turn's tool_calls is malformed")
    if not isinstance(turn.get("text", ""), str) or not isinstance(turn.get("stop_reason", ""), str):
        raise FixtureError(f"{where}: text and stop_reason are strings", "a script turn is malformed")
    if calls and turn.get("stop_reason", "tool_use") != "tool_use":
        raise FixtureError(f"{where}: a turn with tool_calls stops for tool_use", "a script turn with tool_calls has another stop_reason")
    return turn


def read_script(script: Path) -> tuple[dict[tuple[str, int], list[dict]], dict | None]:
    """The model turns an authored script holds for each (Case, Repeat), and the settings every line declares (None when none does); `FixtureError` or `WorkloadError` for a malformed script."""
    turns: dict[tuple[str, int], list[dict]] = {}
    declared = []
    for row in read_json_lines(script):
        key = (row.get("case_id"), row.get("repeat"))
        where = f"{script}: {key!r}"
        if not isinstance(key[0], str) or type(key[1]) is not int or key in turns or not set(row) <= set(SCRIPT_KEYS):
            raise FixtureError(f"{where}: each line is an object of {', '.join(SCRIPT_KEYS)}, with a case_id and a repeat, once per pair", f"{script}: each line needs a case_id and a repeat, once per pair")
        if not isinstance(row.get("turns"), list) or not row["turns"]:
            raise FixtureError(f"{where}: the line has no turns", f"{script}: a line has no turns")
        turns[key] = [_script_turn(turn, where) for turn in row["turns"]]
        declared.append(row.get("settings"))
    if any(item != declared[0] for item in declared):
        raise WorkloadError(f"{script}: the lines do not declare the same settings")
    if declared and declared[0] is not None:
        if not isinstance(declared[0], dict) or not all(isinstance(value, (str, int, float, bool)) or value is None for value in declared[0].values()):
            raise WorkloadError(f"{script}: settings is a flat object")
        return turns, declared[0]
    return turns, None


class ScriptedToolAgent(ToolAgent):
    """Plays the model turns of an authored script; its tool calls run for real. A pair the script holds no line for is `missing` (`no_answer`)."""

    name = SCRIPTED_NAME

    def __init__(self, script: Path, database: Path, dataset_id: str, limits: Limits, traces: trace.Options = trace.Options()):
        super().__init__(database, dataset_id, limits, traces=traces)
        self._turns, declared = read_script(script)
        # The loop holds a follow-up Case's history before its question; a script may declare otherwise, and is then held to it (`check_cases`).
        self.settings = {"history_source": SCRIPTED} | (declared or {}) | self.settings
        self._script = script

    def check_cases(self, cases: list[Case]) -> None:
        """A script that declares `history_source` `none` holds no line for a Case with a history."""
        check_declared_history(self.settings.get("history_source"), cases, lambda case_id: any(key[0] == case_id for key in self._turns), str(self._script))

    def _ask(self, episode: Episode, max_tokens: int) -> Turn:
        turns = self._turns[(episode.case.case_id, episode.repeat)]
        if episode.turns >= len(turns):
            raise ScriptExhausted()
        turn = turns[episode.turns]
        content = ([{"type": "text", "text": turn["text"]}] if "text" in turn else []) + [
            {"type": "tool_use", "id": f"toolu_scripted_{episode.turns + 1}_{index}", "name": call["name"], "input": call["input"]}
            for index, call in enumerate(turn.get("tool_calls", []), start=1)
        ]
        stop_reason = turn.get("stop_reason", "tool_use" if turn.get("tool_calls") else "end_turn")
        return Turn(live.Completion(turn.get("text", ""), 0, 0, stop_reason, 0, tuple(content)), None)

    def answer(self, case: Case, repeat: int) -> Answer | None:
        if (case.case_id, repeat) not in self._turns:
            return None
        return super().answer(case, repeat)


def _valid_tool_uses(completion: live.Completion) -> bool:
    return all(
        isinstance(block.get("id"), str) and isinstance(block.get("name"), str) and isinstance(block.get("input"), dict)
        for block in completion.content if block.get("type") == "tool_use"
    )


class LiveToolAgent(ToolAgent):
    """Asks an Anthropic model, through `live.Meter`: each model turn is a call of the ceiling, retried as the `live` adapter's are."""

    name = LIVE_NAME
    is_live = True

    def __init__(self, model: str, client, system: str, database: Path, dataset_id: str, limits: Limits, traces: trace.Options = trace.Options()):
        super().__init__(database, dataset_id, limits, traces=traces)
        self.settings = {"model": model, "configuration": LIVE_CONFIGURATION, "system_text_sha256": hashlib.sha256(system.encode("utf-8")).hexdigest(), "history_source": SCRIPTED} | self.settings
        self._model, self._client, self._system = model, client, system
        # By its model id only (`budget.MODEL_ADAPTERS`).
        self.budget_names = (model,)
        self.meter: live.Meter | None = None

    def bind(self, terms: Terms) -> None:
        """The budget's terms for this invocation, given by the harness before the first call."""
        self.meter = live.Meter.under(self._model, terms)

    def answer(self, case: Case, repeat: int) -> Answer | None:
        if self.meter.priced:
            return super().answer(case, repeat)
        try:
            answer = super().answer(case, repeat)
        except RunStopped as stopped:
            stopped.fields = live.unpriced_fields(stopped.fields)
            raise
        return None if answer is None else Answer(fields=live.unpriced_fields(answer.fields))

    def _ask(self, episode: Episode, max_tokens: int) -> Turn:
        body = {
            "model": self._model,
            "system": self._system,
            "messages": episode.messages,
            "tools": list(sql_tool.DECLARATIONS),
            "tool_choice": {"type": "auto", "disable_parallel_tool_use": True},
        }
        input_bound = len(json.dumps(body).encode("utf-8")) + live.FRAMING_TOKENS
        label = f"{episode.case.case_id}, turn {episode.turns + 1}"
        call = self.meter.attempt(
            lambda most: self._client.send(body | {"max_tokens": most}, seconds=max(0.0, episode.time_left())),
            input_bound, label, max_tokens, time_left=episode.time_left,
        )
        if not _valid_tool_uses(call.completion):
            # The reply came back with its usage: its tokens are the Episode's, and its tool calls are recorded, not run.
            episode.calls.append(call)
            episode.turns += 1
            episode.output_tokens += call.completion.output_tokens
            episode.steps.append({"kind": "model_turn", "turn": episode.turns, "stop_reason": STOP_REASONS.get(call.completion.stop_reason, "unknown"), "native_stop_reason": call.completion.stop_reason})
            for block in call.completion.content:
                if block.get("type") == "tool_use":
                    episode.steps.append({"kind": "tool_call", "native_tool_call_id": block.get("id"), "function": block.get("name"), "arguments": block.get("input")})
            malformed = live.MalformedReply("a tool_use block has no id, name or input object")
            # Already counted in `episode.calls`: the stop adds nothing to the Episode's attempts, charges or tokens.
            raise RunStopped(live.MALFORMED_REPLY, str(malformed), {
                "observation_status": "failed",
                "usage": {self._model: {"tokens": 0, "latency_seconds": 0.0, "cost_usd": 0.0}},
                "metadata": {"reason": live.MALFORMED_REPLY, "error": f"MalformedReply: {malformed}", "attempts": 0, "charged_tokens": 0, "charged_usd": 0.0},
            })
        return Turn(call.completion, call)

    def _usage(self, episode: Episode) -> dict:
        calls = episode.calls
        return {self._model: {
            "tokens": sum(call.tokens for call in calls) if calls else None,
            "latency_seconds": sum(call.latency_seconds for call in calls) if calls else None,
            "cost_usd": sum(call.cost_usd for call in calls) if calls else None,
        }}


def build_scripted(script: Path, workload_dir: Path, database: Path, limits: Limits = Limits(), traces: trace.Options = trace.Options()) -> ScriptedToolAgent:
    return ScriptedToolAgent(script, database, check_database(workload_dir, database), limits, traces)


def build_live(*, live_flag: bool, model: str | None, environ, workload_dir: Path, database: Path, limits: Limits = Limits(), traces: trace.Options = trace.Options()) -> LiveToolAgent:
    """The live tool-using adapter, or `LiveRefused` (or `WorkloadError`) before any call. The harness binds it to the budget's terms for its model before its first call."""
    key = live.check_request(live=live_flag, model=model, environ=environ, what="the live tool-using agent")
    dataset_id = check_database(workload_dir, database)
    return LiveToolAgent(model, live.AnthropicClient(key), system_text(workload_dir), database, dataset_id, limits, traces)
