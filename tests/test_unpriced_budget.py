"""A budget without a price (`docs/design.md`, section 5, "Unpriced models and adapters"): an `unpriced` entry of `budget.json`, by model or by adapter name, caps calls, tokens and seconds, counted over every attempt, failed ones included. A run with neither a price nor an entry is refused with exit 8 and a `refused` record. Offline; fake clients and fake adapters only, no model call."""

import json
import urllib.error
from collections import Counter
from pathlib import Path

import pytest

from agentkit import budget, harness
from agentkit.adapters import agent, live
from agentkit.adapters.scripted import Answer
from agentkit.cli import main
from agentkit.ledger import read_records
from test_budget import write_budget
from agentkit.cases import Case
from test_live import KEY_VARIABLE, MODEL, PRICE, SYSTEM_TEXT, FakeClient, fake_client, five_cases, live_run  # noqa: F401 (fixtures)

ROOMY = {"calls": 100, "tokens": 1_000_000, "usd": 10}
REASON = "Caps for a model with no known price, for the test"


def unpriced(**caps) -> dict:
    return {"reason": REASON} | caps


def exported(run_id: str, out: Path) -> list[dict]:
    assert main(["export", "--run", run_id, "--out", str(out)]) == 0
    return [json.loads(text) for text in (out / "answers.jsonl").read_text(encoding="utf-8").splitlines()]


def parse(**changes) -> budget.Budget:
    data = json.loads((Path("budget.json")).read_text(encoding="utf-8")) | changes
    return budget.parse(json.dumps(data).encode(), "budget.json")


# The budget file.


def test_the_versioned_budget_is_unchanged_and_holds_no_unpriced_entry():
    limits = budget.load()
    assert limits.unpriced == {}
    assert limits.live == budget.Ceiling(calls=200, tokens=30_000_000, usd=20)


@pytest.mark.parametrize("entry", [
    pytest.param({"reason": REASON}, id="no-cap"),
    pytest.param({"max_calls": 3}, id="no-reason"),
    pytest.param(unpriced(max_calls=0), id="zero-calls"),
    pytest.param(unpriced(max_tokens=-1), id="negative-tokens"),
    pytest.param(unpriced(max_seconds=0), id="zero-seconds"),
    pytest.param(unpriced(max_calls=2.5), id="fractional-calls"),
    pytest.param(unpriced(max_calls=True), id="boolean-calls"),
    pytest.param(unpriced(max_seconds=float("inf")), id="infinite-seconds"),
    pytest.param(unpriced(max_calls=3, usd=1), id="an-amount"),
    pytest.param(unpriced(max_calls=3, input_usd_per_mtok=1.0), id="a-price"),
    pytest.param("max_calls=3", id="not-an-object"),
])
def test_an_unpriced_entry_needs_a_reason_and_at_least_one_positive_cap_and_holds_no_amount(entry):
    with pytest.raises(budget.BudgetError):
        parse(unpriced={MODEL: entry})


def test_a_name_both_priced_and_unpriced_is_refused_and_a_priced_model_keeps_its_mandatory_amounts():
    with pytest.raises(budget.BudgetError):
        parse(prices={MODEL: PRICE}, unpriced={MODEL: unpriced(max_calls=3)})
    without_output = {key: value for key, value in PRICE.items() if key != "output_usd_per_mtok"}
    with pytest.raises(budget.BudgetError):
        parse(prices={MODEL: without_output})


@pytest.mark.parametrize("name", budget.MODEL_ADAPTERS)
def test_an_adapter_that_calls_priced_models_has_no_unpriced_entry_by_its_name(name):
    # Else one entry would lift the spend ceiling off every model the adapter can call.
    assert budget.MODEL_ADAPTERS == (live.NAME, agent.LIVE_NAME)
    with pytest.raises(budget.BudgetError):
        parse(unpriced={name: unpriced(max_calls=3)})


