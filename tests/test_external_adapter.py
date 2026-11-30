"""The external adapter (`docs/design.md`, section 5, "The external adapter"): a team's assistant in its three forms, `command`, `http` and `python`, through `agent-call/1`, against the fake assistant of `tests/fake_assistant.py`. Offline: the `http` form's server listens on 127.0.0.1 only. No model call."""

import hashlib
import json
import socket
import sys
import threading
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import fake_assistant
import jsonschema
import pytest

from agentkit import budget, cli, harness, ledger
from agentkit.adapters import external
from agentkit.cases import Case

ROOT = Path(__file__).resolve().parents[1]
FAKE = Path(fake_assistant.__file__).resolve()
CONTRACT = ROOT / "contracts" / "agent-call-1"
# Only this file holds it: no request may ever carry it.
REFERENCE_TEXT = "REFERENCE-ONLY: customer 12 placed invoice 98, a fact the assistant must never be sent."
SYSTEM_TEXT = "You are a data assistant. Answer in prose."
CASES = [
    {"case_id": "D01", "question": "Which customer placed invoice 98?", "group": "g1", "family": "lookup"},
    {"case_id": "D02", "question": "How many invoices were issued in 2010?", "group": "g2", "family": "count"},
    {"case_id": "D03", "question": "Which track is the longest?", "group": "g3", "family": "lookup"},
]


def schema(name: str) -> jsonschema.Draft202012Validator:
    return jsonschema.Draft202012Validator(json.loads((CONTRACT / name).read_text(encoding="utf-8")))


@pytest.fixture
def workload(tmp_path) -> Path:
    """Three dev Cases, a References file the kit must never send, and an `external` Configuration."""
    directory = tmp_path / "workload"
    directory.mkdir()
    (directory / "workload.json").write_text(json.dumps({
        "cases": {"dev": "cases-dev.jsonl"}, "references": "references.jsonl",
        "configurations": {"external": {"system_text": SYSTEM_TEXT}},
    }), encoding="utf-8")
    (directory / "cases-dev.jsonl").write_text("".join(json.dumps(case) + "\n" for case in CASES), encoding="utf-8")
    (directory / "references.jsonl").write_text("".join(json.dumps({"case_id": case["case_id"], "reference_text": REFERENCE_TEXT}) + "\n" for case in CASES), encoding="utf-8")
    return directory


# A token cap: a call whose tokens are unknown stops the run at the next pair.
TOKEN_CAP = {"max_calls": 20, "max_tokens": 1000}


def allow_external(**caps) -> None:
    """The working directory's budget with an unpriced entry for the external adapter."""
    data = json.loads(Path("budget.json").read_text(encoding="utf-8"))
    data["unpriced"] = {external.NAME: {"reason": "a fake assistant for the tests", **(caps or {"max_calls": 20})}}
    Path("budget.json").write_text(json.dumps(data), encoding="utf-8")


class Plan:
    def __init__(self, tmp_path: Path, **behaviours):
        self.log = tmp_path / "requests.jsonl"
        self.path = tmp_path / "plan.json"
        self.path.write_text(json.dumps({"log": str(self.log), "behaviours": behaviours}), encoding="utf-8")

    def requests(self) -> list[dict]:
        return [json.loads(text) for text in self.log.read_text(encoding="utf-8").splitlines()] if self.log.is_file() else []


def command_for(plan: Plan) -> str:
    return f"{sys.executable} {FAKE} {plan.path}"


@pytest.fixture
def server():
    """A local `http` assistant on 127.0.0.1, playing the plan set on it: `http_500` answers HTTP 500, `garbage` a body that is not JSON, `empty` an empty body."""
    state = {}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["content-length"])))
            plan = fake_assistant.load_plan(state["plan"])
            fake_assistant.log(plan, request)
            kind = fake_assistant.behaviour(plan, request)
            if kind == "http_500":
                body, status = b'{"error": "boom"}', 500
            elif kind == "garbage":
                body, status = b"this is not JSON", 200
            else:
                fields = fake_assistant.reply(plan, request)
                body, status = (b"" if fields is None else json.dumps(fields).encode("utf-8")), 200
            self.send_response(status)
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    httpd.daemon_threads = True
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    state["url"] = f"http://127.0.0.1:{httpd.server_address[1]}/answer"
    yield state
    httpd.shutdown()
    httpd.server_close()


