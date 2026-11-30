"""Generic traces (`agentkit.trace`, `contracts/tool-trace-1/`; `docs/design.md`, section 5, "Generic traces"): one entry per tool call, for any tool, with a size limit per entry whose truncation is flagged, and a mode that keeps only the SHA-256 and size of results. The SQL traces of the tool-using adapters are a special case, and an export maps a generic entry to Hypotrail's steps. Offline; no model call."""

import hashlib
import json
from pathlib import Path

import jsonschema
import pytest

from agentkit import cli, ledger, trace
from agentkit.adapters import agent, external
from agentkit.ledger import read_records
from test_external_adapter import Plan, allow_external, by_case, command_for, export, last_record, run, workload as external_workload  # noqa: F401 (a fixture)
from test_tool_agent import C1_SCRIPT, exported, query, scripted_run, workload, write_script  # noqa: F401 (a fixture)

ROOT = Path(__file__).resolve().parents[1]
CONTRACT = ROOT / "contracts" / "tool-trace-1"
ANSWERS = ROOT / "contracts" / "agent-answers-1" / "line.schema.json"


def entry_schema() -> jsonschema.Draft202012Validator:
    return jsonschema.Draft202012Validator(json.loads((CONTRACT / "entry.schema.json").read_text(encoding="utf-8")))


def lines(path: Path) -> list[dict]:
    return [json.loads(text) for text in path.read_text(encoding="utf-8").splitlines() if text.strip()]


