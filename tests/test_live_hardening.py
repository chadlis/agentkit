"""The `live` adapter against the failures a real provider gives (`docs/design.md`, section 5): retries with backoff, `retry-after`, no retry on a client error, replies it cannot use, the ceiling counted over every attempt, and an interrupted run. Fake clients and a fake `urlopen` only; no socket, no key, no model call."""

import email.message
import http.client
import io
import json
import socket
import ssl
import threading
import urllib.error
from collections import Counter
from types import SimpleNamespace

import pytest

from agentkit.adapters import live
from agentkit.cli import main
from agentkit.ledger import read_records
from test_budget import write_budget
from agentkit.cases import Case
from test_live import KEY_VARIABLE, MODEL, PRICE, SYSTEM_TEXT, five_cases, live_run  # noqa: F401  (five_cases is a fixture)

ROOMY = {"calls": 50, "tokens": 100000, "usd": 10}


def ok(text: str = "an answer", stop_reason: str = "end_turn", input_tokens: int = 10, output_tokens: int = 20):
    return live.Completion(text, input_tokens, output_tokens, stop_reason)


def http_error(code: int, **headers: str) -> urllib.error.HTTPError:
    message = email.message.Message()
    for name, value in headers.items():
        message[name.replace("_", "-")] = value
    return urllib.error.HTTPError(live.MESSAGES_URL, code, "status", message, io.BytesIO(b"{}"))


class Replies:
    """A fake client that plays `outcomes` in order, one per call (an exception is raised, anything else returned), then `then` for every later call."""

    outcomes: list = []
    then = None
    calls: list[dict] = []

    def __init__(self, key: str):
        self.key = key

    def complete(self, model, prompt, max_tokens, system=None, history=()):
        Replies.calls.append({"prompt": prompt, "max_tokens": max_tokens})
        outcome = Replies.outcomes.pop(0) if Replies.outcomes else (Replies.then if Replies.then is not None else ok(f"an answer to: {prompt}"))
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


@pytest.fixture
def replies(monkeypatch):
    """Install `Replies` and record the waits instead of sleeping."""
    Replies.outcomes, Replies.then, Replies.calls = [], None, []
    waits: list[float] = []
    monkeypatch.setattr(live, "AnthropicClient", Replies)
    monkeypatch.setattr(live, "sleep", waits.append)
    monkeypatch.setenv(KEY_VARIABLE, "not-a-real-key")
    return SimpleNamespace(calls=Replies.calls, waits=waits, play=lambda *items, then=None: (Replies.outcomes.extend(items), setattr(Replies, "then", then)))


def exported(run_id: str, out) -> list[dict]:
    assert main(["export", "--run", run_id, "--out", str(out)]) == 0
    return [json.loads(text) for text in (out / "answers.jsonl").read_text(encoding="utf-8").splitlines()]


@pytest.mark.parametrize("transient", [
    pytest.param(lambda: http_error(429), id="429"),
    pytest.param(lambda: http_error(500), id="500"),
    pytest.param(lambda: http_error(529), id="529-overloaded"),
    pytest.param(lambda: http_error(408), id="408"),
    pytest.param(lambda: urllib.error.URLError("the provider cannot be reached"), id="unreachable"),
    pytest.param(lambda: TimeoutError("timed out"), id="timeout"),
    pytest.param(lambda: http.client.RemoteDisconnected("closed"), id="disconnected"),
])
def test_a_transient_failure_is_retried_after_a_backoff_and_the_answer_is_produced(five_cases, replies, transient, tmp_path):
    write_budget(live=ROOMY, prices={MODEL: PRICE})
    replies.play(transient())
    assert live_run(five_cases, "--live") == 0
    assert len(replies.calls) == 6
    assert len(replies.waits) == 1 and 0 < replies.waits[0] <= live.BACKOFF_CAP
    [record] = read_records()
    lines = exported(record["run_id"], tmp_path / "out")
    assert [line["observation_status"] for line in lines] == ["produced"] * 5
    assert [line["metadata"]["attempts"] for line in lines] == [2, 1, 1, 1, 1]