def run(workload: Path, *options: str) -> int:
    return cli.main(["run", "--workload-dir", str(workload), "--set", "dev", "--adapter", "external", *options])


def export(tmp_path: Path, run_id: str) -> list[dict]:
    out = tmp_path / f"out-{run_id}"
    assert cli.main(["export", "--run", run_id, "--out", str(out)]) == 0
    return [json.loads(text) for text in (out / "answers.jsonl").read_text(encoding="utf-8").splitlines()]


def last_record() -> dict:
    return ledger.read_records()[-1]


def by_case(lines: list[dict]) -> dict:
    return {line["case_id"]: line for line in lines}


def test_the_command_form_starts_one_process_for_the_run_and_exports_its_produced_and_failed_lines(workload, tmp_path):
    allow_external()
    plan = Plan(tmp_path, D02="fail")
    command = command_for(plan)
    # One failed line of three: the stop rule failed-share@1 applies to the run, as to any dev run.
    assert run(workload, "--command", command) == cli.EXIT_STOP
    record = last_record()
    assert (record["status"], record["adapter"]) == ("completed", "external")
    lines = by_case(export(tmp_path, record["run_id"]))
    assert lines["D01"]["observation_status"] == "produced" and lines["D01"]["raw_answer"].startswith("The fake assistant read")
    # The assistant's tool calls (`tool-trace/1` entries, none of them SQL), each exported as Hypotrail's tool_call and tool_result.
    assert [step["kind"] for step in lines["D01"]["trace"]] == ["tool_call", "tool_result"] * 3
    assert [(step["tool"], step["status"]) for step in lines["D01"]["trace"] if step["kind"] == "tool_result"] == [("plan", "ok"), ("resolve_identifier", "ok"), ("search", "error")]
    assert lines["D01"]["usage"] == {"assistant": {"tokens": 15, "latency_seconds": lines["D01"]["usage"]["assistant"]["latency_seconds"], "cost_usd": 0.001}}
    assert lines["D01"]["metadata"]["assistant_settings"] == {"model": "fake-model", "temperature": 0}
    assert lines["D02"]["observation_status"] == "failed"
    assert (lines["D02"]["metadata"]["reason"], lines["D02"]["metadata"]["failed_by"]) == ("fake_failure", "assistant")
    assert {line["origin"] for line in lines.values()} == {"external_run"}
    # The export declares the adapter, its form, the producer and the command's SHA-256; never the command itself.
    settings = {json.dumps(line["settings"], sort_keys=True) for line in lines.values()}
    assert settings == {json.dumps({"adapter": "external", "form": "command", "producer": "command", "target_sha256": hashlib.sha256(command.encode()).hexdigest()}, sort_keys=True)}
    assert str(plan.path) not in (Path("ledger") / "runs.jsonl").read_text(encoding="utf-8")
    assert str(plan.path) not in (tmp_path / f"out-{record['run_id']}" / "answers.jsonl").read_text(encoding="utf-8")
    # One request per pair, all to the same process, and each one an agent-call/1 request.
    requests = plan.requests()
    assert [entry["case_id"] for entry in requests] == ["D01", "D02", "D03"]
    assert all(not list(schema("request.schema.json").iter_errors(entry)) for entry in requests)
    answered = [line for line in lines.values() if line["observation_status"] != "missing"]
    assert len(answered) == 3


def test_the_command_process_is_started_once_and_ends_with_the_run(workload, tmp_path, monkeypatch):
    allow_external()
    plan = Plan(tmp_path)
    started = []
    real = external.subprocess.Popen

    def popen(*args, **kwargs):
        started.append(real(*args, **kwargs))
        return started[-1]

    monkeypatch.setattr(external.subprocess, "Popen", popen)
    assert run(workload, "--command", command_for(plan), "--repeats", "2") == 0
    assert len(started) == 1 and started[0].poll() is not None
    assert len(plan.requests()) == 6


