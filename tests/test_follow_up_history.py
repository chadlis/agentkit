"""The frozen history of follow-up Cases (`docs/design.md`, section 2.5; owner decisions of PR 6): `cases.py` reads a Case's `history`, never a References file; it refuses a turn that shows the Case its own Reference; the adapters send the system text, the history, then the question, and every line declares `history_source`. Offline; fake clients and the fake assistant only, no model call, no key."""

import json
import sys
from pathlib import Path

import fake_assistant
import pytest

from agentkit import cases, history_check
from agentkit.adapters import agent, external, live
from agentkit.cases import Case, HistoryError, Turn, read_cases
from agentkit.cli import main
from agentkit.ledger import read_records
from conftest import CHECKOUT
from test_budget import write_budget
from test_export import references_guard
from test_inspect_agent import inspect_run, need_inspect
from test_live_input import FOLLOW_UP, HISTORY_TEXT, HISTORY_USER, stand_in_check, with_a_follow_up  # noqa: F401 (the fixture)
from test_tool_agent import C1_SCRIPT, MODEL, PRICE, ROOMY, exported, fake, scripted_run, text_reply, workload, write_script  # noqa: F401 (the fixtures)

FOLLOW_UPS = [f"D{number}" for number in range(25, 31)]
TWIN_DATABASE = CHECKOUT / "examples" / "chinook" / "data" / "Chinook_Sqlite.sqlite"


def write_cases(workload: Path, rows: list[dict]) -> None:
    (workload / "cases-dev.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def rows_of(workload: Path) -> list[dict]:
    return [json.loads(line) for line in (workload / "cases-dev.jsonl").read_text(encoding="utf-8").splitlines()]


# The Cases file: what it holds, what it refuses.


def test_the_twins_follow_up_cases_hold_their_history_in_order_and_the_others_none_without_opening_the_references(workload_dir):
    references = workload_dir / json.loads((workload_dir / "workload.json").read_text(encoding="utf-8"))["references"]
    with references_guard(references) as seen:
        dev = read_cases(workload_dir, "dev")
    assert seen == []
    followed = {case.case_id: case.history for case in dev if case.history}
    assert sorted(followed) == FOLLOW_UPS
    for number, case_id in enumerate(FOLLOW_UPS, start=1):
        user, assistant = followed[case_id]
        assert (user.role, user.from_case, assistant.role, assistant.from_case) == ("user", None, "assistant", f"D{number:02d}")
    raw = {row["case_id"]: row for row in map(json.loads, (workload_dir / "cases" / "chinook-prose-dev.jsonl").read_text(encoding="utf-8").splitlines())}
    assert {case_id: [turn.text for turn in turns] for case_id, turns in followed.items()} == {case_id: [turn["content"] for turn in raw[case_id]["history"]] for case_id in FOLLOW_UPS}
    assert all(case.history == () for case in dev if case.case_id not in FOLLOW_UPS)


def test_a_case_without_a_history_is_unchanged():
    assert Case("C1", "Q?", "g", "f") == Case("C1", "Q?", "g", "f", ())
    assert cases.history_source(Case("C1", "Q?", "g", "f")) == "none"


@pytest.mark.parametrize(("turn", "code"), [
    pytest.param({"role": "assistant", "content": HISTORY_TEXT, "from_case": "C2"}, cases.HISTORY_SHOWS_OWN_REFERENCE, id="own-case"),
    pytest.param({"role": "assistant", "content": HISTORY_TEXT, "from_case": "C3"}, cases.HISTORY_SOURCE_MISMATCH, id="later-case"),
    pytest.param({"role": "assistant", "content": HISTORY_TEXT, "from_case": "Z9"}, cases.HISTORY_SOURCE_MISMATCH, id="unknown-case"),
    pytest.param({"role": "system", "content": HISTORY_TEXT}, cases.CASE_FIELD_INVALID, id="role"),
    pytest.param({"role": "user", "content": " "}, cases.CASE_FIELD_INVALID, id="blank"),
    pytest.param({"role": "user", "text": HISTORY_TEXT}, cases.CASE_FIELD_INVALID, id="text-key"),
])
def test_a_history_turn_that_shows_its_own_reference_or_is_malformed_is_refused_with_its_code(workload, turn, code):
    rows = rows_of(workload)
    rows[1]["history"] = [{"role": "user", "content": HISTORY_USER}, turn]
    write_cases(workload, rows)
    with pytest.raises(HistoryError) as refused:
        read_cases(workload, "dev")
    assert refused.value.code == code and str(refused.value).startswith(f"{code}: ")


def test_a_run_whose_case_shows_its_own_reference_exits_2_with_nothing_recorded_and_no_call(workload, fake, capsys):
    rows = rows_of(workload)
    rows[1]["history"] = [{"role": "user", "content": HISTORY_USER}, {"role": "assistant", "content": HISTORY_TEXT, "from_case": "C2"}]
    write_cases(workload, rows)
    write_budget(live=ROOMY, prices={MODEL: PRICE})
    assert main(["run", "--workload-dir", str(workload), "--set", "dev", "--adapter", "live", "--model", MODEL, "--live"]) == 2
    assert "HISTORY_SHOWS_OWN_REFERENCE" in capsys.readouterr().err
    assert (fake.bodies, read_records()) == ([], [])


# The external adapter.


def test_an_external_request_for_a_follow_up_holds_the_system_text_the_history_then_the_question_and_one_without_an_empty_history(workload, tmp_path, stand_in_check):
    with_a_follow_up(workload)
    log = tmp_path / "requests.jsonl"
    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps({"log": str(log)}), encoding="utf-8")
    data = json.loads(Path("budget.json").read_text(encoding="utf-8"))
    Path("budget.json").write_text(json.dumps(data | {"unpriced": {external.NAME: {"reason": "the fake assistant", "max_calls": 10}}}), encoding="utf-8")
    assert main(["run", "--workload-dir", str(workload), "--set", "dev", "--adapter", "external", "--command", f"{sys.executable} {fake_assistant.__file__} {plan}", "--configuration", "external"]) == 0
    requests = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    assert [list(request) for request in requests] == [["schema_version", "case_id", "repeat", "configuration", "system_text", "history", "question", "settings"]] * 3
    assert [(request["history"], request["question"]) for request in requests] == [
        ([], HISTORY_USER),
        ([{"role": "user", "text": HISTORY_USER}, {"role": "assistant", "text": HISTORY_TEXT}], FOLLOW_UP),
        ([], "Who is customer 2?"),
    ]
    assert {request["settings"]["history_source"] for request in requests} == {"scripted"}
    lines = exported(read_records()[-1]["run_id"], tmp_path / "out")
    assert [line["metadata"]["history_source"] for line in lines] == ["none", "scripted", "none"]


