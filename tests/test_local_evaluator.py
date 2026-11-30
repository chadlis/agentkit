"""The local mode of the evaluator, `agentkit evaluate --local` (`docs/design.md`, sections 3 and 5): a held-out folder given by path outside the repository, local append-only reservations chained by hash, three published files and a proxy verdict, in a process marked `evaluator`. A guard in code, not a wall.

Synthetic held-out folders and a fake Hypotrail only; no real held-out data is read. Offline; no model call."""

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import jsonschema
import pytest

from agentkit import budget, conductor, decisions, evaluator, evaluator_local, local_reservations, readings, reservations, rules
from agentkit.cli import main
from conftest import ACCEPTANCE, git, reservation_history

ROOT = Path(__file__).resolve().parents[1]
AGGREGATE_SCHEMA = ROOT / "contracts" / "kit-aggregate-1" / "aggregate.schema.json"
REVIEW_SCHEMA = ROOT / "contracts" / "agent-evaluation-review-1" / "review.schema.json"
WORKLOAD = "synthetic_held_out"
CANDIDATES = ("first", "second", "third", "fourth")
# A stand-in for Hypotrail: it keeps the imported answers in its Study, as Hypotrail does, and prints what the evaluator reads.
FAKE_HYPOTRAIL = '''
import json, os, pathlib, sys

args = sys.argv[1:]
command = args[0]


def option(name):
    return args[args.index(name) + 1]


if os.environ.get("AGENTKIT_TEST_HYPOTRAIL_FAILS") == command:
    sys.stderr.write("a synthetic failure\\n")
    sys.exit(2)
if command == "init":
    pathlib.Path(option("--study")).mkdir(parents=True)
    printed = {"references_id": "synthetic-references"}
elif command == "import":
    study = pathlib.Path(option("--study"))
    (study / "imported.jsonl").write_text(pathlib.Path(option("--source")).read_text(encoding="utf-8"), encoding="utf-8")
    # A temporary copy, as a tool may make one: it must land in the reading's working folder.
    import tempfile
    pathlib.Path(tempfile.gettempdir(), "fake-hypotrail-import.jsonl").write_text(pathlib.Path(option("--source")).read_text(encoding="utf-8"), encoding="utf-8")
    printed = {"observation_set_id": "synthetic-observations"}
elif command == "assess":
    study = pathlib.Path(option("--study"))
    lines = [json.loads(line) for line in (study / "imported.jsonl").read_text(encoding="utf-8").splitlines()]
    produced = sum(line["observation_status"] == "produced" for line in lines)
    (study / "criteria.json").write_text(json.dumps({"criteria": {"facts_present": {"metrics": [], "counts": {"unscored": len(lines) - produced}}}}), encoding="utf-8")
    printed = {"assessment": {
        "assessment_id": "synthetic-assessment", "primary_criterion": "text_facts_success",
        "metrics": [{"id": "confirmed_share_of_expected", "value": produced / len(lines), "denominator": len(lines)}],
        "counts": {"scored": produced}, "detailed_metrics_ref": {"path": "criteria.json"},
    }}
elif command == "status":
    printed = {"write_sequence": 4}
elif command == "decide":
    printed = {"decision": {"decision_id": "synthetic-decision", "author": option("--author"), "option": option("--option"), "source": option("--source"), "cited_ids": [option("--artifact")]}}
else:
    pathlib.Path(option("--out")).write_text("synthetic report", encoding="utf-8")
    printed = {}
print(json.dumps(printed))
'''


def json_lines(path: Path) -> list[dict]:
    return [json.loads(text) for text in path.read_text(encoding="utf-8").splitlines() if text.strip()]


