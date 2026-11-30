# agent-call/1

Owner: chadlis/agentkit. No copy elsewhere. The decision is the owner's, 2026-11-30: « agentkit évalue un assistant externe par un adaptateur générique ; l'assistant ne reçoit jamais de Reference. »

What the kit's `external` adapter sends a team's assistant for one (Case, Repeat), and what the assistant answers. The three forms of the adapter carry the same objects (`docs/design.md`, section 5, "The external adapter"):

- `command`: one request per line on the process's stdin, one reply per line on its stdout, UTF-8 JSON with no newline inside;
- `http`: the request as the body of one POST (`content-type: application/json`), the reply as the body of a 2xx answer;
- `python`: `answer(case, repeat)`, whose `case` holds the request's `case_id`, `question`, `history`, `configuration`, `system_text` and `settings`, and which returns an `agentkit.adapters.scripted.Answer` whose `fields` is the reply, or `None`.

## Files

| Schema | Describes |
|---|---|
| `request.schema.json` | One request: `schema_version`, `case_id`, `repeat`, `question`, `history` (`{role, text}` turns, `[]` when the Case has none), `configuration` and `system_text` when a Configuration is declared, and `settings`, the run's settings as the export declares them |
| `response.schema.json` | One reply: `observation_status` (`produced` or `failed`), `raw_answer` (produced) or `failure_reason` (failed), and optionally `trace` (a list of `tool-trace/1` entries, `contracts/tool-trace-1/`, held here as `$defs.tool_trace_entry`), `usage` `{calls, input_tokens, output_tokens, cost}` (null when unknown; `cost` in USD, optional) and `settings`, flat; `schema_version`, `case_id` and `repeat` may be echoed |

JSON Schema 2020-12. The kit checks a reply with the standard library (`agentkit.adapters.external.check_reply`), by the same rules; `tests/test_external_adapter.py` holds both to the examples.

## Rules a schema cannot say

- A request never holds the Reference of the Case it asks: it is built from the Case's id, question and history only, and `cases.py` never opens a References file. A follow-up Case's `history` is the frozen history the Workload declares, built from earlier Cases' reference texts, which D-154 allows (clarified 2026-11-26; `AGENTS.md`). Since 2026-11-30 (PR 6 of the owner's specification) it holds the Case's turns in order, their `role` and `text` only, and is `[]` for a Case without one; before, it was always `[]`. The kit writes the request's keys in the order the assistant is to read them: `configuration` and `system_text`, `history`, `question`, then `settings`, which declare `history_source` `scripted` (`docs/design.md`, section 2.5).
- `trace` holds one `tool-trace/1` entry per tool call, any tool: `step`, `tool`, `arguments`, `status` (`ok` or `error`), `duration_ms` and `result`, or only the result's `result_sha256` and `result_bytes`. A reply whose trace holds anything else, a Hypotrail step with a `kind` included, is `malformed_reply`. The kit then records each entry under the run's trace options (`--trace-entry-bytes`, `--trace-results hash`), and the export writes it as Hypotrail's `tool_call` and `tool_result` steps (`contracts/tool-trace-1/README.md`). Until 2026-11-30 (PR 5 of the owner's specification) a trace was checked loosely, each step an object with a `kind`.
- An echoed `case_id` or `repeat` must name the pair asked: a reply for another pair is refused. In the `command` form, output that answers no request (a second line, a log line) fails the next call and ends the process.
- The reply is strict JSON: `NaN` and `Infinity` are refused. A count is a JSON integer written without a fraction: the kit refuses `1.0`, which JSON Schema's `integer` accepts.
- A reply that is not this contract, an empty reply, a timeout, an error status or a process that ended is the kit's `failed` line, with its reason in `metadata.reason` and `metadata.failed_by` `agentkit`. A `failed` reply keeps the assistant's `failure_reason` as `metadata.reason`, with `failed_by` `assistant`.
- Unknown token counts are `null`, never 0. Under a token bound (a price, an unpriced `max_tokens`), the kit's budget counts them as spending what is left, and the run stops at the next pair; under caps of calls or seconds only, the run goes on (`docs/design.md`, section 5). An assistant whose call cost no token reports 0.

## Examples

`examples/requests.jsonl` and `examples/responses.jsonl`: accepted documents. `examples/refused-requests.jsonl` and `examples/refused-responses.jsonl`: one refused case per line.

## Tests

`tests/test_contracts.py` and `tests/test_external_adapter.py`.
