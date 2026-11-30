"""The kit's named decision rules, each applied by a `PROXY` decision that names it.

`keep-higher-dev-score@1` chooses between two dev Configurations. `held-out-share-at-least@1` gives the evaluator job's verdict on one held-out reading, as a proxy Decision in the job's Hypotrail Study (chadlis/agentkit#26): its aggregate and threshold are the committed `acceptance.json`, fixed before the first reading. The local mode applies the same rule, read from `acceptance.json` of its working directory."""

import hashlib
import json
import math
import re
from dataclasses import dataclass
from pathlib import Path

from agentkit.budget import BudgetError

KEEP_HIGHER_DEV_SCORE = "keep-higher-dev-score@1"
HELD_OUT_SHARE_AT_LEAST = "held-out-share-at-least@1"
ACCEPTANCE_FILE = "acceptance.json"
ACCEPTANCE_KEYS = ("reason", "rule", "aggregate", "at_least")
ACCEPTED, NOT_ACCEPTED = "accepted", "not_accepted"
AGGREGATE_NAME = re.compile(r"criterion\.[a-z0-9_]+\.[a-z0-9_]+")


def keep_higher_dev_score(control: float, candidate: float) -> str:
    """The option id of `keep_after_comparison` that keep-higher-dev-score@1 chooses from the two dev scores; a tie keeps the Control."""
    return "keep_candidate" if candidate > control else "keep_control"


def held_out_share_at_least(value: float | None, at_least: float) -> str:
    """The verdict of held-out-share-at-least@1: `accepted` when the held-out share is at least the threshold; an unscored share (`None`) is `not_accepted`."""
    return ACCEPTED if value is not None and value >= at_least else NOT_ACCEPTED


@dataclass(frozen=True)
class Acceptance:
    """The committed acceptance rule. `at_least` is `None` until the owner fixes it; no reservation is admitted under it until then."""

    rule: str
    aggregate: str
    at_least: float | None

    @property
    def fixed(self) -> bool:
        return self.at_least is not None

    @property
    def digest(self) -> str:
        """The sha256 of the rule, its aggregate and its threshold as canonical JSON; the `reason` is not part of the rule."""
        canonical = json.dumps({"rule": self.rule, "aggregate": self.aggregate, "at_least": self.at_least}, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def parse_acceptance(content: bytes, path: Path | str) -> Acceptance:
    """Validate acceptance bytes read from a committed Git object; a malformed file is invalid input (exit 2)."""
    try:
        data = json.loads(content.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise BudgetError(f"{path}: {error}") from error
    if not isinstance(data, dict) or set(data) != set(ACCEPTANCE_KEYS) or not isinstance(data["reason"], str):
        raise BudgetError(f"{path}: the acceptance rule is an object of {', '.join(ACCEPTANCE_KEYS)}")
    if data["rule"] != HELD_OUT_SHARE_AT_LEAST or not isinstance(data["aggregate"], str) or AGGREGATE_NAME.fullmatch(data["aggregate"]) is None:
        raise BudgetError(f"{path}: the rule is {HELD_OUT_SHARE_AT_LEAST} over a named Criterion aggregate")
    at_least = data["at_least"]
    if at_least is not None and (isinstance(at_least, bool) or not isinstance(at_least, (int, float)) or not math.isfinite(at_least) or not 0 <= at_least <= 1):
        raise BudgetError(f"{path}: at_least is a share from 0 to 1, or null until the owner fixes it")
    return Acceptance(data["rule"], data["aggregate"], at_least)


def proxy_source(repository: str, permit, job_run: str) -> str:
    """The `source` of the job's proxy Decision: the reservation on main that authorised the reading, the Configuration it reserved and the acceptance rule in force."""
    return (
        f"kit:{repository}@{permit.reservation_commit}:reservations.jsonl#{job_run};"
        f"configuration_digest={permit.configuration_digest};acceptance={permit.acceptance.rule}:{permit.acceptance.digest}"
    )


def local_proxy_source(repository: str, kit_commit: str, reading_id: str, hypotrail_python_sha256: str, configuration_digest: str, acceptance: Acceptance) -> str:
    """The `source` of a local reading's proxy Decision: the line of `reservations.local.jsonl` that admitted it, the kit's commit, the SHA-256 of the Python that ran Hypotrail, the Configuration it reserved and the acceptance rule in force."""
    return f"{reading_id};kit={repository}@{kit_commit};hypotrail_python={hypotrail_python_sha256};configuration_digest={configuration_digest};acceptance={acceptance.rule}:{acceptance.digest}"