def synthetic_held_out(folder: Path) -> list[str]:
    """A held-out folder in Hypotrail's Workload layout, with three synthetic held-out Cases and one fixture per Candidate; returns every text of a held-out pair."""
    (folder / "cases").mkdir(parents=True)
    (folder / "references").mkdir()
    (folder / "fixtures").mkdir()
    cases = [{"case_id": f"zq-held-{number}", "question": f"Synthetic held-out question zq-{number}?", "group": f"g{number}", "family": "lookup"} for number in range(1, 4)]
    (folder / "cases" / "dev.jsonl").write_text(json.dumps({"case_id": "zq-dev-1", "question": "A dev question?", "group": "d", "family": "lookup"}) + "\n", encoding="utf-8")
    (folder / "cases" / "held-out.jsonl").write_text("".join(json.dumps(case) + "\n" for case in cases), encoding="utf-8")
    references = [{"case_id": case["case_id"], "reference_text": f"Synthetic reference text zq-ref-{number}."} for number, case in enumerate(cases, start=1)]
    (folder / "references" / "references.jsonl").write_text("".join(json.dumps(item) + "\n" for item in references), encoding="utf-8")
    workload = {"workload_id": WORKLOAD, "cases": {"dev": "cases/dev.jsonl", "public_check": "cases/held-out.jsonl"}, "references": "references/references.jsonl"}
    (folder / "workload.json").write_text(json.dumps(workload), encoding="utf-8")
    answers = []
    for candidate in CANDIDATES:
        lines = []
        for number, case in enumerate(cases, start=1):
            answers.append(f"Synthetic answer zq-answer-{candidate}-{number}.")
            lines.append({"case_id": case["case_id"], "repeat": 0, "observation_status": "produced", "raw_answer": answers[-1], "settings": {"configuration": candidate}})
        (folder / "fixtures" / f"answers-{candidate}.jsonl").write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")
    return [case["case_id"] for case in cases] + [case["question"] for case in cases] + [item["reference_text"] for item in references] + answers


@pytest.fixture
def team(tmp_path, monkeypatch):
    """The kit's working directory is `tmp_path`, with a fixed synthetic threshold; the team's folders are beside it in `team/`, and a fake Hypotrail answers."""
    (tmp_path / rules.ACCEPTANCE_FILE).write_text(json.dumps(ACCEPTANCE), encoding="utf-8")
    folders = {name: tmp_path / "team" / name for name in ("held", "work", "reservations")}
    texts = synthetic_held_out(folders["held"] / WORKLOAD)
    folders["work"].mkdir()
    folders["reservations"].mkdir()
    fake = tmp_path / "fake-hypotrail.py"
    fake.write_text(FAKE_HYPOTRAIL, encoding="utf-8")
    monkeypatch.setattr(conductor, "hypotrail_command", lambda: [sys.executable, str(fake)])

    def read(candidate: str = "first", out: str = "published", held: Path | None = None, work: Path | None = None) -> int:
        return main([
            "evaluate", "--local", "--workload-dir", str(held or folders["held"] / WORKLOAD), "--candidate", candidate,
            "--out", out, "--work-dir", str(work or folders["work"]), "--reservations-dir", str(folders["reservations"]),
        ])

    return read, folders, texts


def reservation_lines(folders: dict) -> list[dict]:
    path = folders["reservations"] / local_reservations.RECORD
    return json_lines(path) if path.is_file() else []


