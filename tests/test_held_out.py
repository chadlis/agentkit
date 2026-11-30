"""The held-out refusal (`docs/design.md`, section 3): the `public_check` Partition is read only under the evaluator entry point, which checks that it runs in the evaluator workflow of a CI job. A guard in code, not a wall. Offline; no model call.

A failing assertion here shows counts only, never a held-out question or Case ID."""

import pytest

from agentkit import evaluator
from agentkit.conductor import HYPOTRAIL_PYTHON
from agentkit.adapters.scripted import ScriptedAdapter
from agentkit.cases import read_cases
from agentkit.cli import main
from agentkit.evaluator import HeldOutRefused
from agentkit.ledger import answers_file, LEDGER_DIR, read_records
from test_ledger import crashed_run

EVALUATOR_WORKFLOW_REF = "chadlis/agentkit/.github/workflows/evaluator.yml@refs/heads/main"


def plain_process(monkeypatch) -> None:
    """No variable of a GitHub Actions job: a local process."""
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.delenv("GITHUB_WORKFLOW_REF", raising=False)


def evaluator_job(monkeypatch, workflow_ref: str = EVALUATOR_WORKFLOW_REF) -> None:
    """The variables GitHub Actions sets in a job of the evaluator workflow, imitated; the job names no other Python for Hypotrail."""
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_WORKFLOW_REF", workflow_ref)
    monkeypatch.delenv(HYPOTRAIL_PYTHON, raising=False)


def count_adapter_calls(monkeypatch) -> list:
    calls = []
    replay = ScriptedAdapter.answer

    def counted(self, case, repeat):
        calls.append((case.case_id, repeat))
        return replay(self, case, repeat)

    monkeypatch.setattr(ScriptedAdapter, "answer", counted)
    return calls


def run_held_out(workload_dir) -> int:
    return main(["run", "--workload-dir", str(workload_dir), "--set", "public_check", "--adapter", "scripted", "--fixture", "concise"])


def test_a_held_out_run_from_a_plain_process_exits_9_with_a_refused_record_and_no_adapter_call(workload_dir, monkeypatch):
    plain_process(monkeypatch)
    calls = count_adapter_calls(monkeypatch)
    assert run_held_out(workload_dir) == 9
    records = read_records()
    assert [(record["set"], record["adapter"], record["status"], len(record["pairs"])) for record in records] == [("public_check", "scripted", "refused", 0)]
    [record] = records
    assert record["start_time"] and record["end_time"]
    adapter_calls = len(calls)
    assert adapter_calls == 0
    assert not answers_file(LEDGER_DIR, record["run_id"]).exists()


def test_reading_the_held_out_cases_outside_the_entry_point_is_refused_even_in_the_evaluator_job(workload_dir, monkeypatch):
    evaluator_job(monkeypatch)
    with pytest.raises(HeldOutRefused):
        read_cases(workload_dir, "public_check")


def test_the_entry_point_in_the_evaluator_job_reads_the_6_held_out_cases(workload_dir, monkeypatch):
    evaluator_job(monkeypatch)
    with evaluator.entry_point():
        cases = read_cases(workload_dir, "public_check")
    dev_ids = {case.case_id for case in read_cases(workload_dir, "dev")}
    held_out_ids = {case.case_id for case in cases}
    counts = {"cases": len(cases), "distinct ids": len(held_out_ids), "ids shared with dev": len(held_out_ids & dev_ids)}
    assert counts == {"cases": 6, "distinct ids": 6, "ids shared with dev": 0}


@pytest.mark.parametrize(
    "environment",
    [
        pytest.param({}, id="plain-process"),
        pytest.param({"GITHUB_WORKFLOW_REF": EVALUATOR_WORKFLOW_REF}, id="not-github-actions"),
        pytest.param({"GITHUB_ACTIONS": "true", "GITHUB_WORKFLOW_REF": "chadlis/agentkit/.github/workflows/ci.yml@refs/heads/main"}, id="another-workflow"),
        pytest.param({"GITHUB_ACTIONS": "true"}, id="no-workflow-ref"),
    ],
)
def test_the_entry_point_refuses_outside_a_job_of_the_evaluator_workflow(workload_dir, monkeypatch, environment):
    plain_process(monkeypatch)
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    with pytest.raises(HeldOutRefused):
        with evaluator.entry_point():
            read_cases(workload_dir, "public_check")


def test_a_held_out_export_from_a_plain_process_exits_9_and_writes_nothing(workload_dir, monkeypatch, tmp_path):
    plain_process(monkeypatch)
    out = tmp_path / "out"
    assert main(["export", "--workload-dir", str(workload_dir), "--set", "public_check", "--adapter", "scripted", "--fixture", "concise", "--out", str(out)]) == 9
    assert [record["status"] for record in read_records()] == ["refused"]
    assert not out.exists()


def test_an_export_of_a_refused_run_is_refused_with_exit_2_and_writes_nothing(workload_dir, monkeypatch, tmp_path):
    plain_process(monkeypatch)
    assert run_held_out(workload_dir) == 9
    assert [record["status"] for record in read_records()] == ["refused"]
    [record] = read_records()
    out = tmp_path / "out"
    assert main(["export", "--run", record["run_id"], "--out", str(out)]) == 2
    assert not out.exists()


def test_a_held_out_run_with_a_fixture_that_cannot_be_read_exits_9_with_a_refused_record(workload_dir, monkeypatch):
    plain_process(monkeypatch)
    assert main(["run", "--workload-dir", str(workload_dir), "--set", "public_check", "--adapter", "scripted", "--fixture", "no-such-fixture"]) == 9
    assert [(record["set"], record["adapter"], record["status"]) for record in read_records()] == [("public_check", "scripted", "refused")]


def test_a_refused_run_marks_a_stale_running_record_failed(workload_dir, monkeypatch):
    plain_process(monkeypatch)
    crashed_run(workload_dir)
    assert [record["status"] for record in read_records()] == ["running"]
    assert run_held_out(workload_dir) == 9
    assert [(record["set"], record["status"]) for record in read_records()] == [("dev", "failed"), ("public_check", "refused")]
    assert read_records()[0]["end_time"]


def test_a_held_out_reading_from_a_plain_process_exits_9_with_a_refused_record_no_adapter_call_and_nothing_published(workload_dir, monkeypatch, tmp_path):
    plain_process(monkeypatch)
    calls = count_adapter_calls(monkeypatch)
    out = tmp_path / "a8-published"
    assert main(["evaluate", "--workload-dir", str(workload_dir), "--candidate", "concise", "--out", str(out)]) == 9
    assert [(record["set"], record["adapter"], record["status"], record["pairs"]) for record in read_records()] == [("public_check", "scripted", "refused", [])]
    adapter_calls = len(calls)
    assert adapter_calls == 0
    assert not out.exists()