def canonical(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def valid(entry: dict) -> bool:
    return not list(entry_schema().iter_errors(entry)) and trace.check_entry(entry) is None


def entry(**fields) -> dict:
    return {"step": 1, "tool": "resolve_identifier", "arguments": {"text": "invoice 98"}, "status": "ok", "duration_ms": 1.5, "result": {"invoice_id": 98}} | fields


# The schema and the kit's own check.


def test_the_contract_examples_are_accepted_and_each_refused_entry_is_refused_by_the_schema_and_the_kits_check():
    examples = lines(CONTRACT / "examples" / "entries.jsonl")
    assert len(examples) >= 5
    for example in examples:
        assert not list(entry_schema().iter_errors(example)), example
        assert trace.check_entry(example) is None, example
    for case in lines(CONTRACT / "examples" / "refused-entries.jsonl"):
        assert list(entry_schema().iter_errors(case["document"])), case["case"]
        assert trace.check_entry(case["document"]) is not None, case["case"]


def test_agent_call_validates_its_trace_against_the_entry_schema():
    """The reply schema of `agent-call/1` holds the entry schema of `tool-trace/1` as its `trace` items, byte for byte."""
    response = json.loads((ROOT / "contracts" / "agent-call-1" / "response.schema.json").read_text(encoding="utf-8"))
    entry_document = json.loads((CONTRACT / "entry.schema.json").read_text(encoding="utf-8"))
    assert response["properties"]["trace"] == {"type": "array", "items": {"$ref": "#/$defs/tool_trace_entry"}}
    assert response["$defs"]["tool_trace_entry"] == {key: value for key, value in entry_document.items() if key not in ("$schema", "$id", "title")}


# Recording an entry: content (the default), truncation, hash.


def test_by_default_an_entry_keeps_its_result_as_today():
    recorded = trace.record(entry(), trace.Options())
    assert recorded == entry()
    assert trace.Options().settings() == {}
    assert valid(recorded)


def test_an_entry_over_the_size_limit_is_cut_and_its_truncation_flagged():
    result = {"rows": [[index, "« quoted \" text »"] for index in range(400)]}
    recorded = trace.record(entry(result=result), trace.Options(entry_bytes=1024))
    assert len(canonical(recorded)) <= 1024
    assert recorded["truncated"] == ["result"]
    assert isinstance(recorded["result"], str) and canonical(result).decode("utf-8").startswith(recorded["result"]) and recorded["result"]
    # The full result is still named: its SHA-256 and its size.
    assert (recorded["result_sha256"], recorded["result_bytes"]) == (hashlib.sha256(canonical(result)).hexdigest(), len(canonical(result)))
    assert (recorded["tool"], recorded["arguments"], recorded["status"], recorded["step"]) == ("resolve_identifier", {"text": "invoice 98"}, "ok", 1)
    assert valid(recorded)
    assert trace.Options(entry_bytes=1024).settings() == {"trace_entry_bytes": 1024}


def test_arguments_that_alone_exceed_the_limit_are_cut_too():
    arguments = {"text": "x" * 5000}
    recorded = trace.record(entry(arguments=arguments, result="y" * 5000), trace.Options(entry_bytes=1024))
    assert len(canonical(recorded)) <= 1024
    assert recorded["truncated"] == ["result", "arguments"]
    assert canonical(arguments).decode("utf-8").startswith(recorded["arguments"])
    assert (recorded["arguments_sha256"], recorded["arguments_bytes"]) == (hashlib.sha256(canonical(arguments)).hexdigest(), len(canonical(arguments)))
    assert valid(recorded)


def test_in_hash_mode_an_entry_keeps_only_the_sha256_and_size_of_its_result():
    result = {"customer": "a confidential name", "total": 12.5}
    options = trace.Options(results=trace.HASH)
    recorded = trace.record(entry(result=result), options)
    assert "result" not in recorded
    assert (recorded["result_sha256"], recorded["result_bytes"]) == (hashlib.sha256(canonical(result)).hexdigest(), len(canonical(result)))
    assert "confidential" not in json.dumps(recorded)
    assert valid(recorded)
    assert options.settings() == {"trace_results": "hash"}
    # A result the assistant already cut keeps the digest of the full result, not of its prefix.
    cut = trace.record(entry(result="z" * 5000), trace.Options(entry_bytes=1024))
    assert trace.record(cut, options) == {key: value for key, value in cut.items() if key not in ("result", "truncated")}


@pytest.mark.parametrize("options", [{"results": "plain"}, {"entry_bytes": 100}, {"entry_bytes": True}])
def test_invalid_trace_options_are_refused(options):
    with pytest.raises(trace.TraceError):
        trace.Options(**options)


# The export: a generic entry becomes Hypotrail's steps; a step with a kind is kept as it is.


def test_the_export_maps_each_generic_entry_to_a_tool_call_and_a_tool_result_and_keeps_steps_with_a_kind():
    hashed = trace.record(entry(step=2, tool="search", status="error", duration_ms=None, result={"error": "no index"}), trace.Options(results=trace.HASH))
    old = {"kind": "tool_call", "tool": "search", "arguments": {"case_id": "D01"}}
    steps = trace.to_steps([entry(), old, hashed])
    assert steps[2] == old
    assert steps[0] == {"kind": "tool_call", "native_tool_call_id": "trace-1", "function": "resolve_identifier", "arguments": {"text": "invoice 98"}}
    assert steps[1] == {"kind": "tool_result", "native_tool_call_id": "trace-1", "app_tool_call_id": None, "result": {"invoice_id": 98}, "tool_error": None,
                        "step": 1, "tool": "resolve_identifier", "status": "ok", "duration_ms": 1.5}
    assert steps[4]["result"] is None and steps[4]["tool_error"] == {"type": "unknown"} and steps[4]["result_sha256"] == hashed["result_sha256"]
    # Read back, the steps give the entries again.
    assert trace.entries(steps) == [entry(), hashed]
    line = {"case_id": "D01", "repeat": 0, "observation_status": "produced", "raw_answer": "A", "trace": steps}
    assert not list(jsonschema.Draft202012Validator(json.loads(ANSWERS.read_text(encoding="utf-8"))).iter_errors(line))


# The external adapter: any tool, in its trace.


def test_an_external_assistants_non_sql_tools_are_recorded_as_generic_entries_and_exported_as_hypotrail_steps(external_workload, tmp_path):
    allow_external()
    plan = Plan(tmp_path)
    assert run(external_workload, "--command", command_for(plan)) == 0
    record = last_record()
    stored = ledger.closed_run(Path("ledger"), record["run_id"])[1][("D01", 0)]["trace"]
    assert [item["tool"] for item in stored] == ["plan", "resolve_identifier", "search"]
    assert all(valid(item) for item in stored)
    assert stored[2]["status"] == "error"
    lines = by_case(export(tmp_path, record["run_id"]))
    steps = lines["D01"]["trace"]
    assert [step["kind"] for step in steps] == ["tool_call", "tool_result"] * 3
    assert [step["function"] for step in steps if step["kind"] == "tool_call"] == ["plan", "resolve_identifier", "search"]
    assert trace.entries(steps) == stored
    assert lines["D01"]["settings"].keys() == {"adapter", "form", "producer", "target_sha256", "history_source"}


def test_an_external_run_in_hash_mode_keeps_no_result_content_in_the_ledger_or_the_export(external_workload, tmp_path):
    allow_external()
    plan = Plan(tmp_path)
    assert run(external_workload, "--command", command_for(plan), "--trace-results", "hash") == 0
    record = last_record()
    answers = (Path("ledger") / "answers" / f"{record['run_id']}.jsonl")
    out = tmp_path / f"out-{record['run_id']}"
    lines = by_case(export(tmp_path, record["run_id"]))
    for text in (answers.read_text(encoding="utf-8"), (out / "answers.jsonl").read_text(encoding="utf-8")):
        assert "confidential-plan-for-" not in text
    results = [step for step in lines["D01"]["trace"] if step["kind"] == "tool_result"]
    assert all(step["result"] is None and len(step["result_sha256"]) == 64 and step["result_bytes"] > 0 for step in results)
    assert all(line["settings"]["trace_results"] == "hash" for line in lines.values())


def test_an_external_result_over_the_entry_limit_is_cut_and_flagged(external_workload, tmp_path):
    allow_external()
    plan = Plan(tmp_path, D01="big")
    assert run(external_workload, "--command", command_for(plan), "--trace-entry-bytes", "2048") == 0
    record = last_record()
    stored = ledger.closed_run(Path("ledger"), record["run_id"])[1][("D01", 0)]["trace"]
    big = next(item for item in stored if item["tool"] == "search")
    assert big["truncated"] == ["result"] and len(canonical(big)) <= 2048 and big["result_bytes"] > 2048
    assert valid(big)
    lines = by_case(export(tmp_path, record["run_id"]))
    assert lines["D01"]["settings"]["trace_entry_bytes"] == 2048
    assert next(step for step in lines["D01"]["trace"] if step["kind"] == "tool_result" and step["tool"] == "search")["truncated"] == ["result"]


@pytest.mark.parametrize("behaviour", ["old_trace", "bad_entry"])
def test_a_reply_whose_trace_is_not_generic_entries_is_a_failed_line(external_workload, tmp_path, behaviour):
    allow_external()
    plan = Plan(tmp_path, D01=behaviour)
    # One failed line of three: failed-share@1 fires (exit 3).
    assert run(external_workload, "--command", command_for(plan)) == cli.EXIT_STOP
    lines = by_case(export(tmp_path, last_record()["run_id"]))
    assert (lines["D01"]["observation_status"], lines["D01"]["metadata"]["reason"]) == ("failed", external.MALFORMED_REPLY)
    assert "trace" in lines["D01"]["metadata"]["detail"]


# The SQL traces of the tool-using adapters: a special case.


def test_a_scripted_tools_trace_is_a_special_case_of_generic_entries(workload, tmp_path):
    script = write_script(tmp_path / "script.jsonl", [{"case_id": "C1", "repeat": 0, "turns": [
        {"tool_calls": [{"name": "describe_schema", "input": {}}, {"name": "query_readonly", "input": {"sql": "DELETE FROM Invoice"}}]},
        C1_SCRIPT["turns"][0], C1_SCRIPT["turns"][1],
    ]}])
    assert scripted_run(workload, script) == 0
    first = exported(read_records()[0]["run_id"], tmp_path / "out")[0]
    results = [step for step in first["trace"] if step["kind"] == "tool_result"]
    assert [(step["step"], step["tool"], step["status"]) for step in results] == [(1, "describe_schema", "ok"), (1, "query_readonly", "error"), (2, "query_readonly", "ok")]
    assert all(isinstance(step["duration_ms"], float) and step["duration_ms"] >= 0 for step in results)
    # The SQL-specific fields stay: the ids Hypotrail's evidence check reads, and the result as the model saw it.
    assert results[2]["app_tool_call_id"] == results[2]["result"]["tool_call_id"] and results[2]["result"]["rows"] == [[10, 1.98], [11, 3.96]]
    entries = trace.entries(first["trace"])
    assert [item["tool"] for item in entries] == ["describe_schema", "query_readonly", "query_readonly"]
    assert all(valid(item) for item in entries)
    assert "trace_results" not in first["settings"] and "trace_entry_bytes" not in first["settings"]


def test_a_scripted_tools_run_in_hash_mode_and_with_a_small_entry_limit(workload, tmp_path):
    script = write_script(tmp_path / "script.jsonl", [{"case_id": "C1", "repeat": 0, "turns": [
        {"tool_calls": [{"name": "describe_schema", "input": {}}]}, C1_SCRIPT["turns"][0], C1_SCRIPT["turns"][1],
    ]}])
    assert scripted_run(workload, script, "--trace-results", "hash") == 0
    first = exported(read_records()[0]["run_id"], tmp_path / "out-hash")[0]
    results = [step for step in first["trace"] if step["kind"] == "tool_result"]
    assert all(step["result"] is None and "result_sha256" in step for step in results)
    # The id the model was given is kept outside the result, so Hypotrail can still link the answer's evidence to the call.
    assert results[1]["app_tool_call_id"] == "agentkit-C1-0-2"
    assert "1.98" not in json.dumps(results) and "FirstName" not in json.dumps(results) and first["settings"]["trace_results"] == "hash"
    assert first["raw_answer"] == C1_SCRIPT["turns"][1]["text"]

    wide = write_script(tmp_path / "wide.jsonl", [{"case_id": "C1", "repeat": 0, "turns": [
        query("SELECT * FROM Invoice, Invoice AS b, Invoice AS c, Customer"), C1_SCRIPT["turns"][1],
    ]}])
    assert scripted_run(workload, wide, "--trace-entry-bytes", "1024") == 0
    second = exported(read_records()[1]["run_id"], tmp_path / "out-cut")[0]
    cut = next(step for step in second["trace"] if step["kind"] == "tool_result")
    assert cut["truncated"] == ["result"] and isinstance(cut["result"], str) and cut["result_bytes"] > 1024
    assert cut["app_tool_call_id"] == "agentkit-C1-0-1" and second["settings"]["trace_entry_bytes"] == 1024
    assert all(valid(item) for item in trace.entries(second["trace"]))


@pytest.mark.parametrize(("adapter", "options"), [
    ("scripted", ("--fixture", "concise", "--trace-results", "hash")),
    ("live", ("--model", "m", "--trace-entry-bytes", "2048")),
])
def test_the_trace_options_are_refused_for_an_adapter_without_a_trace(workload, adapter, options):
    assert cli.main(["run", "--workload-dir", str(workload), "--set", "dev", "--adapter", adapter, *options]) == cli.EXIT_INVALID_INPUT
    assert read_records() == []


@pytest.mark.parametrize("options", [("--trace-results", "plain"), ("--trace-entry-bytes", "10")])
def test_invalid_trace_options_are_refused_before_anything_is_recorded(workload, tmp_path, options):
    script = write_script(tmp_path / "script.jsonl", [C1_SCRIPT])
    assert scripted_run(workload, script, *options) == cli.EXIT_INVALID_INPUT
    assert read_records() == []


def test_export_of_an_existing_run_takes_no_trace_option(workload, tmp_path):
    script = write_script(tmp_path / "script.jsonl", [C1_SCRIPT])
    assert scripted_run(workload, script) == 0
    run_id = read_records()[0]["run_id"]
    assert cli.main(["export", "--run", run_id, "--out", str(tmp_path / "out"), "--trace-results", "hash"]) == cli.EXIT_INVALID_INPUT



def test_an_inspect_tools_trace_is_the_same_special_case_and_refuses_the_hash_mode(workload, tmp_path):
    from test_inspect_agent import inspect_run, need_inspect

    need_inspect()
    script = write_script(tmp_path / "script.jsonl", [{"case_id": "C1", "repeat": 0, "turns": [
        {"tool_calls": [{"name": "query_readonly", "input": {"sql": "DELETE FROM Invoice"}}]}, C1_SCRIPT["turns"][0], C1_SCRIPT["turns"][1],
    ]}])
    assert inspect_run(workload, script) == 0
    first = exported(read_records()[0]["run_id"], tmp_path / "out")[0]
    entries = trace.entries(first["trace"])
    assert [(item["step"], item["tool"], item["status"]) for item in entries] == [(1, "query_readonly", "error"), (2, "query_readonly", "ok")]
    assert all(valid(item) for item in entries)
    assert all(isinstance(item["duration_ms"], float) and item["duration_ms"] >= 0 for item in entries)

    # Inspect's native log, kept under ledger/inspect/, holds every result: the hash mode could not keep them out of the ledger.
    assert inspect_run(workload, script, "--trace-results", "hash") == cli.EXIT_INVALID_INPUT
    assert len(read_records()) == 1
    assert inspect_run(workload, script, "--trace-entry-bytes", "1024") == 0


@pytest.mark.parametrize(("case", "item"), [
    ("unhashable-truncated", entry(truncated=[{}])),
    ("lone-surrogate", entry(result="\ud800")),
    ("not-a-number", entry(result=float("nan"))),
    ("a-set", entry(arguments={"ids": {1, 2}})),
])
def test_an_entry_strict_json_cannot_write_is_refused_and_its_reply_is_a_failed_line_never_a_crash(case, item):
    assert trace.check_entry(item) is not None
    with pytest.raises(external.CallFailed) as failed:
        external.check_reply({"observation_status": "produced", "raw_answer": "A", "trace": [item]}, "D01", 0)
    assert failed.value.reason == external.MALFORMED_REPLY


def test_a_sql_result_strict_json_cannot_write_is_recorded_without_a_crash(workload, tmp_path):
    script = write_script(tmp_path / "script.jsonl", [{"case_id": "C1", "repeat": 0, "turns": [query("SELECT 9e999"), {"text": "Infinite."}]}])
    for options in ((), ("--trace-results", "hash"), ("--trace-entry-bytes", "1024")):
        assert scripted_run(workload, script, *options) == 0
    assert [record["status"] for record in read_records()] == ["completed"] * 3
    hashed = ledger.closed_run(Path("ledger"), read_records()[1]["run_id"])[1][("C1", 0)]["trace"]
    assert next(step for step in hashed if step["kind"] == "tool_result")["result_bytes"] > 0
