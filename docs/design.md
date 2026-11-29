# agentkit design

This is the contract of the kit. It says what each brick does and never does, what the kit hands to Hypotrail, who may read what, how decisions are marked, what bounds the spending, where the kit stops, and how a person or the conductor drives it.

The kit is the producer side of an evaluation: it runs an assistant and exports what it answered. Hypotrail is the evaluator side: it holds the References, scores, compares and records the decision. From Hypotrail back into the kit, the conductor reads the aggregates of a dev Comparison (the two shares of `comparison.delta`), and nothing else does: no per-Case result, no Reference, no Study file, nothing of the held-out set. Anything more reaches the kit's agents only when a person chooses to tell them (K-0003, a `PROXY` decision under D-166).

The public twin is Hypotrail's Chinook prose Workload (`examples/chinook_prose/`): 30 `dev` Cases and 6 `public_check` Cases about the Chinook music-store database, answered in prose, with References and two authored fixture answer files (`answers-concise.jsonl`, `answers-verbose.jsonl`). The Chinook database is under the MIT licence; the Cases, References and fixtures are under CC0 1.0. The kit reads them from a Hypotrail checkout and copies none of them.

## 1. The bricks

| Brick | Does | Never does |
|---|---|---|
| **Cases** (`cases.py`) | Reads the Cases of one Partition of a Workload: `case_id`, `question`, `group`, `family` | Reads a References file; returns Cases of the held-out Partition outside the evaluator job |
| **Adapters** (`adapters/`) | Turn a Case into an answer. `scripted` replays the answer an authored fixture holds for the Case, with no model. `live` calls a model, opt-in and bounded | Receive a Reference or a score; call a model without the live flag, a key and a ceiling; run in CI |
| **Harness** (`harness.py`) | Runs an adapter over (Case, Repeat) pairs of one set. Appends a ledger record before the first call and closes it after the last; counts runs per set | Scores; writes a decision; runs the held-out set outside the evaluator job; spends beyond the budget |
| **Exporter** (`export.py`) | Writes `answers.jsonl` (one line per (Case, Repeat)) and `population.json` for `import agent`, from a closed harness run | Edits an answer; invents a value (an unknown measure is `null`); drops a failed or missing pair |
| **Decision log** (`decisions.py`) | Appends decisions about the kit's own protocol (which Configuration to keep trying, whether to resume after a stop), each marked `HUMAN`, `RELAYED` or `PROXY` | Lets a `PROXY` decision stand without its rule; lets the conductor write `HUMAN` or `RELAYED`; writes into a Hypotrail Study |
| **Conductor** (`conductor.py`) | In automatic mode, runs scripted Configurations on the dev set under the budget and the stops; has Hypotrail import, assess and compare each run with the Control, as a subprocess, and reads back only the aggregates of the dev Comparison (`comparison.delta`); records each choice as `PROXY` under `keep-higher-dev-score@1`; parks on a stop or a limit, with a note | Runs the held-out set; opens a Study file or a References file; runs `hypotrail decide`; makes a live call; resumes after a stop; raises its own budget; writes `HUMAN` |
| **Evaluator job** (`evaluator.py`, `evaluator_job.py`, `.github/workflows/evaluator.yml`) | The only place that runs the held-out set: it reads one frozen Configuration, runs the harness on it, exports, and runs Hypotrail's `init`, `import agent`, `assess --scorer text_facts_v1`, `decide --author proxy` and `report` in the job; it publishes an aggregate report and its review receipt only | Shows per-Case answers, questions or References to an agent session; runs from a local session; spends beyond its own ceiling; writes a person's words or `--author human` |
| **Status** (`agentkit status`) | Read-only: runs per set, budget left, open stops, decisions and their marks | Writes anything |

## 2. The contract with Hypotrail

Hypotrail commit: the `import agent` that accepts `usage`, `metadata` and `settings` is on chadlis/hypotrail's branch `claude/s1-263` (head `941ffd8` when this was written). The kit pins that commit until it reaches `main`, then pins a `main` commit. A change of the pin is its own pull request, with the end-to-end test run against the new commit.

### 2.1 `answers.jsonl`

One JSON object per line, one line per (Case, Repeat) of the run, a `failed` or `missing` pair included. Keys, as `import agent` reads them:

| Key | When | Value |
|---|---|---|
| `case_id` | always | A Case ID of the Partition |
| `repeat` | always | An integer, from 0 |
| `observation_status` | always | `produced`, `failed` or `missing` |
| `raw_answer` | `produced` | The text the assistant returned, whole |
| `outcome` | optional | `answered`, `needs_clarification` or `not_answerable`, when the assistant declares it |
| `origin` | optional | Where the line comes from: `authored_fixture` for the scripted adapter, `external_run` for the live one |
| `producer` | optional | `{model, generation_time, historical_protocol, tool_use}`, strings |
| `usage` | optional | An object of models (or sub-steps), each `{tokens, latency_seconds, cost_usd}`, each a non-negative number or `null` |
| `metadata` | optional | A JSON object: the conversation id and turn, tags, the route an answer took |
| `trace` | optional | The tool-using adapters only: the steps of the Episode, each an object with a `kind`, in the form of Hypotrail's projection of an Inspect log (section 5, "The tool-using agent") |
| `settings` | optional | A flat object of strings, numbers, booleans or `null`: Configuration, model, temperature, seed, data snapshot |

`final_answer` (an already-parsed object) is accepted by Hypotrail; the kit does not write it, because the twin is answered in prose.

Hypotrail records `settings` as declared only when every line holds the same map; otherwise it records them unknown. The exporter therefore writes the run's settings once per run, identical on every line, and keeps per-line facts in `metadata`.

### 2.2 `population.json`

`{"episodes": [{"case_id": "D01", "repeat": 0}, ...]}`: every pair of the run, all Cases of one Partition. Hypotrail requires exactly one line of `answers.jsonl` per pair listed.

