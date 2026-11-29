"""The Inspect adapter end to end: `agentkit export` of `inspect-tools` on the twin's dev set, the same script and SQL tools run in Inspect's loop with its mock model, then Hypotrail's `init`, `import agent` and `assess` at the pinned commit. Offline; no model call."""

import json
from pathlib import Path

from agentkit.adapters import sql_tool
from test_dev_end_to_end import Commands, agentkit_command, hypotrail_command, json_out, kit_clone
from test_inspect_agent import PRODUCER, need_inspect

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "fixtures" / "tool-agent-chinook-prose-dev.jsonl"


def test_an_inspect_run_export_is_imported_with_its_traces_and_assessed_by_hypotrail(workload_dir, tmp_path):
    need_inspect()
    hypotrail = hypotrail_command()
    examples = str(workload_dir.parent)
    database = workload_dir.parent / "chinook" / "data" / "Chinook_Sqlite.sqlite"
    before = sql_tool.sha256(database)
    workload = json.loads((workload_dir / "workload.json").read_text(encoding="utf-8"))
    work = kit_clone(tmp_path)
    commands = Commands(tmp_path, workload_dir / workload["references"], cwd=work)
    out = tmp_path / "export"
    exported = commands.run(
        [*agentkit_command(), "export", "--workload-dir", str(workload_dir), "--set", "dev", "--adapter", "inspect-tools",
         "--script", str(SCRIPT), "--database", str(database), "--out", str(out)],
        "agentkit-export", watch_references=True,
    )
    assert exported.returncode == 0, exported.stdout + exported.stderr
    # The kit and Inspect never opened the References, and nothing reached the network.
    assert commands.log("agentkit-export") == []
    assert sql_tool.sha256(database) == before

    lines = [json.loads(text) for text in (out / "answers.jsonl").read_text(encoding="utf-8").splitlines()]
    produced = [line for line in lines if line["observation_status"] == "produced"]
    assert len(lines) == 30 and len(produced) == 15
    assert all(line["producer"] == {"tool_use": PRODUCER} for line in produced)
    assert all(step["result"]["error"] is None for line in produced for step in line["trace"] if step["kind"] == "tool_result" and isinstance(step["result"], dict) and "error" in step["result"])
    # The native logs stay beside the ledger, one per Episode run.
    assert len(list((work / "ledger" / "inspect").glob("*.eval"))) == 15

    study = str(tmp_path / "study")
    init = json_out(commands.run([*hypotrail, "init", "--workload", "chinook_prose", "--study", study, "--examples-dir", examples, "--json"], "hypotrail-init"))
    imported = commands.run(
        [*hypotrail, "import", "agent", "--study", study, "--source", str(out / "answers.jsonl"), "--population", str(out / "population.json"),
         "--request-id", "import-inspect", "--examples-dir", examples],
        "hypotrail-import",
    )
    assert imported.returncode == 0, imported.stdout + imported.stderr
    assert "15 Episodes produced, 0 failed, 15 missing" in imported.stdout, imported.stdout
    observation_set = imported.stdout.rsplit("Observation set ", 1)[1].strip()

    status = json_out(commands.run([*hypotrail, "status", "--study", study, "--json"], "hypotrail-status"))
    attempt = next(item for item in status["attempts"] if item["request_id"] == "import-inspect")
    normalized = [json.loads(text) for path in sorted((Path(study) / "attempts" / attempt["attempt_id"]).rglob("*.jsonl")) for text in path.read_text(encoding="utf-8").splitlines() if text.strip()]
    traces = {entry["case_id"]: entry["trace"] for entry in normalized if isinstance(entry, dict) and entry.get("trace")}
    assert traces["D01"] == next(line["trace"] for line in lines if line["case_id"] == "D01")

    assessed = json_out(commands.run(
        [*hypotrail, "assess", "--study", study, "--observations", observation_set, "--scorer", "text_facts_v1",
         "--references", init["references_id"], "--examples-dir", examples, "--json"],
        "hypotrail-assess",
    ))
    assert assessed["assessment"]["assessment_id"]
