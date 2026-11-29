"""The evaluator job's Hypotrail Decision (chadlis/agentkit#26, owner decision of round 6, D-265 on chadlis/hypotrail#75): the job records its verdict as a proxy Decision under the committed acceptance rule, with a non-empty source, and never writes HUMAN.

Synthetic metadata and local Git history only; no Case is read. Offline; no model call."""

import json
import re
from pathlib import Path

import pytest
import yaml

from agentkit import budget, readings, reservations, rules
from conftest import ACCEPTANCE, git, reservation_history

ROOT = Path(__file__).resolve().parents[1]
REPOSITORY = "example/kit"
JOB_COMMIT = "a" * 40
HYPOTRAIL_COMMIT = "b" * 40


def job_run(number):
    return f"https://github.com/{REPOSITORY}/actions/runs/{number}"


def reserve(name, number):
    return {
        "kind": "reserve", "candidate": name, "configuration_digest": readings.digest({"fixture": name}),
        "job_commit": JOB_COMMIT, "hypotrail_commit": HYPOTRAIL_COMMIT, "job_run": job_run(number),
    }


def authorise(directory, *, name="first", number=1):
    return reservations.authorise(
        directory, budget.load(), candidate=name, run=job_run(number), attempt="1",
        job_commit=JOB_COMMIT, hypotrail_commit=HYPOTRAIL_COMMIT,
    )


def commit_acceptance(directory: Path, acceptance: dict | None) -> None:
    path = directory / rules.ACCEPTANCE_FILE
    if acceptance is None:
        git(directory, "rm", "--quiet", path.name)
    else:
        path.write_text(json.dumps(acceptance), encoding="utf-8")
        git(directory, "add", path.name)
    git(directory, "commit", "--quiet", "-m", "Merge an acceptance change")


@pytest.fixture
def history(tmp_path):
    directory = tmp_path / "main-budget"
    return directory, reservation_history(directory)


@pytest.mark.parametrize(
    ("value", "at_least", "option"),
    [(0.8, 0.5, "accepted"), (0.5, 0.5, "accepted"), (0.49, 0.5, "not_accepted"), (None, 0.5, "not_accepted"), (0.0, 0.0, "accepted")],
)
def test_the_acceptance_rule_accepts_a_share_at_or_above_its_committed_threshold_and_nothing_unscored(value, at_least, option):
    assert rules.held_out_share_at_least(value, at_least) == option


def test_the_committed_acceptance_rule_names_the_rule_and_its_aggregate_and_leaves_the_threshold_to_the_owner():
    acceptance = rules.parse_acceptance((ROOT / rules.ACCEPTANCE_FILE).read_bytes(), rules.ACCEPTANCE_FILE)
    assert (acceptance.rule, acceptance.aggregate, acceptance.at_least) == (
        rules.HELD_OUT_SHARE_AT_LEAST, "criterion.text_facts_success.confirmed_share_of_expected", None,
    )
    assert not acceptance.fixed


@pytest.mark.parametrize("change", [
    {"rule": "another-rule@1"}, {"at_least": 1.5}, {"at_least": True}, {"aggregate": "Free text"}, {"extra": 1}, {"reason": 3},
])
def test_a_malformed_acceptance_file_is_invalid_input(change):
    with pytest.raises(budget.BudgetError):
        rules.parse_acceptance(json.dumps(ACCEPTANCE | change).encode(), "acceptance.json")


def test_the_permit_carries_the_acceptance_rule_and_the_commit_its_reservation_entered_main_at(history):
    directory, append = history
    entered = append(reserve("first", 1))
    permit = authorise(directory)
    assert permit.reservation_commit == entered
    assert (permit.acceptance.rule, permit.acceptance.at_least) == (ACCEPTANCE["rule"], ACCEPTANCE["at_least"])
    assert re.fullmatch(r"[0-9a-f]{64}", permit.acceptance.digest)