def test_retry_after_is_respected_in_seconds_and_in_milliseconds(five_cases, replies):
    write_budget(live=ROOMY, prices={MODEL: PRICE})
    replies.play(http_error(429, retry_after="3"), http_error(429, retry_after_ms="1500"))
    assert live_run(five_cases, "--live") == 0
    assert replies.waits == [3.0, 1.5]


def test_the_backoff_grows_between_attempts_and_stops_after_the_last_attempt_with_a_failed_line(five_cases, replies, tmp_path):
    write_budget(live=ROOMY, prices={MODEL: PRICE})
    replies.play(then=http_error(503))
    assert live_run(five_cases, "--live") == 1
    assert len(replies.calls) == live.MAX_ATTEMPTS
    assert len(replies.waits) == live.MAX_ATTEMPTS - 1 and replies.waits == sorted(replies.waits)
    [record] = read_records()
    assert (record["status"], record["reason"]) == ("failed", "provider_error")
    lines = exported(record["run_id"], tmp_path / "out")
    assert [line["observation_status"] for line in lines] == ["failed", "missing", "missing", "missing", "missing"]
    assert lines[0]["metadata"]["reason"] == "provider_error" and lines[0]["metadata"]["attempts"] == live.MAX_ATTEMPTS
    assert "503" in lines[0]["metadata"]["error"]


@pytest.mark.parametrize("code", [400, 401, 403, 404, 413, 422])
def test_a_client_error_is_not_retried_and_stops_the_run(five_cases, replies, code):
    write_budget(live=ROOMY, prices={MODEL: PRICE})
    replies.play(then=http_error(code))
    assert live_run(five_cases, "--live") == 1
    assert (len(replies.calls), replies.waits) == (1, [])
    [record] = read_records()
    assert record["reason"] == "provider_error"


def test_x_should_retry_overrides_the_status(five_cases, replies):
    write_budget(live=ROOMY, prices={MODEL: PRICE})
    replies.play(http_error(500, x_should_retry="false"))
    assert live_run(five_cases, "--live") == 1
    assert (len(replies.calls), replies.waits) == (1, [])


def test_a_retry_after_beyond_the_longest_wait_is_not_waited_for(five_cases, replies):
    write_budget(live=ROOMY, prices={MODEL: PRICE})
    replies.play(http_error(429, retry_after=str(int(live.MAX_RETRY_WAIT) + 1)))
    assert live_run(five_cases, "--live") == 1
    assert (len(replies.calls), replies.waits) == (1, [])


def test_every_attempt_counts_against_the_call_ceiling_and_a_retry_it_blocks_leaves_a_failed_line(five_cases, replies, tmp_path):
    # Two calls in all: the first pair's first attempt fails, its retry is the second call and fails, a third is refused by the ceiling.
    write_budget(live={"calls": 2, "tokens": 100000, "usd": 10}, prices={MODEL: PRICE})
    replies.play(then=http_error(429))
    assert live_run(five_cases, "--live") == 8
    assert len(replies.calls) == 2
    [record] = read_records()
    assert (record["status"], record["reason"]) == ("failed", "call_ceiling")
    lines = exported(record["run_id"], tmp_path / "out")
    assert Counter(line["observation_status"] for line in lines) == {"failed": 1, "missing": 4}
    assert lines[0]["metadata"]["reason"] == "provider_error" and lines[0]["metadata"]["attempts"] == 2
    assert [line["metadata"] for line in lines[1:]] == [{"reason": "call_ceiling"}] * 4


def test_an_attempt_without_a_reply_is_charged_its_whole_bound_against_the_token_ceiling(five_cases, replies):
    # The system text and the prompt "Question 1?" bound the input, each with its framing; a timed-out attempt may have been processed, so its bound is charged.
    bound = live.request_bound(SYSTEM_TEXT, Case("C1", "Question 1?", "g", "f"))
    write_budget(live={"calls": 50, "tokens": (bound + live.MAX_OUTPUT_TOKENS) + bound + live.MIN_OUTPUT_TOKENS + 5, "usd": 10}, prices={MODEL: PRICE})
    replies.play(TimeoutError("timed out"))
    assert live_run(five_cases, "--live") == 8
    [record] = read_records()
    assert record["reason"] == "token_ceiling"
    # The retry fits in what the charged attempt left, and nothing after it does.
    assert [call["max_tokens"] for call in replies.calls] == [live.MAX_OUTPUT_TOKENS, live.MIN_OUTPUT_TOKENS + 5]


