"""The local evaluator's reservations: `reservations.local.jsonl`, append-only, in a folder the team chooses (`docs/design.md`, section 5).

One line per reading, written before the reading starts, so that a reading is spent even when it fails. Each line names its Candidate, its Configuration digest and the acceptance rule it was admitted under, and is chained by the SHA-256 of the line before it: a line deleted or edited before the last breaks the chain, and the gate closes (exit 2). The replay admits one reading per Candidate, by name and by Configuration digest, and no more than the total of `budget.json` of the working directory.

This is a guard in code, not a wall. The chain holds no secret: a person who edits the file by hand can rewrite every line and its hashes, delete the last lines or the whole file, or point the reading at another folder, and nothing here detects it. It protects against an accidental second reading and an accidental deletion of an earlier line, not against the person who owns the file."""

import hashlib
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path

from agentkit import budget, ledger, readings, rules
from agentkit.conductor import CONFIGURATION

RECORD = "reservations.local.jsonl"
KEYS = ("number", "kind", "candidate", "configuration_digest", "acceptance_digest", "kit_commit", "hypotrail_commit", "hypotrail_python", "hypotrail_python_sha256", "time", "previous")
TIME = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")


@dataclass(frozen=True)
class Reservation:
    number: int
    digest: str

    @property
    def reading_id(self) -> str:
        """The name of the reading in its outputs: the reservation line's number and SHA-256."""
        return f"local:{RECORD}#{self.number}@{self.digest}"


def line_digest(line: str) -> str:
    """The SHA-256 of a line as written, without its newline."""
    return hashlib.sha256(line.encode("utf-8")).hexdigest()


def _well_formed(event, number: int, previous: str | None) -> bool:
    return (
        isinstance(event, dict) and list(event) == list(KEYS)
        and event["number"] == number and type(event["number"]) is int
        and event["kind"] == "reserve" and event["previous"] == previous
        and all(isinstance(event[key], str) for key in KEYS if key not in ("number", "previous"))
        and CONFIGURATION.fullmatch(event["candidate"]) is not None
        and readings.DIGEST.fullmatch(event["configuration_digest"]) is not None
        and readings.DIGEST.fullmatch(event["acceptance_digest"]) is not None
        and readings.COMMIT.fullmatch(event["kit_commit"]) is not None
        and readings.COMMIT.fullmatch(event["hypotrail_commit"]) is not None
        and bool(event["hypotrail_python"]) and readings.DIGEST.fullmatch(event["hypotrail_python_sha256"]) is not None
        and TIME.fullmatch(event["time"]) is not None
    )


def replay(content: bytes) -> tuple[list[dict], str | None]:
    """The reservations of the file's content, in order, and the SHA-256 of its last line (None when it holds none); refuses a line cut short, malformed, numbered out of order or not chained to the one before it."""
    if content and not content.endswith(b"\n"):
        raise readings.RecordError(f"{RECORD} ends inside a line: the local reservation chain is broken")
    try:
        texts = content.decode("utf-8").split("\n")[:-1]
    except UnicodeDecodeError:
        raise readings.RecordError(f"{RECORD} is not UTF-8: the local reservation chain is broken") from None
    events, previous = [], None
    for number, text in enumerate(texts, start=1):
        try:
            event = json.loads(text)
        except json.JSONDecodeError:
            raise readings.RecordError(f"line {number} of {RECORD} is not JSON: the local reservation chain is broken") from None
        if not _well_formed(event, number, previous):
            raise readings.RecordError(f"line {number} of {RECORD} is not the reservation that follows line {number - 1}: the local reservation chain is broken (a line deleted or edited)")
        events.append(event)
        previous = line_digest(text)
    return events, previous


def _locked(file) -> None:
    try:
        import fcntl
    except ImportError:
        # Without POSIX locks two local readings started at once are not serialized: both can append the same next line, and the next replay then closes the gate (docs/design.md, section 3).
        return
    fcntl.flock(file.fileno(), fcntl.LOCK_EX)


def reserve(
    directory: Path, limits: budget.Budget, acceptance: rules.Acceptance, *,
    candidate: str, configuration_digest: str, kit_commit: str, hypotrail_commit: str,
    hypotrail_python: str, hypotrail_python_sha256: str,
) -> Reservation:
    """Replays `directory/reservations.local.jsonl` and appends this reading's line, or raises `BudgetRefused` and appends nothing.

    Refused (exit 8): an acceptance rule without a threshold, a budget that does not allow one reading per Candidate, a Candidate already reserved by name or Configuration digest, an acceptance rule other than the first reservation's, a Hypotrail interpreter other than the first reservation's (by the SHA-256 of its file), and a reading beyond the total. A budget without a total, a folder that is not one, and a broken chain are invalid input (exit 2)."""
    if not directory.is_dir():
        raise readings.RecordError(f"--reservations-dir {directory} is not a directory: the team chooses and creates it")
    if not acceptance.fixed:
        raise budget.BudgetRefused("reading_reservation", "the acceptance rule has no threshold: no reading is admitted until the owner fixes it")
    if limits.held_out_readings != 1:
        raise budget.BudgetRefused("held_out_readings", "the budget must allow one protected reading per Candidate")
    total = limits.protected_total()
    path = directory / RECORD
    try:
        with path.open("a+b") as file:
            _locked(file)
            file.seek(0)
            events, head = replay(file.read())
            if any(event["candidate"] == candidate or event["configuration_digest"] == configuration_digest for event in events):
                raise budget.BudgetRefused("held_out_readings", "this Candidate has already reserved its held-out reading")
            if events and events[0]["acceptance_digest"] != acceptance.digest:
                raise budget.BudgetRefused("acceptance_changed", "the acceptance rule differs from the one of the first local reservation")
            if events and events[0]["hypotrail_python_sha256"] != hypotrail_python_sha256:
                raise budget.BudgetRefused("hypotrail_python_changed", "the Python that runs Hypotrail differs from the one of the first local reservation")
            if len(events) >= total:
                raise budget.BudgetRefused(budget.TOTAL_READINGS, f"the {total} held-out readings are spent")
            number = len(events) + 1
            event = dict(zip(KEYS, (
                number, "reserve", candidate, configuration_digest, acceptance.digest, kit_commit, hypotrail_commit, hypotrail_python, hypotrail_python_sha256, ledger.now(),
                head,
            ), strict=True))
            text = json.dumps(event, ensure_ascii=False)
            if not _well_formed(event, number, event["previous"]):
                raise readings.RecordError("the local reading cannot name its reservation")
            file.write((text + "\n").encode("utf-8"))
            file.flush()
            os.fsync(file.fileno())
    except OSError as error:
        raise readings.RecordError(f"{path}: the local reservation could not be saved ({type(error).__name__})") from None
    return Reservation(number, line_digest(text))