def test_under_a_token_cap_a_command_that_times_out_gives_a_failed_line_and_the_unknown_tokens_stop_the_run(workload, tmp_path):
    allow_external(**TOKEN_CAP)
    plan = Plan(tmp_path, D02="sleep")
    assert run(workload, "--command", command_for(plan), "--timeout", "1") == cli.EXIT_BUDGET
    record = last_record()
    assert (record["status"], record["reason"]) == ("failed", "token_ceiling")
    lines = by_case(export(tmp_path, record["run_id"]))
    assert lines["D01"]["observation_status"] == "produced"
    assert (lines["D02"]["observation_status"], lines["D02"]["metadata"]["reason"], lines["D02"]["metadata"]["failed_by"]) == ("failed", "timeout", "agentkit")
    assert lines["D02"]["usage"]["assistant"]["tokens"] is None
    # The timed-out call's tokens are unknown: the budget never under-counts them, and the next pair is not called.
    assert (lines["D03"]["observation_status"], lines["D03"]["metadata"]["reason"]) == ("missing", "token_ceiling")
    assert [entry["case_id"] for entry in plan.requests()] == ["D01", "D02"]


@pytest.mark.parametrize(("behaviour", "reason"), [
    ("garbage", external.MALFORMED_REPLY),
    ("empty", external.NO_REPLY),
    ("exit", external.ASSISTANT_EXITED),
    ("wrong_pair", external.MALFORMED_REPLY),
    ("nan", external.MALFORMED_REPLY),
])
def test_a_command_reply_the_kit_cannot_use_is_a_failed_line_with_its_reason_never_a_crash(workload, tmp_path, behaviour, reason):
    allow_external(**TOKEN_CAP)
    plan = Plan(tmp_path, D01=behaviour)
    assert run(workload, "--command", command_for(plan)) == cli.EXIT_BUDGET
    record = last_record()
    assert (record["status"], record["reason"]) == ("failed", "token_ceiling")
    lines = by_case(export(tmp_path, record["run_id"]))
    assert (lines["D01"]["observation_status"], lines["D01"]["metadata"]["reason"]) == ("failed", reason)
    assert [line["observation_status"] for line in lines.values()] == ["failed", "missing", "missing"]


def test_a_command_that_writes_a_line_no_request_asked_for_fails_the_next_call_and_is_stopped(workload, tmp_path):
    allow_external(**TOKEN_CAP)
    plan = Plan(tmp_path, D01="two_lines")
    assert run(workload, "--command", command_for(plan)) == cli.EXIT_BUDGET
    lines = by_case(export(tmp_path, last_record()["run_id"]))
    assert lines["D01"]["observation_status"] == "produced"
    # The extra line is never read as D02's reply: D02 fails, and the process is not asked again.
    assert (lines["D02"]["observation_status"], lines["D02"]["metadata"]["reason"]) == ("failed", external.MALFORMED_REPLY)
    assert [entry["case_id"] for entry in plan.requests()] == ["D01"]


def test_a_command_that_cannot_start_is_a_failed_line(workload, tmp_path):
    allow_external(**TOKEN_CAP)
    assert run(workload, "--command", str(tmp_path / "no-such-assistant")) == cli.EXIT_BUDGET
    lines = by_case(export(tmp_path, last_record()["run_id"]))
    assert lines["D01"]["metadata"]["reason"] == external.ASSISTANT_UNAVAILABLE


def test_the_http_form_posts_once_per_call_to_its_url_and_exports_produced_and_failed_lines(workload, tmp_path, server, monkeypatch):
    allow_external()
    plan = Plan(tmp_path, D02="fail")
    server["plan"] = str(plan.path)
    # A proxy of the environment is not followed: the call goes to the URL only.
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:9")
    assert run(workload, "--url", server["url"]) == cli.EXIT_STOP
    lines = by_case(export(tmp_path, last_record()["run_id"]))
    assert [line["observation_status"] for line in lines.values()] == ["produced", "failed", "produced"]
    assert lines["D02"]["metadata"]["reason"] == "fake_failure"
    assert lines["D01"]["settings"] == {"adapter": "external", "form": "http", "producer": "http", "target_sha256": hashlib.sha256(server["url"].encode()).hexdigest()}
    assert [entry["case_id"] for entry in plan.requests()] == ["D01", "D02", "D03"]


