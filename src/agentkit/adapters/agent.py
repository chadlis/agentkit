"""The tool-using agent (`docs/design.md`, section 5, "The tool-using agent"): a model answers each Case in a loop of turns, with the read-only SQL tools of `sql_tool` on the Workload's database, bounded by its Episode limits and, live, by the live ceiling.

Two adapters share the loop. `scripted-tools` plays the model turns an authored script holds for a Case, with no model: its tool calls run for real on the database. `live-tools` asks an Anthropic model, opt-in, as the `live` adapter does, through the same `live.Meter` (timeouts, retries, the ceiling over every attempt). Each answer records every model turn, tool call and tool result in `trace`, in the steps of Hypotrail's projection of an Inspect log (`src/hypotrail/agentic/projection.py`), so that `import agent` keeps them.

The loop is written here, with the standard library: Inspect, which runs Hypotrail's own Chinook agent, is not a dependency of the kit."""

import json
from dataclasses import dataclass
from pathlib import Path
from time import monotonic

from agentkit.adapters import RunStopped, live, sql_tool
from agentkit.adapters.scripted import Answer, FixtureError
from agentkit.budget import Ceiling, CeilingReached
from agentkit.cases import Case, WorkloadError, read_cases, read_json_lines

__all__ = ["Limits", "build_live", "build_scripted", "check_database", "read_cases"]

SCRIPTED_NAME = "scripted-tools"
LIVE_NAME = "live-tools"
NAMES = (SCRIPTED_NAME, LIVE_NAME)
ORIGINS = {SCRIPTED_NAME: "authored_fixture", LIVE_NAME: live.ORIGIN}
MANIFEST = "data-manifest.json"
CONFIGURATION = "external"
TOOLS = f"{sql_tool.DESCRIBE_SCHEMA},{sql_tool.QUERY_READONLY}"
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
SCRIPT_KEYS = ("case_id", "repeat", "turns", "settings")
TURN_KEYS = ("text", "tool_calls", "stop_reason")


