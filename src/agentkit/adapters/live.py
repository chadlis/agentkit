"""The `live` adapter: asks an Anthropic model each Case's question, opt-in and bounded (`docs/design.md`, section 5).

Each call sends the Workload's `external` system text, then the Case's frozen history, its turns in order, then the question (`docs/design.md`, section 2.5); its lines declare the Configuration `external` and `history_source` `scripted`, and each line's metadata says whether its Case had a history.

It needs `--live`, a key in `AGENTKIT_ANTHROPIC_API_KEY` and, in `budget.json`, a price for its model or an unpriced entry that caps it, and checks the ceiling of the invocation before each attempt, a retry included. Tests replace `AnthropicClient` (or `urllib.request.urlopen` under it); none holds a real key."""

import email.utils
import hashlib
import http.client
import json
import math
import random
import re
import socket
import ssl
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import UTC, datetime
from time import monotonic

from agentkit.adapters import RunStopped
from agentkit.adapters.scripted import Answer
from agentkit.budget import DURATION_CEILING, Allowance, Ceiling, CeilingReached, Price, Terms
from agentkit.cases import SCRIPTED, Case, WorkloadError, configuration_text, history_source

NAME = "live"
ORIGIN = "external_run"
# The Workload's Configuration whose system text `live` sends, as `live-tools` does with its own (`agent.LIVE_CONFIGURATION`).
CONFIGURATION = "external"
KEY_VARIABLE = "AGENTKIT_ANTHROPIC_API_KEY"
# A key is sent in a header: printable ASCII, no white space.
KEY_FORM = re.compile(r"[\x21-\x7e]+")
MESSAGES_URL = "https://api.anthropic.com/v1/messages"
API_VERSION = "2023-06-01"
MODEL_ID = re.compile(r"claude-[a-z0-9][a-z0-9.-]*")
MAX_OUTPUT_TOKENS = 1024
# Below this many output tokens a call is not made: the answer would be cut before it says anything.
MIN_OUTPUT_TOKENS = 16
# Added to the request's UTF-8 length to bound the input tokens of a call before it is made: the message framing.
FRAMING_TOKENS = 16

# Each socket operation of an attempt (connecting, waiting for the reply, each read) may take this long.
TIMEOUT_SECONDS = 120
# The whole attempt, the reply read to its end, must be done within this many seconds, however slowly it trickles.
DEADLINE_SECONDS = 300
# Attempts per call: the first and four retries.
MAX_ATTEMPTS = 5
# The backoff before retry n (from 1) is BACKOFF_BASE * 2 ** (n - 1), at most BACKOFF_CAP, less up to a quarter of jitter: 0.5, 1, 2, then 4 seconds.
BACKOFF_BASE = 0.5
BACKOFF_CAP = 8.0
# A `retry-after` longer than this is not waited for: the pair fails and the run stops.
MAX_RETRY_WAIT = 60.0
# The statuses worth retrying, as the Anthropic SDKs do; `x-should-retry` overrides the status either way.
RETRY_STATUSES = frozenset({408, 409, 429})
# Tokens written to or read from a prompt cache are priced at this multiple of the input price: the dearer of the two (a cache write), so the spend is never under-counted. The kit sends no cache marker.
CACHE_PRICE_FACTOR = 1.25
# At most this much of a provider's error body is read and kept.
ERROR_BODY_BYTES = 2048

PROVIDER_ERROR = "provider_error"
MALFORMED_REPLY = "malformed_reply"
# What one attempt raises when the provider failed it: an HTTP status (`urllib.error.HTTPError`), an unreachable host or a timeout (`OSError`), a broken connection (`http.client.HTTPException`).
CALL_ERRORS = (OSError, http.client.HTTPException)
# The stop reasons of a whole answer.
ANSWERED = ("end_turn", "stop_sequence")

# With a caller's time limit, no attempt starts with less than this many seconds left: it would be cut at once, charged its bound, and may still be billed.
MIN_ATTEMPT_SECONDS = 1.0

# Patched by the tests, so that no test waits.
sleep = time.sleep


class LiveRefused(WorkloadError):
    """The live adapter was asked for without `--live`, a key or a model id: no call is made."""