@pytest.mark.parametrize(("behaviour", "reason", "options"), [
    ("http_500", external.HTTP_STATUS, ()),
    ("garbage", external.MALFORMED_REPLY, ()),
    ("empty", external.NO_REPLY, ()),
    ("sleep", external.TIMEOUT, ("--timeout", "1")),
])
def test_an_http_reply_the_kit_cannot_use_is_a_failed_line_with_its_reason(workload, tmp_path, server, behaviour, reason, options):
    allow_external(**TOKEN_CAP)
    plan = Plan(tmp_path, D01=behaviour)
    server["plan"] = str(plan.path)
    assert run(workload, "--url", server["url"], *options) == cli.EXIT_BUDGET
    lines = by_case(export(tmp_path, last_record()["run_id"]))
    assert (lines["D01"]["observation_status"], lines["D01"]["metadata"]["reason"]) == ("failed", reason)
    if behaviour == "http_500":
        assert lines["D01"]["metadata"]["http_status"] == 500
    assert [line["observation_status"] for line in lines.values()][1:] == ["missing", "missing"]


def test_an_unreachable_url_is_a_failed_line(workload, tmp_path):
    allow_external(**TOKEN_CAP)
    # A port this process holds and does not listen on: the connection is refused.
    with socket.socket() as held:
        held.bind(("127.0.0.1", 0))
        assert run(workload, "--url", f"http://127.0.0.1:{held.getsockname()[1]}/answer") == cli.EXIT_BUDGET
    lines = by_case(export(tmp_path, last_record()["run_id"]))
    assert lines["D01"]["metadata"]["reason"] == external.ASSISTANT_UNAVAILABLE


def test_the_python_form_answers_through_its_class(workload, tmp_path, monkeypatch):
    allow_external()
    plan = Plan(tmp_path, D02="fail")
    monkeypatch.setenv("AGENTKIT_FAKE_PLAN", str(plan.path))
    assert run(workload, "--python", "fake_assistant:FakeAssistant") == cli.EXIT_STOP
    lines = by_case(export(tmp_path, last_record()["run_id"]))
    assert [line["observation_status"] for line in lines.values()] == ["produced", "failed", "produced"]
    assert lines["D01"]["settings"] == {"adapter": "external", "form": "python", "producer": "fake-assistant", "target_sha256": hashlib.sha256(b"fake_assistant:FakeAssistant").hexdigest()}


@pytest.mark.parametrize(("behaviour", "reason"), [
    ("empty", external.NO_REPLY),
    ("raise", external.ASSISTANT_ERROR),
    ("garbage", external.MALFORMED_REPLY),
    ("unwritable", external.MALFORMED_REPLY),
])
def test_a_python_call_that_returns_nothing_or_raises_is_a_failed_line(workload, tmp_path, monkeypatch, behaviour, reason):
    allow_external(**TOKEN_CAP)
    plan = Plan(tmp_path, D01=behaviour)
    monkeypatch.setenv("AGENTKIT_FAKE_PLAN", str(plan.path))
    assert run(workload, "--python", "fake_assistant:FakeAssistant") == cli.EXIT_BUDGET
    lines = by_case(export(tmp_path, last_record()["run_id"]))
    assert (lines["D01"]["observation_status"], lines["D01"]["metadata"]["reason"]) == ("failed", reason)