@dataclass(frozen=True)
class Limits:
    """The Episode limits: Hypotrail's `EpisodeLimits` defaults (AG-11, and #50 for the output token budget)."""

    model_turns: int = 6
    tool_calls: int = 8
    # Working time: model attempts and tool runs, without the backoffs between retries.
    time_seconds: float = 60
    output_token_budget: int = 4_000
    max_output_tokens: int = live.MAX_OUTPUT_TOKENS

    def settings(self) -> dict:
        return {
            "max_model_turns": self.model_turns,
            "max_tool_calls": self.tool_calls,
            "max_working_seconds": self.time_seconds,
            "output_token_budget": self.output_token_budget,
            "max_output_tokens": self.max_output_tokens,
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
        self.messages: list[dict] = [{"role": "user", "content": case.question}]
        self.steps: list[dict] = []
        self.turns = 0
        self.tool_calls = 0
        self.working = 0.0
        self.output_tokens = 0
        self.calls: list[live.Call] = []

    def summary(self) -> dict:
        metadata = {"turns": self.turns, "tool_calls": self.tool_calls, "working_seconds": self.working}
        if self.calls:
            metadata |= {
                "attempts": sum(call.attempts for call in self.calls),
                "charged_tokens": sum(call.charged_tokens for call in self.calls),
                "charged_usd": sum(call.charged_usd for call in self.calls),
            }
        return metadata


class ToolAgent:
    """The loop of both tool-using adapters; `_ask` gives the next model turn."""

    is_live = False

    def __init__(self, database: Path, dataset_id: str, limits: Limits, caps: sql_tool.QueryCaps = sql_tool.QueryCaps()):
        self._database, self._limits, self._caps = Path(database), limits, caps
        self.settings: dict = {"data_snapshot": dataset_id, "tools": TOOLS} | limits.settings()

    # The model side, given by each adapter.
    def _ask(self, episode: Episode, max_tokens: int) -> Turn:
        raise NotImplementedError

    def _usage(self, episode: Episode) -> dict | None:
        return None

    def _execute(self, episode: Episode, use: dict) -> tuple[dict, dict | None]:
        """The tool's result and its `tool_error` (None, or the kind of error that made the call not a call of a known tool with valid arguments)."""
        name, arguments = use["name"], use["input"]
        if name == sql_tool.DESCRIBE_SCHEMA:
            return sql_tool.schema_description(self._database), None
        if name == sql_tool.QUERY_READONLY:
            if set(arguments) != {"sql"} or not isinstance(arguments["sql"], str):
                return {"error": {"code": INVALID_ARGUMENTS, "message": "query_readonly takes one argument, sql, a string"}}, {"type": INVALID_ARGUMENTS}
            tool_call_id = f"agentkit-{episode.case.case_id}-{episode.repeat}-{episode.tool_calls}"
            return sql_tool.run_query(self._database, arguments["sql"], tool_call_id, self._caps), None
        return {"error": {"code": UNKNOWN_TOOL, "message": f"there is no tool {name!r}"}}, {"type": UNKNOWN_TOOL}

    def _fields(self, episode: Episode, status: str, **extra) -> dict:
        fields = {"observation_status": status, **extra, "trace": episode.steps}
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
        if episode.turns and episode.working >= limits.time_seconds:
            raise Stop("time_limit")
        left = limits.output_token_budget - episode.output_tokens
        if left < live.MIN_OUTPUT_TOKENS:
            raise Stop("token_limit")
        turn = self._ask(episode, min(limits.max_output_tokens, left))
        completion = turn.completion
        episode.turns += 1
        if turn.call is not None:
            episode.calls.append(turn.call)
            episode.working += turn.call.latency_seconds
            episode.output_tokens += completion.output_tokens
        episode.steps.append({"kind": "model_turn", "turn": episode.turns, "stop_reason": STOP_REASONS.get(completion.stop_reason, "unknown"), "native_stop_reason": completion.stop_reason})
        uses = [block for block in completion.content if block.get("type") == "tool_use"]
        if completion.stop_reason == "tool_use" and uses:
            episode.messages.append({"role": "assistant", "content": list(completion.content)})
            results = []
            for use in uses:
                if episode.tool_calls >= limits.tool_calls:
                    raise Stop("tool_call_limit")
                episode.tool_calls += 1
                episode.steps.append({"kind": "tool_call", "native_tool_call_id": use["id"], "function": use["name"], "arguments": use["input"]})
                started = monotonic()
                result, tool_error = self._execute(episode, use)
                episode.working += monotonic() - started
                content = json.dumps(result, default=str)
                episode.steps.append({"kind": "tool_result", "native_tool_call_id": use["id"], "app_tool_call_id": result.get("tool_call_id"), "result": json.loads(content), "tool_error": tool_error})
                results.append({"type": "tool_result", "tool_use_id": use["id"], "content": content} | ({"is_error": True} if tool_error is not None else {}))
            episode.messages.append({"role": "user", "content": results})
            return None
        episode.steps.append({"kind": "final_answer", "text": completion.text})
        reason = live.unusable(completion)
        if reason is not None:
            raise Stop(reason)
        return completion.text

    def answer(self, case: Case, repeat: int) -> Answer | None:
        episode = Episode(case, repeat, self._limits)
        while True:
            try:
                text = self._turn(episode)
            except Stop as stop:
                return Answer(fields=self._failed(episode, stop.reason))
            except CeilingReached as reached:
                if episode.turns == 0:
                    raise  # never sent: the pair is `missing`
                # The ceiling refuses a later turn of an Episode under way: the pair was attempted.
                raise RunStopped(reached.reason, str(reached), self._failed(episode, reached.reason)) from reached
            except RunStopped as stopped:
                # A turn's call failed: its line keeps the Episode's trace, and what all its calls spent.
                failed = (stopped.fields or {}).get("metadata") or {"reason": stopped.reason}
                prior = episode.summary()
                metadata = failed | {name: prior[name] for name in ("turns", "tool_calls", "working_seconds")}
                for name in ("attempts", "charged_tokens", "charged_usd"):
                    metadata[name] = prior.get(name, 0) + failed.get(name, 0)
                fields = {"observation_status": "failed", "trace": episode.steps, "metadata": metadata}
                if self.is_live:
                    # The failed call's tokens are unknown, so the Episode's are.
                    fields["usage"] = {self.settings["model"]: {"tokens": None, "latency_seconds": None, "cost_usd": None}}
                raise RunStopped(stopped.reason, str(stopped), fields) from stopped
            if text is not None:
                return Answer(fields=self._fields(episode, "produced", raw_answer=text))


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
    return turn


class ScriptedToolAgent(ToolAgent):
    """Plays the model turns of an authored script; its tool calls run for real. A pair the script holds no line for is `missing` (`no_answer`)."""

    name = SCRIPTED_NAME

    def __init__(self, script: Path, database: Path, dataset_id: str, limits: Limits):
        super().__init__(database, dataset_id, limits)
        self._turns: dict[tuple[str, int], list[dict]] = {}
        declared = []
        for row in read_json_lines(script):
            key = (row.get("case_id"), row.get("repeat"))
            where = f"{script}: {key!r}"
            if not isinstance(key[0], str) or type(key[1]) is not int or key in self._turns or not set(row) <= set(SCRIPT_KEYS):
                raise FixtureError(f"{where}: each line is an object of {', '.join(SCRIPT_KEYS)}, with a case_id and a repeat, once per pair", f"{script}: each line needs a case_id and a repeat, once per pair")
            if not isinstance(row.get("turns"), list) or not row["turns"]:
                raise FixtureError(f"{where}: the line has no turns", f"{script}: a line has no turns")
            self._turns[key] = [_script_turn(turn, where) for turn in row["turns"]]
            declared.append(row.get("settings"))
        if any(item != declared[0] for item in declared):
            raise WorkloadError(f"{script}: the lines do not declare the same settings")
        if declared and declared[0] is not None:
            if not isinstance(declared[0], dict):
                raise WorkloadError(f"{script}: settings is a flat object")
            self.settings = declared[0] | self.settings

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

    def __init__(self, model: str, ceiling: Ceiling, price, client, system: str, database: Path, dataset_id: str, limits: Limits):
        super().__init__(database, dataset_id, limits)
        self.settings = {"model": model, "configuration": CONFIGURATION} | self.settings
        self._model, self._client, self._system = model, client, system
        self.meter = live.Meter(model, ceiling, price)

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
        call = self.meter.attempt(lambda most: self._client.send(body | {"max_tokens": most}), input_bound, label, max_tokens)
        if not _valid_tool_uses(call.completion):
            episode.calls.append(call)
            malformed = live.MalformedReply("a tool_use block has no id, name or input object")
            raise RunStopped(live.MALFORMED_REPLY, str(malformed), {"observation_status": "failed", "metadata": {"reason": live.MALFORMED_REPLY, "error": f"MalformedReply: {malformed}", "attempts": 0, "charged_tokens": 0, "charged_usd": 0.0}})
        return Turn(call.completion, call)

    def _usage(self, episode: Episode) -> dict:
        calls = episode.calls
        return {self._model: {
            "tokens": sum(call.tokens for call in calls) if calls else None,
            "latency_seconds": sum(call.latency_seconds for call in calls) if calls else None,
            "cost_usd": sum(call.cost_usd for call in calls) if calls else None,
        }}


def build_scripted(script: Path, workload_dir: Path, database: Path, limits: Limits = Limits()) -> ScriptedToolAgent:
    return ScriptedToolAgent(script, database, check_database(workload_dir, database), limits)


def build_live(*, live_flag: bool, model: str | None, environ, ceiling: Ceiling, price_of, workload_dir: Path, database: Path, limits: Limits = Limits()) -> LiveToolAgent:
    """The live tool-using adapter, or `LiveRefused` (or `WorkloadError`) before any call."""
    key = live.check_request(live=live_flag, model=model, environ=environ, what="the live tool-using agent")
    dataset_id = check_database(workload_dir, database)
    return LiveToolAgent(model, ceiling, price_of(model), live.AnthropicClient(key), system_text(workload_dir), database, dataset_id, limits)
