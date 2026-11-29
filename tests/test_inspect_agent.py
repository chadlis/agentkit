"""The `inspect-tools` adapter (`agentkit.adapters.inspect_agent`): the same read-only SQL tools inside Inspect's own agent loop, under Inspect's own limits, with a scripted mock model. Its lines are projected from Inspect's native log, read through Inspect's log API. Offline; no model call, no key.

Inspect is the optional `inspect` extra. Without it these tests skip, unless `AGENTKIT_REQUIRE_INSPECT=1` (set by `e2e.yml`) makes them fail; the standard-library path is tested without it in `ci.yml`."""

import json
import os
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from agentkit.cli import main
from agentkit.ledger import read_records
from conftest import CHECKOUT
from test_tool_agent import C1_SCRIPT, database_of, exported, query, workload, write_script  # noqa: F401 (the fixture)

ROOT = Path(__file__).resolve().parents[1]
INSPECT_VERSION = "0.3.287"
PRODUCER = f"Inspect's loop (inspect_ai {INSPECT_VERSION}, mockllm/model playing an authored script): describe_schema,query_readonly"


def need_inspect():
    try:
        import inspect_ai  # noqa: F401
    except ImportError:
        message = "Inspect is not installed: uv sync --extra inspect"
        if os.environ.get("AGENTKIT_REQUIRE_INSPECT") == "1":
            pytest.fail(message)
        pytest.skip(message)


def inspect_run(workload: Path, script: Path, *flags: str, partition: str = "dev") -> int:
    return main(["run", "--workload-dir", str(workload), "--set", partition, "--adapter", "inspect-tools", "--script", str(script), "--database", str(database_of(workload)), *flags])


def test_the_standard_library_path_never_imports_inspect():
    code = "import sys, agentkit.cli, agentkit.adapters.agent, agentkit.export; assert 'inspect_ai' not in sys.modules, 'inspect_ai imported'"
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    manifest = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert manifest["project"]["dependencies"] == []
    assert manifest["project"]["optional-dependencies"]["inspect"] == [f"inspect-ai=={INSPECT_VERSION}"]


def test_ci_runs_the_standard_library_path_without_inspect_and_e2e_runs_inspect_or_fails():
    workflows = ROOT / ".github" / "workflows"
    ci, e2e = ((workflows / name).read_text(encoding="utf-8") for name in ("ci.yml", "e2e.yml"))
    assert "--extra inspect" not in ci and "--all-extras" not in ci
    assert "uv sync --locked --extra inspect" in e2e and 'AGENTKIT_REQUIRE_INSPECT: "1"' in e2e


def test_inspect_tools_without_inspect_installed_is_refused_before_anything_is_recorded(workload, tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "inspect_ai", None)
    monkeypatch.delitem(sys.modules, "agentkit.adapters.inspect_agent", raising=False)
    # An earlier import also left it as an attribute of the package, which `from agentkit.adapters import inspect_agent` would return.
    monkeypatch.delattr("agentkit.adapters.inspect_agent", raising=False)
    script = write_script(tmp_path / "script.jsonl", [C1_SCRIPT])
    assert (inspect_run(workload, script), read_records()) == (2, [])


def test_the_inspect_extra_is_the_version_hypotrail_pins_resolved_as_hypotrails_lock_resolves_it():
    pyproject, lock = CHECKOUT / "pyproject.toml", CHECKOUT / "uv.lock"
    if not lock.is_file():
        message = f"no Hypotrail checkout at {CHECKOUT}"
        if os.environ.get("AGENTKIT_REQUIRE_TWIN") == "1":
            pytest.fail(message)
        pytest.skip(message)
    hypotrail_agent = tomllib.loads(pyproject.read_text(encoding="utf-8"))["project"]["optional-dependencies"]["agent"]
    assert f"inspect-ai=={INSPECT_VERSION}" in hypotrail_agent
    their_packages = tomllib.loads(lock.read_text(encoding="utf-8"))["package"]
    theirs = {package["name"]: package["version"] for package in their_packages}
    assert len(theirs) == len(their_packages), "Hypotrail's lock holds two versions of one package"
    ours = {package["name"]: package for package in tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))["package"]}
    # The closure follows each dependency's extras too (textual needs markdown-it-py[linkify]).
    closure, seen, pending = set(), set(), [("inspect-ai", ())]
    while pending:
        name, extras = pending.pop()
        if (name, extras) in seen:
            continue
        seen.add((name, extras))
        closure.add(name)
        dependencies = list(ours[name].get("dependencies", []))
        for extra in extras:
            dependencies += ours[name].get("optional-dependencies", {}).get(extra, [])
        pending.extend((dependency["name"], tuple(sorted(dependency.get("extra", [])))) for dependency in dependencies)
    assert "linkify-it-py" in closure
    drift = {name: (ours[name]["version"], theirs.get(name)) for name in closure if ours[name]["version"] != theirs.get(name)}
    assert drift == {}


