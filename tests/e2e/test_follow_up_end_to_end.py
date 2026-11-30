"""Follow-up Cases end to end against the pinned Hypotrail (`docs/design.md`, section 2.5; owner decisions of PR 6): a `live` run of the twin's dev set, through a fake client, sends D25 to D30 their frozen history; its export, whose lines declare `history_source` `scripted` and the Configuration `external`, is accepted by Hypotrail's `import agent` and `assess`. A turn that holds its own Case's reference text without naming it is refused before the run, by Hypotrail's check in its own process, the kit's process never opening the References file. Offline; no model call, no key."""

import json
import shutil
from collections import Counter
import sys
from pathlib import Path

from agentkit import harness, history_check
from agentkit.adapters import live
from agentkit.cases import HISTORY_SHOWS_OWN_REFERENCE, configuration_text, read_cases
from agentkit.cli import main
from agentkit.ledger import read_records
from test_dev_end_to_end import Commands, agentkit_command, hypotrail_command, json_out, kit_clone
from test_export import references_guard

ROOT = Path(__file__).resolve().parents[2]
FAKE = ROOT / "tests" / "fake_assistant.py"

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


def own_reference_copy(workload_dir: Path, tmp_path: Path) -> tuple[Path, str]:
    """A copy of the twin whose D25 history ends with D25's own reference text, naming no source; and that text, which the test reads as Hypotrail does."""
    copy = tmp_path / "examples" / "chinook_prose"
    shutil.copytree(workload_dir, copy)
    workload = json.loads((copy / "workload.json").read_text(encoding="utf-8"))
    own = {record["case_id"]: record["reference_text"] for record in map(json.loads, (copy / workload["references"]).read_text(encoding="utf-8").splitlines()) if "reference_text" in record}["D25"]
    cases_file = copy / workload["cases"]["dev"]
    rows = [json.loads(line) for line in cases_file.read_text(encoding="utf-8").splitlines()]
    [d25] = [row for row in rows if row["case_id"] == "D25"]
    d25["history"][1] = {"role": "assistant", "content": own}
    cases_file.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    return copy, own


def test_the_twins_histories_pass_hypotrails_check(workload_dir):
    hypotrail_command()
    assert history_check.run_check(workload_dir, "dev") == {"ok": True}


def test_a_turn_holding_its_own_cases_reference_without_a_source_is_refused_before_any_call_and_the_kit_never_opens_the_references(workload_dir, tmp_path, capsys, monkeypatch):
    hypotrail_command()
    copy, own = own_reference_copy(workload_dir, tmp_path)
    references = copy / json.loads((copy / "workload.json").read_text(encoding="utf-8"))["references"]
    # Without the References the kit reads the turn as it is: only Hypotrail can tell it is D25's own Reference.
    [read] = [case for case in read_cases(copy, "dev") if case.case_id == "D25"]
    assert read.history[1].text == own and read.history[1].from_case is None
    assert history_check.run_check(copy, "dev") == {"ok": False, "code": HISTORY_SHOWS_OWN_REFERENCE, "case_id": "D25", "turn": 1}

    calls = []

    def send(self, body, seconds=live.DEADLINE_SECONDS):
        calls.append(body)
        return live.Completion("An answer.", 10, 20, "end_turn")

    limits = json.loads(Path("budget.json").read_text(encoding="utf-8"))
    Path("budget.json").write_text(json.dumps(limits | {"prices": limits["prices"] | {MODEL: PRICE}}), encoding="utf-8")
    monkeypatch.setattr(live.AnthropicClient, "send", send)
    monkeypatch.setenv(live.KEY_VARIABLE, "not-a-real-key")
    with references_guard(references) as seen:
        code = main(["run", "--workload-dir", str(copy), "--set", "dev", "--adapter", "live", "--model", MODEL, "--live"])
    err = capsys.readouterr().err
    assert (code, calls, read_records(), seen) == (2, [], [], [])
    assert HISTORY_SHOWS_OWN_REFERENCE in err and "'D25'" in err and own not in err


def test_the_external_command_is_never_started_for_such_a_workload_and_only_hypotrails_process_reads_the_references(workload_dir, tmp_path):
    hypotrail_command()
    copy, own = own_reference_copy(workload_dir, tmp_path)
    references = copy / json.loads((copy / "workload.json").read_text(encoding="utf-8"))["references"]
    work = kit_clone(tmp_path)
    limits = json.loads((work / "budget.json").read_text(encoding="utf-8"))
    limits["unpriced"] = {"external": {"reason": "the fake assistant of the end-to-end test", "max_calls": 40}}
    (work / "budget.json").write_text(json.dumps(limits), encoding="utf-8")
    log = tmp_path / "requests.jsonl"
    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps({"log": str(log)}), encoding="utf-8")
    commands = Commands(tmp_path, references, cwd=work)
    refused = commands.run(
        [*agentkit_command(), "run", "--workload-dir", str(copy), "--set", "dev", "--adapter", "external", "--command", f"{sys.executable} {FAKE} {plan}", "--configuration", "external"],
        "agentkit-run", watch_references=True,
    )
    assert refused.returncode == 2, refused.stdout + refused.stderr
    assert HISTORY_SHOWS_OWN_REFERENCE in refused.stderr and own not in refused.stderr + refused.stdout
    assert not log.exists() and not (work / "ledger" / "runs.jsonl").exists()
    # The kit's own process never opened the References; Hypotrail's check, a child process, did.
    assert commands.log("agentkit-run") == []
    assert commands.child_opens("agentkit-run") != []