def kit_commit() -> str:
    return subprocess.run(["git", "-C", str(ROOT), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()


def test_a_local_reading_publishes_only_the_aggregate_its_review_receipt_and_its_metadata_line(team):
    read, folders, _ = team
    assert read() == 0
    assert sorted(path.name for path in Path("published").iterdir()) == ["aggregate.json", "reading.jsonl", "review.json"]
    aggregate = json.loads(Path("published/aggregate.json").read_text(encoding="utf-8"))
    review = json.loads(Path("published/review.json").read_text(encoding="utf-8"))
    assert list(jsonschema.Draft202012Validator(json.loads(AGGREGATE_SCHEMA.read_text(encoding="utf-8"))).iter_errors(aggregate)) == []
    assert list(jsonschema.Draft202012Validator(json.loads(REVIEW_SCHEMA.read_text(encoding="utf-8"))).iter_errors(review)) == []
    [line] = reservation_lines(folders)
    reading_id = f"local:{local_reservations.RECORD}#1@{local_reservations.line_digest(json.dumps(line, ensure_ascii=False))}"
    assert aggregate["counts"] == {"units": 3, "produced": 3, "failed": 0, "missing": 0}
    assert aggregate["kit"] == {"repository": decisions.KIT, "commit": kit_commit(), "candidate": "first"}
    assert aggregate["reading"] == {"number": 1, "allowed": 1, "job_run": reading_id, "actor": "local"}
    assert aggregate["hypotrail"]["commit"] == (ROOT / "hypotrail.pin").read_text(encoding="utf-8").strip()
    # The verdict is a proxy Decision under acceptance.json, cited by the local reservation.
    assert (review["author"], review["option"], review["at_least"], review["value"]) == ("proxy", "accepted", ACCEPTANCE["at_least"], 1.0)
    acceptance = rules.parse_acceptance(json.dumps(ACCEPTANCE).encode(), rules.ACCEPTANCE_FILE)
    assert (line["hypotrail_python"], line["hypotrail_python_sha256"]) == (sys.executable, hashlib.sha256(Path(sys.executable).resolve().read_bytes()).hexdigest())
    assert review["source"] == f"{reading_id};kit={decisions.KIT}@{kit_commit()};hypotrail_python={line['hypotrail_python_sha256']};configuration_digest={line['configuration_digest']};acceptance={acceptance.rule}:{acceptance.digest}"
    assert json_lines(Path("published/reading.jsonl")) == [{
        "candidate": "first", "configuration_digest": readings.digest({"configuration": "first"}), "job_commit": kit_commit(), "job_run": reading_id, "status": "completed",
    }]
    # The working folder is emptied, and the kit's working directory gets no ledger, decision or stop.
    assert list(folders["work"].iterdir()) == []
    assert not Path("ledger").exists() and not Path("decisions").exists() and not Path("stops").exists()


def test_a_second_reading_of_the_same_candidate_is_refused_with_exit_8_and_spends_nothing(team):
    read, folders, _ = team
    assert read("first", "one") == 0
    assert read("first", "two") == 8
    assert len(reservation_lines(folders)) == 1
    assert not Path("two").exists()


def test_a_second_candidate_with_the_same_configuration_is_refused_with_exit_8(team):
    read, folders, _ = team
    held = folders["held"] / WORKLOAD
    (held / "fixtures" / "answers-alias.jsonl").write_bytes((held / "fixtures" / "answers-first.jsonl").read_bytes())
    assert read("first", "one") == 0
    assert read("alias", "two") == 8
    assert [line["candidate"] for line in reservation_lines(folders)] == ["first"]


def test_the_total_cap_is_read_from_the_budget_and_respected(team):
    read, folders, _ = team
    assert budget.load().held_out_total_readings == 3
    assert [read(name, f"out-{name}") for name in CANDIDATES] == [0, 0, 0, 8]
    assert [line["candidate"] for line in reservation_lines(folders)] == ["first", "second", "third"]
    # A lower total in the configuration binds the next reading too.
    limits = json.loads(Path("budget.json").read_text(encoding="utf-8"))
    Path("budget.json").write_text(json.dumps(limits | {"held_out_total_readings": 1}), encoding="utf-8")
    with pytest.raises(budget.BudgetRefused) as refusal:
        local_reservations.reserve(
            folders["reservations"], budget.load(), rules.parse_acceptance(json.dumps(ACCEPTANCE).encode(), "acceptance.json"),
            candidate="fourth", configuration_digest="f" * 64, kit_commit="a" * 40, hypotrail_commit="b" * 40,
            hypotrail_python="python", hypotrail_python_sha256=reservation_lines(folders)[0]["hypotrail_python_sha256"],
        )
    assert refusal.value.reason == budget.TOTAL_READINGS


def test_a_budget_without_a_total_is_invalid_input_and_reserves_nothing(team):
    read, folders, _ = team
    limits = json.loads(Path("budget.json").read_text(encoding="utf-8"))
    del limits["held_out_total_readings"]
    Path("budget.json").write_text(json.dumps(limits), encoding="utf-8")
    assert read() == 2
    assert reservation_lines(folders) == []


@pytest.mark.parametrize("deleted", [0, 1], ids=["first-line", "middle-line"])
def test_a_deleted_line_is_detected_and_closes_the_gate(team, deleted, capsys):
    read, folders, _ = team
    assert [read(name, f"out-{name}") for name in CANDIDATES[:3]] == [0, 0, 0]
    record = folders["reservations"] / local_reservations.RECORD
    kept = [line for number, line in enumerate(record.read_text(encoding="utf-8").splitlines(keepends=True)) if number != deleted]
    record.write_text("".join(kept), encoding="utf-8")
    # The deleted reading would otherwise free a place for a fourth Candidate, or a second reading of the deleted one.
    assert read("fourth", "out-fourth") == 2
    assert read(CANDIDATES[deleted], "out-again") == 2
    assert "chain" in capsys.readouterr().err
    assert record.read_text(encoding="utf-8") == "".join(kept)


def test_an_edited_line_before_the_last_is_detected(team):
    read, folders, _ = team
    assert [read(name, f"out-{name}") for name in CANDIDATES[:2]] == [0, 0]
    record = folders["reservations"] / local_reservations.RECORD
    record.write_text(record.read_text(encoding="utf-8").replace('"candidate": "first"', '"candidate": "renamed"', 1), encoding="utf-8")
    assert read("first", "out-again") == 2


def test_a_line_cut_by_a_crash_closes_the_gate(team):
    read, folders, _ = team
    assert read() == 0
    record = folders["reservations"] / local_reservations.RECORD
    record.write_text(record.read_text(encoding="utf-8") + '{"number": 2', encoding="utf-8")
    assert read("second", "out-second") == 2


def test_a_failed_reading_spends_its_reservation_and_publishes_only_its_metadata_line(team, monkeypatch, capsys):
    read, folders, texts = team
    monkeypatch.setenv("AGENTKIT_TEST_HYPOTRAIL_FAILS", "assess")
    assert read() == 1
    assert [path.name for path in Path("published").iterdir()] == ["reading.jsonl"]
    [line] = json_lines(Path("published/reading.jsonl"))
    assert line["status"] == "failed"
    assert [item["candidate"] for item in reservation_lines(folders)] == ["first"]
    assert list(folders["work"].iterdir()) == []
    printed = capsys.readouterr()
    assert not any(text in printed.out + printed.err for text in texts)
    # The reservation stays spent: the Candidate is not read again.
    monkeypatch.delenv("AGENTKIT_TEST_HYPOTRAIL_FAILS")
    assert read("first", "again") == 8
    assert len(reservation_lines(folders)) == 1


def test_an_error_after_the_reservation_spends_it_and_shows_no_held_out_text(team, monkeypatch, capsys):
    read, folders, texts = team

    def failing(*args, **kwargs):
        raise RuntimeError(f"a synthetic error naming {texts[0]}")

    monkeypatch.setattr(evaluator_local.evaluator_job, "export", failing)
    assert read() == 1
    printed = capsys.readouterr()
    assert texts[0] not in printed.out + printed.err
    assert len(reservation_lines(folders)) == 1
    assert [path.name for path in Path("published").iterdir()] == ["reading.jsonl"]


def test_no_file_outside_the_held_out_working_folder_holds_a_case_or_an_answer(team, tmp_path, monkeypatch):
    read, folders, texts = team
    system_tmp = tmp_path / "system-tmp"
    system_tmp.mkdir()
    monkeypatch.setenv("TMPDIR", str(system_tmp))
    monkeypatch.setattr(evaluator_local.tempfile, "tempdir", None)
    assert read() == 0
    assert read("second", "published-second") == 0
    held = folders["held"]
    written = [path for path in tmp_path.rglob("*") if path.is_file() and not path.is_relative_to(held)]
    holding = sorted(str(path.relative_to(tmp_path)) for path in written if any(text in path.read_text(encoding="utf-8", errors="replace") for text in texts))
    assert holding == []
    assert list(folders["work"].iterdir()) == []
    assert list(system_tmp.iterdir()) == []
    assert os.environ["TMPDIR"] == str(system_tmp)


def test_the_reading_marks_its_process_evaluator_so_that_it_cannot_write_human_or_relayed(team, tmp_path):
    read, _, _ = team
    assert read() == 0
    assert decisions.process() == "evaluator"
    words = tmp_path / "words.txt"
    words.write_text("A person's words.\n", encoding="utf-8")
    common = ["--question", "q", "--option", "o", "--pull-request", f"https://github.com/chadlis/agentkit/pull/1@{'a' * 40}"]
    assert main(["decide", "--mark", "human", "--words-file", str(words), *common]) == 2
    assert main(["decide", "--mark", "relayed", "--words", "w", "--source", "https://github.com/chadlis/agentkit/issues/1", "--relayed-by", "agent", "--question", "q", "--option", "o"]) == 2
    assert decisions.lines() == []


def test_the_committed_null_threshold_refuses_a_local_reading_as_it_refuses_a_github_reservation(team, tmp_path):
    read, folders, _ = team
    Path(rules.ACCEPTANCE_FILE).write_bytes((ROOT / rules.ACCEPTANCE_FILE).read_bytes())
    assert not rules.parse_acceptance((ROOT / rules.ACCEPTANCE_FILE).read_bytes(), rules.ACCEPTANCE_FILE).fixed
    # Local mode: exit 8, nothing reserved, nothing published.
    assert read() == 8
    assert reservation_lines(folders) == []
    assert not Path("published").exists()
    with pytest.raises(budget.BudgetRefused) as local:
        local_reservations.reserve(
            folders["reservations"], budget.load(), rules.parse_acceptance((ROOT / rules.ACCEPTANCE_FILE).read_bytes(), rules.ACCEPTANCE_FILE),
            candidate="first", configuration_digest="c" * 64, kit_commit="a" * 40, hypotrail_commit="b" * 40, hypotrail_python="python", hypotrail_python_sha256="d" * 64,
        )
    # GitHub mode, with the same acceptance.json committed: the reservation is refused at its place, with the same reason.
    history = tmp_path / "main-checkout"
    append = reservation_history(history)
    (history / rules.ACCEPTANCE_FILE).write_bytes((ROOT / rules.ACCEPTANCE_FILE).read_bytes())
    git(history, "add", rules.ACCEPTANCE_FILE)
    git(history, "commit", "--quiet", "-m", "The committed acceptance rule")
    run = "https://github.com/example/kit/actions/runs/1"
    append({"kind": "reserve", "candidate": "first", "configuration_digest": "c" * 64, "job_commit": "a" * 40, "hypotrail_commit": "b" * 40, "job_run": run})
    with pytest.raises(budget.BudgetRefused) as github:
        reservations.authorise(history, budget.load(), candidate="first", run=run, attempt="1", job_commit="a" * 40, hypotrail_commit="b" * 40)
    assert local.value.reason == github.value.reason == "reading_reservation"


def test_a_missing_acceptance_file_refuses_a_local_reading_with_exit_8(team):
    read, folders, _ = team
    Path(rules.ACCEPTANCE_FILE).unlink()
    assert read() == 8
    assert reservation_lines(folders) == []


def test_a_changed_acceptance_rule_after_the_first_reading_is_refused(team):
    read, folders, _ = team
    assert read() == 0
    Path(rules.ACCEPTANCE_FILE).write_text(json.dumps(ACCEPTANCE | {"at_least": 0.1}), encoding="utf-8")
    assert read("second", "out-second") == 8
    Path(rules.ACCEPTANCE_FILE).write_text(json.dumps(ACCEPTANCE | {"reason": "The same rule"}), encoding="utf-8")
    assert read("second", "out-second") == 0
    assert [line["candidate"] for line in reservation_lines(folders)] == ["first", "second"]


def test_a_held_out_or_working_folder_inside_a_repository_is_refused_with_exit_2(team, tmp_path):
    read, folders, _ = team
    inside = ROOT / "src"
    assert read(held=inside) == 2
    assert read(work=inside) == 2
    # The working directory's own repository counts too.
    git(tmp_path, "init", "--quiet")
    assert read() == 2
    assert reservation_lines(folders) == []


def test_the_twins_held_out_set_is_refused_with_exit_9_it_is_read_by_the_github_mode_only(team):
    read, folders, _ = team
    held = folders["held"] / WORKLOAD
    workload = json.loads((held / "workload.json").read_text(encoding="utf-8"))
    (held / "workload.json").write_text(json.dumps(workload | {"workload_id": evaluator_local.TWIN}), encoding="utf-8")
    assert read() == 9
    assert reservation_lines(folders) == []


@pytest.mark.parametrize("option", [["--reservations-checkout", "x"], ["--work-dir"], ["--reservations-dir"]], ids=["github-checkout", "no-work-dir", "no-reservations-dir"])
def test_local_options_are_checked_before_anything_is_read(team, option):
    _, folders, _ = team
    arguments = {
        "--workload-dir": str(folders["held"] / WORKLOAD), "--candidate": "first", "--out": "published",
        "--work-dir": str(folders["work"]), "--reservations-dir": str(folders["reservations"]),
    }
    if option[0] in arguments and len(option) == 1:
        del arguments[option[0]]
    flat = [item for pair in arguments.items() for item in pair] + (option if len(option) == 2 else [])
    assert main(["evaluate", "--local", *flat]) == 2
    assert reservation_lines(folders) == []


def test_the_github_mode_refuses_the_local_options(team, tmp_path):
    _, folders, _ = team
    arguments = ["evaluate", "--workload-dir", str(folders["held"] / WORKLOAD), "--candidate", "first", "--out", "published"]
    assert main([*arguments, "--work-dir", str(folders["work"])]) == 2
    assert main([*arguments, "--reservations-dir", str(folders["reservations"])]) == 2


def test_an_out_inside_the_working_folder_is_refused(team):
    read, folders, _ = team
    assert read(out=str(folders["work"] / "published")) == 2
    assert reservation_lines(folders) == []


def test_each_line_is_chained_by_the_sha256_of_the_previous_one(team):
    read, folders, _ = team
    assert [read(name, f"out-{name}") for name in CANDIDATES[:3]] == [0, 0, 0]
    raw = (folders["reservations"] / local_reservations.RECORD).read_text(encoding="utf-8").splitlines()
    lines = [json.loads(text) for text in raw]
    assert [line["number"] for line in lines] == [1, 2, 3]
    assert [line["previous"] for line in lines] == [None, local_reservations.line_digest(raw[0]), local_reservations.line_digest(raw[1])]
    assert {line["kind"] for line in lines} == {"reserve"}


@pytest.mark.parametrize("path", ["src/agentkit/evaluator_local.py", "src/agentkit/local_reservations.py"])
def test_the_local_mode_never_writes_a_human_decision(path):
    text = (ROOT / path).read_text(encoding="utf-8")
    assert "HUMAN" not in text and "--words" not in text and "file_relayed" not in text


def test_outside_the_local_entry_point_the_held_out_partition_is_still_refused(team):
    assert not evaluator.inside()
    with evaluator.local_entry_point():
        assert evaluator.inside()
    assert not evaluator.inside()
    assert os.environ["AGENTKIT_PROCESS"] == "evaluator"


def test_reservations_inside_out_are_refused(team):
    _, folders, _ = team
    out = folders["reservations"].parent
    assert main([
        "evaluate", "--local", "--workload-dir", str(folders["held"] / WORKLOAD), "--candidate", "first", "--out", str(out),
        "--work-dir", str(folders["work"]), "--reservations-dir", str(folders["reservations"]),
    ]) == 2
    assert reservation_lines(folders) == []


@pytest.mark.parametrize("broken", ["no-held-out-cases", "no-references"])
def test_a_held_out_folder_the_reading_cannot_use_is_refused_before_a_place_is_spent(team, broken):
    read, folders, _ = team
    held = folders["held"] / WORKLOAD
    if broken == "no-held-out-cases":
        (held / "cases" / "held-out.jsonl").unlink()
    else:
        (held / "references" / "references.jsonl").unlink()
    assert read() == 2
    assert reservation_lines(folders) == []
    assert not Path("published").exists()


def wrapper(tmp_path: Path, name: str) -> Path:
    """A stand-in for a Python 3.13 of the team's own, named by AGENTKIT_HYPOTRAIL_PYTHON: it runs the fake Hypotrail for `-m hypotrail`."""
    path = tmp_path / name
    path.write_text(f'#!/bin/sh\n# {name}\nshift 2\nexec "{sys.executable}" "{tmp_path / "fake-hypotrail.py"}" "$@"\n', encoding="utf-8")
    path.chmod(0o755)
    return path


def test_the_local_mode_follows_agentkit_hypotrail_python_and_pins_it_in_its_reservations(team, tmp_path, monkeypatch):
    read, folders, _ = team
    monkeypatch.undo()
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("AGENTKIT_PROCESS", raising=False)
    first = wrapper(tmp_path, "python-a")
    monkeypatch.setenv(conductor.HYPOTRAIL_PYTHON, str(first))
    assert conductor.hypotrail_command()[0] == str(first)
    assert read() == 0
    [line] = reservation_lines(folders)
    assert (line["hypotrail_python"], line["hypotrail_python_sha256"]) == (str(first), hashlib.sha256(first.read_bytes()).hexdigest())
    review = json.loads(Path("published/review.json").read_text(encoding="utf-8"))
    assert f";hypotrail_python={line['hypotrail_python_sha256']};" in review["source"]
    # Another interpreter is refused: the first reservation pinned it.
    monkeypatch.setenv(conductor.HYPOTRAIL_PYTHON, str(wrapper(tmp_path, "python-b")))
    assert read("second", "out-second") == 8
    assert len(reservation_lines(folders)) == 1
    # An interpreter that cannot be read is invalid input, before anything is reserved.
    monkeypatch.setenv(conductor.HYPOTRAIL_PYTHON, str(tmp_path / "no-such-python"))
    assert read("second", "out-second") == 2
    assert len(reservation_lines(folders)) == 1


def test_the_github_mode_still_refuses_agentkit_hypotrail_python(team, monkeypatch, tmp_path):
    _, folders, _ = team
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_WORKFLOW_REF", "chadlis/agentkit/.github/workflows/evaluator.yml@refs/heads/main")
    monkeypatch.setenv(conductor.HYPOTRAIL_PYTHON, str(wrapper(tmp_path, "python-a")))
    assert main(["evaluate", "--workload-dir", str(folders["held"] / WORKLOAD), "--candidate", "first", "--out", "published"]) == 2