def test_an_http_status_is_not_charged_tokens(five_cases, replies):
    bound = live.request_bound(SYSTEM_TEXT, Case("C1", "Question 1?", "g", "f"))
    tokens = bound + live.MIN_OUTPUT_TOKENS + 1
    write_budget(live={"calls": 50, "tokens": tokens, "usd": 10}, prices={MODEL: PRICE})
    replies.play(http_error(429), then=ok(input_tokens=1, output_tokens=1))
    live_run(five_cases, "--live")
    # The 429 spent nothing: the retry still had its whole bound.
    assert replies.calls[1]["max_tokens"] == replies.calls[0]["max_tokens"]


@pytest.mark.parametrize(("completion", "reason"), [
    pytest.param(ok("cut in the midd", stop_reason="max_tokens"), "output_cap", id="truncated"),
    pytest.param(ok("", stop_reason="end_turn"), "empty_answer", id="empty"),
    pytest.param(ok("   \n", stop_reason="end_turn"), "empty_answer", id="blank"),
    pytest.param(ok("", stop_reason="refusal"), "refusal", id="refusal"),
    pytest.param(ok("calling a tool", stop_reason="tool_use"), "unexpected_stop_reason", id="tool-use"),
])
def test_an_answer_the_kit_cannot_use_is_a_failed_line_with_its_reason_and_the_run_goes_on(five_cases, replies, tmp_path, completion, reason):
    write_budget(live=ROOMY, prices={MODEL: PRICE})
    replies.play(completion)
    assert live_run(five_cases, "--live") == 0
    [record] = read_records()
    assert record["status"] == "completed"
    lines = exported(record["run_id"], tmp_path / "out")
    assert [line["observation_status"] for line in lines] == ["failed"] + ["produced"] * 4
    assert lines[0]["metadata"]["reason"] == reason
    assert lines[0]["metadata"]["stop_reason"] == completion.stop_reason
    # The tokens of a reply are known, and counted.
    assert lines[0]["usage"][MODEL]["tokens"] == 30


def test_a_malformed_reply_is_a_failed_line_and_stops_the_run(five_cases, replies, tmp_path):
    write_budget(live=ROOMY, prices={MODEL: PRICE})
    replies.play(live.MalformedReply("the reply is not JSON"))
    assert live_run(five_cases, "--live") == 1
    assert len(replies.calls) == 1
    [record] = read_records()
    assert (record["status"], record["reason"]) == ("failed", "malformed_reply")
    lines = exported(record["run_id"], tmp_path / "out")
    assert lines[0]["observation_status"] == "failed" and lines[0]["metadata"]["reason"] == "malformed_reply"
    assert lines[0]["usage"][MODEL]["tokens"] is None