class MalformedReply(ValueError):
    """The provider answered 200 with a body that is not a Messages API reply. Its tokens are kept when the body gives them."""

    def __init__(self, message: str, input_tokens: int | None = None, output_tokens: int | None = None, cache_tokens: int = 0):
        super().__init__(message)
        self.input_tokens, self.output_tokens, self.cache_tokens = input_tokens, output_tokens, cache_tokens


@dataclass(frozen=True)
class Completion:
    text: str
    input_tokens: int
    output_tokens: int
    stop_reason: str | None
    # Of `input_tokens`, those written to or read from a prompt cache.
    cache_tokens: int = 0
    # The reply's content blocks, as the API gave them.
    content: tuple = ()


def _tokens(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def parse_reply(body: bytes) -> Completion:
    """The text, tokens, stop reason and blocks of a Messages API reply; raises `MalformedReply` on anything else."""
    try:
        reply = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as error:
        raise MalformedReply(f"the reply is not JSON: {type(error).__name__}") from error
    if not isinstance(reply, dict):
        raise MalformedReply("the reply is not a JSON object")
    usage = reply.get("usage")
    if not isinstance(usage, dict) or not _tokens(usage.get("input_tokens")) or not _tokens(usage.get("output_tokens")):
        raise MalformedReply("the reply has no usage with input_tokens and output_tokens")
    cache_tokens = sum(usage[name] for name in ("cache_creation_input_tokens", "cache_read_input_tokens") if _tokens(usage.get(name)))
    tokens = (usage["input_tokens"] + cache_tokens, usage["output_tokens"], cache_tokens)
    content, stop_reason = reply.get("content"), reply.get("stop_reason")
    if not isinstance(content, list) or not all(isinstance(block, dict) and isinstance(block.get("type"), str) for block in content):
        raise MalformedReply("the reply's content is not a list of typed blocks", *tokens)
    texts = [block.get("text") for block in content if block["type"] == "text"]
    if not all(isinstance(text, str) for text in texts):
        raise MalformedReply("a text block of the reply holds no text", *tokens)
    if not isinstance(stop_reason, str):
        raise MalformedReply("the reply's stop_reason is not a string", *tokens)
    return Completion("".join(texts), tokens[0], tokens[1], stop_reason, cache_tokens, tuple(content))


def within_deadline(work, seconds: float = DEADLINE_SECONDS):
    """`work()`, run in a worker thread, or `TimeoutError` when it is not done after `seconds`; the abandoned thread ends at its next socket timeout."""
    box = {}

    def run():
        try:
            box["value"] = work()
        except BaseException as error:  # handed to the caller's thread
            box["error"] = error

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(seconds)
    if worker.is_alive():
        raise TimeoutError(f"the attempt took more than {seconds:g} seconds")
    if "error" in box:
        raise box["error"]
    return box["value"]


class MarkedHandshake(ssl.SSLSocket):
    """A TLS socket whose failed handshake marks its error `before_request`: no byte of the request was written, so the provider cannot have processed it."""

    def do_handshake(self, *args, **kwargs):
        try:
            return super().do_handshake(*args, **kwargs)
        except ssl.SSLError as error:
            error.before_request = True
            raise


def tls_context() -> ssl.SSLContext:
    """The default verifying context, whose sockets mark a failed handshake (`MarkedHandshake`)."""
    context = ssl.create_default_context()
    context.set_alpn_protocols(["http/1.1"])
    context.sslsocket_class = MarkedHandshake
    return context


class AnthropicClient:
    """One attempt at the Messages API through the standard library. Only the live adapters call it, through `Meter.attempt`, which retries."""

    def __init__(self, key: str):
        self._key = key

    def send(self, body: dict, seconds: float = DEADLINE_SECONDS) -> Completion:
        """One attempt, done within `seconds` (at most `DEADLINE_SECONDS`) or `TimeoutError`."""
        request = urllib.request.Request(
            MESSAGES_URL,
            data=json.dumps(body).encode("utf-8"),
            method="POST",
            headers={"x-api-key": self._key, "anthropic-version": API_VERSION, "content-type": "application/json"},
        )

        def attempt() -> bytes:
            with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS, context=tls_context()) as response:
                return response.read()

        return parse_reply(within_deadline(attempt, min(seconds, DEADLINE_SECONDS)))

    def complete(self, model: str, prompt: str, max_tokens: int, system: str | None = None, history: tuple = ()) -> Completion:
        """One call: the system text when given, then the `history` messages in order, then `prompt` as the last user message."""
        body = {"model": model, "max_tokens": max_tokens}
        if system is not None:
            body["system"] = system
        return self.send(body | {"messages": [*history, {"role": "user", "content": prompt}]})


