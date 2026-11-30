"""The `external` adapter: asks a team's own assistant, outside the kit's process, through one contract, `agent-call/1` (`contracts/agent-call-1/`; `docs/design.md`, section 5, "The external adapter").

Three forms share the contract:
- `command`: a long-lived process, started at the run's first call and once per run, given one request line on stdin and answering one reply line on stdout per call;
- `http`: one POST of the request to the given URL per call, which gets the reply as its body, within a maximal delay;
- `python`: an importable class, `module:Class`, with a `name` and `answer(case, repeat) -> Answer | None`, whose `case` holds the request's fields and whose `Answer.fields` is the reply.

The request holds the Case's question and history, the Configuration and its system text when one is declared, and the run's settings: never a Reference, since `cases.py` never reads one. A call that times out, a reply that cannot be read or does not follow the contract, an error status, a process that ended and a call that returns nothing each give a `failed` line with its reason, never a crash. Every call is counted by the budget before it is made, a failed one included (`budget.Allowance`, under the adapter's own entry `external`). The kit itself reads no provider key and makes no network call: the `http` form posts only to its URL, with no proxy and no redirect, and the `command` form's process does not inherit the kit's own key variable."""

import hashlib
import http.client
import importlib
import json
import math
import os
import select
import shlex
import ssl
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from time import monotonic

from agentkit import trace
from agentkit.adapters import live
from agentkit.adapters.scripted import Answer
from agentkit.budget import Allowance, CeilingReached, Terms
from agentkit.cases import SCRIPTED, Case, Turn, WorkloadError

NAME = "external"
ORIGIN = live.ORIGIN
AGENT_CALL = "agent-call/1"
COMMAND, HTTP, PYTHON = "command", "http", "python"
FORMS = (COMMAND, HTTP, PYTHON)
# The most one call may take, in seconds, when the run gives no --timeout. A duration cap of the budget shortens it to what is left.
DEFAULT_TIMEOUT = 60.0
# A reply longer than this is not read: the call fails `malformed_reply`.
MAX_REPLY_BYTES = 16 * 1024 * 1024
# The entry of a line's `usage`: the assistant as a whole, whatever models it called.
USAGE_ENTRY = "assistant"

# The reasons of a `failed` line the kit gives, `metadata.failed_by` `agentkit`; a reply the assistant fails itself keeps its own `failure_reason`, `failed_by` `assistant`.
TIMEOUT = "timeout"
MALFORMED_REPLY = "malformed_reply"
NO_REPLY = "no_reply"
HTTP_STATUS = "http_status"
ASSISTANT_EXITED = "assistant_exited"
ASSISTANT_UNAVAILABLE = "assistant_unavailable"
ASSISTANT_ERROR = "assistant_error"

REQUEST_KEYS = ("schema_version", "case_id", "repeat", "question", "history", "configuration", "system_text", "settings")
RESPONSE_KEYS = frozenset({"schema_version", "case_id", "repeat", "observation_status", "raw_answer", "failure_reason", "trace", "usage", "settings"})
USAGE_KEYS = ("calls", "input_tokens", "output_tokens")
ROLES = ("user", "assistant")


class ExternalError(WorkloadError):
    """The external adapter cannot be built from its options: invalid input, refused before anything is recorded."""


@dataclass(frozen=True)
class ExternalCase:
    """What the `python` form's `answer` receives as its `case`: the fields of the request, nothing else of the Case."""

    case_id: str
    question: str
    history: tuple = ()
    configuration: str | None = None
    system_text: str | None = None
    settings: dict = field(default_factory=dict)


class CallFailed(Exception):
    """One call gave no reply the kit can use: the pair is a `failed` line with `reason`."""

    def __init__(self, reason: str, detail: str, **metadata):
        super().__init__(detail)
        self.reason, self.detail, self.metadata = reason, detail, metadata


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def history(case: Case) -> list[dict]:
    """The Case's frozen history, `{role, text}` turns in order, as `cases.py` read it from the Workload (`docs/design.md`, section 2.5); empty for a Case without one. Only each turn's role and text: never its source, never a Reference."""
    turns = []
    for turn in case.history:
        if not isinstance(turn, Turn) or turn.role not in ROLES or not isinstance(turn.text, str):
            raise WorkloadError(f"{case.case_id}: a history turn is {{role: user or assistant, text}}")
        turns.append({"role": turn.role, "text": turn.text})
    return turns


