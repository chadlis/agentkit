# agent-evaluation-review/1

Owner: chadlis/agentkit. The decision is the owner's round 6 ([chadlis/hypotrail#75 comment 7237036855](https://github.com/chadlis/hypotrail/issues/75#issuecomment-7237036855), D-265), applied to this kit in chadlis/agentkit#26. The separate receipt follows MLkit's (D-271).

`review.json` is the receipt of the evaluator job's proxy Decision, published beside `aggregate.json` (`kit-aggregate/1`, whose `decision` stays null). It holds the Decision's id, the Assessment it cites, the Candidate, the rule `held-out-share-at-least@1`, the aggregate and threshold the rule read, the option and the Decision's `source`. Aggregates and ids only.

## Files

| Schema | Describes |
|---|---|
| `review.schema.json` | `review.json` |

## Rules a schema cannot say

- The job's Study, which holds the Decision itself, is deleted when the reading ends. This receipt is the lasting record of the proxy verdict. The owner confirms or not in their own words after reading the aggregate report; Hypotrail's `review import` at the pin reads ranking receipts only.
- `option` is `accepted` when `value` is at least `at_least`, and `not_accepted` otherwise, a null `value` included.
- A leak search over every published file finds no held-out question, answer, Reference text or entity id.

## Examples

`examples/review.json` (placeholder ids, zero commits and digests). `examples/refused.jsonl`: one refused case per line.

## Tests

`tests/test_contracts.py` checks the examples. `tests/e2e/test_evaluate.py` validates the receipt the job publishes.
