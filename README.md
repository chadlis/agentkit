# agentkit

A reference kit for evaluating a free-text agent outside Hypotrail. It runs an assistant over the Cases of a Workload, counts every run, refuses the held-out set outside a separate evaluator job, and exports one line per (Case, Repeat) in the format of Hypotrail's `import agent`. Hypotrail then scores, compares and records the decision.

It runs on a public twin only: the Chinook prose Workload (`chinook_prose`) of chadlis/hypotrail. Its patterns are meant to be copied by teams that evaluate their own assistant.

## Status

Under construction. `agentkit run` runs the `scripted` adapter on the dev set, counted in the run ledger before its first call; `agentkit export` writes the files `import agent` reads from a closed ledger run; `agentkit status` prints the runs per set and per status. The held-out set (`public_check`) is refused outside the evaluator entry point: exit 9 and a ledger record `refused`, a guard in code and not a wall (`docs/design.md`, section 3). Every run is checked against `budget.json` before it spends: a run that would exceed a limit exits 8 with a ledger record `refused`. The `live` adapter (Anthropic, opt-in) sends the Workload's `external` system text, then a follow-up Case's frozen history, then the question, needs `--live`, `--model`, a key in `AGENTKIT_ANTHROPIC_API_KEY` and, in `budget.json`, a price for its model or an `unpriced` entry that caps its calls, tokens or seconds (a run with neither exits 8 with a ledger record `refused`), retries transient provider errors with backoff and `retry-after`, records a reply it cannot use as a `failed` line with its reason, and stops at its ceiling, counted over every attempt; the versioned budget allows 20 USD, 200 calls and 30,000,000 tokens per invocation and prices one model, with no `unpriced` entry; `docs/first-live-run.md` is the procedure of the first live run. The `external` adapter asks a team's own assistant, outside the kit's process, through the contract `agent-call/1`: a long-lived process started once per run (`--command`, one JSON line per call on stdin and stdout), a URL that gets one POST per call (`--url`, with `--timeout`), or an importable class (`--python module:Class`). It never sends the Reference of the Case it asks (before a run that sends a history, Hypotrail checks it in its own process); a follow-up Case's history, built by the Workload from earlier Cases' reference texts, is sent before the question, as the live adapters send it, and every line declares its `history_source` ([`docs/design.md`](docs/design.md#25-what-the-adapters-send-the-system-text-the-frozen-history-the-question), section 2.5). A timeout, an unreadable reply, an error status or a call that returns nothing is a `failed` line with its reason; every call counts against the unpriced entry `external` of `budget.json`, which the versioned budget does not hold, so a team adds it before its first run. A cap of calls or seconds alone is enough: tokens the assistant does not report then stop nothing, whereas under `max_tokens` or a price they stop the run at the next pair. The tool-using agent, `scripted-tools` (an authored script of model turns, no model) or `live-tools` (opt-in, as `live`), answers with read-only SQL tools on `--database`, the Workload's SQLite file checked against its data manifest, and records every tool call and result in each line's `trace`. A trace holds one generic entry per tool call, for any tool (`tool-trace/1`: tool, arguments, result, status, duration and step), the SQL calls of the tool-using adapters as a special case and an external assistant's tools as it reports them; an entry over `--trace-entry-bytes` (default 262,144) is cut and flagged `truncated`, and `--trace-results hash` keeps only each result's SHA-256 and size (not for `inspect-tools`, whose Inspect log keeps every result). The export writes each entry as Hypotrail's `tool_call` and `tool_result` steps. `agentkit decide` appends a decision to `decisions/log.jsonl`, `PROXY` with its rule, `HUMAN` with a file of the person's words or `RELAYED` with verbatim owner words and their message URL. `agentkit cite` prints the citation a Hypotrail Decision holds as its `source`. A stop rule of `stops.json` that fires on a dev run exits 3 and writes `stops/STOP-<run>.json`; every later run exits 5 until a `HUMAN` decision cites it. `agentkit status` also lists the open stops and the decisions with their marks. Add `--json` for `kit-status/1`. `agentkit conduct` runs scripted Configurations on the dev set under the budget and the stops, has Hypotrail compare each with the Control, writes one `PROXY` decision per Comparison, and parks on a stop or a limit with a note; while it runs, its marker file refuses `decide --mark human` and `decide --mark relayed` (a guard, not a wall).

The read-only evaluator checks a reservation merged on `main` (`agentkit verify-reservation`) before it retrieves the held-out Workload. It records its verdict as a Hypotrail Decision with `--author proxy` under the committed acceptance rule (`acceptance.json`), never as `HUMAN`; the owner confirms in their own words after reading the aggregate report. The rule's threshold is the owner's to fix, and no reservation is admitted until it is. The owner set one reading per Candidate and three in total ([D-220](https://github.com/chadlis/hypotrail/issues/75#issuecomment-7223332432)). A reservation is tied to one dispatch and stays spent after a failure. Only the owner can return a total slot by merging a pull request ([D-234](https://github.com/chadlis/hypotrail/issues/75#issuecomment-7225276774)). See the reservation procedure in [`docs/design.md`](docs/design.md#5-the-budget).

For a team's confidential held-out set that cannot go through GitHub Actions, `agentkit evaluate --local` reads a held-out folder given by path outside the repository. It is a guard in code, not a wall, and says so. It appends its reservation to `reservations.local.jsonl` in a folder the team chooses before it reads a Case: one reading per Candidate, the total of `budget.json`, the reservation spent even after a failure, and each line chained by the SHA-256 of the previous one, so that a deleted or edited line before the last closes the gate (exit 2). It publishes `aggregate.json`, `review.json` and `reading.jsonl` only; the pairs stay in a temporary directory of the team's working folder, deleted at the end. Its verdict is a proxy Decision under `acceptance.json`, so with the threshold still `null` it admits no reading (exit 8), and its process is marked `evaluator`. It does not protect against a person who edits the reservations file by hand (rewriting the chain, deleting its last lines or the whole file), edits `budget.json` or `acceptance.json`, or reads the folder directly. Unlike the job, it follows `AGENTKIT_HYPOTRAIL_PYTHON`, for a team on Python 3.12: the reservation records that interpreter's path and the SHA-256 of its file, and the first reservation pins it (exit 8 for another), but nothing checks the Hypotrail installed for it. It refuses the twin's held-out set, which stays the GitHub mode's ([`docs/design.md`](docs/design.md#3-the-wall)).

Evidence is ordered `HUMAN > RELAYED > PROXY`. A relay carries a source URL and the copying agent's name, without authentication. The ordinary tests run offline. A second step of `ci.yml` verifies committed quotes against the reviewed public source.

## Layout

- `src/agentkit/`: the package. `cli.py` is the `agentkit` command.
  - `cases.py`: reads a Workload's Cases by Partition, a follow-up Case's frozen history included, never its References; refuses a history turn that names its own Case; the held-out Partition only under the evaluator entry point.
  - `adapters/`: the assistant adapters, `scripted` in `scripted.py` (replays authored fixture answers, no model) and `live` in `live.py` (calls an Anthropic model, opt-in, bounded by the live ceiling; tested with a fake client only); `agent.py`, the tool-using `scripted-tools` and `live-tools`, with `sql_tool.py`, its read-only SQL tools enforced by SQLite. `inspect_agent.py`, the optional `inspect-tools`: the same tools in Inspect's own agent loop with a scripted mock model, needing the `inspect` extra. `external.py`, the `external` adapter: a team's assistant as a command, a URL or a Python class, through `agent-call/1`.
  - `trace.py`: the generic trace entry, `tool-trace/1`: its check, its size limit and flagged truncation, the hash mode, and its mapping to Hypotrail's steps for the export.
  - `budget.py`: reads `budget.json` of the working directory and checks dev runs, both held-out limits, the live ceiling and the price or `unpriced` caps of a live model or adapter before a run spends; its `Allowance` counts a budgeted adapter's calls, tokens and seconds over every attempt.
  - `history_check.py`: before a run whose Cases hold a history, has the pinned Hypotrail check them against the References in its own process (under `AGENTKIT_HYPOTRAIL_PYTHON` when set), and refuses a turn that holds its own Case's Reference; the kit never opens the References.
  - `harness.py`: runs an adapter over (Case, Repeat) pairs, with a ledger record `running` before the first call, closed after the last.
  - `ledger.py`: the run ledger, `ledger/runs.jsonl` of the working directory, one record per run, and the answers each run recorded under `ledger/answers/`. A run that crashes stays `running`; the next run marks it `failed`.
  - `rules.py`: the named decision rules, `keep-higher-dev-score@1` first, and `held-out-share-at-least@1`, the evaluator job's acceptance rule.
  - `export.py`: writes `answers.jsonl` and `population.json` for `import agent`, from a `completed` ledger run, or one the harness stopped with a reason (such as the live ceiling, a provider error or a malformed reply; its unreached pairs are `missing`, with the reason).
  - `decisions.py`: the decision log, with its `HUMAN`, `RELAYED` and `PROXY` marks, and its citation. A process marked `conductor` or `evaluator` (`AGENTKIT_PROCESS`, inherited by its children) cannot write `HUMAN` or `RELAYED`.
  - `stops.py`: the rules of `stops.json` and the stop files under `stops/`, open until a `HUMAN` decision cites them.
  - `conductor.py`: the automatic loop on the dev set, under budget: it runs Hypotrail `import agent`, `assess` and `compare` as a subprocess, in a temporary Study it deletes, keeps only the Comparison's delta, writes `PROXY` decisions under `keep-higher-dev-score@1`, and leaves a note in `ledger/conductor/`.
  - `markers.py`: the conductor's marker file, `ledger/conductor/<conduct_id>.json`, on which `decide --mark human` and `decide --mark relayed` refuse while its process lives.
  - `evaluator.py`: the entry point of the evaluator job; it checks that it runs in a job of `evaluator.yml`. The local entry point checks nothing of the environment and marks the process `evaluator`.
  - `evaluator_job.py`: the held-out reading, with the harness, export, Hypotrail Study and proxy Decision inside the job and an aggregate report and its review receipt outside it.
  - `evaluator_local.py`: the local mode, `agentkit evaluate --local`: the same reading of a held-out folder outside the repository, its pairs in the team's working folder, three files outside it.
  - `local_reservations.py`: the local mode's append-only, hash-chained `reservations.local.jsonl`.
  - `reservations.py`: the evaluator's budget check against committed reservation history.
  - `readings.py`: the evaluator's `reading.jsonl`, the outcome metadata of a reading, with nothing of its pairs.
- `tests/`: offline tests; no network, no model call (`test_offline.py` reruns the suite with every socket blocked but those to its own servers on 127.0.0.1, where the external adapter's http tests serve their fake assistant), except `test_relayed_sources.py`, which checks the relayed quotes online only under `AGENTKIT_VERIFY_RELAYED_SOURCES=1`. `tests/e2e/test_dev_end_to_end.py` runs the export through Hypotrail's `init`, `import agent`, `assess`, `compare` and a proxy `decide` whose `--source` is the `agentkit cite` line of the kit's own `PROXY` decision, and imports a three-repeat export and one with `failed` and `missing` lines. `tests/e2e/test_tool_agent_end_to_end.py` imports and assesses a `scripted-tools` export with its traces. `tests/test_external_adapter.py` runs the `external` adapter against `tests/fake_assistant.py`, a fake assistant in the three forms, and `tests/e2e/test_external_end_to_end.py` imports and assesses its export with the pinned Hypotrail, with generic traces, one cut and one hashed, too. `tests/test_traces.py` tests the generic traces. `tests/test_follow_up_history.py` and `tests/test_live_input.py` test the follow-up Cases' history and what each adapter sends, and `tests/e2e/test_follow_up_end_to_end.py` has the pinned Hypotrail import and assess a `live` export of the twin's follow-up Cases, and refuse before any call, through Hypotrail's check, a turn that holds its own Case's reference text without naming it. `tests/test_sql_tool.py` also compares the copied SQL policy with Hypotrail's SQL tool at the checkout. `tests/e2e/test_conduct.py` runs `agentkit conduct` against the pinned Hypotrail, and `tests/e2e/test_evaluate.py` runs `agentkit evaluate` there with the variables of an evaluator job imitated. `tests/test_local_evaluator.py` tests the local mode on synthetic held-out folders with a fake Hypotrail, and `tests/e2e/test_evaluate_local.py` against the pinned Hypotrail.
- `.github/workflows/`: `ci.yml` (pytest on Python 3.12 and 3.13, then the online check of the relayed quotes), `e2e.yml` (the whole suite on Python 3.12 and 3.13 against Hypotrail checked out at `hypotrail.pin`, or at `hypotrail_ref` when dispatched) and `evaluator.yml` (the evaluator job: manual dispatch only, in the protected environment `held-out`, no secret).
- `fixtures/tool-agent-chinook-prose-dev.jsonl`: the authored script of `scripted-tools` for 15 dev Cases of the twin.
- `budget.json`: the kit's limits, model prices and, optionally, the caps of models or adapters without a price, raised only by a pull request that says why.
- `reservations.jsonl`: the append-only metadata of evaluator reservations and owner-only returns.
- `acceptance.json`: the evaluator job's acceptance rule; its threshold is the owner's to fix before the first reservation.
- `stops.json`: the stop rules and their thresholds.
- `decisions/log.jsonl`: the kit's decision log (`kit-decision/1`), appended by `agentkit decide`. `ledger/` and `stops/` are not committed.
- `hypotrail.pin`: the chadlis/hypotrail commit the kit is tested against.
- `contracts/`: the file formats shared with Hypotrail and mlkit (JSON Schemas and examples), the copied ones pinned in `contracts.lock.json`; their changes in `docs/contracts/CHANGELOG.md`.
- `docs/first-live-run.md`: the bounded first live run of the tool-using agent on the dev set: the command, the cost estimate, the stop rule.
- `docs/design.md`: the bricks, the contract with Hypotrail (with what the adapters send: the system text, a follow-up Case's frozen history, the question), the wall, the decision log, the budget, the stops, and the two modes.

## How it feeds Hypotrail

```
agentkit run --workload-dir hypotrail/examples/chinook_prose --set dev --adapter scripted --fixture concise
  -> Run r-0001 completed (in ledger/runs.jsonl)
agentkit export --run r-0001 --out OUT
  -> OUT/answers.jsonl, OUT/population.json
agentkit status
  -> dev: 1 run (1 completed, 0 failed, 0 refused, 0 running), the open stops and the decisions
agentkit decide --mark proxy --rule NAME@VERSION --question TEXT --option TEXT --run r-0001
agentkit decide --mark human --words-file FILE --question TEXT --option TEXT --stop STOP-r-0002
agentkit conduct --workload-dir hypotrail/examples/chinook_prose --set dev --configurations concise,verbose
  -> r-0001, r-0002, one PROXY decision, and ledger/conductor/c-0001-note.md
agentkit evaluate --workload-dir hypotrail/examples/chinook_prose --candidate concise --out published --reservations-checkout budget-checkout
  -> published/aggregate.json, published/aggregate.md, published/review.json and published/reading.jsonl, in a job of evaluator.yml only
agentkit evaluate --local --workload-dir /team/held-out/acme --candidate concise --out published --work-dir /team/held-out-work --reservations-dir /team/reservations
  -> published/aggregate.json, published/review.json and published/reading.jsonl; one line appended to /team/reservations/reservations.local.jsonl
agentkit run --workload-dir hypotrail/examples/chinook_prose --set dev --adapter scripted-tools --script fixtures/tool-agent-chinook-prose-dev.jsonl --database hypotrail/examples/chinook/data/Chinook_Sqlite.sqlite
  -> Run r-0003 completed, each line with its trace of tool calls
agentkit run --workload-dir hypotrail/examples/chinook_prose --set dev --adapter external --command "python my_assistant.py" --configuration external
  -> Run r-0004 completed, the team's assistant asked once per (Case, Repeat), under budget.json's unpriced entry external
agentkit cite K-0001
  -> kit:chadlis/agentkit@<commit>:decisions/log.jsonl#K-0001;mark=PROXY;level=none, once the line is committed
hypotrail import agent --study STUDY --source answers.jsonl --population population.json --request-id ID
hypotrail assess / compare / report
```

`--repeats N` runs every Case N times (`repeat` 0 to N-1), one line per (Case, Repeat); a failed pair and a pair the run did not reach keep their lines, `failed` and `missing` (`docs/design.md`, section 2.4). `agentkit export` given the options of `run` instead of `--run` makes a new run and exports it. Exporting any other run (a crashed or refused one) is refused (exit 2).

The scripted run's `settings` are the map each line of its fixture declares; a fixture whose lines declare different maps is refused (exit 2).

The format is the one of `import agent` at the Hypotrail commit in `hypotrail.pin`, written down in `contracts/agent-answers-1/`.

## Install

Needs [uv](https://docs.astral.sh/uv/) and Python 3.12 or 3.13. `ci.yml` and `e2e.yml` run the whole suite under each.

```
uv sync --locked
uv run --locked pytest
```

The `inspect-tools` adapter needs the optional extra, `uv sync --locked --extra inspect` (Inspect, at the version Hypotrail pins), on 3.12 as on 3.13; without it its tests are skipped. The tests that need the twin are skipped without a Hypotrail checkout. To run them, as `e2e.yml` does:

```
git clone https://github.com/chadlis/hypotrail && git -C hypotrail checkout "$(cat hypotrail.pin)"
uv sync --locked --python 3.13 --extra inspect
uv pip install ./hypotrail
HYPOTRAIL_CHECKOUT=hypotrail AGENTKIT_REQUIRE_TWIN=1 AGENTKIT_REQUIRE_INSPECT=1 uv run --locked --no-sync pytest
```

The pinned Hypotrail needs Python 3.13. With the kit on 3.12 (`uv sync --locked --python 3.12 --extra inspect`), give Hypotrail a Python 3.13 of its own and name it in `AGENTKIT_HYPOTRAIL_PYTHON`, which the conductor runs every Hypotrail command with. `agentkit evaluate` refuses the variable (exit 2) and needs Python 3.13, as `evaluator.yml` runs it; `agentkit evaluate --local` follows it and pins the interpreter in its reservations; on 3.12 its tests against the real Hypotrail skip (`docs/design.md`, section 2.3):

```
uv venv --python 3.13 ../hypotrail-python && uv pip install --python ../hypotrail-python ./hypotrail
AGENTKIT_HYPOTRAIL_PYTHON="$PWD/../hypotrail-python/bin/python" HYPOTRAIL_CHECKOUT=hypotrail AGENTKIT_REQUIRE_TWIN=1 AGENTKIT_REQUIRE_INSPECT=1 uv run --locked --no-sync pytest
```

## License

Not chosen yet.
