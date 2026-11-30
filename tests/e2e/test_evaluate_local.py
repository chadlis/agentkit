"""The end-to-end tests of the local mode, `agentkit evaluate --local`, against the pinned Hypotrail: a copy of the twin's Workload under another `workload_id`, outside the repository, stands for a team's confidential held-out folder. Offline; no model call.

A failing assertion here shows counts and ids only, never a held-out question, answer or Reference text."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import jsonschema

from agentkit import conductor, local_reservations
from conftest import ACCEPTANCE
from test_conduct import files_holding
from test_dev_end_to_end import ROOT, agentkit_command, hypotrail_command, kit_clone
from test_evaluate import held_out_cases, held_out_texts, json_lines

TEAM_WORKLOAD = "team_held_out"
CANDIDATE = "team-candidate"


def team_folder(workload_dir: Path, tmp_path: Path) -> tuple[dict, list[str]]:
    """A team's folders beside the kit: the held-out folder (the twin under another `workload_id`, with a faithful fixture), its working folder and its reservations folder. Returns them and the answers."""
    team = tmp_path / "team"
    held = team / "held" / TEAM_WORKLOAD
    shutil.copytree(workload_dir, held)
    workload = json.loads((held / "workload.json").read_text(encoding="utf-8"))
    (held / "workload.json").write_text(json.dumps(workload | {"workload_id": TEAM_WORKLOAD}), encoding="utf-8")
    cases, references = held_out_cases(workload_dir)
    answers, lines = [], []
    for case in cases:
        reference = references[case["case_id"]]
        answers.append(reference["reference_text"])
        lines.append({"case_id": case["case_id"], "repeat": 0, "observation_status": "produced", "raw_answer": answers[-1], "outcome": reference["expected_outcome"], "settings": {"configuration": CANDIDATE}})
    (held / "fixtures" / f"answers-{CANDIDATE}.jsonl").write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")
    folders = {"held": held, "work": team / "work", "reservations": team / "reservations"}
    folders["work"].mkdir()
    folders["reservations"].mkdir()
    return folders, answers


def evaluate_local(work: Path, folders: dict, out: Path, candidate: str = CANDIDATE, env: dict | None = None) -> subprocess.CompletedProcess:
    environment = {key: value for key, value in os.environ.items() if key not in ("HYPOTRAIL_ANTHROPIC_API_KEY", "GITHUB_ACTIONS", "GITHUB_WORKFLOW_REF")} | (env or {})
    return subprocess.run([
        *agentkit_command(), "evaluate", "--local", "--workload-dir", str(folders["held"]), "--candidate", candidate, "--out", str(out),
        "--work-dir", str(folders["work"]), "--reservations-dir", str(folders["reservations"]),
    ], cwd=work, env=environment, capture_output=True, text=True, timeout=600)


def kit_files(work: Path) -> list[Path]:
    listed = subprocess.run(["git", "-C", str(work), "status", "--porcelain", "--ignored", "--untracked-files=all"], capture_output=True, text=True, check=True).stdout.splitlines()
    return [work / line[3:] for line in listed]


def test_a_local_reading_of_a_team_folder_is_assessed_and_decided_by_the_pinned_hypotrail_and_leaves_no_pair_outside_the_working_folder(workload_dir, tmp_path):
    hypotrail_command()
    folders, answers = team_folder(workload_dir, tmp_path)
    work = kit_clone(tmp_path)
    (work / "acceptance.json").write_text(json.dumps(ACCEPTANCE), encoding="utf-8")
    out = tmp_path / "published"
    system_tmp = tmp_path / "system-tmp"
    system_tmp.mkdir()
    done = evaluate_local(work, folders, out, env={"TMPDIR": str(system_tmp)})
    assert done.returncode == 0, done.stdout + done.stderr
    # Hypotrail's temporary files, too, went in the working folder.
    assert list(system_tmp.iterdir()) == []
    assert sorted(path.name for path in out.iterdir()) == ["aggregate.json", "reading.jsonl", "review.json"]
    aggregate = json.loads((out / "aggregate.json").read_text(encoding="utf-8"))
    review = json.loads((out / "review.json").read_text(encoding="utf-8"))
    for schema, document in (("kit-aggregate-1/aggregate.schema.json", aggregate), ("agent-evaluation-review-1/review.schema.json", review)):
        assert list(jsonschema.Draft202012Validator(json.loads((ROOT / "contracts" / schema).read_text(encoding="utf-8"))).iter_errors(document)) == []
    assert aggregate["counts"] == {"units": 6, "produced": 6, "failed": 0, "missing": 0}
    values = {item["name"]: item["value"] for item in aggregate["aggregates"]}
    assert (review["author"], review["option"], review["value"]) == ("proxy", "accepted", values[ACCEPTANCE["aggregate"]])
    assert review["source"].startswith("local:reservations.local.jsonl#1@")
    [line] = json_lines(folders["reservations"] / local_reservations.RECORD)
    assert line["candidate"] == CANDIDATE
    # The Python that ran Hypotrail, AGENTKIT_HYPOTRAIL_PYTHON on a kit under 3.12, is recorded and named in the review.
    assert line["hypotrail_python"] == conductor.hypotrail_command()[0]
    assert f";hypotrail_python={line['hypotrail_python_sha256']};" in review["source"]
    # No pair outside the working folder: not in the published files, the reservations, nor anything the reading wrote in the kit's clone.
    needles = held_out_texts(workload_dir) + answers
    written = [*out.iterdir(), *folders["reservations"].iterdir(), *kit_files(work)]
    assert {path.relative_to(work).parts[0] for path in kit_files(work)} == {"acceptance.json"}
    holding = files_holding(needles, written)
    assert holding == 0
    assert list(folders["work"].iterdir()) == []
    # A second reading of the Candidate is refused before it reads a Case.
    again = evaluate_local(work, folders, tmp_path / "published-again")
    assert again.returncode == 8, again.stdout + again.stderr
    assert not (tmp_path / "published-again").exists()


def test_with_the_committed_acceptance_rule_the_local_mode_admits_no_reading(workload_dir, tmp_path):
    hypotrail_command()
    folders, _ = team_folder(workload_dir, tmp_path)
    work = kit_clone(tmp_path)
    assert json.loads((work / "acceptance.json").read_text(encoding="utf-8"))["at_least"] is None
    done = evaluate_local(work, folders, tmp_path / "published")
    assert done.returncode == 8, done.stdout + done.stderr
    assert list(folders["reservations"].iterdir()) == []
    assert not (tmp_path / "published").exists()


def test_the_twins_own_folder_is_refused_with_exit_9(workload_dir, tmp_path):
    folders, _ = team_folder(workload_dir, tmp_path)
    twin = tmp_path / "twin-copy" / "chinook_prose"
    shutil.copytree(workload_dir, twin)
    work = kit_clone(tmp_path)
    done = evaluate_local(work, {**folders, "held": twin}, tmp_path / "published", candidate="concise")
    assert done.returncode == 9, done.stdout + done.stderr
    assert list(folders["reservations"].iterdir()) == []
