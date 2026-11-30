# tool-trace/1

Owner: chadlis/agentkit. No copy elsewhere. The decision is the owner's, 2026-11-30: « La trace accepte n'importe quel outil ; on peut ne garder que des empreintes des résultats. »

One entry per tool call, for any tool: what an external assistant reports in the `trace` of an `agent-call/1` reply, and what the kit records for each tool call of its own tool-using adapters (`docs/design.md`, section 5, "Generic traces").

## Files

| Schema | Describes |
|---|---|
| `entry.schema.json` | One entry: `step` (the number, from 1, of the agent's step that made the call; calls of one step share it), `tool` (1 to 256 characters), `arguments` (an object), `status` (`ok` or `error`), `duration_ms` (a non-negative number, `null` when unknown) and `result` (any JSON value); or, in place of `result`, `result_sha256` and `result_bytes`; and `truncated` when the kit cut the entry |

JSON Schema 2020-12. `agent-call-1/response.schema.json` holds the same schema as `$defs.tool_trace_entry`, and a test keeps the two equal. The kit checks an entry with the standard library (`agentkit.trace.check_entry`), by the same rules and two more: the entry is strict JSON (no `NaN` or `Infinity`, no lone surrogate), and a count (`step`, a size) is a JSON integer written without a fraction, so the kit refuses `1.0`, which JSON Schema's `integer` accepts.

## Rules a schema cannot say

- Digests and sizes are taken of a value's canonical JSON: keys sorted, separators `,` and `:` with no space, UTF-8 with no ASCII escape (`json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))`). `result_bytes` is the length of those bytes, `result_sha256` their SHA-256 in lowercase hex. A result of the kit's own SQL loop that strict JSON cannot write (SQLite's `inf`) is written `Infinity` there.
- The size limit of an entry (`--trace-entry-bytes`, default 262,144, at least 1,024) is measured on the entry's canonical JSON. Over it, the kit replaces `result`, then `arguments` if the entry is still over, by the longest prefix of the value's canonical JSON text with which the entry fits, lists the fields cut in `truncated`, and names the full value with `<field>_sha256` and `<field>_bytes`. A cut field is therefore a string; an uncut `arguments` is an object.
- In hash mode (`--trace-results hash`; `inspect-tools` refuses it, its Inspect log holding every result) the kit keeps `result_sha256` and `result_bytes` and drops `result`; a result already cut keeps the digest and size of the full result. An assistant may itself send the digest in place of a result.
- `status` is `error` when the call failed, the tool's own error result included; its detail is in `result`.
- An export (`agent-answers/1`) writes each entry as two of Hypotrail's steps with the same `native_tool_call_id`: a `tool_call` (`function` the tool, `arguments`, with `arguments_sha256` and `arguments_bytes` when cut) and a `tool_result` (`app_tool_call_id`, `result`, `null` when only its digest is kept, `tool_error`, then `step`, `tool`, `status`, `duration_ms`, the result's digest and size, and `truncated`). An external assistant's entry gets the id `trace-<n>`, its position in the trace, `app_tool_call_id` `null` and `tool_error` `{"type": "unknown"}` when its status is `error`. The SQL calls of `scripted-tools`, `live-tools` and `inspect-tools` keep their own ids and `tool_error`.

## Examples

`examples/entries.jsonl`: accepted entries (a plan, an identifier resolved, a failed search, a SQL query in hash mode, a cut result, cut arguments and result, cut arguments in hash mode). `examples/refused-entries.jsonl`: one refused case per line.

## Tests

`tests/test_traces.py`.