def test_the_terms_of_an_unpriced_entry_are_its_caps_within_the_live_ceiling():
    limits = parse(live={"calls": 50, "tokens": 1000, "usd": 10}, unpriced={MODEL: unpriced(max_calls=80, max_seconds=30)})
    terms = limits.terms(MODEL)
    assert (terms.entry, terms.price, terms.seconds) == (MODEL, None, 30)
    # The live ceiling still binds: the lower of the two counts.
    assert (terms.ceiling.calls, terms.ceiling.tokens) == (50, 1000)
    # By adapter name, when the model has no entry.
    by_adapter = parse(unpriced={"external": unpriced(max_tokens=500)}).terms("some-model", "external")
    assert (by_adapter.entry, by_adapter.ceiling.tokens, by_adapter.seconds) == ("external", 500, None)
    assert parse().terms("some-model", "external") is None


# The live adapter with an unpriced model.


def test_a_live_run_of_a_model_with_neither_a_price_nor_a_cap_exits_8_with_a_refused_record_and_no_call(five_cases, fake_client, monkeypatch, capsys):
    write_budget(live=ROOMY, prices={})
    monkeypatch.setenv(KEY_VARIABLE, "not-a-real-key")
    assert (live_run(five_cases, "--live"), len(fake_client)) == (8, 0)
    [record] = read_records()
    assert (record["status"], record["reason"], record["pairs"], record["adapter"]) == ("refused", budget.NO_PRICE_OR_CAP, [], live.NAME)
    assert f"no price and no unpriced entry for {MODEL!r}" in capsys.readouterr().err


def test_an_unpriced_model_stops_at_its_call_cap_and_the_remaining_pairs_are_missing_with_the_reason(five_cases, fake_client, monkeypatch, tmp_path):
    write_budget(live=ROOMY, prices={}, unpriced={MODEL: unpriced(max_calls=3)})
    monkeypatch.setenv(KEY_VARIABLE, "not-a-real-key")
    assert live_run(five_cases, "--live") == 8
    assert len(fake_client) == 3
    [record] = read_records()
    assert (record["status"], record["reason"]) == ("failed", "call_ceiling")
    lines = exported(record["run_id"], tmp_path / "out")
    assert [line["observation_status"] for line in lines] == ["produced"] * 3 + ["missing"] * 2
    assert [line["metadata"] for line in lines[3:]] == [{"reason": "call_ceiling"}] * 2
    # No price: the cost is unknown, never 0.
    assert {line["usage"][MODEL]["cost_usd"] for line in lines[:3]} == {None}
    assert {line["metadata"]["charged_usd"] for line in lines[:3]} == {None}
    assert {line["usage"][MODEL]["tokens"] for line in lines[:3]} == {30}


def test_an_unpriced_model_stops_at_its_token_cap(five_cases, fake_client, monkeypatch, tmp_path):
    # The system text and the question ("Question 1?") bound the input, each with its framing; each fake call counts 10 + 20 = 30 tokens.
    # A cap of that bound + 43 gives the first call 43 output tokens; it leaves 13 + the bound, and 13 is below the 16 a call needs.
    bound = live.request_bound(SYSTEM_TEXT, Case("C1", "Question 1?", "g", "f"))
    write_budget(live=ROOMY, prices={}, unpriced={MODEL: unpriced(max_tokens=bound + 43)})
    monkeypatch.setenv(KEY_VARIABLE, "not-a-real-key")
    assert live_run(five_cases, "--live") == 8
    assert len(fake_client) == 1 and fake_client[0]["max_tokens"] == 43
    [record] = read_records()
    assert (record["status"], record["reason"]) == ("failed", "token_ceiling")
    lines = exported(record["run_id"], tmp_path / "out")
    assert [line["observation_status"] for line in lines] == ["produced"] + ["missing"] * 4
    assert [line["metadata"] for line in lines[1:]] == [{"reason": "token_ceiling"}] * 4


class Clock:
    """A clock the fake client advances by one second per call."""

    def __init__(self):
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch) -> Clock:
    ticking = Clock()
    monkeypatch.setattr(budget, "monotonic", ticking)

    class SlowClient(FakeClient):
        def complete(self, model, prompt, max_tokens, system=None, history=()):
            ticking.now += 1.0
            return super().complete(model, prompt, max_tokens, system, history)

    monkeypatch.setattr(live, "AnthropicClient", SlowClient, raising=False)
    return ticking