def test_an_episode_runs_in_inspects_loop_with_the_real_tool_and_its_line_is_projected_from_inspects_log(workload, tmp_path):
    need_inspect()
    from inspect_ai.log import read_eval_log

    script = write_script(tmp_path / "script.jsonl", [C1_SCRIPT])
    assert inspect_run(workload, script) == 0
    [record] = read_records()
    assert (record["status"], record["adapter"]) == ("completed", "inspect-tools")
    lines = exported(record["run_id"], tmp_path / "out")
    assert [line["observation_status"] for line in lines] == ["produced", "missing", "missing"]
    first = lines[0]
    assert first["raw_answer"] == "Customer 1 received invoice 10 ($1.98) and invoice 11 ($3.96)."
    assert first["origin"] == "authored_fixture"
    assert [step["kind"] for step in first["trace"]] == ["model_turn", "tool_call", "tool_result", "model_turn", "final_answer"]
    assert first["trace"][0] == {"kind": "model_turn", "turn": 1, "stop_reason": "tool_calls"}
    assert first["trace"][3] == {"kind": "model_turn", "turn": 2, "stop_reason": "stop"}
    call, result = first["trace"][1], first["trace"][2]
    assert (call["function"], call["arguments"]) == ("query_readonly", {"sql": "SELECT InvoiceId, Total FROM Invoice WHERE CustomerId = 1 ORDER BY InvoiceId"})
    assert result["native_tool_call_id"] == call["native_tool_call_id"]
    assert result["result"]["rows"] == [[10, 1.98], [11, 3.96]] and result["result"]["error"] is None
    assert result["app_tool_call_id"] == result["result"]["tool_call_id"] == "agentkit-C1-0-0" and result["tool_error"] is None
    assert first["producer"] == {"tool_use": PRODUCER}
    assert "usage" not in first
    assert [line["metadata"] for line in lines[1:]] == [{"reason": "no_answer"}] * 2
    settings = first["settings"]
    assert settings["configuration"] == "scripted-sql" and settings["data_snapshot"] == "small-store-1"
    assert (settings["loop"], settings["inspect_version"], settings["model"]) == ("inspect", INSPECT_VERSION, "mockllm/model")
    assert (settings["model_turns"], settings["time_seconds"], settings["output_token_budget"], settings["max_output_tokens"]) == (6, 60, 4000, 1024)
    assert (settings["token_budget_metering"], settings["parallel_tool_calls"]) == ("output", False)
    assert "tool_call_cap" not in settings
    # The native log is kept beside the ledger, and its header holds the limits Inspect enforced.
    metadata = first["metadata"]
    assert (metadata["turns"], metadata["tool_calls"], metadata["limit"]) == (2, 1, None)
    log = read_eval_log(str(tmp_path / metadata["inspect_log"]), header_only=True)
    config = log.eval.config
    assert (config.turn_limit, config.time_limit, config.token_limit, config.token_limit_type, config.message_limit) == (6, 60, 4000, "output", None)
    assert log.plan.config.max_tokens == 1024 and log.plan.config.parallel_tool_calls is False
    assert log.eval.packages["inspect_ai"] == INSPECT_VERSION


def test_a_denied_statement_and_an_unknown_tool_are_answered_by_inspect_and_the_episode_goes_on(workload, tmp_path):
    need_inspect()
    script = write_script(tmp_path / "script.jsonl", [{"case_id": "C1", "repeat": 0, "turns": [
        query("DELETE FROM Invoice"),
        {"tool_calls": [{"name": "describe_schema", "input": {}}]},
        {"tool_calls": [{"name": "drop_everything", "input": {}}]},
        {"text": "I cannot change the data."},
    ]}])
    assert inspect_run(workload, script) == 0
    first = exported(read_records()[0]["run_id"], tmp_path / "out")[0]
    results = [step for step in first["trace"] if step["kind"] == "tool_result"]
    assert results[0]["result"]["error"]["code"] == "DENIED_ACTION"
    assert [table["name"] for table in results[1]["result"]["tables"]] == ["Customer", "Invoice"]
    # Inspect's own answer to a call of an unknown tool: an error of type `parsing`, its text not JSON.
    assert (results[2]["tool_error"], results[2]["result"]) == ({"type": "parsing"}, None)
    assert first["observation_status"] == "produced"


