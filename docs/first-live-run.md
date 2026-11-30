# The first live run

The owner set the live ceiling on 2026-11-29: « 7 20 dollars mnt et après » (a live spending ceiling of 20 USD, a first real run now and later ones). This page is the procedure of that first run: one bounded run of the tool-using agent (`live-tools`, `docs/design.md`, section 5) on the 30 `dev` Cases of `chinook_prose`, then Hypotrail's `import agent` and `assess`. It is never run on `public_check`, never in CI and never in a test.

## What bounds it

`budget.json` holds the ceiling of one invocation: 200 calls, 30,000,000 tokens and 20 USD, and one priced model, `claude-haiku-5-5`. The kit checks all three before every attempt of every model turn, and the run stops at the first one reached (exit 8). The ceiling is per invocation: the kit does not add up what several invocations spent. "Later runs" each get their own 20 USD, so whoever starts one checks what the earlier ones cost (below) first.

The Episode limits bound each Case: at most 6 model turns, 4,000 output tokens, 1,024 output tokens per turn and 60 seconds.

## The prices

Read on 2026-11-29 from <https://platform.claude.com/docs/en/about-claude/pricing>, in USD per million tokens:

| Claude Haiku 5.5 | Input | 5-minute cache write | 1-hour cache write | Cache read | Output |
|---|---|---|---|---|---|
| Prompts up to 100,000 tokens | 0.10 | 0.125 | 0.20 | 0.01 | 0.50 |
| Prompts over 100,000 tokens | 0.50 | 0.625 | 1.00 | 0.05 | 2.50 |

The kit counts a call at one price per model. `budget.json` holds the dearer card (prompts over 100,000 tokens), so that the ceiling never counts a long prompt below its price. The kit sends no cache marker, so no cache write is expected. If one happens, the kit counts any cache token at 1.25 times the input price, which is the 5-minute write price (`budget.py` refuses a recorded cache price above that).

## The cost estimate

The figures come from the request the run sends. The system text is 1,006 bytes (the Workload's `external` text and the kit's paragraph on the tools), the two tool declarations are 515 bytes, and the schema `describe_schema` returns is 7,002 bytes. Before each call the kit counts the request at one token per byte, which bounds its real token count.

- **The bound.** With parallel tool use off, a live turn makes at most one tool call. In the worst case an Episode uses all 6 turns and every tool result fills its 64 KiB cap: turn k resends about 1.6 KB and (k - 1) results of about 66 KB, about 1.0 MB of text over the Episode, which is at most about 1,000,000 input tokens, plus 4,000 output tokens. Thirty such Episodes are about 30,000,000 input and 120,000 output tokens. The token ceiling stops the run there, and what it can spend is bounded by the ceiling itself: at the counted price, 30,000,000 tokens cost 29.88 × 0.50 + 0.12 × 2.50 = **about 15.24 USD**, or about 18.98 USD if every input token were a cache token (counted at 0.625), both under the 20 USD ceiling; the billed cost cannot be higher. The ceiling bounds the spend, not the number of Episodes: before each call the kit reserves the request's length in bytes as JSON, where a tool result, a string inside the request, counts up to twice its size with its escapes, so a run of worst-case Episodes can reach the ceiling (exit 8) before its last Cases, which are then `missing`.
- **The expected cost.** A typical Episode takes 3 or 4 turns: the schema once, one or two small query results, then the answer. That sends about 35 KB, roughly 10,000 input tokens, and returns up to about 1,000 output tokens, thinking included. For 30 Episodes, about 300,000 input and 30,000 output tokens: 0.3 × 0.10 + 0.03 × 0.50 = **about 0.05 USD billed** (prompts under 100,000 tokens), and 0.3 × 0.50 + 0.03 × 2.50 = **about 0.23 USD as the kit counts it**.

This is an estimate. The ledger records what was spent: each exported line's `metadata.charged_usd` is what its attempts charged the ceiling, and `usage` holds the tokens and cost of its replies.

## The run