def test_an_unpriced_model_stops_at_its_duration_cap(five_cases, fake_client, clock, monkeypatch, tmp_path):
    # The clock starts at the first call; the calls end at 1, 2 and 3 seconds, and no call starts at or past 2.5.
    write_budget(live=ROOMY, prices={}, unpriced={MODEL: unpriced(max_seconds=2.5)})
    monkeypatch.setenv(KEY_VARIABLE, "not-a-real-key")
    assert live_run(five_cases, "--live") == 8
    assert len(fake_client) == 3
    [record] = read_records()
    assert (record["status"], record["reason"]) == ("failed", budget.DURATION_CEILING)
    lines = exported(record["run_id"], tmp_path / "out")
    assert [line["observation_status"] for line in lines] == ["produced"] * 3 + ["missing"] * 2
    assert [line["metadata"] for line in lines[3:]] == [{"reason": budget.DURATION_CEILING}] * 2


class FailingFirst(FakeClient):
    """Fails the first attempt with a server error, which is retried, then answers."""

    def complete(self, model, prompt, max_tokens, system=None, history=()):
        if not FakeClient.calls:
            FakeClient.calls.append({"model": model, "prompt": prompt, "max_tokens": max_tokens})
            raise urllib.error.HTTPError(live.MESSAGES_URL, 500, "Server Error", None, None)
        return super().complete(model, prompt, max_tokens, system, history)


def test_a_failed_attempt_counts_against_the_call_cap(five_cases, fake_client, monkeypatch, tmp_path):
    monkeypatch.setattr(live, "AnthropicClient", FailingFirst, raising=False)
    monkeypatch.setattr(live, "sleep", lambda seconds: None)
    write_budget(live=ROOMY, prices={}, unpriced={MODEL: unpriced(max_calls=3)})
    monkeypatch.setenv(KEY_VARIABLE, "not-a-real-key")
    assert live_run(five_cases, "--live") == 8
    assert len(fake_client) == 3
    [record] = read_records()
    lines = exported(record["run_id"], tmp_path / "out")
    assert [line["observation_status"] for line in lines] == ["produced"] * 2 + ["missing"] * 3
    assert lines[0]["metadata"]["attempts"] == 2


def test_a_retry_the_duration_cap_would_wait_past_is_refused_and_not_waited_for(five_cases, fake_client, clock, monkeypatch, tmp_path):
    waits = []
    monkeypatch.setattr(live, "sleep", waits.append)

    class AsksToWait(FakeClient):
        def complete(self, model, prompt, max_tokens, system=None, history=()):
            FakeClient.calls.append({"model": model, "prompt": prompt, "max_tokens": max_tokens})
            raise urllib.error.HTTPError(live.MESSAGES_URL, 429, "Too Many Requests", {"retry-after": "30"}, None)

    monkeypatch.setattr(live, "AnthropicClient", AsksToWait, raising=False)
    write_budget(live=ROOMY, prices={}, unpriced={MODEL: unpriced(max_seconds=10)})
    monkeypatch.setenv(KEY_VARIABLE, "not-a-real-key")
    assert live_run(five_cases, "--live") == 8
    assert (len(fake_client), waits) == (1, [])
    [record] = read_records()
    assert (record["status"], record["reason"]) == ("failed", budget.DURATION_CEILING)
    lines = exported(record["run_id"], tmp_path / "out")
    assert [line["observation_status"] for line in lines] == ["failed"] + ["missing"] * 4
    assert (lines[0]["metadata"]["reason"], lines[0]["metadata"]["retry_refused_by"], lines[0]["metadata"]["charged_usd"]) == ("provider_error", budget.DURATION_CEILING, None)


