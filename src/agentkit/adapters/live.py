"""The `live` adapter: asks an Anthropic model each Case's question, opt-in and bounded (`docs/design.md`, section 5).

It needs `--live`, a key in `AGENTKIT_ANTHROPIC_API_KEY` and a price for its model in `budget.json`, and checks the ceiling of the invocation before each attempt, a retry included. Tests replace `AnthropicClient` (or `urllib.request.urlopen` under it); none holds a real key."""

import email.utils
import http.client
import json
import math
import random
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import UTC, datetime
from time import monotonic

from agentkit.adapters import RunStopped
from agentkit.adapters.scripted import Answer
from agentkit.budget import Ceiling, CeilingReached, Price
from agentkit.cases import Case, WorkloadError

NAME = "live"
ORIGIN = "external_run"
KEY_VARIABLE = "AGENTKIT_ANTHROPIC_API_KEY"
MESSAGES_URL = "https://api.anthropic.com/v1/messages"
API_VERSION = "2023-06-01"
MODEL_ID = re.compile(r"claude-[a-z0-9][a-z0-9.-]*")
MAX_OUTPUT_TOKENS = 1024
# Below this many output tokens a call is not made: the answer would be cut before it says anything.
MIN_OUTPUT_TOKENS = 16
# Added to the prompt's UTF-8 length to bound the input tokens of a call before it is made: the message framing.
FRAMING_TOKENS = 16

# Each socket operation of an attempt (connecting, waiting for the reply, each read) may take this long.
TIMEOUT_SECONDS = 120
# The whole reply of an attempt must have arrived within this many seconds, however slowly it trickles.
DEADLINE_SECONDS = 300
# Attempts per pair: the first and two retries.
MAX_ATTEMPTS = 3
# The backoff before retry n (from 1) is BACKOFF_BASE * 2 ** (n - 1), at most BACKOFF_CAP, less up to a quarter of jitter.
BACKOFF_BASE = 0.5
BACKOFF_CAP = 8.0
# A `retry-after` longer than this is not waited for: the pair fails and the run stops.
MAX_RETRY_WAIT = 60.0
# The statuses worth retrying, as the Anthropic SDKs do; `x-should-retry` overrides the status either way.
RETRY_STATUSES = frozenset({408, 409, 429})

PROVIDER_ERROR = "provider_error"
MALFORMED_REPLY = "malformed_reply"
# What one attempt raises when the provider failed it: an HTTP status (`urllib.error.HTTPError`), an unreachable host or a timeout (`OSError`), a broken connection (`http.client.HTTPException`).
CALL_ERRORS = (OSError, http.client.HTTPException)
# The stop reasons of a whole answer.
ANSWERED = ("end_turn", "stop_sequence")

# Patched by the tests, so that no test waits.
sleep = time.sleep


class LiveRefused(WorkloadError):
    """The live adapter was asked for without `--live`, a key, a model id or a price: no call is made."""


class MalformedReply(ValueError):
    """The provider answered 200 with a body that is not a Messages API reply. Its tokens are kept when the body gives them."""

    def __init__(self, message: str, input_tokens: int | None = None, output_tokens: int | None = None):
        super().__init__(message)
        self.input_tokens, self.output_tokens = input_tokens, output_tokens


@dataclass(frozen=True)
class Completion:
    text: str
    input_tokens: int
    output_tokens: int
    stop_reason: str | None