### 2.3 The Hypotrail commands

```
hypotrail init --workload chinook_prose --study STUDY
hypotrail import agent --study STUDY --source answers.jsonl --population population.json --request-id ID
hypotrail assess --study STUDY --observations OBSERVATION_SET_ID --scorer text_facts_v1 --references REFERENCES_ID
hypotrail compare --study STUDY --control ASSESSMENT_ID --candidate ASSESSMENT_ID
hypotrail report --study STUDY --out report.html
```

What the Study records of the kit is what the file declares (`declared`) or cannot establish (`unknown`); nothing is `verified`. The kit never claims, in a line, that it worked independently.

### 2.4 Repeats, and the `failed` and `missing` lines

- `--repeats N` (default 1) runs every Case N times, `repeat` 0 to N-1; the pairs are listed Case by Case. Below 1 is invalid input (exit 2), refused before anything is recorded. `agentkit export --run` takes no `--repeats`: the run's pairs are the ones it recorded.
- A pair the adapter answers `failed` keeps its line, with the reason in `metadata.reason`. A `failed` answer without `metadata.reason` is refused: a fixture line is refused when the fixture is read (exit 2, nothing recorded), and any other adapter's answer closes its run `failed` without a reason, which is not exported (exit 2). A pair the run did not reach (a ceiling, a stop) is a `missing` line whose `metadata.reason` is the reason the run stopped. A pair the scripted fixture holds no answer for (any `repeat` but 0 of the twin's fixtures) is a `missing` line with `metadata.reason` `no_answer`, as Hypotrail counts an Episode its log does not hold. The scripted adapter never replays repeat 0's answer for another repeat: that would fake repeats and show a false zero variance. Repeated material will come from a separate authored fixture with three repeats, marked as authored (planned in Hypotrail's real-assistant thread) (drive, 2026-11-26). No pair of the population is dropped: `answers.jsonl` and `population.json` list the same pairs.
- In `usage`, a measure (`tokens`, `latency_seconds`, `cost_usd`) an entry does not give is exported `null`, never 0.

### 2.5 What the live adapters send: an open owner question

**Today.**
- `live` sends one user message, the Case's `question`, with no system text. Its settings hold only `model`.
- `live-tools` sends the Workload's `configurations.external.system_text` and a paragraph on its tools (Configuration `external+sql_tools`, with the text's SHA-256), then the `question`.
- Neither sends a follow-up Case's `history`, and `cases.py` does not read it.
- The scripted adapters replay what their files hold. Hypotrail's two `chinook_prose` fixtures declare `history_source` `scripted`. The kit's tool-agent script declares `none`.

**What Hypotrail's contracts say, at `hypotrail.pin`.**
- **The system text.** A Workload must declare its `configurations` (`src/hypotrail/agentic/workload.schema.json`). "The system text … belongs to the Configuration and is declared by the Workload" (`src/hypotrail/agentic/prompt.py`).
- **The history.**
  - A Case may hold a `history` of `user` and `assistant` turns, each with an optional `from_case` (`src/hypotrail/agentic/cases.py`).
  - `init` refuses a turn that shows the Case its own Reference. It also refuses a turn whose `from_case` is not an earlier Case of the same Partition with that exact `reference_text` (`study.check_histories`).
  - D-154, item 1, on chadlis/hypotrail#75: "A later turn may receive a scripted history built from earlier turns' Reference texts, as frozen Case input that the Protocol declares. Its own Reference is never shown."
  - In `chinook_prose`, 6 of the 30 dev Cases (D25 to D30) are follow-ups. Each has a user turn and an assistant turn taken from the reference text of D01 to D06. One of its declared limitations reads "A follow-up Case receives a scripted history built from an earlier Case's reference text: it measures a turn after an ideal history, not a conversation."
- **An Import.** How an imported Attempt's outputs were produced "stays `declared` or `unknown`" (GLOSSARY, Protocol). `import agent` records `settings` and `producer` as declared, and checks nothing of what the producer sent. Hypotrail's handbook suggests `settings` keys, "not enforced", among them `history_source` (`scripted` or `own`) and `configuration` (`docs/handbook/chapters/08-agent-answers.html`). Its fixtures declare `history_source` `scripted`. So the vocabulary exists, but nothing requires an external producer to send a history or a system text.

So the contract defines what a Case is: its history is frozen Case input that a later turn "may receive". It does not say what an external producer must send. Nothing is implemented here.

There is also a rule of this kit to settle first. Its `AGENTS.md` reads "Reference answers are never shown to an evaluated agent". Hypotrail's `AGENTS.md` keeps the same sentence but adds a dated clarification (2026-11-26, D-154), under which its first clause reads "the Reference of the Case being answered is never shown to the evaluated agent". The kit's rule has no such clarification. Sending a history shows the agent the reference texts of earlier Cases, so under the kit's rule as written that is not allowed. Only the owner changes that rule.

**Options.**
1. **Leave it as is, and declare it.**
   - The live lines declare `history_source` `none` and `live` declares no Configuration.
   - The follow-up Cases are then measured without their context: 6 of the 30 dev Cases, so a low score on D25 to D30 reads as missing context, not as the agent's error.
2. **Send the system text in `live` too.**
   - It sends the Workload's `external` text and declares the Configuration `external`, as `live-tools` does with its own.
   - Then both adapters answer under a Configuration the Workload declares.
3. **Send the scripted history.**
   - For a follow-up Case, the history's turns are sent in order before the `question`, and the lines declare `history_source` `scripted`.
   - This is what the Workload's limitation describes and what Hypotrail's fixtures declare.
   - It needs the kit's `AGENTS.md` rule to receive the clarification that Hypotrail's received.
   - The evaluator's held-out reading is scripted and would be unchanged.
4. **Send the agent's own history.**
   - Answer D01 first, then send its answer with D25.
   - Lines would declare `history_source` `own`, a value the handbook suggests.
   - This measures a conversation, but it couples Cases and depends on their order.
   - It is not what the `chinook_prose` limitation describes, which is a scripted history.