def test_no_reference_ever_appears_in_a_request_of_any_form(workload, tmp_path, server, monkeypatch):
    allow_external()
    plan = Plan(tmp_path)
    server["plan"] = str(plan.path)
    monkeypatch.setenv("AGENTKIT_FAKE_PLAN", str(plan.path))
    assert run(workload, "--command", command_for(plan), "--configuration", "external") == 0
    assert run(workload, "--url", server["url"]) == 0
    assert run(workload, "--python", "fake_assistant:FakeAssistant") == 0
    requests = plan.requests()
    assert len(requests) == 9
    text = plan.log.read_text(encoding="utf-8")
    assert REFERENCE_TEXT not in text and "reference" not in text.lower()
    assert all(set(entry) <= set(external.REQUEST_KEYS) for entry in requests)


def test_a_declared_configuration_sends_its_system_text_and_the_export_declares_its_digest(workload, tmp_path):
    allow_external()
    plan = Plan(tmp_path)
    assert run(workload, "--command", command_for(plan), "--configuration", "external") == 0
    first = plan.requests()[0]
    assert (first["configuration"], first["system_text"], first["history"]) == ("external", SYSTEM_TEXT, [])
    settings = export(tmp_path, last_record()["run_id"])[0]["settings"]
    assert (settings["configuration"], settings["system_text_sha256"]) == ("external", hashlib.sha256(SYSTEM_TEXT.encode()).hexdigest())
    assert SYSTEM_TEXT not in json.dumps(settings)


def test_a_request_holds_the_cases_history_in_order_and_nothing_else_of_the_case():
    @dataclass(frozen=True)
    class FollowUp(Case):
        history: tuple = ()

    case = FollowUp("D25", "And for January?", "g9", "follow_up", ({"role": "user", "text": "Q1", "from_case": "D01"}, {"role": "assistant", "text": "A1"}))
    request = external.build_request(case, 1, {"adapter": "external"})
    assert request == {"schema_version": "agent-call/1", "case_id": "D25", "repeat": 1, "question": "And for January?",
                       "history": [{"role": "user", "text": "Q1"}, {"role": "assistant", "text": "A1"}], "settings": {"adapter": "external"}}
    assert not list(schema("request.schema.json").iter_errors(request))
    plain = external.build_request(Case("D01", "Q", "g", "f"), 0, {})
    assert plain["history"] == []


def test_the_command_process_does_not_inherit_the_kits_provider_key(monkeypatch):
    monkeypatch.setenv("AGENTKIT_ANTHROPIC_API_KEY", "not-a-real-key")
    assert "AGENTKIT_ANTHROPIC_API_KEY" not in external.child_environment()
    assert external.child_environment({"PATH": "/bin", "AGENTKIT_ANTHROPIC_API_KEY": "x"}) == {"PATH": "/bin"}


def test_without_a_price_or_unpriced_entry_the_run_is_refused_and_the_assistant_never_started(workload, tmp_path):
    plan = Plan(tmp_path)
    assert run(workload, "--command", command_for(plan)) == cli.EXIT_BUDGET
    record = last_record()
    assert (record["status"], record["reason"]) == ("refused", budget.NO_PRICE_OR_CAP)
    assert plan.requests() == []


def test_the_call_cap_counts_failed_calls_and_leaves_the_rest_missing(workload, tmp_path):
    allow_external(max_calls=2)
    plan = Plan(tmp_path, D01="fail", D02="fail")
    assert run(workload, "--command", command_for(plan)) == cli.EXIT_BUDGET
    record = last_record()
    assert (record["status"], record["reason"]) == ("failed", "call_ceiling")
    lines = by_case(export(tmp_path, record["run_id"]))
    assert [line["observation_status"] for line in lines.values()] == ["failed", "failed", "missing"]
    assert lines["D03"]["metadata"]["reason"] == "call_ceiling"
    assert len(plan.requests()) == 2


def test_the_token_cap_counts_the_tokens_the_assistant_reports(workload, tmp_path):
    allow_external(max_tokens=20)
    plan = Plan(tmp_path)
    assert run(workload, "--command", command_for(plan)) == cli.EXIT_BUDGET
    record = last_record()
    assert (record["status"], record["reason"]) == ("failed", "token_ceiling")
    assert len(plan.requests()) == 2


