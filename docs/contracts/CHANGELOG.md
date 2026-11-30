# Contract changes

The contracts this repository owns, under `contracts/` (all but `agent-answers-1/`, which is chadlis/hypotrail's and copied here). One line per change: date, contract, version, what changed, the pull request. A copying repository moves its copy in its own contract-pin pull request (D-172 on chadlis/hypotrail#75, rule 5).

| Date | Contract | Version | Change | Pull request |
|---|---|---|---|---|
| 2026-11-26 | `kit-decision/1`, `kit-citation/1` | 1 | First written, from C4 of D-172 | chadlis/agentkit#11 |
| 2026-11-26 | `kit-aggregate/1` | 1 | First written, from C5 of D-172 | chadlis/agentkit#11 |
| 2026-11-26 | `kit-status/1` | 1 | First written, from C6 of D-172 | chadlis/agentkit#11 |
| 2026-11-27 | `kit-aggregate/1` | 1 | A dated note in the README: the refusal of a second reading and of a candidate made after the first is not yet enforced across job runs (chadlis/agentkit#25; the job's Decision is chadlis/agentkit#26; the kit log line for these choices is held for the owner); the schema is unchanged | chadlis/agentkit#24 |
| 2026-11-27 | `kit-decision/1` | 1 | Conformance tests enforce the existing timestamp format | chadlis/agentkit#29 |
| 2026-11-27 | `kit-aggregate/1` | 1 | Document the candidate field and the evaluator's publication boundary | chadlis/agentkit#29 |
| 2026-11-27 | `kit-status/1` | 1 | Document the status object inside the C6 JSON response envelope | chadlis/agentkit#29 |
| 2026-11-27 | `kit-aggregate/1` | 1 | Document the per-Candidate and total reading limits, durable reservations and owner-only returns | Replacement for chadlis/agentkit#27 (D-220 and D-234) |
| 2026-11-28 | `kit-citation/1`, `kit-status/1` | 1 | Accept `human_unverified` for `HUMAN` evidence and preserve existing accepted citations and status responses. [Owner decision, round 5](https://github.com/chadlis/hypotrail/issues/75#issuecomment-7235501369) | chadlis/agentkit#40 |
| 2026-11-29 | `kit-aggregate/1` | 1 | A dated note in the README: the job's Decision is a proxy Decision published in a separate `review.json` receipt, `decision` stays null; the schema is unchanged. [Owner decision, round 6](https://github.com/chadlis/hypotrail/issues/75#issuecomment-7237036855) | chadlis/agentkit#44 |
| 2026-11-29 | `agent-evaluation-review/1` | 1 | First written: the receipt of the evaluator job's proxy Decision. [Owner decision, round 6](https://github.com/chadlis/hypotrail/issues/75#issuecomment-7237036855) | chadlis/agentkit#44 |
| 2026-11-29 | `kit-aggregate/1` | 1 | A dated note in the README: the refusals of a second reading and of a Candidate made after the first hold across job runs through the committed reservation history; the schema is unchanged | chadlis/agentkit#45 |
| 2026-11-30 | `agent-evaluation-review/1` | 1 | Accept the `source` of a local reading (`agentkit evaluate --local`): `local:reservations.local.jsonl#<n>@<sha256>;kit=<repository>@<commit>;hypotrail_python=<sha256>;configuration_digest=<sha256>;acceptance=<rule>:<sha256>`; every receipt the schema accepted before is still accepted. New example `review-local.json` and four refused local sources. `kit-aggregate/1` is unchanged: a local reading fills `reading.job_run` with its reservation's name and `reading.actor` with `local`. Owner decision of 2026-11-30: « Un mode local de l'évaluateur existe pour les jeux réservés confidentiels. C'est une garde dans le code, pas un mur, et il le déclare. Le mode GitHub reste inchangé. » | chadlis/agentkit#54 |
| 2026-11-30 | `agent-call/1` | 1 | First written: the request and reply of the external adapter's three forms. Owner decision « agentkit évalue un assistant externe par un adaptateur générique ; l'assistant ne reçoit jamais de Reference. » | PR 2 of the owner's specification (this pull request) |