**Recommendation.** Options 2 and 3, each line declaring `configuration` and `history_source`, once the owner has given the kit's rule the clarification that Hypotrail's received under D-154. Until then the adapters stay as they are. The first live run is read with option 1's caveat: its D25 to D30 answers had no context.

**Questions for the owner.**
- (a) Does the kit's rule take Hypotrail's clarification of 2026-11-26, so that a follow-up Case may be sent earlier Cases' reference texts?
- (b) Should `live` send the Workload's system text?
- (c) Should the scripted history be sent to the live adapters, and should every live line adopt the handbook's suggested `history_source` and `configuration` keys?

## 3. The wall

| Who | dev Cases | dev References | held-out Cases | held-out References | Per-Case results, held-out | Aggregate report, held-out |
|---|---|---|---|---|---|---|
| Kit agents and the conductor | read | never | never | never | never | after the decision only, if a person shares it |
| Agent guide (the person's chat session) | read | never | never | never | never | read |
| The person | read | read in Hypotrail | read | read in Hypotrail | after the decision | read |
| Evaluator job | read | through Hypotrail only | read | through Hypotrail only | writes, inside the job | writes |

The held-out set is the `public_check` Partition of the twin.

**What holds, and what does not.**
- `agentkit.cases` and the harness refuse the held-out Partition unless they are called under the evaluator entry point (`agentkit.evaluator`), which checks that it runs in a GitHub Actions job of `.github/workflows/evaluator.yml` (`GITHUB_ACTIONS` and `GITHUB_WORKFLOW_REF`). A refused run is checked before its adapter is built: it exits 9, marks a stale `running` record `failed` as any run does, writes a ledger record `refused` with no pair, and calls no adapter; exporting it is refused (exit 2). This is a refusal in code, testable. It is a guard, not a wall: the entry point reads the environment of a CI job, which a local process can imitate.
- The evaluator job is the only caller of the entry point. It runs `agentkit verify-reservation` before it retrieves the held-out Workload and passes the same committed snapshot to `agentkit evaluate`. It reads one Configuration, a scripted fixture, on the held-out set. Its harness run, the run's answers, the export and Hypotrail's Study are in a temporary directory outside the kit's working directory, which it deletes when the reading ends, on an error or SIGTERM too; SIGKILL leaves it in `$TMPDIR`. The kit's ledger counts the reading in a record that lists no pair. `OUT` must be empty or new. The workflow publishes `aggregate.json` (`kit-aggregate/1`, its `decision` null), `review.json` (`agent-evaluation-review/1`, the receipt of the job's proxy Decision: its id, the Assessment id, the rule, the aggregate and threshold it read, the option and the source), `aggregate.md` made from those two alone, and a separate metadata line in `reading.jsonl` (section 5). No Comparison is made: a reading is of one Configuration. The job writes no line in the kit's decision log. Outside a job of the workflow, `agentkit evaluate` exits 9 with a ledger record `refused`; a reading it cannot name in its report (no job commit, run or actor, no git checkout of Hypotrail, a candidate that is not a fixture name, an `OUT` that holds files, a fixture it cannot replay) exits 2 and records nothing. After the local reading starts, any error, SIGINT or SIGTERM closes it `failed`, with the reason `hypotrail` (a failing Hypotrail command, exit 1), `interrupted` or `error` (exit 1), and retains the metadata line only. The reservation was already spent on `main` and remains spent even if the process dies before it writes the local record. What the job prints never names a held-out Case: Hypotrail's stdout and stderr are not echoed, only the command and its exit code; a fixture error is reported without its pair; any other error after the count by its type only, with no traceback.
- **The job's Decision** ([owner decision, round 6](https://github.com/chadlis/hypotrail/issues/75#issuecomment-7237036855), D-265, applied to this kit; chadlis/agentkit#26). After `assess`, the job applies `held-out-share-at-least@1` (`agentkit.rules`) to the aggregate named in the acceptance rule of its reservation (section 5) and records one Hypotrail Decision with `--author proxy`, citing the Assessment (D-190), with option `accepted` when the share is at least the threshold and `not_accepted` otherwise, an unscored share included. Its `source` is never empty: `kit:<repository>@<commit>:reservations.jsonl#<job run>;configuration_digest=<sha256>;acceptance=<rule>:<sha256>`, the `main` commit at which its reservation entered the history, the reserved Configuration and the digest of the acceptance rule. The job refuses a reply of Hypotrail that does not record that author, option, source and Assessment (exit 1, `hypotrail`). It never writes `--author human`, words or a `file_relayed` channel: the owner confirms or not, in their own words, after reading the aggregate report. `kit-aggregate/1` is unchanged, as in MLkit (D-271), and the receipt is `agent-evaluation-review/1` (`contracts/agent-evaluation-review-1/`). The job's Study, and the Decision record in it, are deleted with the temporary directory when the reading ends: `review.json` is the lasting record of the proxy verdict. Hypotrail's `review import` at the pin reads ranking receipts only, so the owner's confirmation of an Agentkit verdict is not yet a Record against that Decision in the panel; it is the owner's own record, in their words, citing the receipt. The source cites the reservation rather than an owner decision, because no owner message has set an acceptance rule for this kit (the round 5 rule is MLkit's): the reservation is the owner-merged act that authorised the reading, and the acceptance digest names the rule it was admitted under.
- The conductor's Hypotrail subprocess reads the full References file, the held-out References included, inside a temporary Study outside the kit's working directory, which the conductor deletes when its loop ends; only the dev Comparison's delta is kept, under `ledger/conductor/` (section 7). The conductor itself reads back only that delta. This is a boundary in code between two processes of the same user, not a wall.
- On the twin, the held-out Cases and References are public files of a Hypotrail checkout. The kit demonstrates the pattern; it protects nothing that is not already public.
- A real wall comes from the place: the held-out set stored where only the evaluator job's identity can read it, and a job identity the agents do not have. The workflow runs in a protected GitHub environment with a required reviewer; the storage and the identities are the deploying team's to provide.

## 4. The decision log

`decisions/log.jsonl`, one JSON object per decision, in the form `kit-decision/1` (`contracts/kit-decision-1/`; it adds `schema_version` to the fields below):

| Field | Value |
|---|---|
| `id`, `time` | A sequence id and a UTC timestamp |
| `question`, `option` | What was decided, and the option kept |
| `mark` | `HUMAN`, `RELAYED` or `PROXY` |
| `rule` | Required for `PROXY` (the rule applied by name and version) and `RELAYED` (`owner-relayed@1`) |
| `words` | The person's words from their file for `HUMAN`. The owner's exact words from the cited message for `RELAYED` |
| `relayed_by` | Required for `RELAYED`: the name of the copying agent |
| `source` | For `RELAYED`, the HTTPS URL of the message. Otherwise, an object of `run`, `stop` and `pull_request` (a pull request as `https://github.com/<owner>/<repo>/pull/<n>@<40-hex commit>`: its merge commit, or the head it was reviewed at, as K-0001 cites) |
| `by` | The process that wrote the line (`conductor`, `cli`, `evaluator`) |

- A `PROXY` line without a `rule`, or a `HUMAN` line without `words`, is refused.
- The conductor's and evaluator's processes refuse `HUMAN` and `RELAYED`. The writing process is named by `AGENTKIT_PROCESS`, which the conductor and the evaluator entry point set for themselves and their children; unset, it is `cli`. A `HUMAN` line is written only by `agentkit decide --mark human --words-file FILE` in an unmarked process. This is a refusal in code, testable. It is a guard against an accidental `HUMAN` write, not a wall: a child process can reset the variable, and any unmarked shell counts as `cli` (K-0002). While the conductor's loop runs, its marker file also refuses `decide --mark human` and `decide --mark relayed`, whatever `AGENTKIT_PROCESS` says (section 7). It is a guard too: not a wall, not authentication. A `HUMAN` or `PROXY` decision cites a run of the ledger (`--run`), a stop file (`--stop`) or a pull request (`--pull-request`); anything else is refused (exit 2). The ids are `K-0001`, `K-0002`, and so on.
- `HUMAN` means "a person's words were transcribed"; it does not authenticate anyone. The authenticated act is a pull request merged from a human account. The log says which.
- `agentkit cite ID` prints the line's citation (`kit-citation/1`), which a Hypotrail Decision may hold as its `source`. It is refused (exit 2) unless the line is, as it is now, in the log at the commit checked out. Its level is derived, never stored: `pr` for a `HUMAN` line that cites a pull request in that form (cited and form-checked offline, never verified with the forge: nothing checks that the pull request exists, was merged or holds that commit), `relayed` for any other `HUMAN` line or any `RELAYED` line, `none` for a `PROXY` line.
- [D-215](https://github.com/chadlis/hypotrail/issues/75#issuecomment-7223332432) ranks evidence as `HUMAN > RELAYED > PROXY`. `HUMAN` has the person's words from their file. `RELAYED` preserves the exact words from a cited owner message and identifies the copying agent. `PROXY` applies a rule.
- `agentkit decide --mark relayed --words TEXT --source HTTPS_URL --relayed-by NAME` records the relayed words with the fixed rule. Empty words or agent names, missing sources and invalid HTTPS URLs are refused. The offline writer checks the format without authenticating the speaker or checking the quote against the URL. The opt-in online CI check looks up only reviewed public decision-log comments and verifies the exact quote. It is skipped in the ordinary offline suite.
- `agentkit status --json` reports decision marks and levels as `kit-status/1`. Agentkit's gate field is null. The separate MLkit phase gate accepts `HUMAN` or `RELAYED`. Agentkit stops continue to require `HUMAN`.
- `keep-higher-dev-score@1` (`agentkit.rules`) answers `keep_after_comparison` from the two dev `text_facts_success` shares of a Comparison: it keeps the Candidate when its share is higher, and the Control otherwise, a tie included (drive, 2026-11-26).
- These marks belong to the kit. They never become Decisions in a Hypotrail Study, and a Hypotrail Decision never becomes a kit mark: the two are reviewed apart.

## 5. The budget

`budget.json`, versioned with the code:

- **dev runs**: the number of harness runs allowed on the dev set in the current cycle.
- **held-out readings**: one per frozen Candidate and three in total, fixed by the owner before the first reading ([D-220](https://github.com/chadlis/hypotrail/issues/75#issuecomment-7223332432)).
- **live ceiling**, per invocation: maximum model calls, tokens and spend.

Every limit is checked before spending: a run that would exceed it is refused and recorded, not started. A ceiling is raised only by a commit to `budget.json` with its reason, through a pull request.

The kit reads `budget.json` from its working directory, the one that holds `ledger/`. From the repository root this is the versioned file. Existing budget files without `held_out_total_readings` still support dev runs and the conductor. Protected reads require an explicit total. A missing or malformed file is invalid input (exit 2).

| Key | Value |
|---|---|
| `reason` | Why the limits are what they are: the commit that raises one says so here |
| `dev_runs` | An integer: dev runs allowed in the cycle. The cycle is the whole ledger of the working directory; a dev run counts unless it was `refused` |
| `held_out_readings` | One held-out reading per Candidate. Both its name and its Configuration identify a previously read Candidate |
| `held_out_total_readings` | Three spent held-out readings across all Candidates. A refused run spends nothing |
| `live` | `{calls, tokens, usd}`: the ceiling of one live invocation. A ceiling of 0 refuses every live run |
| `prices` | By model id, `{input_usd_per_mtok, output_usd_per_mtok, as_of, source}`: prices in USD per million tokens, each above 0 so that the spend ceiling binds, the date they were read and the public pricing page they were read from, as text |

A run that would exceed `dev_runs`, `held_out_readings` or `held_out_total_readings`, or a live run under a ceiling of 0, exits 8 with a ledger record `refused` that names the limit in its `reason`, and calls no adapter.

**Durable reservations.** [D-234](https://github.com/chadlis/hypotrail/issues/75#issuecomment-7225276774) makes the reservation itself the spend. Use the following order with the existing protected environment:

1. Dispatch the evaluator on `main` for the named Candidate. Keep the job waiting for its required environment approval.
2. Merge a pull request appending one line to `reservations.jsonl` on `main`. The line is an object with `kind` set to `reserve`, the `candidate` name, the `configuration_digest`, the dispatch's `job_commit` and `job_run` URL, and the pinned `hypotrail_commit`. The Configuration's author can compute the digest from the declared settings as UTF-8 JSON with sorted keys, compact separators and unescaped Unicode. The reservation requires no Candidate fixture, Case or Reference payload.
3. Approve the protected job after the reservation is on `main`. It checks out the current `main` history separately from its frozen dispatch commit. The preflight replays the committed log before retrieving the protected Workload. The evaluator checks the same reservation again before opening the Candidate fixture. Only attempt 1 of the exact named dispatch, Candidate and two commit pins can use it. The Configuration digest must match the actual fixture settings before the harness runs.

One append per `main` commit gives an unambiguous order even if two requests were prepared together. A non-append change, malformed log or unavailable return evidence closes the gate with exit 2. A conflicting request for the last place or a repeated Candidate name or digest is refused at its place in the history. Each request uses the budget committed on `main` when its reservation entered the history. Earlier admitted reservations stay valid. A later budget increase gives capacity to new eligible dispatches. The refused dispatch keeps its exit 8 even if capacity becomes available later. A missing or mismatched reservation, or a repeated dispatch attempt, also exits 8. The gate refuses before a protected checkout when the log cannot establish an available reservation. The job runs with `contents: read` and stays serialized. No later artifact or local ledger update is needed to keep a place spent after a crash. The count never depends on the runner's ledger: a job run starts with an empty one (chadlis/agentkit#25). The committed reservation history refuses a second reservation of a Candidate, by name or Configuration digest. The history, together with the Hypotrail checkout's Git history at the first admitted reservation's `hypotrail_commit`, refuses a Candidate made after that reservation. The job reads current `main` rather than its own frozen commit, because the reservation is merged after the dispatch.

**The acceptance rule.** `acceptance.json`, versioned with the code, names the rule of the job's proxy Decision (section 3): `{reason, rule, aggregate, at_least}`, the rule `held-out-share-at-least@1`, the aggregate `criterion.text_facts_success.confirmed_share_of_expected`, and the threshold, a share from 0 to 1. The threshold is the owner's: it is `null` until the owner fixes it by a pull request. Replay reads the file at the `main` commit where each reservation entered the history, as it reads the budget. A reservation made while that commit holds no file or a `null` threshold is refused at its place (`reading_reservation`, exit 8) and spends no place; the Candidate may be reserved again once the threshold is fixed. The first admitted reservation fixes the rule: a later reservation under a different rule, aggregate or threshold (the `reason` aside) is refused at its place (`acceptance_changed`, exit 8). A malformed file, or a commit Git cannot list, closes the gate (exit 2). The rule applies to the whole history, which was empty when it was introduced: no reservation predates it.

The Candidate fixture must be a regular Git blob at the job's Hypotrail pin and an unmodified, unlinked regular file in the checkout. It must have the same Git object at the first admitted reservation's Hypotrail pin. This freezes the set of Candidates before the first possible reading and preserves the `made_after_first_reading` refusal (exit 8). That refusal comes after replay has admitted the reservation, so the reservation keeps its place spent until an owner return (D-234). A "refused run" that spends nothing, in the budget table, is a run refused before any reservation was admitted. A second Candidate using a previously reserved Configuration digest also refuses. The evaluator compares earlier Candidates' Git object IDs before opening a fixture so it can refuse a byte-identical alias. For different Git objects it verifies the actual settings digest after the reserved fixture is available and before the harness runs.

To return one total slot, append an object with `kind` set to `return` and the original `job_run` in a PR personally merged by the repository owner. Attempt 1 must already be terminal when that PR is merged. The evaluator checks the actual merge commit, GitHub account ID of the merger, and original run completion using GitHub's public read API. A return by another merger, or one merged too early, frees no capacity and leaves the slot available for a later authenticated return. A valid return restores the total capacity while the original dispatch, Candidate name and Configuration digest remain spent. The run's separate `reading.jsonl` artifact describes its outcome and is useful for diagnosing failures. It is independent of the reservation history.

**The live adapter** (drive, 2026-11-26; questions of chadlis/agentkit#5):
- Anthropic only, through the Messages API, called with the Python standard library. The model id is given explicitly (`--model`); there is no default model.
- It needs `--live`, the key in `AGENTKIT_ANTHROPIC_API_KEY`, and a price for its model in `budget.json`. Without any of them the run is refused before any call, with exit 2, and nothing is recorded.
- Before each call it checks the ceiling: the calls made, the tokens counted and the spend so far, and it bounds the call's output tokens to what remains of the token and spend ceilings. When a limit is reached, the harness closes the run `failed` with the limit as its `reason` (`call_ceiling`, `token_ceiling` or `cost_ceiling`); `agentkit run` exits 8.
- Each attempt has a timeout: 120 seconds per socket operation, and 300 seconds for the whole attempt, its reply read to the end, enforced by running it in a worker thread.
- A transient failure is retried, at most 5 attempts per call: HTTP 408, 409, 429 and 5xx, an unreachable provider, a timeout, a broken connection. The wait is the provider's `retry-after-ms` or `retry-after` (seconds or an HTTP date) when it gives one, otherwise an exponential backoff of 0.5, 1, 2 then 4 seconds, less up to a quarter of jitter; a provider that asks for more than 60 seconds is not waited for. Any other 4xx (a client error: bad request, key, permission, model) and a TLS certificate failure are not retried. `x-should-retry` overrides the status either way, as the Anthropic SDKs read it. A key that a header cannot carry (white space, a character outside printable ASCII) is refused before any call, with exit 2.
- Every attempt is a call of the ceiling, checked before it is made. An attempt that got an HTTP status, or that cannot have reached the provider (a name that does not resolve, a refused connection, a TLS handshake that failed with a TLS error, its certificate included, before any byte of the request was written; a handshake that times out or whose connection is reset is charged as below), is charged no tokens. Any other attempt without a usable reply (a timeout, a broken connection, a TLS error while the request is written or the reply read, a reply that is not the API's and gives no usage, an error the client did not expect) is charged its whole bound, input and output, since the provider may have processed it. Tokens written to or read from a prompt cache are priced at 1.25 times the input price, the dearer cache rate; the kit sends no cache marker. When the ceiling refuses a retry, the pair is a `failed` line (`provider_error`, with `retry_refused_by`) and the run closes `failed` with the ceiling's reason; `agentkit run` exits 8.
- A call that still fails (retries spent, a client error, a wait too long, an error the client did not expect) gives a `failed` line with `metadata.reason` `provider_error`, the last error, and for an HTTP status its `http_status` and the provider's `provider_error_type` and `provider_error_message`; the harness closes the run `failed` with that reason; `agentkit run` exits 1. Its tokens and cost are unknown: `null`.
- A 200 reply that is not the API's (not JSON, no usage, content that is not a list of typed blocks, a text block without text, no stop reason) gives a `failed` line with `metadata.reason` `malformed_reply`, and closes the run `failed` with that reason; `agentkit run` exits 1. Its tokens are kept when the reply gives them, `null` otherwise. Blocks other than text (thinking, for instance) are not part of the answer.
- A reply the kit cannot use as an answer is a `failed` line and the run goes on: `output_cap` (stop reason `max_tokens`: the output bound cut it; the reason Hypotrail gives the same Episode), `refusal`, `unexpected_stop_reason` (any stop reason but `end_turn` and `stop_sequence`) and `empty_answer` (no text but white space). Its `metadata` holds the `stop_reason`, and its tokens and cost are counted. The stop rule `failed-share@1` applies to such a run (section 6).
- A line's `usage` holds the tokens, cost and latency of the attempt that replied. Its `metadata` holds `attempts`, `charged_tokens` and `charged_usd` (what all its attempts charged the ceiling, the bounds of attempts without a reply included) and `elapsed_seconds` (backoffs included). The sum of `charged_tokens` over the lines of a run is what the ceiling counted.
- A run interrupted mid-way (Ctrl-C, a kill) keeps its record `running` and the answers it recorded; the next run marks it `failed` without a reason, and it is never exported. What the pair it was on had spent is recorded nowhere: the ceiling is per invocation, and such a run is not resumed.
- Such a run, closed by the harness with a stated reason, is exported; a `failed` run without a reason (one that crashed) is not. Every pair the run did not send to the model is a `missing` line, whose `metadata` carries the reason: a pair never sent was not attempted. `failed` means the model was called and the call failed.

**The tool-using agent** (chadlis/agentkit, second slice of the live work):
- Two adapters share one loop. `scripted-tools` plays the model turns an authored script holds for a (Case, Repeat) (`--script FILE`), with no model; its tool calls run for real. `live-tools` asks an Anthropic model, under every rule of the live adapter above: `--live`, `--model`, the key, a price, the ceiling checked before each attempt of each model turn, the same retries and charges; each model turn is a call of the ceiling. The repository's script for the twin is `fixtures/tool-agent-chinook-prose-dev.jsonl` (15 dev Cases, authored from the database, not from the References); a pair the script holds no line for is `missing` (`no_answer`).
- The model may call two tools on the Workload's database, given by `--database FILE` and refused (exit 2, nothing recorded) unless its SHA-256 is a source of the Workload's `data-manifest.json`, whose `dataset_id` the run's settings name as `data_snapshot`. For `chinook_prose` the file is the checkout's `examples/chinook/data/Chinook_Sqlite.sqlite`. `describe_schema` returns the tables, columns, types and foreign keys; `query_readonly` runs one statement. The policy is Hypotrail's (`src/hypotrail/agentic/sql_tool.py`, AG-03 and AG-04), re-implemented with the standard library in `adapters/sql_tool.py`: SQLite itself enforces it, with a read-only `mode=ro` URI, no attached database, and an authorizer that allows SELECT, reads of the file's own tables and thirteen functions, and denies everything else; one statement per call; a query stops at 1 second or 100,000,000 VM instructions, and returns at most 200 rows and 64 KiB, marked `truncated`. The kit never filters the SQL text. A drift test (`tests/test_sql_tool.py`) compares the copy with Hypotrail's tool at the checkout the end-to-end tests use (the pinned commit in CI): the allow-list, the authorizer's decisions, the error codes, the caps, the attach limit, the size cut, the schema's queries, the tool descriptions, and the results of both `run_query` on the same file; it skips without a checkout, and fails under `AGENTKIT_REQUIRE_TWIN=1`. The differences are intentional: the kit's progress handler has no stop flag (Hypotrail's interrupts a statement whose awaiting Inspect task was cancelled; the kit runs a query in the loop's own thread, bounded by its 1 s cap); the kit opens the file with `check_same_thread=False`; `schema_description` returns a `SQL_ERROR` result for a file that cannot be read, where Hypotrail's raises; `run_query` returns a `SQL_ERROR` result when the file cannot be opened, where Hypotrail's opens it before its `try` and raises; and the kit mints each `tool_call_id` as `agentkit-<case_id>-<repeat>-<n>`, where Hypotrail mints `hypotrail-<uuid4>`.
- The system text is the Workload's `configurations.external.system_text` and a paragraph naming the two tools; the live run's settings name this Configuration `external+sql_tools` and hold the text's SHA-256 (`system_text_sha256`). Tools are offered with `tool_choice` `auto` and parallel tool use off. The question is the Case's `question`; a follow-up Case's `history` is not sent.
- The Episode limits are Hypotrail's `EpisodeLimits` defaults, recorded in the settings under the names of Hypotrail's `requested_limits` where the two overlap: `model_turns` 6, `time_seconds` 60, `output_token_budget` 4,000 (`token_budget_metering` `output`), `max_output_tokens` 1,024 per turn, `parallel_tool_calls` false. The time limit bounds the whole Episode, as Inspect's `time_limit` that Hypotrail sets: each attempt of a model call is given at most the Episode's time left, no attempt starts with less than 1 second left, no retry is waited for past it (a client error still stops the run), and it is checked before each model turn and each tool call. An Episode that reaches one is a `failed` line whose `metadata.reason` is Hypotrail's stop reason for the same limit (`{limit.type}_limit`): `turn_limit`, `token_limit` or `time_limit`, and the run goes on. A turn cut at a bound the token budget shrank below the 1,024 per-turn cap is `token_limit`, as Inspect's token limit would end it, not `output_cap`. Hypotrail's assessment scores `turn_limit` and `token_limit` false (the agent's own failure) and leaves `time_limit` unscored. An Episode whose model call the time limit cut keeps what its attempts charged; its tokens are `null` when an attempt was charged its bound.
- The kit keeps one limit Hypotrail does not: `tool_call_cap`, 8 tool calls per Episode. Hypotrail declares `tool_calls` not enforceable (Inspect has no such limit; one call per turn bounds it), so the kit names its cap and stop reason `tool_call_cap`, outside the `_limit` reasons: Hypotrail reads such an Episode as failed for a reason of its own, every Criterion unscored, never held against the agent. With parallel tool use off a live Episode cannot reach it (6 turns, one call each); a script that calls several tools in a turn can. The kit has no Episode cost limit (Hypotrail's `cost_limit`); the invocation's ceiling bounds the spend instead, and its reasons (`call_ceiling`, `token_ceiling`, `cost_ceiling`) are not limits of the agent.
- A final turn the live adapter could not use is a `failed` line too (`output_cap`, a turn cut at the full per-turn cap, which Hypotrail leaves unscored; `refusal`, `unexpected_stop_reason`, `empty_answer`), and so is a script that runs out of turns (`script_exhausted`).
- Each line's `trace` holds, in order, a `model_turn` step (`turn`, `stop_reason` as Inspect names it, `native_stop_reason` as the API gave it), then either a `tool_call` (`native_tool_call_id`, `function`, `arguments`) and its `tool_result` (`native_tool_call_id`, `app_tool_call_id`, the `result` the model was given, `tool_error`) for each call, or a `final_answer` (`text`). A turn cut or stopped while it calls tools records its `tool_call` steps, runs none, and fails the Episode with its reason. An unknown tool or invalid arguments give a result whose `error.code` is `UNKNOWN_TOOL` or `INVALID_ARGUMENTS`, with the `tool_error` `{"type": "parsing"}` Inspect gives the same call; a denied or failed statement, or a database that cannot be read, is a result whose `error.code` says why. Every line of these adapters declares `producer.tool_use` `agentkit's own loop, not Inspect: describe_schema,query_readonly`, which Hypotrail records as declared. `metadata` holds `turns`, `tool_calls` and `elapsed_seconds`, and, live, `attempts`, `charged_tokens` and `charged_usd` summed over the Episode's calls; `usage` sums the tokens, cost and latency of its model turns.
- A live call that fails in the middle of an Episode stops the run as the live adapter does; its `failed` line keeps the trace so far, and its tokens are `null` unless the failed call's are known. A reply whose `tool_use` block is malformed (no id, name or input object) stops the run with `malformed_reply`: its tokens are known and kept, and its `tool_call` steps are recorded, not run. A later turn the ceiling refuses gives a `failed` line whose reason is the ceiling's, with the trace so far; the run closes `failed` with that reason (exit 8). A first turn the ceiling refuses leaves the pair `missing`.
- **Why the kit's loop is not Inspect's.** Hypotrail's ADR 0001 gives Inspect the agent loop, its tool calls and its native log, for the agents Hypotrail runs itself. The kit is a producer outside Hypotrail: it hands Hypotrail a file through `import agent`, the path Hypotrail keeps for outputs produced elsewhere, and its rule for the live adapters is the standard library, with no import of Hypotrail or Inspect. So the loop is written in the kit. What that implies: the `trace` is written by this loop in the step vocabulary of Hypotrail's projection, never projected from an Inspect log, and `producer.tool_use` says so; Hypotrail records it as declared, nothing as verified. The limits are the kit's own implementation of the same values, not Inspect's enforcement: the kit bounds each turn's `max_tokens` by what is left of the token budget and stops before a turn that would get fewer than 16, where Inspect checks its limit against the usage it records, and the tool-call cap has no Inspect counterpart. A Comparison of this agent with Hypotrail's own Inspect-run agent compares two loops as well as two Configurations.

## 6. The stops

| Exit | Meaning |
|---|---|
| 0 | Done |
| 2 | Invalid input (a Case file, a fixture, a budget file, a stops file, a refused decision) |
| 3 | A stop rule fired on this run: a stop file is written |
| 5 | An open stop blocks new runs |
| 7 | Gate: a blocking question has no `HUMAN` answer |
| 8 | Budget: this run would exceed a limit |
| 9 | Held-out refused outside the evaluator job |

`stops.json`, versioned with the code and read from the working directory as `budget.json` is, holds the stop rules (K-0001, a `PROXY` decision under D-166). Both apply to dev runs only:

| Rule | Fires on |
|---|---|
| `budget-reached@1` | The dev run that spends the last of the `dev_runs` of `budget.json` |
| `failed-share@1` | A dev run whose `failed` lines are more than the share `above` (0.2) of its `produced` and `failed` lines. `missing` lines do not count: the scripted repeats beyond a fixture are `missing` by design (section 2.4) |

- A rule is checked on a run the harness completes. A run it stops keeps its exit: 8 at a live ceiling, 1 on a provider error. It fires no rule.
- A fired rule writes `stops/STOP-<run>.json` (`id`, `rule`, `rules`, `run`, `time`), the ledger record of the run names the stop, and `agentkit run` exits 3. `agentkit export` with the options of a run exports it, then exits 3.
- While a stop is open, every run exits 5 with a ledger record `refused` whose `reason` is `stop_open`, and calls no adapter. This is checked after the held-out refusal and before the budget.
- A missing or malformed `stops.json` is invalid input (exit 2).

A stop is resumed only by a `HUMAN` decision that cites it in `source.stop`; a `PROXY` decision that cites it resumes nothing. In automatic mode, a stop parks the conductor and leaves a note for the person.

## 7. Driving the kit

**Accompanied.** The person works in a chat session (the agent guide) with the kit's repository open. The guide reads `agentkit status` before proposing a run, says what it costs in budget, and runs only what the person asks. After a run it points to the ledger record and the exported files; it shows numbers where they are written and does not retype them. The person imports the export into a dev Study of Hypotrail and decides there, in their own words. The guide says who made each choice: the person, a `PROXY` rule, or the conductor.

**The guide's JSON contract (C6).** Commands on the guide surface with `--json` return one object with `ok` (boolean success), `code` (a machine-readable string, `OK` for success), `exit` (the integer process exit status), `message` (a human-readable string) and `details` (an object). A successful `status --json` has `kit-status/1` in `details`. On refusal the guide reads `code` for the command's repository because exit numbers can mean different things across kits. Agentkit currently prints human-readable status. Its `--json` status and `docs/guide-surface.json` are deliverables of the status ticket.

**Automatic.** The conductor runs alone on the dev set: it tries Configurations within the dev budget, records each rule-based choice as `PROXY`, and parks on any stop, gate or budget limit. It never touches the held-out set. The details follow, under "The conductor". When the person returns, the agent guide reads the ledger and the log and tells what happened: runs spent, `PROXY` decisions, parked stops, what waits for them. The guide does not iterate in this mode.

**The held-out pass**, in both modes, is the evaluator job, started by a person: a manual dispatch of `evaluator.yml` with the candidate's name, in the protected environment `held-out` (section 3).

### The conductor

`agentkit conduct --workload-dir DIR --set dev --configurations A,B` (K-0003, a `PROXY` decision under D-166):

- A Configuration is the name of a scripted fixture (`fixtures/answers-NAME.jsonl`). The conductor makes no live call: `--adapter live` is refused with exit 2, and nothing is recorded. A name list that is not distinct fixture names is refused with exit 2 too.
- It runs each Configuration once, in order, through the harness, so every run is counted, budgeted and checked against the stops as `agentkit run` is. It exports each completed run and has Hypotrail `init` (once), `import agent` and `assess --scorer text_facts_v1` it, in a dev Study in a temporary directory outside the kit's working directory, with the exports it imports. Hypotrail runs as a subprocess. `hypotrail init` copies the whole References file into the Study, the held-out References included, so the conductor deletes the directory when the loop ends, on an error, SIGINT or SIGTERM too. SIGKILL or a power loss leaves the temporary Study in `$TMPDIR`, outside the kit, and a stale marker. It keeps only each dev Comparison's delta, with the two Configurations and their runs, in `ledger/conductor/<conduct_id>-comparisons.jsonl`.
- The first Configuration is the Control. Each later one is compared with the Control (`hypotrail compare`), and `keep-higher-dev-score@1` applied to the two shares of `comparison.delta` gives one `PROXY` line, which cites the Candidate's run. The Configuration it keeps is the Control of the next Comparison. Of what Hypotrail prints, the conductor reads only the ids it passes on and that delta. It never opens a Study file or a References file, never runs `hypotrail decide`, and nothing of the held-out set is left in the kit's working directory.
- It parks on the first of: a stop its run fires (exit 3), an open stop (exit 5), a budget limit (exit 8), the held-out set (exit 9, checked before a fixture is read). A failing Hypotrail command ends the loop with exit 1. It never resumes a stop and never edits `budget.json`.
- When the loop ends, on an error, SIGINT or SIGTERM too, it writes `ledger/conductor/<conduct_id>-note.md` for the person: the runs spent, the `PROXY` decisions, and the stop or limit that parked it, or that it is done.

**The marker file** (chadlis/agentkit#22; drive, 2026-11-27, delegated and reversible):

1. It is built with the conductor.
2. It covers the whole `conduct` loop. The conductor writes `ledger/conductor/<conduct_id>.json` (its pid and start time) when the loop starts, and removes it when the loop ends, on an error, SIGINT or SIGTERM too; SIGKILL or a power loss leaves it, stale.
3. `agentkit decide` with `--mark human` or `--mark relayed` refuses (exit 2) while any marker names a live pid, whatever `AGENTKIT_PROCESS` says, so a child of the conductor that resets the variable is refused while the loop runs. The conductor resolves its marker directory once, as an absolute path, and names it in `AGENTKIT_CONDUCTOR_DIR` for its children, so that a child started in another directory looks there as well as in its own `ledger/conductor/`. A stale marker, whose pid is gone, is reported on stderr and ignored. A marker that cannot be read refuses both marks.
4. It is a guard against an accidental `HUMAN` write, not a wall, not authentication: a process can delete the file; a child that both resets `AGENTKIT_CONDUCTOR_DIR` and runs in another directory, or a process the conductor did not start, sees no marker outside its own working directory; a reused pid reads as live; and a person's process in the same working directory at the same time is refused as well.
