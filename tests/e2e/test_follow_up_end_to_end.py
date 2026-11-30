"""Follow-up Cases end to end against the pinned Hypotrail (`docs/design.md`, section 2.5; owner decisions of PR 6): a `live` run of the twin's dev set, through a fake client, sends D25 to D30 their frozen history; its export, whose lines declare `history_source` `scripted` and the Configuration `external`, is accepted by Hypotrail's `import agent` and `assess`. A turn that holds its own Case's reference text without naming it is beyond what the kit sees without the References file: Hypotrail's `init`, which reads them, refuses that Workload. Offline; no model call, no key."""

import json
import shutil
from collections import Counter
from pathlib import Path

from agentkit import harness
from agentkit.adapters import live
from agentkit.cases import configuration_text, read_cases
from test_dev_end_to_end import Commands, agentkit_command, hypotrail_command, json_out

MODEL = "claude-fake-model"
PRICE = {"input_usd_per_mtok": 1.0, "output_usd_per_mtok": 5.0, "as_of": "2026-11-30", "source": "a pricing page, for the test"}
FOLLOW_UPS = [f"D{number}" for number in range(25, 31)]


class RecordingClient:
    """Stands for the Anthropic client: keeps every call's system text, history and question, and answers each with a short text."""

    def __init__(self):
        self.calls = []

    def complete(self, model, prompt, max_tokens, system=None, history=()):
        self.calls.append({"system": system, "history": list(history), "question": prompt})
        return live.Completion(f"An answer to: {prompt}", 10, 20, "end_turn")


def test_a_live_export_with_follow_up_cases_is_imported_and_assessed_by_hypotrail(workload_dir, tmp_path):
    hypotrail = hypotrail_command()
    workload = json.loads((workload_dir / "workload.json").read_text(encoding="utf-8"))
    limits = json.loads(Path("budget.json").read_text(encoding="utf-8"))
    limits["prices"] = limits["prices"] | {MODEL: PRICE}
    Path("budget.json").write_text(json.dumps(limits), encoding="utf-8")
    commands = Commands(tmp_path, workload_dir / workload["references"])
    client = RecordingClient()
    system = configuration_text(workload_dir, live.CONFIGURATION)
    run_id = harness.run(workload_dir, "dev", live.LiveAdapter(MODEL, client, system))

    # The system text, then the history, then the question: D25 to D30 with their two turns, every other Case with none.
    dev = read_cases(workload_dir, "dev")
    assert [call["question"] for call in client.calls] == [case.question for case in dev]
    assert {call["system"] for call in client.calls} == {system}
    assert [case.case_id for case, call in zip(dev, client.calls, strict=True) if call["history"]] == FOLLOW_UPS
    for case, call in zip(dev, client.calls, strict=True):
        assert call["history"] == [{"role": turn.role, "content": turn.text} for turn in case.history]

    out = tmp_path / "export"
    result = commands.run([*agentkit_command(), "export", "--run", run_id, "--out", str(out)], "agentkit-export", watch_references=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert commands.log("agentkit-export") == []
    lines = [json.loads(text) for text in (out / "answers.jsonl").read_text(encoding="utf-8").splitlines()]
    assert Counter(line["observation_status"] for line in lines) == {"produced": 30}
    assert {(line["settings"]["configuration"], line["settings"]["history_source"]) for line in lines} == {("external", "scripted")}
    assert [line["case_id"] for line in lines if line["metadata"]["history_source"] == "scripted"] == FOLLOW_UPS

    examples = str(workload_dir.parent)
    study = str(tmp_path / "study")
    init = json_out(commands.run([*hypotrail, "init", "--workload", "chinook_prose", "--study", study, "--examples-dir", examples, "--json"], "hypotrail-init"))
    imported = commands.run(
        [*hypotrail, "import", "agent", "--study", study, "--source", str(out / "answers.jsonl"), "--population", str(out / "population.json"),
         "--request-id", "import-follow-ups", "--examples-dir", examples],
        "hypotrail-import",
    )
    assert imported.returncode == 0, imported.stdout + imported.stderr
    assert "30 Episodes produced, 0 failed, 0 missing" in imported.stdout, imported.stdout
    observation_set = imported.stdout.rsplit("Observation set ", 1)[1].strip()
    assessed = json_out(commands.run(
        [*hypotrail, "assess", "--study", study, "--observations", observation_set, "--scorer", "text_facts_v1",
         "--references", init["references_id"], "--examples-dir", examples, "--json"],
        "hypotrail-assess",
    ))
    assert assessed["assessment"]["assessment_id"]


def test_a_turn_that_holds_its_own_cases_reference_text_is_refused_by_hypotrails_init_where_the_references_are_read(workload_dir, tmp_path):
    hypotrail = hypotrail_command()
    examples = tmp_path / "examples"
    shutil.copytree(workload_dir.parent / "chinook_prose", examples / "chinook_prose")
    if (workload_dir.parent / "chinook").is_dir():
        shutil.copytree(workload_dir.parent / "chinook", examples / "chinook")
    copy = examples / "chinook_prose"
    workload = json.loads((copy / "workload.json").read_text(encoding="utf-8"))
    # Read by the test, as Hypotrail reads it; the kit never opens this file.
    own = {record["case_id"]: record["reference_text"] for record in map(json.loads, (copy / workload["references"]).read_text(encoding="utf-8").splitlines()) if "reference_text" in record}["D25"]
    cases_file = copy / workload["cases"]["dev"]
    rows = [json.loads(line) for line in cases_file.read_text(encoding="utf-8").splitlines()]
    [d25] = [row for row in rows if row["case_id"] == "D25"]
    d25["history"][1] = {"role": "assistant", "content": own}
    cases_file.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")

    # Without the References file the kit cannot tell this turn from an earlier Case's text: it reads the history as it is.
    [read] = [case for case in read_cases(copy, "dev") if case.case_id == "D25"]
    assert read.history[1].text == own and read.history[1].from_case is None
    # Hypotrail's Workload check, which reads the References, refuses it before any Study holds it.
    commands = Commands(tmp_path, copy / workload["references"])
    refused = commands.run([*hypotrail, "init", "--workload", "chinook_prose", "--study", str(tmp_path / "study"), "--examples-dir", str(examples), "--json"], "hypotrail-init")
    assert refused.returncode != 0
    assert "HISTORY_SHOWS_OWN_REFERENCE" in refused.stdout + refused.stderr, refused.stdout + refused.stderr