def history_messages(case: Case) -> list[dict]:
    """The Case's frozen history as Messages API messages, in order; none for a Case without a history. Only the turns' role and text: never their source, never a Reference."""
    return [{"role": turn.role, "content": turn.text} for turn in case.history]


def request_bound(system: str, case: Case) -> int:
    """The input tokens of a call bounded before it is made: the UTF-8 length of the system text, of every history turn and of the question, each with its framing."""
    texts = [system, *(turn.text for turn in case.history), case.question]
    return sum(len(text.encode("utf-8")) for text in texts) + FRAMING_TOKENS * len(texts)


def with_history(fields: dict | None, case: Case) -> dict | None:
    """`fields` whose metadata says what history the line's Case was sent: `history_source` (`scripted` or `none`) and `history_turns`."""
    if fields is None:
        return None
    metadata = fields.get("metadata") if isinstance(fields.get("metadata"), dict) else {}
    return fields | {"metadata": metadata | {"history_source": history_source(case), "history_turns": len(case.history)}}


def check_request(*, live: bool, model: str | None, environ, what: str = "the live adapter") -> str:
    """The key, once `--live`, an explicit model id and a well-formed key are given; `LiveRefused` before any call otherwise."""
    if not live:
        raise LiveRefused(f"{what} calls a paid model: it needs --live")
    if not model or not MODEL_ID.fullmatch(model):
        raise LiveRefused(f"{what} needs an explicit Anthropic model id (--model claude-...); there is no default")
    key = environ.get(KEY_VARIABLE)
    if not key:
        raise LiveRefused(f"{what} needs its key in {KEY_VARIABLE}")
    if not KEY_FORM.fullmatch(key):
        raise LiveRefused(f"the key in {KEY_VARIABLE} holds white space or a character a header cannot carry")
    return key


def build(*, live: bool, model: str | None, environ, workload_dir) -> "LiveAdapter":
    """The adapter, or `LiveRefused` (or `WorkloadError` for a Workload without an `external` system text) before any call. The harness binds it to the budget's terms for its model before its first call."""
    key = check_request(live=live, model=model, environ=environ)
    return LiveAdapter(model, AnthropicClient(key), configuration_text(workload_dir, CONFIGURATION))


def unpriced_fields(fields: dict | None) -> dict | None:
    """`fields` with every cost unknown (`null`): an unpriced model's spend is never counted as 0."""
    if fields is None:
        return None
    fields = dict(fields)
    if isinstance(fields.get("usage"), dict):
        fields["usage"] = {name: measures | {"cost_usd": None} if isinstance(measures, dict) else measures for name, measures in fields["usage"].items()}
    if isinstance(fields.get("metadata"), dict) and "charged_usd" in fields["metadata"]:
        fields["metadata"] = fields["metadata"] | {"charged_usd": None}
    return fields


def _retry_after(headers) -> float | None:
    """The wait the provider asks for, in seconds: `retry-after-ms`, or `retry-after` in seconds or as an HTTP date; None when it asks none."""
    if headers is None:
        return None
    for name, scale in (("retry-after-ms", 1000.0), ("retry-after", 1.0)):
        value = headers.get(name)
        if value is None:
            continue
        try:
            seconds = float(value) / scale
        except ValueError:
            try:
                seconds = (email.utils.parsedate_to_datetime(value) - datetime.now(UTC)).total_seconds()
            except (TypeError, ValueError):
                continue
        if math.isfinite(seconds):
            return max(0.0, seconds)
    return None


def _cause(error: BaseException) -> BaseException:
    """What a `URLError` wraps (its `reason`), or the error itself."""
    if isinstance(error, urllib.error.URLError) and not isinstance(error, urllib.error.HTTPError) and isinstance(error.reason, BaseException):
        return error.reason
    return error


def never_sent(error: BaseException) -> bool:
    """True when the request cannot have reached the provider: the name did not resolve, the connection was refused, or the TLS handshake failed (its certificate included).

    A TLS error after the handshake (while the request is written, or the reply read) is not: the provider may have processed the request."""
    cause = _cause(error)
    if isinstance(cause, ssl.SSLError):
        return isinstance(cause, ssl.SSLCertVerificationError) or getattr(cause, "before_request", False) is True
    return isinstance(cause, (socket.gaierror, ConnectionRefusedError))


