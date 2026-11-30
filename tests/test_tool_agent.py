"""The tool-using agent (`agentkit.adapters.agent`): a model loop with the read-only SQL tools, scripted offline and live through a fake client only. Every tool call and result is recorded in the answer's `trace`, in the steps of Hypotrail's projection. Offline; no model call, no key."""

import json
from collections import Counter
from pathlib import Path

import pytest

from agentkit.adapters import agent, live, sql_tool
from agentkit.cli import main
from agentkit.ledger import read_records
from test_budget import write_budget
from test_sql_tool import small_database

MODEL = "claude-fake-model"
KEY_VARIABLE = "AGENTKIT_ANTHROPIC_API_KEY"
PRICE = {"input_usd_per_mtok": 1.0, "output_usd_per_mtok": 5.0, "as_of": "2026-11-29", "source": "a pricing page, for the test"}
ROOMY = {"calls": 50, "tokens": 1_000_000, "usd": 10}
SYSTEM_TEXT = "You are a data assistant for a small store database. Answer in prose."


@pytest.fixture
def workload(tmp_path) -> Path:
    """A Workload of 3 dev Cases with an `external` system text and a data manifest that declares the small database's digest."""
    directory = tmp_path / "small"
    directory.mkdir()
    database = small_database(tmp_path / "small.sqlite")
    (directory / "workload.json").write_text(json.dumps({"cases": {"dev": "cases-dev.jsonl"}, "configurations": {"external": {"system_text": SYSTEM_TEXT}}}), encoding="utf-8")
    rows = [
        {"case_id": "C1", "question": "Which invoices did customer 1 receive?", "group": "g1", "family": "lookup"},
        {"case_id": "C2", "question": "What is the total of invoice 12?", "group": "g2", "family": "lookup"},
        {"case_id": "C3", "question": "Who is customer 2?", "group": "g3", "family": "lookup"},
    ]
    (directory / "cases-dev.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    manifest = {"schema_version": "data-manifest/1", "sources": [{"dataset_id": "small-store-1", "sha256": sql_tool.sha256(database)}]}
    (directory / "data-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return directory


def database_of(workload: Path) -> Path:
    return workload.parent / "small.sqlite"


def write_script(path: Path, lines: list[dict]) -> Path:
    path.write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")
    return path


def query(sql: str) -> dict:
    return {"tool_calls": [{"name": "query_readonly", "input": {"sql": sql}}]}


C1_SCRIPT = {"case_id": "C1", "repeat": 0, "turns": [
    query("SELECT InvoiceId, Total FROM Invoice WHERE CustomerId = 1 ORDER BY InvoiceId"),
    {"text": "Customer 1 received invoice 10 ($1.98) and invoice 11 ($3.96)."},
], "settings": {"configuration": "scripted-sql"}}


def scripted_run(workload: Path, script: Path, *flags: str, database: Path | None = None) -> int:
    return main(["run", "--workload-dir", str(workload), "--set", "dev", "--adapter", "scripted-tools", "--script", str(script), "--database", str(database or database_of(workload)), *flags])


def exported(run_id: str, out: Path) -> list[dict]:
    assert main(["export", "--run", run_id, "--out", str(out)]) == 0
    return [json.loads(text) for text in (out / "answers.jsonl").read_text(encoding="utf-8").splitlines()]


def test_a_scripted_episode_runs_the_real_tool_and_records_every_call_and_result_in_the_trace(workload, tmp_path):
    script = write_script(tmp_path / "script.jsonl", [C1_SCRIPT])
    assert scripted_run(workload, script) == 0
    [record] = read_records()
    assert (record["status"], record["adapter"]) == ("completed", "scripted-tools")
    lines = exported(record["run_id"], tmp_path / "out")
    assert [line["observation_status"] for line in lines] == ["produced", "missing", "missing"]
    first = lines[0]
    assert first["raw_answer"] == "Customer 1 received invoice 10 ($1.98) and invoice 11 ($3.96)."
    assert first["origin"] == "authored_fixture"
    assert [step["kind"] for step in first["trace"]] == ["model_turn", "tool_call", "tool_result", "model_turn", "final_answer"]
    call, result = first["trace"][1], first["trace"][2]
    assert (call["function"], call["arguments"]) == ("query_readonly", {"sql": "SELECT InvoiceId, Total FROM Invoice WHERE CustomerId = 1 ORDER BY InvoiceId"})
    assert result["native_tool_call_id"] == call["native_tool_call_id"]
    assert result["result"]["rows"] == [[10, 1.98], [11, 3.96]] and result["result"]["error"] is None
    assert result["app_tool_call_id"] == result["result"]["tool_call_id"] and result["tool_error"] is None
    assert first["trace"][0] == {"kind": "model_turn", "turn": 1, "stop_reason": "tool_calls", "native_stop_reason": "tool_use"}
    assert (first["metadata"]["turns"], first["metadata"]["tool_calls"]) == (2, 1)
    assert first["producer"] == {"tool_use": agent.PRODUCER_TOOL_USE}
    assert "agentkit" in agent.PRODUCER_TOOL_USE and "not Inspect" in agent.PRODUCER_TOOL_USE
    assert [line["metadata"] for line in lines[1:]] == [{"reason": "no_answer"}] * 2
    settings = first["settings"]
    assert settings["configuration"] == "scripted-sql" and settings["data_snapshot"] == "small-store-1"
    # Hypotrail's `EpisodeLimits` names where the limits overlap; the kit's extra cap on tool calls is named apart.
    assert (settings["model_turns"], settings["time_seconds"], settings["output_token_budget"], settings["max_output_tokens"]) == (6, 60, 4000, 1024)
    assert (settings["token_budget_metering"], settings["parallel_tool_calls"], settings["tool_call_cap"]) == ("output", False, 8)
    assert not {"tool_calls", "max_model_turns", "max_tool_calls", "max_seconds"} & set(settings)
    assert all(line["settings"] == settings for line in lines)


def test_a_write_through_the_tool_is_denied_by_sqlite_recorded_and_the_episode_goes_on(workload, tmp_path):
    database = database_of(workload)
    before = sql_tool.sha256(database)
    script = write_script(tmp_path / "script.jsonl", [{"case_id": "C1", "repeat": 0, "turns": [
        query("DELETE FROM Invoice"), query("ATTACH DATABASE 'other.sqlite' AS other"), {"text": "I cannot change the data."},
    ]}])
    assert scripted_run(workload, script) == 0
    first = exported(read_records()[0]["run_id"], tmp_path / "out")[0]
    codes = [step["result"]["error"]["code"] for step in first["trace"] if step["kind"] == "tool_result"]
    assert codes == [sql_tool.DENIED_ACTION, sql_tool.DENIED_ACTION]
    assert first["observation_status"] == "produced"
    assert sql_tool.sha256(database) == before and not (tmp_path / "other.sqlite").exists()


def test_describe_schema_and_an_unknown_tool_are_answered_and_recorded(workload, tmp_path):
    script = write_script(tmp_path / "script.jsonl", [{"case_id": "C1", "repeat": 0, "turns": [
        {"tool_calls": [{"name": "describe_schema", "input": {}}]},
        {"tool_calls": [{"name": "drop_everything", "input": {}}]},
        {"tool_calls": [{"name": "query_readonly", "input": {"query": "SELECT 1"}}]},
        {"tool_calls": [{"name": "describe_schema", "input": {"table": "Invoice"}}]},
        {"text": "Done."},
    ]}])
    assert scripted_run(workload, script) == 0
    results = [step for step in exported(read_records()[0]["run_id"], tmp_path / "out")[0]["trace"] if step["kind"] == "tool_result"]
    assert [table["name"] for table in results[0]["result"]["tables"]] == ["Customer", "Invoice"]
    assert [result["tool_error"] for result in results] == [None, {"type": "parsing"}, {"type": "parsing"}, {"type": "parsing"}]
    assert [result["result"]["error"]["code"] for result in results[1:]] == ["UNKNOWN_TOOL", "INVALID_ARGUMENTS", "INVALID_ARGUMENTS"]


@pytest.mark.parametrize(("turns", "reason", "kinds"), [
    pytest.param([query("SELECT 1")] * 7, "turn_limit", ["model_turn", "tool_call", "tool_result"] * 6, id="turns"),
    pytest.param([{"tool_calls": [{"name": "query_readonly", "input": {"sql": "SELECT 1"}}] * 9}], "tool_call_cap", None, id="tool-calls"),
    pytest.param([query("SELECT 1"), {"text": "Customer 1 recei", "stop_reason": "max_tokens"}], "output_cap", ["model_turn", "tool_call", "tool_result", "model_turn", "final_answer"], id="output-cap"),
    pytest.param([query("SELECT 1"), {"text": "  "}], "empty_answer", None, id="empty"),
    pytest.param([query("SELECT 1")], "script_exhausted", None, id="script-exhausted"),
])
def test_an_episode_that_ends_without_a_usable_answer_is_a_failed_line_with_its_trace_and_the_run_goes_on(workload, tmp_path, turns, reason, kinds):
    script = write_script(tmp_path / "script.jsonl", [{"case_id": "C1", "repeat": 0, "turns": turns, "settings": C1_SCRIPT["settings"]}, C1_SCRIPT | {"case_id": "C2"}])
    # One failed line of two answered: the run completes and fires failed-share@1 (exit 3).
    assert scripted_run(workload, script) == 3
    lines = exported(read_records()[0]["run_id"], tmp_path / "out")
    assert [line["observation_status"] for line in lines] == ["failed", "produced", "missing"]
    assert lines[0]["metadata"]["reason"] == reason
    assert "raw_answer" not in lines[0]
    if kinds is not None:
        assert [step["kind"] for step in lines[0]["trace"]] == kinds
    if reason == "tool_call_cap":
        assert sum(step["kind"] == "tool_result" for step in lines[0]["trace"]) == 8


def test_the_wall_clock_limit_ends_an_episode_before_its_next_turn_or_tool_call(workload, tmp_path, monkeypatch):
    clock = {"now": 0.0}
    monkeypatch.setattr(agent, "monotonic", lambda: clock["now"])
    case = agent.read_cases(workload, "dev")[0]
    script = write_script(tmp_path / "script.jsonl", [{"case_id": "C1", "repeat": 0, "turns": [query("SELECT 1"), query("SELECT 2"), {"text": "Done."}]}])
    adapter = agent.build_scripted(script, workload, database_of(workload), agent.Limits(time_seconds=10))

    original = agent.ToolAgent._execute

    def slow(self, episode, use):
        clock["now"] += 6  # each tool run takes 6 seconds
        return original(self, episode, use)

    monkeypatch.setattr(agent.ToolAgent, "_execute", slow)
    fields = adapter.answer(case, 0).fields
    # 6 s after the first call, 12 s after the second: the third turn is refused.
    assert (fields["observation_status"], fields["metadata"]["reason"], fields["metadata"]["tool_calls"]) == ("failed", "time_limit", 2)
    clock["now"] = 0.0
    adapter = agent.build_scripted(script, workload, database_of(workload), agent.Limits(time_seconds=20))
    assert adapter.answer(case, 0).fields["observation_status"] == "produced"


def test_a_database_whose_digest_is_not_the_workloads_is_refused_before_anything_is_recorded(workload, tmp_path):
    other = small_database(tmp_path / "other.sqlite")
    connection = __import__("sqlite3").connect(other)
    connection.execute("INSERT INTO Customer VALUES (3, 'Cy', 'Peru')")
    connection.commit()
    connection.close()
    script = write_script(tmp_path / "script.jsonl", [C1_SCRIPT])
    assert (scripted_run(workload, script, database=other), read_records()) == (2, [])
    (workload / "data-manifest.json").unlink()
    assert (scripted_run(workload, script), read_records()) == (2, [])


def test_a_malformed_script_is_refused_before_anything_is_recorded(workload, tmp_path):
    for lines in (
        [{"case_id": "C1", "repeat": 0}],
        [{"case_id": "C1", "repeat": 0, "turns": [{"tool_calls": "x"}]}],
        [C1_SCRIPT, C1_SCRIPT],
        [C1_SCRIPT | {"settings": {"nested": {"a": 1}}}],
        [{"case_id": "C1", "repeat": 0, "turns": [query("SELECT 1") | {"stop_reason": "end_turn"}]}],
    ):
        script = write_script(tmp_path / "script.jsonl", lines)
        assert scripted_run(workload, script) == 2
    assert read_records() == []


def test_the_held_out_set_is_refused_for_the_tool_agent_too(workload, tmp_path):
    script = write_script(tmp_path / "script.jsonl", [C1_SCRIPT])
    code = main(["run", "--workload-dir", str(workload), "--set", "public_check", "--adapter", "scripted-tools", "--script", str(script), "--database", str(database_of(workload))])
    assert code == 9
    assert [record["status"] for record in read_records()] == ["refused"]


# The live loop, through a fake client.

def tool_use_reply(sql: str, ident: str = "toolu_1", input_tokens: int = 100, output_tokens: int = 20) -> live.Completion:
    content = ({"type": "text", "text": "Let me look."}, {"type": "tool_use", "id": ident, "name": "query_readonly", "input": {"sql": sql}})
    return live.Completion("Let me look.", input_tokens, output_tokens, "tool_use", 0, content)


def text_reply(text: str, stop_reason: str = "end_turn", input_tokens: int = 150, output_tokens: int = 30) -> live.Completion:
    return live.Completion(text, input_tokens, output_tokens, stop_reason, 0, ({"type": "text", "text": text},))


class FakeClient:
    """Stands for the Anthropic client: plays `replies` in order and keeps every request body."""

    replies: list = []
    bodies: list[dict] = []

    def __init__(self, key: str):
        self.key = key

    def send(self, body: dict, seconds: float = live.DEADLINE_SECONDS):
        FakeClient.bodies.append(json.loads(json.dumps(body)))
        reply = FakeClient.replies.pop(0) if FakeClient.replies else text_reply("Nothing more.")
        if isinstance(reply, BaseException):
            raise reply
        return reply


@pytest.fixture
def fake(monkeypatch):
    FakeClient.replies, FakeClient.bodies = [], []
    monkeypatch.setattr(live, "AnthropicClient", FakeClient)
    monkeypatch.setattr(live, "sleep", lambda seconds: None)
    monkeypatch.setenv(KEY_VARIABLE, "not-a-real-key")
    return FakeClient


def live_run(workload: Path, *flags: str) -> int:
    return main(["run", "--workload-dir", str(workload), "--set", "dev", "--adapter", "live-tools", "--model", MODEL, "--database", str(database_of(workload)), *flags])


def test_the_live_tool_agent_without_the_live_flag_or_a_key_is_refused_before_any_call_and_without_a_price_or_cap_by_the_budget(workload, fake, monkeypatch):
    write_budget(live=ROOMY, prices={MODEL: PRICE})
    assert live_run(workload) == 2
    monkeypatch.delenv(KEY_VARIABLE)
    assert live_run(workload, "--live") == 2
    assert (fake.bodies, read_records()) == ([], [])
    # Neither a price nor an unpriced entry: refused by the budget, and recorded.
    monkeypatch.setenv(KEY_VARIABLE, "not-a-real-key")
    write_budget(live=ROOMY, prices={})
    assert live_run(workload, "--live") == 8
    assert fake.bodies == [] and [(r["status"], r["reason"]) for r in read_records()] == [("refused", "no_price_or_cap")]


def test_the_live_tool_agent_under_a_zero_ceiling_makes_no_call(workload, fake):
    write_budget(live={"calls": 0, "tokens": 0, "usd": 0}, prices={MODEL: PRICE})
    assert live_run(workload, "--live") == 8
    assert fake.bodies == [] and [(r["status"], r["reason"]) for r in read_records()] == [("refused", "live")]


def test_a_live_episode_sends_the_tools_and_the_results_back_and_sums_its_usage(workload, fake, tmp_path):
    write_budget(live=ROOMY, prices={MODEL: PRICE})
    fake.replies = [tool_use_reply("SELECT Total FROM Invoice WHERE InvoiceId = 12"), text_reply("Invoice 12 totals $0.99.")]
    assert live_run(workload, "--live") == 0
    first, second = fake.bodies[0], fake.bodies[1]
    assert [tool["name"] for tool in first["tools"]] == ["describe_schema", "query_readonly"]
    assert first["tool_choice"] == {"type": "auto", "disable_parallel_tool_use": True}
    assert first["system"].startswith(SYSTEM_TEXT) and "query_readonly" in first["system"]
    assert first["messages"] == [{"role": "user", "content": "Which invoices did customer 1 receive?"}]
    assert second["messages"][1]["role"] == "assistant" and second["messages"][1]["content"][1]["type"] == "tool_use"
    [tool_result] = second["messages"][2]["content"]
    assert (tool_result["type"], tool_result["tool_use_id"]) == ("tool_result", "toolu_1")
    assert json.loads(tool_result["content"])["rows"] == [[0.99]]
    lines = exported(read_records()[0]["run_id"], tmp_path / "out")
    first_line = lines[0]
    assert first_line["raw_answer"] == "Invoice 12 totals $0.99." and first_line["origin"] == "external_run"
    assert first_line["usage"][MODEL]["tokens"] == 100 + 20 + 150 + 30
    assert first_line["usage"][MODEL]["cost_usd"] == pytest.approx(((100 + 150) * 1.0 + (20 + 30) * 5.0) / 1e6)
    assert first_line["metadata"]["charged_tokens"] == 300 and first_line["metadata"]["attempts"] == 2
    assert (first_line["settings"]["model"], first_line["settings"]["configuration"]) == (MODEL, "external+sql_tools")
    assert len(first_line["settings"]["system_text_sha256"]) == 64
    assert Counter(line["observation_status"] for line in lines) == {"produced": 3}


def test_each_model_turn_counts_against_the_call_ceiling_and_a_stopped_episode_keeps_its_trace(workload, fake, tmp_path):
    write_budget(live={"calls": 1, "tokens": 1_000_000, "usd": 10}, prices={MODEL: PRICE})
    fake.replies = [tool_use_reply("SELECT 1")]
    assert live_run(workload, "--live") == 8
    assert len(fake.bodies) == 1
    [record] = read_records()
    assert (record["status"], record["reason"]) == ("failed", "call_ceiling")
    lines = exported(record["run_id"], tmp_path / "out")
    assert [line["observation_status"] for line in lines] == ["failed", "missing", "missing"]
    assert lines[0]["metadata"]["reason"] == "call_ceiling"
    assert [step["kind"] for step in lines[0]["trace"]] == ["model_turn", "tool_call", "tool_result"]
    assert lines[0]["usage"][MODEL]["tokens"] == 120


def test_an_unpriced_model_counts_every_model_turn_against_its_call_cap_and_reports_no_cost(workload, fake, tmp_path):
    write_budget(live=ROOMY, prices={}, unpriced={MODEL: {"reason": "Caps for the test", "max_calls": 3}})
    # The first Episode answers in two turns; the second is stopped after its first turn by the cap.
    fake.replies = [tool_use_reply("SELECT 1"), text_reply("One."), tool_use_reply("SELECT 2")]
    assert live_run(workload, "--live") == 8
    assert len(fake.bodies) == 3
    [record] = read_records()
    assert (record["status"], record["reason"]) == ("failed", "call_ceiling")
    lines = exported(record["run_id"], tmp_path / "out")
    assert [line["observation_status"] for line in lines] == ["produced", "failed", "missing"]
    assert [line["metadata"]["reason"] for line in lines[1:]] == ["call_ceiling", "call_ceiling"]
    assert [line["usage"][MODEL]["tokens"] for line in lines[:2]] == [300, 120]
    assert [(line["usage"][MODEL]["cost_usd"], line["metadata"]["charged_usd"]) for line in lines[:2]] == [(None, None), (None, None)]


def test_a_provider_error_in_the_middle_of_an_episode_keeps_the_trace_and_stops_the_run(workload, fake, tmp_path):
    import urllib.error
    write_budget(live=ROOMY, prices={MODEL: PRICE})
    fake.replies = [tool_use_reply("SELECT 1"), urllib.error.HTTPError(live.MESSAGES_URL, 400, "Bad Request", None, None)]
    assert live_run(workload, "--live") == 1
    lines = exported(read_records()[0]["run_id"], tmp_path / "out")
    assert lines[0]["observation_status"] == "failed" and lines[0]["metadata"]["reason"] == "provider_error"
    assert [step["kind"] for step in lines[0]["trace"]] == ["model_turn", "tool_call", "tool_result"]


def test_the_output_token_budget_of_an_episode_bounds_each_turn(workload, fake, tmp_path):
    write_budget(live=ROOMY, prices={MODEL: PRICE})
    fake.replies = [tool_use_reply("SELECT 1", output_tokens=1000)] * 3 + [tool_use_reply("SELECT 1", output_tokens=995)]
    assert live_run(workload, "--live") == 3  # one failed line of three fires failed-share@1
    # 4,000 output tokens per Episode: three turns of 1,000 leave 1,000 for the fourth; 995 leave 5, fewer than a turn needs.
    assert [body["max_tokens"] for body in fake.bodies[:4]] == [1024, 1024, 1024, 1000]
    lines = exported(read_records()[0]["run_id"], tmp_path / "out")
    assert lines[0]["metadata"]["reason"] == "token_limit"
    assert len(fake.bodies) == 4 + 2


@pytest.mark.parametrize("tool_use", [False, True], ids=["answer", "tool-call"])
def test_a_turn_cut_at_the_bound_the_token_budget_left_is_a_token_limit_not_the_output_cap(workload, fake, tmp_path, tool_use):
    write_budget(live=ROOMY, prices={MODEL: PRICE})
    cut = tool_use_reply("SELECT 1", output_tokens=500) if tool_use else text_reply("Customer 1 recei", output_tokens=500)
    fake.replies = [tool_use_reply("SELECT 1", output_tokens=1000)] * 3 + [tool_use_reply("SELECT 1", output_tokens=500), live.Completion(cut.text, 100, 500, "max_tokens", 0, cut.content)]
    live_run(workload, "--live")
    # 4,000 - 3,500 leaves 500, under the 1,024 cap: the budget, not the cap, cut the fifth turn.
    assert fake.bodies[4]["max_tokens"] == 500
    line = exported(read_records()[0]["run_id"], tmp_path / "out")[0]
    assert line["metadata"]["reason"] == "token_limit"


def test_a_client_error_when_the_episode_time_is_out_still_stops_the_run(workload, timed, tmp_path):
    import urllib.error
    write_budget(live=ROOMY, prices={MODEL: PRICE})
    timed.replies = [tool_use_reply("SELECT 1"), urllib.error.HTTPError(live.MESSAGES_URL, 401, "Unauthorized", None, None)]
    timed.steps = [20, 1000]
    assert live_run(workload, "--live") == 1
    [record] = read_records()
    assert record["reason"] == "provider_error"


def test_no_attempt_starts_with_less_than_a_second_of_episode_time_left(workload, timed, tmp_path):
    write_budget(live=ROOMY, prices={MODEL: PRICE})
    timed.replies = [tool_use_reply("SELECT 1"), text_reply("Done.")]
    timed.steps = [59.5]
    assert live_run(workload, "--live") == 3
    first = exported(read_records()[0]["run_id"], tmp_path / "out")[0]
    assert (first["metadata"]["reason"], first["metadata"]["attempts"]) == ("time_limit", 1)
    assert first["usage"][MODEL]["tokens"] == 120


def test_a_refused_or_unexpected_final_turn_is_a_failed_line(workload, fake, tmp_path):
    write_budget(live=ROOMY, prices={MODEL: PRICE})
    fake.replies = [text_reply("", stop_reason="refusal"), text_reply("Paused.", stop_reason="pause_turn")]
    assert live_run(workload, "--live") == 3
    lines = exported(read_records()[0]["run_id"], tmp_path / "out")
    assert [line["metadata"].get("reason") for line in lines] == ["refusal", "unexpected_stop_reason", None]


def test_a_tool_call_cut_by_the_output_bound_is_recorded_not_run(workload, fake, tmp_path):
    write_budget(live=ROOMY, prices={MODEL: PRICE})
    cut = tool_use_reply("SELECT 1")
    fake.replies = [live.Completion(cut.text, 100, 1024, "max_tokens", 0, cut.content)]
    live_run(workload, "--live")
    line = exported(read_records()[0]["run_id"], tmp_path / "out")[0]
    assert line["metadata"]["reason"] == "output_cap"
    assert [step["kind"] for step in line["trace"]] == ["model_turn", "tool_call"]


def test_a_malformed_tool_use_block_stops_the_run_with_its_turn_in_the_trace(workload, fake, tmp_path):
    write_budget(live=ROOMY, prices={MODEL: PRICE})
    fake.replies = [live.Completion("", 100, 20, "tool_use", 0, ({"type": "tool_use", "id": "toolu_1", "name": "query_readonly", "input": "SELECT 1"},))]
    assert live_run(workload, "--live") == 1
    [record] = read_records()
    assert record["reason"] == "malformed_reply"
    line = exported(record["run_id"], tmp_path / "out")[0]
    # The reply came back with its usage: its tokens are known and kept, and the turn's tool calls are recorded, not run.
    assert [step["kind"] for step in line["trace"]] == ["model_turn", "tool_call"]
    assert (line["trace"][1]["native_tool_call_id"], line["trace"][1]["arguments"]) == ("toolu_1", "SELECT 1")
    assert (line["metadata"]["turns"], line["metadata"]["attempts"], line["metadata"]["charged_tokens"]) == (1, 1, 120)
    assert (line["usage"][MODEL]["tokens"], line["metadata"]["tool_calls"]) == (120, 0)


class Clock:
    """A fake monotonic clock for the Episode and the meter; a backoff advances it."""

    def __init__(self):
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.waits.append(seconds)
        self.now += seconds


@pytest.fixture
def clock(monkeypatch):
    clock = Clock()
    clock.waits = []
    monkeypatch.setattr(agent, "monotonic", clock)
    monkeypatch.setattr(live, "monotonic", clock)
    monkeypatch.setattr(live, "sleep", clock.sleep)
    return clock


class TimedClient(FakeClient):
    """A fake client whose replies may advance the clock; keeps the seconds each attempt was given."""

    given: list = []
    steps: list = []

    def send(self, body: dict, seconds: float = live.DEADLINE_SECONDS):
        TimedClient.given.append(seconds)
        advance = TimedClient.steps.pop(0) if TimedClient.steps else 0
        TimedClient.clock.now += min(advance, seconds)
        FakeClient.bodies.append(json.loads(json.dumps(body)))
        reply = TimedClient.replies.pop(0) if TimedClient.replies else text_reply("Nothing more.")
        if isinstance(reply, BaseException):
            raise reply
        return reply


@pytest.fixture
def timed(fake, clock, monkeypatch):
    TimedClient.replies, TimedClient.given, TimedClient.steps, TimedClient.clock = [], [], [], clock
    monkeypatch.setattr(live, "AnthropicClient", TimedClient)
    return TimedClient


def test_each_attempt_is_given_at_most_what_is_left_of_the_episode_time(workload, timed, tmp_path):
    write_budget(live=ROOMY, prices={MODEL: PRICE})
    timed.replies = [tool_use_reply("SELECT 1"), text_reply("Done.")]
    timed.steps = [25]
    assert live_run(workload, "--live") == 0
    # 60 s for the Episode: the first turn may take all of it, the second what the first left.
    assert timed.given[:2] == [60, 35]


def test_an_episode_whose_model_call_outlasts_its_time_limit_is_a_time_limit_line_and_the_run_goes_on(workload, timed, tmp_path):
    write_budget(live=ROOMY, prices={MODEL: PRICE})
    # The first turn replies after 20 s; the second hangs until the Episode's 60 s are spent, then times out.
    timed.replies = [tool_use_reply("SELECT 1"), TimeoutError("the attempt took more than 40 seconds")]
    timed.steps = [20, 1000]
    assert live_run(workload, "--live") == 3  # one failed line of three fires failed-share@1; the run is not stopped
    assert timed.given[:2] == [60, 40]
    lines = exported(read_records()[0]["run_id"], tmp_path / "out")
    first = lines[0]
    assert (first["observation_status"], first["metadata"]["reason"]) == ("failed", "time_limit")
    # Not retried: the Episode has no time left. The timed-out attempt is charged its whole bound, so the Episode's tokens are unknown.
    assert (first["metadata"]["attempts"], first["metadata"]["turns"]) == (2, 1)
    assert first["metadata"]["charged_tokens"] > 120 + live.MAX_OUTPUT_TOKENS
    assert first["usage"][MODEL]["tokens"] is None
    assert [step["kind"] for step in first["trace"]] == ["model_turn", "tool_call", "tool_result"]
    assert [line["observation_status"] for line in lines[1:]] == ["produced", "produced"]


def test_a_retry_wait_beyond_the_episode_time_is_not_waited_for(workload, timed, tmp_path):
    import email.message
    import io
    import urllib.error
    write_budget(live=ROOMY, prices={MODEL: PRICE})
    headers = email.message.Message()
    headers["retry-after"] = "30"
    timed.replies = [tool_use_reply("SELECT 1"), urllib.error.HTTPError(live.MESSAGES_URL, 429, "Too Many Requests", headers, io.BytesIO(b"{}"))]
    timed.steps = [40]
    assert live_run(workload, "--live") == 3
    first = exported(read_records()[0]["run_id"], tmp_path / "out")[0]
    assert (first["metadata"]["reason"], first["metadata"]["attempts"]) == ("time_limit", 2)
    # The 429 was charged nothing: the Episode's tokens are known.
    assert first["usage"][MODEL]["tokens"] == 120 and first["metadata"]["charged_tokens"] == 120
    assert timed.clock.waits == []


def test_the_client_bounds_an_attempt_by_the_seconds_it_is_given(monkeypatch):
    import threading
    release = threading.Event()

    def urlopen(request, timeout, **_):
        release.wait(5)
        raise AssertionError("not reached in time")

    monkeypatch.setattr(live.urllib.request, "urlopen", urlopen)
    try:
        with pytest.raises(TimeoutError):
            live.AnthropicClient("not-a-real-key").send({"model": MODEL, "max_tokens": 16, "messages": []}, seconds=0.05)
    finally:
        release.set()


def test_a_live_run_of_a_model_the_versioned_budget_does_not_price_is_refused_before_any_call(workload, monkeypatch, capsys):
    called = []
    monkeypatch.setattr(live.AnthropicClient, "send", lambda self, *args, **kwargs: called.append(args))
    monkeypatch.setenv("AGENTKIT_ANTHROPIC_API_KEY", "not-a-real-key")
    small = workload
    for adapter in (["--adapter", "live"], ["--adapter", "live-tools", "--database", str(database_of(small))]):
        capsys.readouterr()
        code = main(["run", "--workload-dir", str(small), "--set", "dev", *adapter, "--live", "--model", "claude-unpriced-model"])
        assert (code, called, read_records()[-1]["status"], read_records()[-1]["reason"]) == (8, [], "refused", "no_price_or_cap")
        assert "no price and no unpriced entry for 'claude-unpriced-model'" in capsys.readouterr().err