@pytest.mark.parametrize(("turns", "reason"), [
    pytest.param([query("SELECT 1")] * 7, "turn_limit", id="turns"),
    pytest.param([{"text": "x" * 20_000, "tool_calls": [{"name": "query_readonly", "input": {"sql": "SELECT 1"}}]}, {"text": "Done."}], "token_limit", id="tokens"),
    pytest.param([query("SELECT 1"), {"text": "Customer 1 recei", "stop_reason": "max_tokens"}], "output_cap", id="output-cap"),
    pytest.param([query("SELECT 1")], "script_exhausted", id="script-exhausted"),
])
def test_an_episode_inspect_stops_is_a_failed_line_with_the_reason_hypotrail_projects_and_the_run_goes_on(workload, tmp_path, turns, reason):
    need_inspect()
    script = write_script(tmp_path / "script.jsonl", [{"case_id": "C1", "repeat": 0, "turns": turns, "settings": C1_SCRIPT["settings"]}, C1_SCRIPT | {"case_id": "C2"}])
    # One failed line of two answered: the run completes and fires failed-share@1 (exit 3).
    assert inspect_run(workload, script) == 3
    lines = exported(read_records()[0]["run_id"], tmp_path / "out")
    assert [line["observation_status"] for line in lines] == ["failed", "produced", "missing"]
    assert lines[0]["metadata"]["reason"] == reason and "raw_answer" not in lines[0]
    if reason == "turn_limit":
        assert lines[0]["metadata"]["limit"] == {"type": "turn", "limit": 6}
        assert sum(step["kind"] == "model_turn" for step in lines[0]["trace"]) == 6


@pytest.mark.parametrize(("final", "stop_reason", "answer"), [
    pytest.param({"text": "I will not answer that.", "stop_reason": "refusal"}, "content_filter", "I will not answer that.", id="refusal"),
    pytest.param({"text": "  "}, "stop", "  ", id="empty"),
])
def test_a_final_turn_hypotrails_projection_keeps_is_produced_where_the_kits_loop_fails_it(workload, tmp_path, final, stop_reason, answer):
    need_inspect()
    script = write_script(tmp_path / "script.jsonl", [{"case_id": "C1", "repeat": 0, "turns": [query("SELECT 1"), final]}])
    assert inspect_run(workload, script) == 0
    first = exported(read_records()[0]["run_id"], tmp_path / "out")[0]
    assert (first["observation_status"], first["raw_answer"], first["trace"][-2]["stop_reason"]) == ("produced", answer, stop_reason)


def test_the_time_limit_is_inspects_and_stops_a_slow_tool(workload, tmp_path, monkeypatch):
    need_inspect()
    from agentkit.adapters import agent, inspect_agent, sql_tool

    original = sql_tool.run_query

    def slow(*args, **kwargs):
        __import__("time").sleep(3)
        return original(*args, **kwargs)

    monkeypatch.setattr(inspect_agent, "LIMITS", agent.Limits(time_seconds=1))
    monkeypatch.setattr(sql_tool, "run_query", slow)
    script = write_script(tmp_path / "script.jsonl", [{"case_id": "C1", "repeat": 0, "turns": [query("SELECT 1"), {"text": "Done."}]}])
    # Its only answered line failed: the run completes and fires failed-share@1 (exit 3).
    assert inspect_run(workload, script) == 3
    [first, *_] = exported(read_records()[0]["run_id"], tmp_path / "out")
    assert (first["observation_status"], first["metadata"]["reason"], first["metadata"]["limit"]) == ("failed", "time_limit", {"type": "time", "limit": 1})
    assert first["settings"]["time_seconds"] == 1


def test_inspect_tools_takes_no_live_flag_no_model_and_no_fixture(workload, tmp_path):
    script = write_script(tmp_path / "script.jsonl", [C1_SCRIPT])
    for flags in (["--live"], ["--model", "claude-fake-model"], ["--fixture", "concise"]):
        assert inspect_run(workload, script, *flags) == 2
    assert main(["run", "--workload-dir", str(workload), "--set", "dev", "--adapter", "inspect-tools", "--database", str(database_of(workload))]) == 2
    assert read_records() == []


def test_the_held_out_set_is_refused_for_the_inspect_adapter_too(workload, tmp_path):
    script = write_script(tmp_path / "script.jsonl", [C1_SCRIPT])
    assert inspect_run(workload, script, partition="public_check") == 9
    assert [record["status"] for record in read_records()] == ["refused"]