def retry_wait(error: BaseException, attempt: int) -> float | None:
    """How long to wait before retrying after `attempt` (from 1) failed with `error`, or None when the call is not retried."""
    if attempt >= MAX_ATTEMPTS or isinstance(_cause(error), ssl.SSLCertVerificationError):
        return None
    if isinstance(error, urllib.error.HTTPError):
        should = (error.headers.get("x-should-retry") if error.headers is not None else None) or ""
        if should.lower() == "false":
            return None
        if should.lower() != "true" and error.code not in RETRY_STATUSES and error.code < 500:
            return None
        asked = _retry_after(error.headers)
        if asked is not None:
            return asked if asked <= MAX_RETRY_WAIT else None
    return min(BACKOFF_CAP, BACKOFF_BASE * 2 ** (attempt - 1)) * (1 - 0.25 * random.random())


def describe(error: BaseException) -> dict:
    """What a line keeps of a failed attempt: the error, and for an HTTP status the status and the provider's error type and message."""
    described = {"error": f"{type(error).__name__}: {error}"}
    if isinstance(error, urllib.error.HTTPError):
        described["http_status"] = error.code
        try:
            body = error.read(ERROR_BODY_BYTES)
        except Exception:  # the body is a courtesy: a status without one is still described
            body = b""
        finally:
            error.close()
        try:
            detail = json.loads(body.decode("utf-8")).get("error")
        except (UnicodeDecodeError, ValueError, AttributeError):
            detail = None
        if isinstance(detail, dict):
            described |= {f"provider_error_{name}": str(detail[name])[:500] for name in ("type", "message") if name in detail}
    return described


class TimeUp(Exception):
    """The caller's time ran out during a call: before an attempt, in one, or before a retry it would have waited for. What the call's attempts charged the ceiling is kept; `tokens_known` is False when an attempt was charged its bound."""

    def __init__(self, attempts: int, charged_tokens: int, charged_usd: float, tokens_known: bool):
        super().__init__("the time limit was reached during the call")
        self.attempts, self.charged_tokens, self.charged_usd, self.tokens_known = attempts, charged_tokens, charged_usd, tokens_known


@dataclass(frozen=True)
class Call:
    """A call that got a reply: the reply, the attempts it took, the last attempt's latency, and what every attempt spent."""

    completion: Completion
    attempts: int
    latency_seconds: float
    tokens: int
    cost_usd: float
    charged_tokens: int
    charged_usd: float
    elapsed_seconds: float