# The replaying adapters declare history_source as their files do, and are held to it.


def test_scripted_tools_declares_scripted_by_default_and_its_episode_holds_the_history_before_the_question(workload, tmp_path, stand_in_check):
    with_a_follow_up(workload)
    script = write_script(tmp_path / "script.jsonl", [{"case_id": "C2", "repeat": 0, "turns": [{"text": "Its total is 5.94."}]}])
    adapter = agent.build_scripted(script, workload, workload.parent / "small.sqlite")
    assert adapter.settings["history_source"] == "scripted"
    [_, follow_up, _] = read_cases(workload, "dev")
    assert agent.Episode(follow_up, 0, agent.Limits()).messages == [
        {"role": "user", "content": HISTORY_USER}, {"role": "assistant", "content": HISTORY_TEXT}, {"role": "user", "content": FOLLOW_UP},
    ]
    assert scripted_run(workload, script) == 0
    lines = exported(read_records()[-1]["run_id"], tmp_path / "out")
    # The pairs the script holds no line for are missing: their settings declare the run's history_source, their metadata only the reason.
    assert [(line["observation_status"], line["settings"]["history_source"], line["metadata"].get("history_source")) for line in lines] == [
        ("missing", "scripted", None), ("produced", "scripted", "scripted"), ("missing", "scripted", None),
    ]


def test_a_script_that_declares_no_history_and_replays_a_follow_up_case_is_refused_before_the_run_is_recorded(workload, tmp_path, capsys, stand_in_check):
    with_a_follow_up(workload)
    line = {"case_id": "C2", "repeat": 0, "turns": [{"text": "Its total is 5.94."}], "settings": {"history_source": "none"}}
    script = write_script(tmp_path / "script.jsonl", [C1_SCRIPT | {"settings": {"history_source": "none"}}, line])
    assert scripted_run(workload, script) == 2
    assert cases.HISTORY_SOURCE_INCONSISTENT in capsys.readouterr().err
    assert read_records() == []
    # The same script without the follow-up Case's line is consistent: it declares none and replays no follow-up.
    assert scripted_run(workload, write_script(tmp_path / "plain.jsonl", [C1_SCRIPT | {"settings": {"history_source": "none"}}])) == 0
    assert {line["settings"]["history_source"] for line in exported(read_records()[-1]["run_id"], tmp_path / "out")} == {"none"}


