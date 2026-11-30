"""The external adapter end to end: `agentkit export` of the twin's dev set through the `command` form, the fake assistant of `tests/fake_assistant.py` answering, then Hypotrail's `init`, `import agent` and `assess` at the pinned commit. No request holds a reference text of the Workload, and the kit never opens its References file. Offline; no model call."""

import json
import sys
from pathlib import Path

from test_dev_end_to_end import Commands, agentkit_command, hypotrail_command, json_out, kit_clone

ROOT = Path(__file__).resolve().parents[2]
FAKE = ROOT / "tests" / "fake_assistant.py"


def test_an_external_export_is_imported_and_assessed_by_hypotrail_and_no_request_holds_a_reference(workload_dir, tmp_path):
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
    texts = [json.loads(text)["reference_text"] for text in references.read_text(encoding="utf-8").splitlines() if text.strip()]
    sent = log.read_text(encoding="utf-8")
    assert texts and [text for text in texts if json.dumps(text)[1:-1] in sent or text in sent] == []

    lines = [json.loads(text) for text in (out / "answers.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [line["observation_status"] for line in lines].count("failed") == 1
    assert {line["settings"]["adapter"] for line in lines} == {"external"}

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