def test_a_price_for_the_adapter_bounds_its_spend_at_the_dearer_rate(workload, tmp_path):
    data = json.loads(Path("budget.json").read_text(encoding="utf-8"))
    data["live"]["usd"] = 0.00002
    data["prices"]["external"] = {"input_usd_per_mtok": 1, "output_usd_per_mtok": 2, "as_of": "2026-11-30", "source": "a synthetic price"}
    Path("budget.json").write_text(json.dumps(data), encoding="utf-8")
    plan = Plan(tmp_path)
    # 15 tokens a call at 2 USD per million: 0.00003 USD after the first call, above the ceiling.
    assert run(workload, "--command", command_for(plan)) == cli.EXIT_BUDGET
    assert last_record()["reason"] == "cost_ceiling"
    assert len(plan.requests()) == 1


@pytest.mark.parametrize("options", [
    (),
    ("--command", "x", "--url", "http://127.0.0.1:1/"),
    ("--url", "ftp://example.invalid/"),
    ("--python", "no_such_module_here:Assistant"),
    ("--python", "fake_assistant"),
    ("--command", "'unbalanced"),
    ("--command", "x", "--timeout", "0"),
    ("--command", "x", "--fixture", "concise"),
    ("--command", "x", "--configuration", "no-such-configuration"),
])
def test_invalid_options_are_refused_before_anything_is_recorded(workload, options):
    allow_external()
    assert run(workload, *options) == cli.EXIT_INVALID_INPUT
    assert ledger.read_records() == []


def test_the_external_options_are_refused_for_another_adapter(workload):
    assert cli.main(["run", "--workload-dir", str(workload), "--set", "dev", "--adapter", "scripted", "--fixture", "concise", "--url", "http://127.0.0.1:1/"]) == cli.EXIT_INVALID_INPUT


def test_the_held_out_set_is_refused_before_the_assistant_is_built(workload, tmp_path):
    allow_external()
    plan = Plan(tmp_path)
    assert cli.main(["run", "--workload-dir", str(workload), "--set", "public_check", "--adapter", "external", "--command", command_for(plan)]) == cli.EXIT_HELD_OUT_REFUSED
    assert plan.requests() == []


def test_the_contract_examples_and_the_kits_reply_check_agree():
    """`check_reply` follows `response.schema.json`: the examples are accepted by both, each refused case by both."""
    response = schema("response.schema.json")
    for text in (CONTRACT / "examples" / "responses.jsonl").read_text(encoding="utf-8").splitlines():
        reply = json.loads(text)
        assert not list(response.iter_errors(reply))
        external.check_reply(reply, reply.get("case_id", "D01"), reply.get("repeat", 0))
    for text in (CONTRACT / "examples" / "refused-responses.jsonl").read_text(encoding="utf-8").splitlines():
        case = json.loads(text)
        assert list(response.iter_errors(case["document"])), case["case"]
        with pytest.raises(external.CallFailed):
            external.check_reply(case["document"], "D01", 0)


def test_the_harness_closes_an_adapter_whatever_ended_the_run(workload):
    allow_external()

    class Closing:
        name, settings, is_live, budget_names = "external", {"adapter": "external"}, True, ("external",)
        closed = False

        def bind(self, terms):
            pass

        def answer(self, case, repeat):
            raise RuntimeError("an adapter bug")

        def close(self):
            Closing.closed = True

    with pytest.raises(RuntimeError):
        harness.run(workload, "dev", Closing())
    assert Closing.closed



def test_under_a_calls_only_cap_a_reply_without_token_counts_is_recorded_and_every_pair_is_answered(workload, tmp_path):
    allow_external(max_calls=3)
    plan = Plan(tmp_path, D01="no_usage", D02="no_usage", D03="no_usage")
    assert run(workload, "--command", command_for(plan)) == 0
    record = last_record()
    assert record["status"] == "completed"
    lines = by_case(export(tmp_path, record["run_id"]))
    assert [line["observation_status"] for line in lines.values()] == ["produced", "produced", "produced"]
    assert {line["usage"]["assistant"]["tokens"] for line in lines.values()} == {None}
    assert {(line["metadata"]["input_tokens"], line["metadata"]["output_tokens"]) for line in lines.values()} == {(None, None)}