def test_the_scripted_adapter_keeps_the_fixtures_declaration_and_is_held_to_it(workload, tmp_path, capsys, stand_in_check):
    with_a_follow_up(workload)
    (workload / "fixtures").mkdir()
    answer = {"repeat": 0, "observation_status": "produced", "raw_answer": "An authored answer.", "settings": {"history_source": "none"}}
    (workload / "fixtures" / "answers-none.jsonl").write_text("".join(json.dumps(answer | {"case_id": case_id}) + "\n" for case_id in ("C1", "C2")), encoding="utf-8")
    assert main(["run", "--workload-dir", str(workload), "--set", "dev", "--adapter", "scripted", "--fixture", "none"]) == 2
    assert cases.HISTORY_SOURCE_INCONSISTENT in capsys.readouterr().err and read_records() == []
    scripted = answer | {"settings": {"history_source": "scripted"}}
    (workload / "fixtures" / "answers-scripted.jsonl").write_text("".join(json.dumps(scripted | {"case_id": case_id}) + "\n" for case_id in ("C1", "C2")), encoding="utf-8")
    assert main(["run", "--workload-dir", str(workload), "--set", "dev", "--adapter", "scripted", "--fixture", "scripted"]) == 0


def test_the_twins_fixtures_and_the_kits_script_declare_history_source_consistently_with_what_they_replay(workload_dir):
    dev = read_cases(workload_dir, "dev")
    from agentkit.adapters.scripted import ScriptedAdapter

    for fixture in ("concise", "verbose"):
        adapter = ScriptedAdapter(workload_dir / "fixtures" / f"answers-{fixture}.jsonl")
        assert adapter.settings["history_source"] == "scripted"
        adapter.check_cases(dev)
    turns, declared = agent.read_script(Path(__file__).resolve().parents[1] / "fixtures" / "tool-agent-chinook-prose-dev.jsonl")
    assert declared["history_source"] == "none" and not {case_id for case_id, _ in turns} & set(FOLLOW_UPS)


# The twin's follow-up Cases, D25 to D30, through the live adapters.


def test_live_sends_each_twin_follow_up_its_system_text_history_and_question_in_that_order(workload_dir, monkeypatch, tmp_path):
    bodies = []

    def send(self, body, seconds=live.DEADLINE_SECONDS):
        bodies.append(body)
        return live.Completion("An answer.", 10, 20, "end_turn")

    monkeypatch.setattr(live.AnthropicClient, "send", send)
    monkeypatch.setenv(live.KEY_VARIABLE, "not-a-real-key")
    write_budget(live=ROOMY, prices={MODEL: PRICE})
    assert main(["run", "--workload-dir", str(workload_dir), "--set", "dev", "--adapter", "live", "--model", MODEL, "--live"]) == 0
    system = cases.configuration_text(workload_dir, "external")
    dev = read_cases(workload_dir, "dev")
    assert len(bodies) == 30
    for case, body in zip(dev, bodies, strict=True):
        assert list(body) == ["model", "max_tokens", "system", "messages"] and body["system"] == system
        assert body["messages"] == [{"role": turn.role, "content": turn.text} for turn in case.history] + [{"role": "user", "content": case.question}]
        assert len(body["messages"]) == (3 if case.case_id in FOLLOW_UPS else 1)
    lines = exported(read_records()[-1]["run_id"], tmp_path / "out")
    assert {(line["settings"]["configuration"], line["settings"]["history_source"]) for line in lines} == {("external", "scripted")}
    assert [line["case_id"] for line in lines if line["metadata"]["history_source"] == "scripted"] == FOLLOW_UPS
    assert {line["metadata"]["history_source"] for line in lines if line["case_id"] not in FOLLOW_UPS} == {"none"}


def test_live_tools_sends_a_twin_follow_up_its_history_before_the_question(workload_dir, fake, tmp_path):
    if not TWIN_DATABASE.is_file():
        pytest.skip("no Chinook database in the checkout")
    write_budget(live=ROOMY, prices={MODEL: PRICE})
    fake.replies = [text_reply(f"Answer {number}.") for number in range(30)]
    assert main(["run", "--workload-dir", str(workload_dir), "--set", "dev", "--adapter", "live-tools", "--model", MODEL, "--live", "--database", str(TWIN_DATABASE)]) == 0
    by_question = {body["messages"][-1]["content"]: body for body in fake.bodies if isinstance(body["messages"][-1]["content"], str)}
    for case in read_cases(workload_dir, "dev"):
        body = by_question[case.question]
        assert body["system"] == agent.system_text(workload_dir)
        assert body["messages"] == [{"role": turn.role, "content": turn.text} for turn in case.history] + [{"role": "user", "content": case.question}]
    lines = exported(read_records()[-1]["run_id"], tmp_path / "out")
    assert [line["case_id"] for line in lines if line["metadata"]["history_source"] == "scripted"] == FOLLOW_UPS