From the repository root, with Hypotrail checked out at `hypotrail.pin` (as in the README's Install):

```
git clone https://github.com/chadlis/hypotrail && git -C hypotrail checkout "$(cat hypotrail.pin)"
uv sync --locked
uv pip install ./hypotrail
uv run --locked --no-sync agentkit status
```

`status` must show no open stop and dev runs left. Then the one live command:

```
AGENTKIT_ANTHROPIC_API_KEY="$HYPOTRAIL_ANTHROPIC_API_KEY" uv run --locked --no-sync agentkit run --live --workload-dir hypotrail/examples/chinook_prose --set dev --adapter live-tools --model claude-haiku-5-5 --database hypotrail/examples/chinook/data/Chinook_Sqlite.sqlite
```

The key goes to that one command only, as a prefix assignment. It is not exported, not written to a file and not passed to any other command. The kit reads it from `AGENTKIT_ANTHROPIC_API_KEY`.

What the exit code means:

| Exit | Meaning |
|---|---|
| 0 | The run completed |
| 1 | A provider error, or a reply that is not the API's (`malformed_reply`), stopped it |
| 2 | Refused before any call: no key, a database not in the manifest |
| 3 | The run completed and fired a stop rule: `failed-share@1` (more than 20 % of the answered lines failed) or `budget-reached@1` (it spent the last of the `dev_runs`) |
| 5 | An open stop refused the run |
| 8 | Refused by the budget (a model with no price, for instance), or stopped at the ceiling |

The command prints the run id, `r-NNNN`.

## Export, import, assess

```
uv run --locked --no-sync agentkit export --run r-NNNN --out first-live
uv run --locked --no-sync python -m hypotrail init --workload chinook_prose --study first-live-study --examples-dir hypotrail/examples --json
uv run --locked --no-sync python -m hypotrail import agent --study first-live-study --source first-live/answers.jsonl --population first-live/population.json --request-id first-live-run --examples-dir hypotrail/examples
uv run --locked --no-sync python -m hypotrail assess --study first-live-study --observations OBSERVATION_SET --scorer text_facts_v1 --references REFERENCES_ID --examples-dir hypotrail/examples --json
```

`REFERENCES_ID` is the `references_id` that `init` prints. `OBSERVATION_SET` is the id printed after "Observation set" by `import agent`. The kit never reads the References; only Hypotrail does. Before the run's first call, Hypotrail also checks the follow-up Cases' histories against them, in its own process (`docs/design.md`, section 2.5): the run needs Hypotrail installed for the kit's Python or named in `AGENTKIT_HYPOTRAIL_PYTHON`, or it exits 2 with `HISTORY_CHECK_UNAVAILABLE`. `ledger/`, `first-live/` and the Study are not committed.

## The stop rule

Stop at the first systematic error, and never rerun for a better score.

A systematic error is one that would recur on a rerun. For example:
- the same `metadata.reason` on several lines (`output_cap`, `token_limit`, `turn_limit`, `refusal`, `empty_answer`);
- a client error from the provider or a malformed reply (exit 1; the line's `metadata` names it);
- a stop file (exit 3);
- the ceiling reached (exit 8);
- a tool result that errs in the same way on several Cases.

When one appears, stop: record what was seen, with the run id and the reasons, and decide on a change before any new run. A new run is for a change that fixes a cause, recorded with its reason. It is never the same run again in the hope of a better score. A transient error (one timeout that a retry absorbed) is not systematic.

A known limit, not an error: 6 of the 30 dev Cases (D25 to D30) are follow-ups with a scripted history. Since 2026-11-30 (`docs/design.md`, section 2.5) `live-tools` sends that history before their question, and its lines declare `history_source` `scripted`; such a run measures "a turn after an ideal history, not a conversation", as the Workload declares. A run before that date sent the question alone, so its D25 to D30 scores measure a question without its context: a low score there is expected, not a systematic error of the run.

One known risk: this model thinks by default (adaptive thinking), and the kit sends no `thinking` or `effort` parameter. Its thinking tokens count inside the 1,024 output tokens of a turn and the 4,000 of an Episode, so cut turns (`output_cap`, `token_limit`) are the first systematic error to look for.