def _tokens(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def parse_reply(body: bytes) -> Completion:
    """The text, tokens and stop reason of a Messages API reply; raises `MalformedReply` on anything else."""
    try:
        reply = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as error:
        raise MalformedReply(f"the reply is not JSON: {type(error).__name__}") from error
    if not isinstance(reply, dict):
        raise MalformedReply("the reply is not a JSON object")
    usage = reply.get("usage")
    if not isinstance(usage, dict) or not _tokens(usage.get("input_tokens")) or not _tokens(usage.get("output_tokens")):
        raise MalformedReply("the reply has no usage with input_tokens and output_tokens")
    # Tokens read from a cache are billed input too; the kit sends no cache marker, so these are 0 or absent.
    input_tokens = usage["input_tokens"] + sum(usage.get(name) or 0 for name in ("cache_creation_input_tokens", "cache_read_input_tokens") if _tokens(usage.get(name)))
    tokens = (input_tokens, usage["output_tokens"])
    content, stop_reason = reply.get("content"), reply.get("stop_reason")
    if not isinstance(content, list) or not all(isinstance(block, dict) for block in content):
        raise MalformedReply("the reply's content is not a list of blocks", *tokens)
    texts = [block.get("text") for block in content if block.get("type") == "text"]
    if not all(isinstance(text, str) for text in texts):
        raise MalformedReply("a text block of the reply holds no text", *tokens)
    if not isinstance(stop_reason, str):
        raise MalformedReply("the reply's stop_reason is not a string", *tokens)
    return Completion("".join(texts), *tokens, stop_reason)


class AnthropicClient:
    """One attempt at the Messages API through the standard library. Only `LiveAdapter.answer` calls it, and retries."""

    def __init__(self, key: str):
        self._key = key

    def complete(self, model: str, prompt: str, max_tokens: int) -> Completion:
        body = json.dumps({"model": model, "max_tokens": max_tokens, "messages": [{"role": "user", "content": prompt}]}).encode("utf-8")
        request = urllib.request.Request(
            MESSAGES_URL,
            data=body,
            method="POST",
            headers={"x-api-key": self._key, "anthropic-version": API_VERSION, "content-type": "application/json"},
        )
        deadline = monotonic() + DEADLINE_SECONDS
        chunks = []
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            while chunk := response.read(65536):
                chunks.append(chunk)
                if monotonic() > deadline:
                    raise TimeoutError(f"the reply took more than {DEADLINE_SECONDS} seconds")
        return parse_reply(b"".join(chunks))


def build(*, live: bool, model: str | None, environ, ceiling: Ceiling, price_of) -> "LiveAdapter":
    """The adapter, or `LiveRefused` before any call. `price_of(model)` raises when the budget holds no price."""
    if not live:
        raise LiveRefused("the live adapter calls a paid model: it needs --live")
    if not model or not MODEL_ID.fullmatch(model):
        raise LiveRefused("the live adapter needs an explicit Anthropic model id (--model claude-...); there is no default")
    key = environ.get(KEY_VARIABLE)
    if not key:
        raise LiveRefused(f"the live adapter needs its key in {KEY_VARIABLE}")
    return LiveAdapter(model, ceiling, price_of(model), AnthropicClient(key))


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


def retry_wait(error: BaseException, attempt: int) -> float | None:
    """How long to wait before retrying after `attempt` (from 1) failed with `error`, or None when the pair is not retried."""
    if attempt >= MAX_ATTEMPTS:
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


class LiveAdapter:
    name = NAME
    is_live = True

    def __init__(self, model: str, ceiling: Ceiling, price: Price, client):
        self.settings = {"model": model}
        self._model, self._ceiling, self._price, self._client = model, ceiling, price, client
        # Counted over every attempt: a retry is a call, and an attempt that got no reply is charged its whole bound.
        self.calls = 0
        self.tokens = 0
        self.usd = 0.0

    def _input_bound(self, prompt: str) -> int:
        return len(prompt.encode("utf-8")) + FRAMING_TOKENS

    def _output_bound(self, prompt: str) -> int:
        """The output tokens the next attempt may use within the ceiling; raises `CeilingReached` when that is too few."""
        if self.calls >= self._ceiling.calls:
            raise CeilingReached("call_ceiling")
        input_bound = self._input_bound(prompt)
        by_tokens = self._ceiling.tokens - self.tokens - input_bound
        if by_tokens < MIN_OUTPUT_TOKENS:
            raise CeilingReached("token_ceiling")
        left = self._ceiling.usd - self.usd - input_bound * self._price.input_usd_per_mtok / 1e6
        by_cost = math.floor(left * 1e6 / self._price.output_usd_per_mtok)
        if by_cost < MIN_OUTPUT_TOKENS:
            raise CeilingReached("cost_ceiling")
        return min(MAX_OUTPUT_TOKENS, by_tokens, by_cost)

    def _charge(self, input_tokens: int, output_tokens: int) -> tuple[int, float]:
        tokens = input_tokens + output_tokens
        cost = (input_tokens * self._price.input_usd_per_mtok + output_tokens * self._price.output_usd_per_mtok) / 1e6
        self.tokens += tokens
        self.usd += cost
        return tokens, cost

    def _failed(self, reason: str, error: BaseException, attempts: int, latency: float, **metadata) -> dict:
        return {
            "observation_status": "failed",
            "usage": {self._model: {"tokens": None, "latency_seconds": latency, "cost_usd": None}},
            "metadata": {"reason": reason, "error": f"{type(error).__name__}: {error}", "attempts": attempts} | metadata,
        }

    def answer(self, case: Case, repeat: int) -> Answer:
        """One answer, after at most `MAX_ATTEMPTS` attempts. A reply the kit cannot use as an answer (cut, empty, refused) is a `failed` answer and the run goes on; a provider that keeps failing, or refuses the request, or a reply that is not the API's, stops the run with a `failed` line."""
        started = monotonic()
        attempts = 0
        while True:
            try:
                max_tokens = self._output_bound(case.question)
            except CeilingReached as reached:
                if attempts == 0:
                    raise
                # The pair was sent and failed; the ceiling forbids the retry.
                fields = self._failed(PROVIDER_ERROR, error, attempts, monotonic() - started, retry_refused_by=reached.reason)
                raise RunStopped(reached.reason, f"the retry for {case.case_id} is refused: {reached.reason}", fields) from error
            attempts += 1
            self.calls += 1
            try:
                completion = self._client.complete(self._model, case.question, max_tokens)
                break
            except MalformedReply as malformed:
                fields = self._failed(MALFORMED_REPLY, malformed, attempts, monotonic() - started)
                if malformed.input_tokens is not None:
                    tokens, cost = self._charge(malformed.input_tokens, malformed.output_tokens)
                    fields["usage"][self._model] |= {"tokens": tokens, "cost_usd": cost}
                else:
                    self._charge(self._input_bound(case.question), max_tokens)
                raise RunStopped(MALFORMED_REPLY, f"the reply for {case.case_id} is not the API's", fields) from malformed
            except CALL_ERRORS as failure:
                error = failure
                if not isinstance(error, urllib.error.HTTPError):
                    # No reply: the provider may have processed the request, so its whole bound is spent.
                    self._charge(self._input_bound(case.question), max_tokens)
                wait = retry_wait(error, attempts)
                if wait is None:
                    fields = self._failed(PROVIDER_ERROR, error, attempts, monotonic() - started)
                    raise RunStopped(PROVIDER_ERROR, f"the call for {case.case_id} failed: {type(error).__name__}", fields) from error
                sleep(wait)
        latency = monotonic() - started
        tokens, cost = self._charge(completion.input_tokens, completion.output_tokens)
        usage = {self._model: {"tokens": tokens, "latency_seconds": latency, "cost_usd": cost}}
        reason = None
        if completion.stop_reason == "max_tokens":
            reason = "output_cap"
        elif completion.stop_reason == "refusal":
            reason = "refusal"
        elif completion.stop_reason not in ANSWERED:
            reason = "unexpected_stop_reason"
        elif not completion.text.strip():
            reason = "empty_answer"
        if reason is not None:
            return Answer(fields={
                "observation_status": "failed",
                "usage": usage,
                "metadata": {"reason": reason, "stop_reason": completion.stop_reason, "attempts": attempts},
            })
        return Answer(fields={
            "observation_status": "produced",
            "raw_answer": completion.text,
            "usage": usage,
            "metadata": {"attempts": attempts},
        })