class Meter:
    """The live ceiling of one invocation, counted over every attempt, and the retries. A retry is a call; an attempt that may have reached the provider without a reply is charged its whole bound.

    With no `price` (an unpriced entry of the budget), the spend is not counted, only the calls, the tokens and, with `seconds`, the time since the first attempt; the adapter's lines then give every cost as unknown (`unpriced_fields`)."""

    def __init__(self, model: str, ceiling: Ceiling, price: Price | None, seconds: float | None = None):
        self.model, self._ceiling, self._price = model, ceiling, price
        self.priced = price is not None
        self.allowance = Allowance(Terms(model, ceiling, price, seconds))
        self.usd = 0.0

    @classmethod
    def under(cls, model: str, terms: Terms) -> "Meter":
        return cls(model, terms.ceiling, terms.price, terms.seconds)

    @property
    def calls(self) -> int:
        return self.allowance.calls

    @property
    def tokens(self) -> int:
        return self.allowance.tokens

    def output_bound(self, input_bound: int, most: int = MAX_OUTPUT_TOKENS) -> int:
        """The output tokens the next attempt may use within the ceiling, at most `most`; raises `CeilingReached` when that is too few, or when the calls or the seconds are spent."""
        self.allowance.check()
        by_tokens = self.allowance.tokens_left() - input_bound
        if by_tokens < MIN_OUTPUT_TOKENS:
            raise CeilingReached("token_ceiling")
        if not self.priced:
            return min(most, by_tokens)
        left = self._ceiling.usd - self.usd - input_bound * CACHE_PRICE_FACTOR * self._price.input_usd_per_mtok / 1e6
        by_cost = math.floor(left * 1e6 / self._price.output_usd_per_mtok)
        if by_cost < MIN_OUTPUT_TOKENS:
            raise CeilingReached("cost_ceiling")
        return min(most, by_tokens, by_cost)

    def charge(self, input_tokens: int, output_tokens: int, cache_tokens: int = 0) -> tuple[int, float]:
        """Counts an attempt's tokens and returns them with their cost; unpriced, the cost is 0 here and unknown in the lines."""
        tokens = input_tokens + output_tokens
        cost = ((input_tokens + (CACHE_PRICE_FACTOR - 1) * cache_tokens) * self._price.input_usd_per_mtok + output_tokens * self._price.output_usd_per_mtok) / 1e6 if self.priced else 0.0
        self.allowance.spend(tokens=tokens)
        self.usd += cost
        return tokens, cost

    def failed_line(self, reason: str, error: BaseException, spent: dict, attempts: int, started: float, **metadata) -> dict:
        """A `failed` line for a call that got no usable reply: its tokens and cost unknown (`null`) unless `spent` knows them."""
        return {
            "observation_status": "failed",
            "usage": {self.model: {"tokens": spent.get("tokens"), "latency_seconds": spent.get("latency"), "cost_usd": spent.get("cost")}},
            "metadata": {"reason": reason, **describe(error), "attempts": attempts, "charged_tokens": spent["charged_tokens"], "charged_usd": spent["charged_usd"], "elapsed_seconds": monotonic() - started} | metadata,
        }

    def attempt(self, send, input_bound: int, label: str, most: int = MAX_OUTPUT_TOKENS, time_left=None) -> Call:
        """`send(max_tokens)` until it replies, at most `MAX_ATTEMPTS` times, each attempt within the ceiling.

        With `time_left` (a function giving the caller's seconds left), no attempt starts and no retry is waited for once they are spent: `TimeUp` is raised instead. `send` is then expected to bound each attempt by `time_left()` itself.

        A call that keeps failing, fails with a client error, asks for too long a wait, or replies with a body that is not the API's raises `RunStopped` with a `failed` line; so does a retry the ceiling refuses, with the ceiling's reason. The ceiling refusing the first attempt raises `CeilingReached`, with no line: the call was not made."""
        started = monotonic()
        attempts = 0
        spent = {"charged_tokens": 0, "charged_usd": 0.0}
        bounded = {"any": False}

        def time_up() -> TimeUp:
            return TimeUp(attempts, spent["charged_tokens"], spent["charged_usd"], not bounded["any"])

        def charge(*tokens) -> tuple[int, float]:
            charged = self.charge(*tokens)
            spent["charged_tokens"] += charged[0]
            spent["charged_usd"] += charged[1]
            return charged

        while True:
            try:
                max_tokens = self.output_bound(input_bound, most)
            except CeilingReached as reached:
                if attempts == 0:
                    raise
                # The call was made and failed; the ceiling refuses the retry.
                fields = self.failed_line(PROVIDER_ERROR, error, spent, attempts, started, retry_refused_by=reached.reason)
                raise RunStopped(reached.reason, f"the retry for {label} is refused: {reached.reason}", fields) from error
            if time_left is not None and time_left() < MIN_ATTEMPT_SECONDS:
                raise time_up()
            attempts += 1
            self.allowance.spend(calls=1)
            sent = monotonic()
            try:
                completion = send(max_tokens)
                break
            except MalformedReply as malformed:
                if malformed.input_tokens is not None:
                    spent["tokens"], spent["cost"] = charge(malformed.input_tokens, malformed.output_tokens, malformed.cache_tokens)
                    spent["latency"] = monotonic() - sent
                else:
                    charge(input_bound, max_tokens)
                fields = self.failed_line(MALFORMED_REPLY, malformed, spent, attempts, started)
                raise RunStopped(MALFORMED_REPLY, f"the reply for {label} is not the API's", fields) from malformed
            except CALL_ERRORS as failure:
                error = failure
                if not isinstance(error, urllib.error.HTTPError) and not never_sent(error):
                    # No reply: the provider may have processed the request, so its whole bound is spent.
                    charge(input_bound, max_tokens)
                    bounded["any"] = True
                wait = retry_wait(error, attempts)
                if wait is None:
                    # A client error, or the last attempt: the run stops, whatever time is left.
                    fields = self.failed_line(PROVIDER_ERROR, error, spent, attempts, started)
                    raise RunStopped(PROVIDER_ERROR, f"the call for {label} failed: {type(error).__name__}", fields) from error
                seconds_left = self.allowance.seconds_left()
                if seconds_left is not None and wait + MIN_ATTEMPT_SECONDS > seconds_left:
                    # The duration cap refuses the retry: it is not waited for.
                    fields = self.failed_line(PROVIDER_ERROR, error, spent, attempts, started, retry_refused_by=DURATION_CEILING)
                    raise RunStopped(DURATION_CEILING, f"the retry for {label} is refused: {DURATION_CEILING}", fields) from error
                if time_left is not None and wait + MIN_ATTEMPT_SECONDS > time_left():
                    raise time_up() from error
                sleep(wait)
            except Exception as unexpected:
                # Anything else the client raised (a header it cannot encode, a bug): not retried, and its bound is spent, since the request may have gone out.
                charge(input_bound, max_tokens)
                fields = self.failed_line(PROVIDER_ERROR, unexpected, spent, attempts, started)
                raise RunStopped(PROVIDER_ERROR, f"the call for {label} failed: {type(unexpected).__name__}", fields) from unexpected
        latency = monotonic() - sent
        tokens, cost = charge(completion.input_tokens, completion.output_tokens, completion.cache_tokens)
        return Call(completion, attempts, latency, tokens, cost, spent["charged_tokens"], spent["charged_usd"], monotonic() - started)