def build_request(case: Case, repeat: int, settings: dict, configuration: str | None = None, system_text: str | None = None) -> dict:
    """The `agent-call/1` request for (Case, Repeat): built from the Case's id, question and history only, so that no Reference can reach it."""
    request = {"schema_version": AGENT_CALL, "case_id": case.case_id, "repeat": repeat}
    if configuration is not None:
        request |= {"configuration": configuration, "system_text": system_text}
    # Written in the order the assistant is to read them: the system text, the history, then the question.
    return request | {"history": history(case), "question": case.question, "settings": dict(settings)}


def _count(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _scalar(value) -> bool:
    return value is None or isinstance(value, (str, bool, int)) or (isinstance(value, float) and math.isfinite(value))


def check_reply(reply, case_id: str, repeat: int) -> dict:
    """`reply` when it is an `agent-call/1` reply for (case_id, repeat); `CallFailed` (`malformed_reply`) with what is wrong otherwise. The same rules as `response.schema.json`, with the standard library."""

    def bad(why: str):
        raise CallFailed(MALFORMED_REPLY, f"the reply {why}")

    if not isinstance(reply, dict):
        bad("is not a JSON object")
    unknown = sorted(set(reply) - RESPONSE_KEYS)
    if unknown:
        bad(f"has keys agent-call/1 does not hold: {', '.join(unknown)}")
    if "schema_version" in reply and reply["schema_version"] != AGENT_CALL:
        bad(f"is not {AGENT_CALL}")
    if ("case_id" in reply and reply["case_id"] != case_id) or ("repeat" in reply and (not _count(reply["repeat"]) or reply["repeat"] != repeat)):
        bad("answers another (Case, Repeat)")
    status = reply.get("observation_status")
    if status == "produced":
        if not isinstance(reply.get("raw_answer"), str) or "failure_reason" in reply:
            bad("is produced without a raw_answer text, or with a failure_reason")
    elif status == "failed":
        if not isinstance(reply.get("failure_reason"), str) or not reply["failure_reason"] or "raw_answer" in reply:
            bad("is failed without a failure_reason, or with a raw_answer")
    else:
        bad("has no observation_status produced or failed")
    steps = reply.get("trace", [])
    if not isinstance(steps, list):
        bad("has a trace that is not a list of tool-trace/1 entries")
    for position, entry in enumerate(steps, start=1):
        why = trace.check_entry(entry)
        if why is not None:
            bad(f"has a trace whose entry {position} is not a tool-trace/1 entry: it {why}")
    usage = reply.get("usage", {name: None for name in USAGE_KEYS})
    if (
        not isinstance(usage, dict) or not set(USAGE_KEYS) <= set(usage) <= {*USAGE_KEYS, "cost"}
        or not all(usage[name] is None or _count(usage[name]) for name in USAGE_KEYS)
        or not (usage.get("cost") is None or (isinstance(usage["cost"], (int, float)) and not isinstance(usage["cost"], bool) and math.isfinite(usage["cost"]) and usage["cost"] >= 0))
    ):
        bad("has a usage that is not {calls, input_tokens, output_tokens, cost}, each a non-negative number or null")
    settings = reply.get("settings", {})
    if not isinstance(settings, dict) or not all(isinstance(key, str) and key and _scalar(value) for key, value in settings.items()):
        bad("has settings that are not a flat object")
    try:
        # What the ledger and the export will write: strict JSON, so a value a Python class returns that JSON cannot hold, or a NaN, fails the call here and not the run later.
        json.dumps(reply, allow_nan=False)
    except (TypeError, ValueError, RecursionError) as error:
        bad(f"holds a value JSON cannot write: {type(error).__name__}")
    return reply


def _no_constant(name: str):
    raise ValueError(f"{name} is not JSON")


def parse_reply(body: bytes):
    """The JSON a reply's bytes hold; `CallFailed` for nothing (`no_reply`) or for what is not JSON (`malformed_reply`)."""
    if not body.strip():
        raise CallFailed(NO_REPLY, "the call returned nothing")
    try:
        return json.loads(body.decode("utf-8"), parse_constant=_no_constant)
    except (UnicodeDecodeError, ValueError, RecursionError) as error:
        raise CallFailed(MALFORMED_REPLY, f"the reply is not JSON: {type(error).__name__}") from error


def child_environment(environ=None) -> dict:
    """The environment of the `command` form's process: the kit's, without the kit's own provider key variable."""
    return {key: value for key, value in (os.environ if environ is None else environ).items() if key != live.KEY_VARIABLE}


class CommandAssistant:
    """The `command` form: one process for the run, started at its first call, one JSON line each way per call. POSIX only (`select` on pipes)."""

    form = COMMAND

    def __init__(self, command: str):
        try:
            self.argv = shlex.split(command)
        except ValueError as error:
            raise ExternalError(f"--command cannot be split into arguments: {error}") from error
        if not self.argv:
            raise ExternalError("--command is empty")
        self.target = command
        self.producer = COMMAND
        self._process: subprocess.Popen | None = None
        self._ended = False
        self._buffer = b""

    def _start(self) -> None:
        try:
            self._process = subprocess.Popen(self.argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=child_environment(), bufsize=0)
        except OSError as error:
            self._ended = True
            raise CallFailed(ASSISTANT_UNAVAILABLE, f"the command could not start: {type(error).__name__}") from error
        os.set_blocking(self._process.stdin.fileno(), False)

    def _end(self) -> None:
        """Kills the process: a call it did not answer in time would answer the next one."""
        self._ended = True
        if self._process is not None and self._process.poll() is None:
            self._process.kill()
            self._process.wait()

    def call(self, request: dict, seconds: float) -> bytes:
        if self._ended:
            raise CallFailed(ASSISTANT_EXITED, "the command's process has ended")
        if self._process is None:
            self._start()
        deadline = monotonic() + seconds
        out = (json.dumps(request, ensure_ascii=False) + "\n").encode("utf-8")
        stdin, stdout = self._process.stdin.fileno(), self._process.stdout.fileno()
        if not self._buffer and select.select([stdout], [], [], 0)[0]:
            self._buffer = os.read(stdout, 65536)
            if not self._buffer:
                self._end()
                raise CallFailed(ASSISTANT_EXITED, "the command's process closed its output")
        if self._buffer:
            # Output that answers no request: every later reply would be read for the wrong pair.
            self._end()
            raise CallFailed(MALFORMED_REPLY, "the command's process wrote output that answers no request")
        while out or b"\n" not in self._buffer:
            left = deadline - monotonic()
            if left <= 0:
                self._end()
                raise CallFailed(TIMEOUT, f"no reply within {seconds:g} seconds")
            readable, writable, _ = select.select([stdout], [stdin] if out else [], [], left)
            if writable:
                try:
                    out = out[os.write(stdin, out):]
                except BlockingIOError:
                    pass
                except OSError as error:
                    self._end()
                    raise CallFailed(ASSISTANT_EXITED, f"the command's process does not read its input: {type(error).__name__}") from error
            if readable:
                chunk = os.read(stdout, 65536)
                if not chunk:
                    self._end()
                    raise CallFailed(ASSISTANT_EXITED, "the command's process closed its output")
                self._buffer += chunk
                if len(self._buffer) > MAX_REPLY_BYTES and b"\n" not in self._buffer:
                    self._end()
                    raise CallFailed(MALFORMED_REPLY, f"the reply is longer than {MAX_REPLY_BYTES} bytes")
        line, _, self._buffer = self._buffer.partition(b"\n")
        return line

    def close(self) -> None:
        """Closes the process's input and waits for it to end, briefly; kills it otherwise."""
        if self._process is None:
            return
        try:
            self._process.stdin.close()
        except OSError:
            pass
        try:
            self._process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self._end()
        self._process.stdout.close()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect is not followed: the call goes to the given URL only, and a 3xx is an error status."""

    def redirect_request(self, *args, **kwargs):
        return None


class HttpAssistant:
    """The `http` form: one POST of the request per call to the URL, and nothing else: no proxy of the environment, no redirect."""

    form = HTTP

    def __init__(self, url: str):
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise ExternalError("--url is an http or https URL with a host")
        self.target = url
        self.producer = HTTP
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect(), urllib.request.HTTPSHandler(context=ssl.create_default_context()))

    def call(self, request: dict, seconds: float) -> bytes:
        message = urllib.request.Request(
            self.target, data=json.dumps(request, ensure_ascii=False).encode("utf-8"), method="POST",
            headers={"content-type": "application/json", "accept": "application/json"},
        )

        def attempt() -> bytes:
            with self._opener.open(message, timeout=seconds) as response:
                return response.read(MAX_REPLY_BYTES + 1)

        try:
            body = live.within_deadline(attempt, seconds)
        except urllib.error.HTTPError as error:
            error.close()
            raise CallFailed(HTTP_STATUS, f"the URL answered HTTP {error.code}", http_status=error.code) from error
        except (OSError, http.client.HTTPException) as error:
            cause = error.reason if isinstance(error, urllib.error.URLError) and isinstance(error.reason, BaseException) else error
            if isinstance(cause, TimeoutError):
                raise CallFailed(TIMEOUT, f"no reply within {seconds:g} seconds") from error
            raise CallFailed(ASSISTANT_UNAVAILABLE, f"the URL could not be reached: {type(cause).__name__}") from error
        if len(body) > MAX_REPLY_BYTES:
            raise CallFailed(MALFORMED_REPLY, f"the reply is longer than {MAX_REPLY_BYTES} bytes")
        return body

    def close(self) -> None:
        pass


class PythonAssistant:
    """The `python` form: `module:Class`, imported and built once, with no argument. It runs in the kit's process: no timeout is applied to it."""

    form = PYTHON

    def __init__(self, spec: str):
        module_name, _, class_name = spec.partition(":")
        if not module_name or not class_name.isidentifier():
            raise ExternalError("--python is module:Class")
        try:
            assistant = getattr(importlib.import_module(module_name), class_name)()
        except Exception as error:  # the team's module: whatever it raises is invalid input
            raise ExternalError(f"--python {spec}: the class cannot be imported and built: {type(error).__name__}: {error}") from error
        if not isinstance(getattr(assistant, "name", None), str) or not assistant.name or not callable(getattr(assistant, "answer", None)):
            raise ExternalError(f"--python {spec}: the class has no name text and no answer(case, repeat)")
        self.target = spec
        self.producer = assistant.name
        self._assistant = assistant

    def call(self, request: dict, seconds: float):
        case = ExternalCase(request["case_id"], request["question"], tuple(request["history"]), request.get("configuration"), request.get("system_text"), request["settings"])
        try:
            answer = self._assistant.answer(case, request["repeat"])
        except Exception as error:  # the team's code: a failed line, never a crash
            raise CallFailed(ASSISTANT_ERROR, f"answer raised {type(error).__name__}") from error
        if answer is None:
            raise CallFailed(NO_REPLY, "the call returned nothing")
        if not isinstance(answer, Answer):
            raise CallFailed(MALFORMED_REPLY, "answer returned neither an Answer nor None")
        return answer.fields

    def close(self) -> None:
        pass


def configuration_text(workload_dir: Path, name: str) -> str:
    """The system text the Workload declares for the Configuration `name`."""
    try:
        text = json.loads((workload_dir / "workload.json").read_text(encoding="utf-8"))["configurations"][name]["system_text"]
    except (OSError, UnicodeDecodeError, ValueError, KeyError, TypeError) as error:
        raise ExternalError(f"{workload_dir}: no configurations.{name}.system_text in workload.json ({type(error).__name__})") from error
    if not isinstance(text, str):
        raise ExternalError(f"{workload_dir}: configurations.{name}.system_text is not text")
    return text


class ExternalAdapter:
    """The adapter over one of the three forms. Budgeted by its own name: it has no model (`budget.json`, `unpriced.external`)."""

    name = NAME
    is_live = True
    budget_names = (NAME,)

    def __init__(self, assistant, timeout: float = DEFAULT_TIMEOUT, configuration: str | None = None, system_text: str | None = None, traces: trace.Options = trace.Options()):
        if not (isinstance(timeout, (int, float)) and math.isfinite(timeout) and timeout > 0):
            raise ExternalError("--timeout is a number of seconds above 0")
        self._assistant, self._timeout = assistant, float(timeout)
        self._configuration, self._system_text = configuration, system_text
        # What the export declares: the adapter, its form, the producer, and the SHA-256 of the command, URL or module:Class, never the text itself.
        self.settings = {"adapter": NAME, "form": assistant.form, "producer": assistant.producer, "target_sha256": sha256(assistant.target), "history_source": SCRIPTED}
        if configuration is not None:
            self.settings |= {"configuration": configuration, "system_text_sha256": sha256(system_text)}
        self._traces = traces
        self.settings |= traces.settings()
        self.allowance: Allowance | None = None

    def bind(self, terms: Terms) -> None:
        self.allowance = Allowance(terms)

    def _check(self) -> None:
        """Before each call: the budget's calls, tokens and seconds; with a price, the spend, every token counted at the dearer of its two prices."""
        self.allowance.check()
        price = self.allowance.terms.price
        if price is not None and self.allowance.tokens * max(price.input_usd_per_mtok, price.output_usd_per_mtok) / 1e6 >= self.allowance.terms.ceiling.usd:
            raise CeilingReached("cost_ceiling")

    def _spend_unknown(self) -> None:
        """A call whose tokens are unknown. Under a token bound (a price, an unpriced `max_tokens`) they leave none, so the next call stops at the token ceiling, never under-counted; under caps of calls or seconds only, no token bound applies and the run goes on. The call itself was counted before it was made."""
        if self.allowance.terms.token_cap:
            self.allowance.spend(tokens=None)

    def answer(self, case: Case, repeat: int) -> Answer:
        """One call, counted before it is made; its reply, or a `failed` line, whose metadata says what history its Case was sent. Raises `CeilingReached` only before a call, which leaves the pair `missing`."""
        return Answer(fields=live.with_history(self._answer(case, repeat).fields, case))

    def _answer(self, case: Case, repeat: int) -> Answer:
        self._check()
        request = build_request(case, repeat, self.settings, self._configuration, self._system_text)
        seconds = self._timeout
        left = self.allowance.seconds_left()
        if left is not None:
            seconds = max(min(seconds, left), 0.001)
        self.allowance.spend(calls=1)
        started = monotonic()
        try:
            raw = self._assistant.call(request, seconds)
            reply = check_reply(parse_reply(raw) if isinstance(raw, (bytes, bytearray)) else raw, case.case_id, repeat)
        except CallFailed as failed:
            self._spend_unknown()
            latency = monotonic() - started
            return Answer(fields={
                "observation_status": "failed",
                "usage": {USAGE_ENTRY: {"tokens": None, "latency_seconds": latency, "cost_usd": None}},
                "metadata": {"reason": failed.reason, "failed_by": "agentkit", "detail": failed.detail, "elapsed_seconds": latency, "input_tokens": None, "output_tokens": None} | failed.metadata,
            })
        latency = monotonic() - started
        usage = reply.get("usage", {})
        tokens = usage["input_tokens"] + usage["output_tokens"] if _count(usage.get("input_tokens")) and _count(usage.get("output_tokens")) else None
        if tokens is None:
            self._spend_unknown()
        else:
            self.allowance.spend(tokens=tokens)
        metadata = {"elapsed_seconds": latency, "assistant_calls": usage.get("calls"), "input_tokens": usage.get("input_tokens"), "output_tokens": usage.get("output_tokens")}
        if "settings" in reply:
            metadata["assistant_settings"] = reply["settings"]
        fields = {"observation_status": reply["observation_status"]}
        if reply["observation_status"] == "produced":
            fields["raw_answer"] = reply["raw_answer"]
        else:
            metadata = {"reason": reply["failure_reason"], "failed_by": "assistant"} | metadata
        if "trace" in reply:
            # Each entry as the run's trace options say: cut over the entry limit, or only its result's digest. The export maps them to Hypotrail's steps.
            fields["trace"] = [trace.record(entry, self._traces) for entry in reply["trace"]]
        fields["usage"] = {USAGE_ENTRY: {"tokens": tokens, "latency_seconds": latency, "cost_usd": usage.get("cost")}}
        fields["metadata"] = metadata
        return Answer(fields=fields)

    def close(self) -> None:
        try:
            self._assistant.close()
        except OSError:
            pass


def build(*, command: str | None, url: str | None, python: str | None, timeout: float | None, workload_dir: Path, configuration: str | None, traces: trace.Options = trace.Options()) -> ExternalAdapter:
    """The adapter for exactly one of `--command`, `--url` and `--python`; `ExternalError` otherwise. Nothing is started: the command's process starts at the first call."""
    given = [value for value in (command, url, python) if value is not None]
    if len(given) != 1:
        raise ExternalError("the external adapter needs exactly one of --command, --url and --python")
    if command is not None:
        assistant = CommandAssistant(command)
    elif url is not None:
        assistant = HttpAssistant(url)
    else:
        assistant = PythonAssistant(python)
    system_text = None if configuration is None else configuration_text(workload_dir, configuration)
    return ExternalAdapter(assistant, DEFAULT_TIMEOUT if timeout is None else timeout, configuration, system_text, traces)