@pytest.mark.parametrize("unset", [None, ACCEPTANCE | {"at_least": None}], ids=["no-file", "no-threshold"])
def test_a_reservation_merged_before_the_owner_fixes_a_threshold_is_refused_and_spends_no_place(history, unset):
    directory, append = history
    commit_acceptance(directory, unset)
    append(reserve("first", 1))
    with pytest.raises(budget.BudgetRefused) as refusal:
        authorise(directory)
    assert refusal.value.reason == "reading_reservation"
    commit_acceptance(directory, ACCEPTANCE)
    # The refused reservation spent no place and did not use the Candidate's one reading.
    for number, name in enumerate(("first", "second", "third"), start=2):
        append(reserve(name, number))
    assert authorise(directory, name="third", number=4).configuration_digest == reserve("third", 4)["configuration_digest"]


def test_a_reservation_under_a_changed_acceptance_rule_is_refused_at_its_place(history):
    directory, append = history
    append(reserve("first", 1))
    commit_acceptance(directory, ACCEPTANCE | {"at_least": 0.1})
    append(reserve("second", 2))
    with pytest.raises(budget.BudgetRefused) as refusal:
        authorise(directory, name="second", number=2)
    assert refusal.value.reason == "acceptance_changed"
    # Restoring the first rule admits a later dispatch; the first reservation keeps its permit and its rule.
    commit_acceptance(directory, ACCEPTANCE | {"reason": "The first rule, restored"})
    append(reserve("third", 3))
    assert authorise(directory, name="third", number=3).acceptance.digest == authorise(directory).acceptance.digest


def test_a_malformed_committed_acceptance_file_closes_the_gate(history):
    directory, append = history
    (directory / rules.ACCEPTANCE_FILE).write_text("{", encoding="utf-8")
    git(directory, "add", rules.ACCEPTANCE_FILE)
    git(directory, "commit", "--quiet", "-m", "Merge a broken acceptance file")
    append(reserve("first", 1))
    with pytest.raises(budget.BudgetError):
        authorise(directory)


def test_the_proxy_source_cites_the_reservation_the_configuration_and_the_acceptance_rule():
    permit = reservations.Permit(
        "c" * 64, HYPOTRAIL_COMMIT, (), reservation_commit="d" * 40,
        acceptance=rules.parse_acceptance(json.dumps(ACCEPTANCE).encode(), "acceptance.json"),
    )
    source = rules.proxy_source("chadlis/agentkit", permit, job_run(7))
    assert source == (
        f"kit:chadlis/agentkit@{'d' * 40}:reservations.jsonl#{job_run(7)};"
        f"configuration_digest={'c' * 64};acceptance={ACCEPTANCE['rule']}:{permit.acceptance.digest}"
    )


@pytest.mark.parametrize("path", [".github/workflows/evaluator.yml", "src/agentkit/evaluator_job.py", "src/agentkit/rules.py"])
def test_the_job_never_writes_a_human_decision(path):
    text = (ROOT / path).read_text(encoding="utf-8")
    assert re.search(r"--author[ =\"',]+human", text) is None
    assert "HUMAN" not in text
    assert "--words" not in text and "file_relayed" not in text


def test_the_job_records_its_verdict_with_author_proxy():
    text = (ROOT / "src/agentkit/evaluator_job.py").read_text(encoding="utf-8")
    assert '"--author", "proxy"' in text
    assert '"--source"' in text


def test_the_workflow_publishes_the_review_receipt_with_the_aggregate_report():
    workflow = yaml.safe_load((ROOT / ".github/workflows/evaluator.yml").read_text(encoding="utf-8"))
    upload = next(step for step in workflow["jobs"]["held-out-reading"]["steps"] if step.get("with", {}).get("name") == "aggregate")
    assert upload["with"]["path"].split() == ["published/aggregate.json", "published/aggregate.md", "published/review.json"]


def test_a_git_failure_reading_the_acceptance_rule_closes_the_gate_instead_of_refusing_the_reservation(history, monkeypatch):
    directory, append = history
    append(reserve("first", 1))
    real = reservations._git

    def failing(where, *args):
        if rules.ACCEPTANCE_FILE in args:
            return reservations.subprocess.CompletedProcess(args, 128, b"", b"fatal")
        return real(where, *args)

    monkeypatch.setattr(reservations, "_git", failing)
    with pytest.raises(readings.RecordError, match="acceptance"):
        authorise(directory)
