"""The external adapter end to end: `agentkit export` of the twin's dev set through the `command` form, the fake assistant of `tests/fake_assistant.py` answering, then Hypotrail's `init`, `import agent` and `assess` at the pinned commit. No request holds the Reference of the Case it asks; an earlier Case's reference text reaches a request only as a turn of the frozen history the Workload declares (D-154, clarified 2026-11-26); and the kit never opens the References file. Offline; no model call."""

import json
import sys
from pathlib import Path

from test_dev_end_to_end import Commands, agentkit_command, hypotrail_command, json_out, kit_clone

ROOT = Path(__file__).resolve().parents[2]
FAKE = ROOT / "tests" / "fake_assistant.py"


def test_an_external_export_is_imported_and_assessed_by_hypotrail_and_no_request_holds_its_own_reference(workload_dir, tmp_path):
    hypotrail = hypotrail_command()
    examples = str(workload_dir.parent)
    workload = json.loads((workload_dir / "workload.json").read_text(encoding="utf-8"))
    references = workload_dir / workload["references"]
    work = kit_clone(tmp_path)
    limits = json.loads((work / "budget.json").read_text(encoding="utf-8"))
    limits["unpriced"] = {"external": {"reason": "the fake assistant of the end-to-end test", "max_calls": 40}}
    (work / "budget.json").write_text(json.dumps(limits), encoding="utf-8")
    log = tmp_path / "requests.jsonl"
    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps({"log": str(log), "behaviours": {"D02": "fail"}}), encoding="utf-8")

    commands = Commands(tmp_path, references, cwd=work)
    out = tmp_path / "export"
    exported = commands.run(
        [*agentkit_command(), "export", "--workload-dir", str(workload_dir), "--set", "dev", "--adapter", "external",
         "--command", f"{sys.executable} {FAKE} {plan}", "--configuration", "external", "--out", str(out)],
        "agentkit-export", watch_references=True,
    )
    assert exported.returncode == 0, exported.stdout + exported.stderr
    # The kit never opened the References, and nothing reached the network.
    assert commands.log("agentkit-export") == []

    requests = [json.loads(text) for text in log.read_text(encoding="utf-8").splitlines()]
    assert len(requests) == 30
    texts = {record["case_id"]: record["reference_text"] for record in map(json.loads, references.read_text(encoding="utf-8").splitlines()) if "reference_text" in record}
    cases = {case["case_id"]: case for case in map(json.loads, (workload_dir / workload["cases"]["dev"]).read_text(encoding="utf-8").splitlines())}
    assert texts and len(requests) == len(cases)
    for request in requests:
        # The Reference of the Case asked is in no field of its request.
        own = texts[request["case_id"]]
        assert own not in json.dumps(request, ensure_ascii=False) and json.dumps(own)[1:-1] not in json.dumps(request)
        # Any other reference text is a turn of the history the Workload declares for this Case, as declared, and nowhere else.
        declared = [{"role": turn["role"], "text": turn["content"]} for turn in cases[request["case_id"]].get("history", [])]
        assert request["history"] == declared
        outside = json.dumps({key: value for key, value in request.items() if key != "history"}, ensure_ascii=False)
        assert [case_id for case_id, text in texts.items() if text in outside] == []
    # The six follow-up Cases of the twin, D25 to D30, were sent their history; the others none.
    assert [request["case_id"] for request in requests if request["history"]] == [f"D{number}" for number in range(25, 31)]

    lines = [json.loads(text) for text in (out / "answers.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [line["observation_status"] for line in lines].count("failed") == 1
    assert {line["settings"]["adapter"] for line in lines} == {"external"}
    assert {(line["settings"]["configuration"], line["settings"]["history_source"]) for line in lines} == {("external", "scripted")}
    assert {line["case_id"]: line["metadata"]["history_source"] for line in lines if line["metadata"]["history_source"] == "scripted"}.keys() == {f"D{number}" for number in range(25, 31)}

    study = str(tmp_path / "study")
    init = json_out(commands.run([*hypotrail, "init", "--workload", "chinook_prose", "--study", study, "--examples-dir", examples, "--json"], "hypotrail-init"))
    imported = commands.run(
        [*hypotrail, "import", "agent", "--study", study, "--source", str(out / "answers.jsonl"), "--population", str(out / "population.json"),
         "--request-id", "import-external", "--examples-dir", examples],
        "hypotrail-import",
    )
    assert imported.returncode == 0, imported.stdout + imported.stderr
    assert "29 Episodes produced, 1 failed, 0 missing" in imported.stdout, imported.stdout
    observation_set = imported.stdout.rsplit("Observation set ", 1)[1].strip()

    assessed = json_out(commands.run(
        [*hypotrail, "assess", "--study", study, "--observations", observation_set, "--scorer", "text_facts_v1",
         "--references", init["references_id"], "--examples-dir", examples, "--json"],
        "hypotrail-assess",
    ))
    assert assessed["assessment"]["assessment_id"]


def test_an_export_with_generic_traces_is_imported_by_hypotrail_with_its_traces_kept_and_assessed(workload_dir, tmp_path):
    """Generic traces (`tool-trace/1`) end to end: tools that are not SQL, an entry cut at the entry limit, and the hash mode, each exported as Hypotrail's steps that the pinned Hypotrail imports, keeps and assesses."""
    hypotrail = hypotrail_command()
    examples = str(workload_dir.parent)
    references = workload_dir / json.loads((workload_dir / "workload.json").read_text(encoding="utf-8"))["references"]
    work = kit_clone(tmp_path)
    limits = json.loads((work / "budget.json").read_text(encoding="utf-8"))
    limits["unpriced"] = {"external": {"reason": "the fake assistant of the end-to-end test", "max_calls": 80}}
    (work / "budget.json").write_text(json.dumps(limits), encoding="utf-8")
    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps({"log": str(tmp_path / "requests.jsonl"), "behaviours": {"D01": "big"}}), encoding="utf-8")
    commands = Commands(tmp_path, references, cwd=work)
    study = str(tmp_path / "study")
    init = json_out(commands.run([*hypotrail, "init", "--workload", "chinook_prose", "--study", study, "--examples-dir", examples, "--json"], "hypotrail-init"))

    for mode, options in (("cut", ("--trace-entry-bytes", "2048")), ("hash", ("--trace-results", "hash"))):
        out = tmp_path / f"export-{mode}"
        exported = commands.run(
            [*agentkit_command(), "export", "--workload-dir", str(workload_dir), "--set", "dev", "--adapter", "external",
             "--command", f"{sys.executable} {FAKE} {plan}", *options, "--out", str(out)],
            f"agentkit-export-{mode}",
        )
        assert exported.returncode == 0, exported.stdout + exported.stderr
        lines = [json.loads(text) for text in (out / "answers.jsonl").read_text(encoding="utf-8").splitlines()]
        first = next(line for line in lines if line["case_id"] == "D01")
        results = [step for step in first["trace"] if step["kind"] == "tool_result"]
        assert [step["tool"] for step in results] == ["plan", "resolve_identifier", "search"]
        if mode == "cut":
            assert results[2]["truncated"] == ["result"] and isinstance(results[2]["result"], str)
        else:
            assert all(step["result"] is None and "result_sha256" in step for step in results)
            assert "confidential-" not in (out / "answers.jsonl").read_text(encoding="utf-8")

        request_id = f"import-generic-{mode}"
        imported = commands.run(
            [*hypotrail, "import", "agent", "--study", study, "--source", str(out / "answers.jsonl"), "--population", str(out / "population.json"),
             "--request-id", request_id, "--examples-dir", examples],
            f"hypotrail-import-{mode}",
        )
        assert imported.returncode == 0, imported.stdout + imported.stderr
        assert "30 Episodes produced, 0 failed, 0 missing" in imported.stdout, imported.stdout
        observation_set = imported.stdout.rsplit("Observation set ", 1)[1].strip()

        status = json_out(commands.run([*hypotrail, "status", "--study", study, "--json"], f"hypotrail-status-{mode}"))
        attempt = next(item for item in status["attempts"] if item["request_id"] == request_id)
        normalized = [json.loads(text) for path in sorted((Path(study) / "attempts" / attempt["attempt_id"]).rglob("*.jsonl")) for text in path.read_text(encoding="utf-8").splitlines() if text.strip()]
        traces = {entry["case_id"]: entry["trace"] for entry in normalized if isinstance(entry, dict) and entry.get("trace")}
        assert traces["D01"] == first["trace"]

        assessed = json_out(commands.run(
            [*hypotrail, "assess", "--study", study, "--observations", observation_set, "--scorer", "text_facts_v1",
             "--references", init["references_id"], "--examples-dir", examples, "--json"],
            f"hypotrail-assess-{mode}",
        ))
        assert assessed["assessment"]["assessment_id"]