def test_under_a_calls_only_cap_a_run_without_token_counts_stops_exactly_at_max_calls(workload, tmp_path):
    allow_external(max_calls=4)
    plan = Plan(tmp_path, D01="no_usage", D02="no_usage", D03="no_usage")
    assert run(workload, "--command", command_for(plan), "--repeats", "2") == cli.EXIT_BUDGET
    record = last_record()
    assert (record["status"], record["reason"]) == ("failed", "call_ceiling")
    lines = export(tmp_path, record["run_id"])
    assert [line["observation_status"] for line in lines] == ["produced"] * 4 + ["missing"] * 2
    assert {line["metadata"]["reason"] for line in lines[4:]} == {"call_ceiling"}
    assert len(plan.requests()) == 4


def test_under_a_calls_only_cap_a_failed_call_is_counted_and_the_run_goes_on(workload, tmp_path):
    allow_external(max_calls=2)
    plan = Plan(tmp_path, D01="garbage")
    assert run(workload, "--command", command_for(plan)) == cli.EXIT_BUDGET
    record = last_record()
    assert (record["status"], record["reason"]) == ("failed", "call_ceiling")
    lines = by_case(export(tmp_path, record["run_id"]))
    assert [line["observation_status"] for line in lines.values()] == ["failed", "produced", "missing"]
    assert lines["D01"]["metadata"]["reason"] == external.MALFORMED_REPLY
    assert (lines["D01"]["metadata"]["input_tokens"], lines["D01"]["metadata"]["output_tokens"], lines["D01"]["usage"]["assistant"]["tokens"]) == (None, None, None)


def test_under_a_seconds_only_cap_a_run_without_token_counts_stops_at_the_duration(workload, tmp_path):
    allow_external(max_seconds=3)
    plan = Plan(tmp_path, D01="slow", D02="slow", D03="slow")
    assert run(workload, "--command", command_for(plan), "--repeats", "20") == cli.EXIT_BUDGET
    record = last_record()
    assert (record["status"], record["reason"]) == ("failed", "duration_ceiling")
    lines = export(tmp_path, record["run_id"])
    produced = [line for line in lines if line["observation_status"] == "produced"]
    missing = [line for line in lines if line["observation_status"] == "missing"]
    # Each call takes 0.3 seconds and reports no tokens: several pairs are answered past the first unknown-token call, and the rest are missing at the duration.
    assert len(produced) >= 2 and {line["usage"]["assistant"]["tokens"] for line in produced} == {None}
    assert missing and {line["metadata"]["reason"] for line in missing} == {"duration_ceiling"}
    assert "token_ceiling" not in {line["metadata"].get("reason") for line in lines}


def test_under_a_token_cap_a_reply_without_token_counts_stops_the_run_at_the_next_pair(workload, tmp_path):
    allow_external(max_tokens=1000)
    plan = Plan(tmp_path, D01="no_usage")
    assert run(workload, "--command", command_for(plan)) == cli.EXIT_BUDGET
    record = last_record()
    assert (record["status"], record["reason"]) == ("failed", "token_ceiling")
    lines = by_case(export(tmp_path, record["run_id"]))
    assert [line["observation_status"] for line in lines.values()] == ["produced", "missing", "missing"]
    assert len(plan.requests()) == 1


def test_the_budget_says_whether_a_token_bound_applies_to_an_entry():
    data = json.loads(Path("budget.json").read_text(encoding="utf-8"))
    data["unpriced"] = {"a": {"reason": "r", "max_calls": 2}, "b": {"reason": "r", "max_seconds": 3}, "c": {"reason": "r", "max_tokens": 5}, "d": {"reason": "r", "max_calls": 2, "max_tokens": 5}}
    limits = budget.parse(json.dumps(data).encode(), "budget.json")
    assert [limits.terms(name).token_cap for name in ("a", "b", "c", "d")] == [False, False, True, True]
    assert limits.terms(next(iter(limits.prices))).token_cap is True
