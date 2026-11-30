"""A fake team assistant for the external adapter's offline tests, in the three forms of `agent-call/1` (`contracts/agent-call-1/`).

- `command`: `python tests/fake_assistant.py PLAN`, one request line in, one reply line out, until stdin closes.
- `http`: `reply` is served by the tests' local server on 127.0.0.1.
- `python`: `fake_assistant:FakeAssistant`, which reads its plan from `AGENTKIT_FAKE_PLAN`.

Its trace holds three tools that are not SQL (`plan`, `resolve_identifier`, `search`), as `tool-trace/1` entries.

The plan is a JSON file: `log`, a file every request is appended to, and `behaviours`, by case_id (default `produce`). No model, no network."""

import json
import os
import sys
import time

AGENT_CALL = "agent-call/1"
SLEEP_SECONDS = 30


def load_plan(path: str) -> dict:
    with open(path, encoding="utf-8") as file:
        return json.load(file)


def behaviour(plan: dict, request: dict) -> str:
    return plan.get("behaviours", {}).get(request.get("case_id"), "produce")


def log(plan: dict, request) -> None:
    with open(plan["log"], "a", encoding="utf-8") as file:
        file.write(json.dumps(request, ensure_ascii=False) + "\n")


def trace(kind: str, request: dict):
    """The assistant's tool calls in `tool-trace/1` (`contracts/tool-trace-1/`): a plan, an identifier resolved and a search that fails, none of them SQL. `big` makes the search's result long; `old_trace` and `bad_entry` are traces the contract refuses."""
    case_id = request["case_id"]
    if kind == "old_trace":
        return [{"kind": "tool_call", "tool": "search", "arguments": {"case_id": case_id}}]
    if kind == "bad_entry":
        return [{"step": 0, "tool": "plan", "arguments": {}, "status": "done", "duration_ms": 1}]
    search = {"error": {"code": "NO_INDEX", "message": "the search index is not built"}}
    if kind == "big":
        search = {"hits": [{"id": index, "text": f"« hit {index} » with a \"quote\""} for index in range(200)]}
    return [
        {"step": 1, "tool": "plan", "arguments": {"question": request["question"]}, "result": {"plan": f"confidential-plan-for-{case_id}", "steps": ["resolve", "search"]}, "status": "ok", "duration_ms": 0.25},
        {"step": 2, "tool": "resolve_identifier", "arguments": {"text": case_id}, "result": {"id": f"confidential-id-{case_id}"}, "status": "ok", "duration_ms": 1.5},
        {"step": 3, "tool": "search", "arguments": {"query": case_id}, "result": search, "status": "ok" if kind == "big" else "error", "duration_ms": None},
    ]


def reply(plan: dict, request: dict) -> dict | None:
    """The reply of `behaviour`, or None for a call that returns nothing; `sleep` waits past every test timeout first."""
    kind = behaviour(plan, request)
    usage = {"calls": 1, "input_tokens": 10, "output_tokens": 5, "cost": 0.001}
    if kind == "sleep":
        time.sleep(SLEEP_SECONDS)
    if kind == "slow":
        time.sleep(0.3)
    if kind == "empty":
        return None
    if kind == "fail":
        return {"schema_version": AGENT_CALL, "observation_status": "failed", "failure_reason": "fake_failure", "usage": usage}
    answer = {
        "schema_version": AGENT_CALL,
        "case_id": request["case_id"],
        "repeat": request["repeat"],
        "observation_status": "produced",
        "raw_answer": f"The fake assistant read {len(request['question'])} characters for {request['case_id']}.",
        "trace": trace(kind, request),
        "usage": usage,
        "settings": {"model": "fake-model", "temperature": 0},
    }
    if kind in ("no_usage", "slow"):
        del answer["usage"]
    if kind == "wrong_pair":
        answer["case_id"] = "NOT-" + request["case_id"]
    return answer


class FakeAssistant:
    name = "fake-assistant"

    def __init__(self):
        self.plan = load_plan(os.environ["AGENTKIT_FAKE_PLAN"])

    def answer(self, case, repeat):
        from agentkit.adapters.scripted import Answer

        request = {"case_id": case.case_id, "repeat": repeat, "question": case.question, "history": list(case.history),
                   "configuration": case.configuration, "system_text": case.system_text, "settings": case.settings}
        log(self.plan, request)
        if behaviour(self.plan, request) == "raise":
            raise RuntimeError("the fake assistant broke")
        if behaviour(self.plan, request) == "garbage":
            return "not an Answer"
        if behaviour(self.plan, request) == "unwritable":
            return Answer(fields={"observation_status": "produced", "raw_answer": "A", "trace": [{"kind": "tool_call", "arguments": {1, 2}}]})
        fields = reply(self.plan, request)
        return None if fields is None else Answer(fields=fields)


def main(plan_path: str) -> int:
    plan = load_plan(plan_path)
    for line in sys.stdin:
        request = json.loads(line)
        log(plan, request)
        kind = behaviour(plan, request)
        if kind == "exit":
            return 0
        if kind == "garbage":
            sys.stdout.write("this is not JSON\n")
        elif kind == "nan":
            sys.stdout.write('{"observation_status": "produced", "raw_answer": "A", "settings": {"temperature": NaN}}\n')
        elif kind == "two_lines":
            sys.stdout.write(json.dumps(reply(plan, request)) + "\n" + json.dumps(reply(plan, request)) + "\n")
        else:
            fields = reply(plan, request)
            sys.stdout.write("\n" if fields is None else json.dumps(fields) + "\n")
        sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
