"""What the live adapters send today (`docs/design.md`, section 2.5, an open owner question): `live` sends the Case's question alone, `live-tools` the Workload's system text and the question, and neither sends a follow-up Case's history. Fake clients only; offline, no key."""

import json

from agentkit.adapters import agent, live
from test_budget import write_budget
from test_live import fake_client, live_run as simple_run  # noqa: F401 (the fixture)
from test_tool_agent import MODEL, PRICE, ROOMY, fake, live_run as tools_run, workload  # noqa: F401 (the fixtures)

HISTORY_TEXT = "Customer 1 received invoice 10 and invoice 11."


def with_a_follow_up(workload):
    """C2 becomes a follow-up Case with a scripted history, as `chinook_prose`'s D25 to D30 are."""
    path = workload / "cases-dev.jsonl"
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    rows[1] |= {"question": "And what was its total?", "history": [
        {"role": "user", "content": "Which invoices did customer 1 receive?"},
        {"role": "assistant", "content": HISTORY_TEXT, "from_case": "C1"},
    ]}
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    return workload


def test_live_sends_the_question_alone_and_no_history(workload, fake_client, monkeypatch):
    with_a_follow_up(workload)
    write_budget(live=ROOMY, prices={MODEL: PRICE})
    monkeypatch.setenv("AGENTKIT_ANTHROPIC_API_KEY", "not-a-real-key")
    assert simple_run(workload, "--live") == 0
    assert [call["prompt"] for call in fake_client] == ["Which invoices did customer 1 receive?", "And what was its total?", "Who is customer 2?"]
    assert HISTORY_TEXT not in json.dumps(fake_client)


def test_the_live_clients_request_body_has_no_system_text(monkeypatch):
    bodies = []
    monkeypatch.setattr(live.AnthropicClient, "send", lambda self, body, seconds=live.DEADLINE_SECONDS: bodies.append(body))
    live.AnthropicClient("not-a-real-key").complete(MODEL, "Who is customer 2?", 64)
    assert bodies == [{"model": MODEL, "max_tokens": 64, "messages": [{"role": "user", "content": "Who is customer 2?"}]}]


def test_live_tools_sends_the_workloads_system_text_and_the_question_but_no_history(workload, fake):
    with_a_follow_up(workload)
    write_budget(live=ROOMY, prices={MODEL: PRICE})
    assert tools_run(workload, "--live") == 0
    first_turns = [body for body in fake.bodies if len(body["messages"]) == 1]
    assert [body["messages"] for body in first_turns] == [
        [{"role": "user", "content": question}] for question in ("Which invoices did customer 1 receive?", "And what was its total?", "Who is customer 2?")
    ]
    assert all(body["system"] == agent.system_text(workload) for body in fake.bodies)
    assert HISTORY_TEXT not in json.dumps(fake.bodies)