def test_the_live_ceiling_still_bounds_an_unpriced_model(five_cases, fake_client, monkeypatch):
    write_budget(live={"calls": 2, "tokens": 1_000_000, "usd": 10}, prices={}, unpriced={MODEL: unpriced(max_seconds=3600)})
    monkeypatch.setenv(KEY_VARIABLE, "not-a-real-key")
    assert (live_run(five_cases, "--live"), len(fake_client)) == (8, 2)
    assert read_records()[0]["reason"] == "call_ceiling"
    write_budget(live={"calls": 0, "tokens": 0, "usd": 0}, prices={}, unpriced={MODEL: unpriced(max_calls=3)})
    assert (live_run(five_cases, "--live"), len(fake_client)) == (8, 2)
    assert read_records()[-1]["reason"] == "live"


# An adapter budgeted by its name, as the external adapter will be.


class CountedAdapter:
    """A budgeted adapter with no model: it binds the terms of its entry and charges every call, failed ones included, to a `budget.Allowance`."""

    name = "external-fake"
    is_live = True
    budget_names = (name,)
    settings = {"adapter": name}

    def __init__(self, tokens_per_call: int = 10, fail_every: int = 0):
        self.calls, self.tokens_per_call, self.fail_every = 0, tokens_per_call, fail_every
        self.allowance = None

    def bind(self, terms: "budget.Terms") -> None:
        self.allowance = budget.Allowance(terms)

    def answer(self, case, repeat):
        self.allowance.check()
        self.calls += 1
        self.allowance.spend(calls=1, tokens=self.tokens_per_call)
        if self.fail_every and self.calls % self.fail_every == 0:
            return Answer(fields={"observation_status": "failed", "metadata": {"reason": "assistant_error"}})
        return Answer(fields={"observation_status": "produced", "raw_answer": f"answer {self.calls}"})


def test_an_adapter_with_no_entry_is_refused_by_name_and_records_refused(five_cases):
    write_budget(live=ROOMY, prices={})
    adapter = CountedAdapter()
    with pytest.raises(budget.BudgetRefused) as refused:
        harness.run(five_cases, "dev", adapter)
    assert (refused.value.reason, adapter.calls) == (budget.NO_PRICE_OR_CAP, 0)
    assert [(record["status"], record["reason"], record["adapter"]) for record in read_records()] == [("refused", budget.NO_PRICE_OR_CAP, "external-fake")]


@pytest.mark.parametrize(("caps", "calls", "reason"), [
    pytest.param({"max_calls": 2}, 2, "call_ceiling", id="calls"),
    pytest.param({"max_tokens": 25}, 3, "token_ceiling", id="tokens"),
])
def test_an_adapter_budgeted_by_name_stops_at_its_cap_counting_its_failed_calls(five_cases, tmp_path, caps, calls, reason):
    write_budget(live=ROOMY, prices={}, unpriced={"external-fake": unpriced(**caps)})
    # Every second call fails: it counts as a call and its tokens as spent.
    adapter = CountedAdapter(fail_every=2)
    run_id = harness.run(five_cases, "dev", adapter)
    assert adapter.calls == calls
    [record] = read_records()
    assert (record["status"], record["reason"]) == ("failed", reason)
    lines = exported(run_id, tmp_path / "out")
    assert Counter(line["observation_status"] for line in lines) == Counter(["produced", "failed", "produced"][:calls]) + Counter({"missing": 5 - calls})
    assert [line["metadata"] for line in lines[calls:]] == [{"reason": reason}] * (5 - calls)


def test_an_allowance_given_the_most_an_attempt_may_use_refuses_it_beyond_the_tokens_left():
    allowance = budget.Allowance(budget.Terms("external", budget.Ceiling(10, 25, 1), None, None))
    allowance.check(tokens_bound=10)
    allowance.spend(calls=1, tokens=20)
    with pytest.raises(budget.CeilingReached) as reached:
        allowance.check(tokens_bound=10)
    assert reached.value.reason == "token_ceiling"
    allowance.check(tokens_bound=5)


def test_an_unknown_token_count_under_a_token_cap_stops_the_next_call():
    terms = budget.Terms("external", budget.Ceiling(10, 1000, 1), None, None)
    allowance = budget.Allowance(terms)
    allowance.check()
    allowance.spend(calls=1, tokens=None)
    with pytest.raises(budget.CeilingReached) as reached:
        allowance.check()
    assert reached.value.reason == "token_ceiling"
