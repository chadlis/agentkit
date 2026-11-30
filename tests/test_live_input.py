"""What the live adapters send (`docs/design.md`, section 2.5, settled by the owner's decisions of PR 6): `live` and `live-tools` send the Workload's system text, then a follow-up Case's frozen history, its turns in order, then the question; a Case without a history is sent its question alone after the system text. Each line declares its Configuration and `history_source`. Fake clients only; offline, no key."""

import json

import pytest

from agentkit import history_check
from agentkit.adapters import agent, live
from agentkit.cases import Case, Turn
from agentkit.ledger import read_records
from test_budget import write_budget
from test_live import SYSTEM_TEXT as LIVE_SYSTEM_TEXT, fake_client, live_run as simple_run  # noqa: F401 (the fixture)
from test_tool_agent import MODEL, PRICE, ROOMY, SYSTEM_TEXT, exported, fake, live_run as tools_run, workload  # noqa: F401 (the fixtures)

HISTORY_USER = "Which invoices did customer 1 receive?"
HISTORY_TEXT = "Customer 1 received invoice 10 and invoice 11."
FOLLOW_UP = "And what was its total?"


@pytest.fixture
def stand_in_check(monkeypatch) -> list[tuple]:
    """Hypotrail's pre-flight check of the histories (`agentkit.history_check`), replaced by a stand-in that passes and records what it was asked: these synthetic Workloads have no References file for Hypotrail to read. The real check runs against the twin, in `tests/test_follow_up_history.py` and `tests/e2e/test_follow_up_end_to_end.py`."""
    asked: list[tuple] = []

    def run_check(workload_dir, partition):
        asked.append((workload_dir, partition))
        return {"ok": True}

    monkeypatch.setattr(history_check, "run_check", run_check)
    return asked


def with_a_follow_up(workload):
    """C2 becomes a follow-up Case with a scripted history, as `chinook_prose`'s D25 to D30 are."""
    path = workload / "cases-dev.jsonl"
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    rows[1] |= {"question": FOLLOW_UP, "history": [
        {"role": "user", "content": HISTORY_USER},
        {"role": "assistant", "content": HISTORY_TEXT, "from_case": "C1"},
    ]}
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    return workload


def test_live_sends_the_system_text_then_the_history_then_the_question(workload, fake_client, monkeypatch, tmp_path, stand_in_check):
    with_a_follow_up(workload)
    write_budget(live=ROOMY, prices={MODEL: PRICE})
    monkeypatch.setenv("AGENTKIT_ANTHROPIC_API_KEY", "not-a-real-key")
    assert simple_run(workload, "--live") == 0
    assert [(call["system"], call["history"], call["prompt"]) for call in fake_client] == [
        (SYSTEM_TEXT, [], HISTORY_USER),
        (SYSTEM_TEXT, [{"role": "user", "content": HISTORY_USER}, {"role": "assistant", "content": HISTORY_TEXT}], FOLLOW_UP),
        (SYSTEM_TEXT, [], "Who is customer 2?"),
    ]
    lines = exported(read_records()[-1]["run_id"], tmp_path / "out")
    assert {json.dumps(line["settings"], sort_keys=True) for line in lines} == {json.dumps(
        {"model": MODEL, "configuration": "external", "system_text_sha256": live.hashlib.sha256(SYSTEM_TEXT.encode()).hexdigest(), "history_source": "scripted"}, sort_keys=True)}
    assert [(line["metadata"]["history_source"], line["metadata"]["history_turns"]) for line in lines] == [("none", 0), ("scripted", 2), ("none", 0)]


def test_the_live_clients_request_body_is_the_system_text_the_history_then_the_question(monkeypatch):
    bodies = []
    monkeypatch.setattr(live.AnthropicClient, "send", lambda self, body, seconds=live.DEADLINE_SECONDS: bodies.append(body))
    client = live.AnthropicClient("not-a-real-key")
    client.complete(MODEL, "Who is customer 2?", 64)
    case = Case("C2", FOLLOW_UP, "g", "follow_up", (Turn("user", HISTORY_USER), Turn("assistant", HISTORY_TEXT, "C1")))
    client.complete(MODEL, case.question, 64, system=LIVE_SYSTEM_TEXT, history=tuple(live.history_messages(case)))
    assert bodies == [
        {"model": MODEL, "max_tokens": 64, "messages": [{"role": "user", "content": "Who is customer 2?"}]},
        {"model": MODEL, "max_tokens": 64, "system": LIVE_SYSTEM_TEXT, "messages": [
            {"role": "user", "content": HISTORY_USER}, {"role": "assistant", "content": HISTORY_TEXT}, {"role": "user", "content": FOLLOW_UP},
        ]},
    ]
    # The turn's source names an earlier Case; it is not sent.
    assert "from_case" not in json.dumps(bodies) and "C1" not in json.dumps(bodies)


def test_live_needs_the_workloads_external_system_text(workload, fake_client, monkeypatch):
    (workload / "workload.json").write_text(json.dumps({"cases": {"dev": "cases-dev.jsonl"}}), encoding="utf-8")
    write_budget(live=ROOMY, prices={MODEL: PRICE})
    monkeypatch.setenv("AGENTKIT_ANTHROPIC_API_KEY", "not-a-real-key")
    assert (simple_run(workload, "--live"), fake_client) == (2, [])


def test_live_tools_sends_the_workloads_system_text_then_the_history_then_the_question(workload, fake, tmp_path, stand_in_check):
    with_a_follow_up(workload)
    write_budget(live=ROOMY, prices={MODEL: PRICE})
    assert tools_run(workload, "--live") == 0
    first_turns = [body["messages"] for body in fake.bodies if body["messages"][-1]["role"] == "user" and isinstance(body["messages"][-1]["content"], str)]
    assert first_turns == [
        [{"role": "user", "content": HISTORY_USER}],
        [{"role": "user", "content": HISTORY_USER}, {"role": "assistant", "content": HISTORY_TEXT}, {"role": "user", "content": FOLLOW_UP}],
        [{"role": "user", "content": "Who is customer 2?"}],
    ]
    assert all(body["system"] == agent.system_text(workload) for body in fake.bodies)
    lines = exported(read_records()[-1]["run_id"], tmp_path / "out")
    assert {(line["settings"]["configuration"], line["settings"]["history_source"]) for line in lines} == {(agent.LIVE_CONFIGURATION, "scripted")}
    assert [line["metadata"]["history_source"] for line in lines] == ["none", "scripted", "none"]