@pytest.mark.parametrize("where", ["call", "backoff"])
def test_an_interrupted_live_run_stays_running_is_marked_failed_by_the_next_run_and_is_never_exported(five_cases, replies, monkeypatch, tmp_path, where):
    write_budget(live=ROOMY, prices={MODEL: PRICE})
    if where == "call":
        replies.play(ok(), ok(), KeyboardInterrupt())
    else:
        replies.play(ok(), ok(), http_error(503))
        monkeypatch.setattr(live, "sleep", lambda seconds: (_ for _ in ()).throw(KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):
        live_run(five_cases, "--live")
    [record] = read_records()
    assert record["status"] == "running"
    answers = (tmp_path / "ledger" / "answers" / f"{record['run_id']}.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(answers) == 2
    assert main(["export", "--run", record["run_id"], "--out", str(tmp_path / "out")]) == 2
    replies.play()
    assert live_run(five_cases, "--live") == 0
    assert [item["status"] for item in read_records()] == ["failed", "completed"]
    assert main(["export", "--run", record["run_id"], "--out", str(tmp_path / "again")]) == 2


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def reply(**fields) -> dict:
    return {"content": [{"type": "text", "text": "Hello"}], "stop_reason": "end_turn", "usage": {"input_tokens": 3, "output_tokens": 4}} | fields


def test_the_client_parses_text_tokens_and_stop_reason_and_sets_a_timeout(monkeypatch):
    seen = {}

    def urlopen(request, timeout, context=None):
        seen.update(timeout=timeout, body=json.loads(request.data))
        return FakeResponse(json.dumps(reply(content=[{"type": "thinking", "thinking": ""}, {"type": "text", "text": "Hel"}, {"type": "text", "text": "lo"}])).encode())

    monkeypatch.setattr(live.urllib.request, "urlopen", urlopen)
    completion = live.AnthropicClient("not-a-real-key").complete(MODEL, "Hi?", 64)
    assert (completion.text, completion.input_tokens, completion.output_tokens, completion.stop_reason) == ("Hello", 3, 4, "end_turn")
    assert seen["timeout"] == live.TIMEOUT_SECONDS and seen["body"]["max_tokens"] == 64


@pytest.mark.parametrize("body", [
    pytest.param(b"not json", id="not-json"),
    pytest.param(b"\xff\xfe", id="not-utf8"),
    pytest.param(json.dumps([1]).encode(), id="a-list"),
    pytest.param(json.dumps(reply(content="Hello")).encode(), id="content-a-string"),
    pytest.param(json.dumps(reply(content=["Hello"])).encode(), id="block-a-string"),
    pytest.param(json.dumps(reply(content=[{"type": "text", "text": 5}])).encode(), id="text-not-a-string"),
    pytest.param(json.dumps({k: v for k, v in reply().items() if k != "usage"}).encode(), id="no-usage"),
    pytest.param(json.dumps(reply(usage={"input_tokens": -1, "output_tokens": 4})).encode(), id="negative-tokens"),
    pytest.param(json.dumps(reply(usage={"input_tokens": True, "output_tokens": 4})).encode(), id="boolean-tokens"),
    pytest.param(json.dumps(reply(stop_reason=7)).encode(), id="stop-reason-not-a-string"),
    pytest.param(b"", id="empty-body"),
])
def test_a_reply_that_is_not_the_apis_raises_malformed_reply(monkeypatch, body):
    monkeypatch.setattr(live.urllib.request, "urlopen", lambda request, timeout, context=None: FakeResponse(body))
    with pytest.raises(live.MalformedReply):
        live.AnthropicClient("not-a-real-key").complete(MODEL, "Hi?", 64)


def test_a_malformed_reply_with_readable_usage_keeps_its_tokens(monkeypatch):
    monkeypatch.setattr(live.urllib.request, "urlopen", lambda request, timeout, context=None: FakeResponse(json.dumps(reply(content="x")).encode()))
    with pytest.raises(live.MalformedReply) as raised:
        live.AnthropicClient("not-a-real-key").complete(MODEL, "Hi?", 64)
    assert (raised.value.input_tokens, raised.value.output_tokens) == (3, 4)


def test_an_attempt_that_outlasts_the_deadline_times_out_however_slowly_its_reply_trickles(monkeypatch):
    release = threading.Event()
    monkeypatch.setattr(live, "DEADLINE_SECONDS", 0.05)

    def urlopen(request, timeout, context=None):
        release.wait(5)  # a provider that keeps the connection open, under every socket timeout
        return FakeResponse(json.dumps(reply()).encode())

    monkeypatch.setattr(live.urllib.request, "urlopen", urlopen)
    try:
        with pytest.raises(TimeoutError):
            live.AnthropicClient("not-a-real-key").complete(MODEL, "Hi?", 64)
    finally:
        release.set()


def test_an_http_status_reaches_the_adapter_as_the_http_error(monkeypatch):
    def urlopen(request, timeout, context=None):
        raise http_error(429, retry_after="2")

    monkeypatch.setattr(live.urllib.request, "urlopen", urlopen)
    with pytest.raises(urllib.error.HTTPError) as raised:
        live.AnthropicClient("not-a-real-key").complete(MODEL, "Hi?", 64)
    assert raised.value.code == 429


def test_a_client_error_marked_retryable_is_retried(five_cases, replies):
    write_budget(live=ROOMY, prices={MODEL: PRICE})
    replies.play(http_error(400, x_should_retry="true"))
    assert live_run(five_cases, "--live") == 0
    assert len(replies.waits) == 1


def test_retry_after_as_an_http_date_and_on_a_5xx_is_respected(five_cases, replies):
    write_budget(live=ROOMY, prices={MODEL: PRICE})
    import email.utils
    from datetime import UTC, datetime, timedelta
    replies.play(http_error(529, retry_after="2"), http_error(429, retry_after=email.utils.format_datetime(datetime.now(UTC) + timedelta(seconds=30), usegmt=True)))
    assert live_run(five_cases, "--live") == 0
    assert replies.waits[0] == 2.0 and 25 < replies.waits[1] <= 30


def test_a_client_error_line_keeps_the_status_and_the_providers_error(five_cases, replies, tmp_path):
    write_budget(live=ROOMY, prices={MODEL: PRICE})
    body = json.dumps({"type": "error", "error": {"type": "not_found_error", "message": "model: claude-fake-model"}}).encode()
    error = urllib.error.HTTPError(live.MESSAGES_URL, 404, "Not Found", email.message.Message(), io.BytesIO(body))
    replies.play(error)
    assert live_run(five_cases, "--live") == 1
    [record] = read_records()
    metadata = exported(record["run_id"], tmp_path / "out")[0]["metadata"]
    assert (metadata["http_status"], metadata["provider_error_type"], metadata["provider_error_message"]) == (404, "not_found_error", "model: claude-fake-model")


def test_every_live_line_says_what_its_attempts_charged_the_ceiling(five_cases, replies, tmp_path):
    bound = live.request_bound(SYSTEM_TEXT, Case("C1", "Question 1?", "g", "f"))
    write_budget(live=ROOMY, prices={MODEL: PRICE})
    replies.play(TimeoutError("timed out"), http_error(429))
    assert live_run(five_cases, "--live") == 0
    [record] = read_records()
    lines = exported(record["run_id"], tmp_path / "out")
    # The timed-out attempt is charged its bound, the 429 nothing, the answer its 30 tokens.
    assert lines[0]["metadata"]["charged_tokens"] == bound + live.MAX_OUTPUT_TOKENS + 30
    assert lines[0]["usage"][MODEL]["tokens"] == 30
    assert [line["metadata"]["charged_tokens"] for line in lines[1:]] == [30] * 4


@pytest.mark.parametrize(("cause", "retried"), [
    pytest.param(socket.gaierror("name does not resolve"), True, id="dns"),
    pytest.param(ConnectionRefusedError("refused"), True, id="refused"),
    pytest.param(ssl.SSLCertVerificationError("certificate verify failed"), False, id="certificate"),
])
def test_a_request_that_never_reached_the_provider_is_charged_nothing(five_cases, replies, tmp_path, cause, retried):
    write_budget(live=ROOMY, prices={MODEL: PRICE})
    replies.play(urllib.error.URLError(cause))
    code = live_run(five_cases, "--live")
    [record] = read_records()
    first = exported(record["run_id"], tmp_path / "out")[0]
    if retried:
        assert (code, first["metadata"]["charged_tokens"], first["metadata"]["attempts"]) == (0, 30, 2)
    else:
        assert (code, first["metadata"]["charged_tokens"], first["metadata"]["attempts"]) == (1, 0, 1)


def test_a_tls_error_while_reading_the_reply_is_charged_its_whole_bound(five_cases, replies, tmp_path):
    bound = live.request_bound(SYSTEM_TEXT, Case("C1", "Question 1?", "g", "f"))
    write_budget(live=ROOMY, prices={MODEL: PRICE})
    # Raised by getresponse() or read(): the request was written, and the provider may have processed and billed it.
    replies.play(ssl.SSLEOFError("EOF occurred in violation of protocol"), ssl.SSLError("record layer failure"))
    assert live_run(five_cases, "--live") == 0
    [record] = read_records()
    first = exported(record["run_id"], tmp_path / "out")[0]
    assert (first["metadata"]["charged_tokens"], first["metadata"]["attempts"]) == (2 * (bound + live.MAX_OUTPUT_TOKENS) + 30, 3)


def test_a_tls_error_while_writing_the_request_after_the_handshake_is_charged_its_whole_bound():
    # urlopen wraps an error of the request's sending in a URLError; past the handshake, the bytes may have reached the provider.
    assert not live.never_sent(urllib.error.URLError(ssl.SSLEOFError("EOF occurred in violation of protocol")))
    assert not live.never_sent(ssl.SSLEOFError("EOF occurred in violation of protocol"))


def test_a_failed_tls_handshake_is_marked_as_never_sent():
    client, server = socket.socketpair()
    try:
        server.sendall(b"HTTP/1.1 400 Bad Request\r\n\r\n")  # not TLS: the client's handshake fails before any request is written
        server.shutdown(socket.SHUT_WR)
        with pytest.raises(ssl.SSLError) as raised:
            live.tls_context().wrap_socket(client, server_hostname="api.anthropic.com")
    finally:
        client.close()
        server.close()
    assert not isinstance(raised.value, ssl.SSLCertVerificationError)
    assert live.never_sent(urllib.error.URLError(raised.value))


def test_the_client_sends_through_the_marking_tls_context(monkeypatch):
    seen = {}

    def urlopen(request, timeout, context):
        seen["context"] = context
        return FakeResponse(json.dumps(reply()).encode())

    monkeypatch.setattr(live.urllib.request, "urlopen", urlopen)
    live.AnthropicClient("not-a-real-key").complete(MODEL, "Hi?", 64)
    assert seen["context"].verify_mode == ssl.CERT_REQUIRED and seen["context"].check_hostname
    assert issubclass(seen["context"].sslsocket_class, live.MarkedHandshake)


def test_a_malformed_reply_with_tokens_records_them_and_one_without_is_charged_its_bound(five_cases, replies, tmp_path):
    bound = live.request_bound(SYSTEM_TEXT, Case("C1", "Question 1?", "g", "f"))
    write_budget(live=ROOMY, prices={MODEL: PRICE})
    replies.play(live.MalformedReply("no blocks", 3, 4))
    live_run(five_cases, "--live")
    [record] = read_records()
    line = exported(record["run_id"], tmp_path / "out")[0]
    assert (line["usage"][MODEL]["tokens"], line["metadata"]["charged_tokens"]) == (7, 7)
    write_budget(live=ROOMY, prices={MODEL: PRICE})
    replies.play(live.MalformedReply("not JSON"))
    live_run(five_cases, "--live")
    line = exported(read_records()[-1]["run_id"], tmp_path / "again")[0]
    assert (line["usage"][MODEL]["tokens"], line["metadata"]["charged_tokens"]) == (None, bound + live.MAX_OUTPUT_TOKENS)


def test_an_unexpected_client_error_is_a_failed_line_and_a_closed_run_not_a_crash(five_cases, replies, tmp_path):
    write_budget(live=ROOMY, prices={MODEL: PRICE})
    replies.play(UnicodeEncodeError("latin-1", "é", 0, 1, "not latin-1"))
    assert live_run(five_cases, "--live") == 1
    [record] = read_records()
    assert (record["status"], record["reason"]) == ("failed", "provider_error")
    assert exported(record["run_id"], tmp_path / "out")[0]["metadata"]["reason"] == "provider_error"


@pytest.mark.parametrize("key", ["with space", "line\nbreak", "caf\u00e9"])
def test_a_key_a_header_cannot_carry_is_refused_before_any_call(five_cases, replies, monkeypatch, key):
    write_budget(live=ROOMY, prices={MODEL: PRICE})
    monkeypatch.setenv(KEY_VARIABLE, key)
    assert (live_run(five_cases, "--live"), len(replies.calls), read_records()) == (2, 0, [])


def test_cache_tokens_are_priced_at_the_dearer_cache_rate(monkeypatch):
    body = json.dumps(reply(usage={"input_tokens": 10, "output_tokens": 0, "cache_read_input_tokens": 100})).encode()
    completion = live.parse_reply(body)
    assert (completion.input_tokens, completion.cache_tokens) == (110, 100)
    meter = live.Meter(MODEL, live.Ceiling(5, 10000, 1.0), live.Price(1.0, 5.0))
    tokens, cost = meter.charge(completion.input_tokens, completion.output_tokens, completion.cache_tokens)
    assert tokens == 110 and cost == pytest.approx((10 + 100 * live.CACHE_PRICE_FACTOR) / 1e6)