def unusable(completion: Completion) -> str | None:
    """Why a reply is no answer, or None for a whole answer: cut by the output bound (`output_cap`, Hypotrail's reason for the same Episode), refused, stopped for another reason, or empty."""
    if completion.stop_reason == "max_tokens":
        return "output_cap"
    if completion.stop_reason == "refusal":
        return "refusal"
    if completion.stop_reason not in ANSWERED:
        return "unexpected_stop_reason"
    if not completion.text.strip():
        return "empty_answer"
    return None


class LiveAdapter:
    name = NAME
    is_live = True

    def __init__(self, model: str, client, system: str):
        # The Configuration `external` of the Workload (owner decision 3 of PR 6), and the history policy: a follow-up Case's frozen history is sent.
        self.settings = {"model": model, "configuration": CONFIGURATION, "system_text_sha256": hashlib.sha256(system.encode("utf-8")).hexdigest(), "history_source": SCRIPTED}
        self._model, self._client, self._system = model, client, system
        # By its model id only (`budget.MODEL_ADAPTERS`).
        self.budget_names = (model,)
        self.meter: Meter | None = None

    def bind(self, terms: Terms) -> None:
        """The budget's terms for this invocation, given by the harness before the first call."""
        self.meter = Meter.under(self._model, terms)

    def answer(self, case: Case, repeat: int) -> Answer:
        try:
            answer = self._answer(case, repeat)
        except RunStopped as stopped:
            stopped.fields = with_history(stopped.fields if self.meter.priced else unpriced_fields(stopped.fields), case)
            raise
        return Answer(fields=with_history(answer.fields if self.meter.priced else unpriced_fields(answer.fields), case))

    def _answer(self, case: Case, repeat: int) -> Answer:
        """One answer, after at most `MAX_ATTEMPTS` attempts. A reply the kit cannot use as an answer (cut, empty, refused) is a `failed` answer and the run goes on; a provider that keeps failing or refuses the request, or a reply that is not the API's, stops the run with a `failed` line."""
        history = history_messages(case)
        input_bound = request_bound(self._system, case)
        call = self.meter.attempt(
            lambda max_tokens: self._client.complete(self._model, case.question, max_tokens, system=self._system, history=tuple(history)), input_bound, case.case_id,
        )
        completion = call.completion
        usage = {self._model: {"tokens": call.tokens, "latency_seconds": call.latency_seconds, "cost_usd": call.cost_usd}}
        metadata = {"attempts": call.attempts, "charged_tokens": call.charged_tokens, "charged_usd": call.charged_usd, "elapsed_seconds": call.elapsed_seconds}
        reason = unusable(completion)
        if reason is not None:
            return Answer(fields={"observation_status": "failed", "usage": usage, "metadata": {"reason": reason, "stop_reason": completion.stop_reason} | metadata})
        return Answer(fields={"observation_status": "produced", "raw_answer": completion.text, "usage": usage, "metadata": metadata})