def test_inspect_tools_gives_a_follow_up_its_history_as_sample_input_and_traces_only_the_scripts_turns(workload, tmp_path, stand_in_check):
    need_inspect()
    with_a_follow_up(workload)
    script = write_script(tmp_path / "script.jsonl", [{"case_id": "C2", "repeat": 0, "turns": [
        {"tool_calls": [{"name": "query_readonly", "input": {"sql": "SELECT Total FROM Invoice WHERE InvoiceId = 11"}}]},
        {"text": "Its total is 3.96."},
    ]}])
    assert inspect_run(workload, script) == 0
    [line] = [line for line in exported(read_records()[-1]["run_id"], tmp_path / "out") if line["case_id"] == "C2"]
    assert (line["observation_status"], line["raw_answer"], line["settings"]["history_source"], line["metadata"]["history_source"]) == ("produced", "Its total is 3.96.", "scripted", "scripted")
    assert [step["kind"] for step in line["trace"]] == ["model_turn", "tool_call", "tool_result", "model_turn", "final_answer"]
    assert HISTORY_TEXT not in json.dumps(line["trace"])
    from inspect_ai.log import read_eval_log

    [sample] = read_eval_log(line["metadata"]["inspect_log"]).samples
    assert [(message.role, message.text) for message in sample.input] == [("user", HISTORY_USER), ("assistant", HISTORY_TEXT), ("user", FOLLOW_UP)]


# Hypotrail's pre-flight check of the histories (`agentkit.history_check`).


def test_a_run_with_a_history_hypotrail_cannot_check_is_refused_before_anything_is_recorded(workload, fake, monkeypatch, capsys):
    with_a_follow_up(workload)
    monkeypatch.setenv(history_check.HYPOTRAIL_PYTHON, str(Path("no-such-python").resolve()))
    write_budget(live=ROOMY, prices={MODEL: PRICE})
    assert main(["run", "--workload-dir", str(workload), "--set", "dev", "--adapter", "live-tools", "--model", MODEL, "--live", "--database", str(workload.parent / "small.sqlite")]) == 2
    assert history_check.HISTORY_CHECK_UNAVAILABLE in capsys.readouterr().err
    assert (fake.bodies, read_records()) == ([], [])


def test_a_run_without_any_history_never_asks_hypotrail(workload, fake, monkeypatch):
    monkeypatch.setenv(history_check.HYPOTRAIL_PYTHON, str(Path("no-such-python").resolve()))
    write_budget(live=ROOMY, prices={MODEL: PRICE})
    assert main(["run", "--workload-dir", str(workload), "--set", "dev", "--adapter", "live-tools", "--model", MODEL, "--live", "--database", str(workload.parent / "small.sqlite")]) == 0


def test_hypotrails_verdict_is_reported_by_code_case_and_turn_only(monkeypatch):
    monkeypatch.setattr(history_check, "run_check", lambda directory, partition: {"ok": False, "code": "HISTORY_SOURCE_MISMATCH", "case_id": "C2", "turn": 1, "from_case": "C1"})
    with pytest.raises(HistoryError) as refused:
        history_check.check(Path("w"), "dev", [Case("C2", "Q", "g", "f", (Turn("user", "U"),))])
    assert refused.value.code == "HISTORY_SOURCE_MISMATCH" and "'C2'" in str(refused.value) and "turn 1" in str(refused.value)


def test_a_hypotrail_refusal_that_is_not_about_histories_is_reported_as_a_check_that_could_not_run(monkeypatch):
    monkeypatch.setattr(history_check, "run_check", lambda directory, partition: {"ok": False, "code": "CASE_ID_NOT_UNIQUE"})
    with pytest.raises(HistoryError) as refused:
        history_check.check(Path("w"), "dev", [Case("C2", "Q", "g", "f", (Turn("user", "U"),))])
    assert refused.value.code == history_check.HISTORY_CHECK_UNAVAILABLE and "CASE_ID_NOT_UNIQUE" in str(refused.value)
