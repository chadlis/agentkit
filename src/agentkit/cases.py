"""The Cases of one Partition of a Workload. This module reads `workload.json` and the Cases file it names; it never opens the References file.

A follow-up Case holds a `history`: frozen `user` and `assistant` turns, sent before its question (`docs/design.md`, section 2.5). Under D-154 on chadlis/hypotrail#75, clarified 2026-11-26, a history may be built from earlier Cases' reference texts, as frozen Case input the Workload declares; the Reference of the Case being answered is never shown. Without the References file, this module refuses what the Cases file alone shows: a turn that names the Case itself as its source (`HISTORY_SHOWS_OWN_REFERENCE`), or a source that is not an earlier Case of the same file (`HISTORY_SOURCE_MISMATCH`). That a turn's text is not the Case's own `reference_text` is checked by Hypotrail, which reads the References, in its own process before the run (`history_check`)."""

import json
from dataclasses import dataclass
from pathlib import Path

from agentkit import evaluator

DEV = "dev"
PARTITIONS = (DEV, evaluator.HELD_OUT)


# The roles of a history turn, Hypotrail's `HISTORY_ROLES`.
HISTORY_ROLES = ("user", "assistant")
# What a run's lines declare of the history sent (`settings.history_source` and `metadata.history_source`): the Workload's frozen history, or none.
SCRIPTED, NONE = "scripted", "none"
# Hypotrail's codes for the same refusals (`agentic/cases.py`, `agentic/study.py`).
CASE_FIELD_INVALID = "CASE_FIELD_INVALID"
HISTORY_SHOWS_OWN_REFERENCE = "HISTORY_SHOWS_OWN_REFERENCE"
HISTORY_SOURCE_MISMATCH = "HISTORY_SOURCE_MISMATCH"
HISTORY_SOURCE_INCONSISTENT = "HISTORY_SOURCE_INCONSISTENT"


class WorkloadError(ValueError):
    """The Workload directory, its `workload.json` or a Cases file cannot be read as a Workload."""


class HistoryError(WorkloadError):
    """A Case's history is refused: invalid input, refused before any call, with a `code`."""

    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code


@dataclass(frozen=True)
class Turn:
    """One turn of a follow-up Case's history: its role, its text and, optionally, the earlier Case whose reference text it is."""

    role: str
    text: str
    from_case: str | None = None


@dataclass(frozen=True)
class Case:
    case_id: str
    question: str
    group: str
    family: str
    # The frozen history sent before the question, in order; empty for a Case that has none.
    history: tuple[Turn, ...] = ()


def _turn(turn, where: str) -> Turn:
    """A turn `{role, content, from_case?}`, as Hypotrail reads it; `HistoryError` (`CASE_FIELD_INVALID`) otherwise."""
    valid = (
        isinstance(turn, dict) and set(turn) <= {"role", "content", "from_case"} and turn.get("role") in HISTORY_ROLES
        and isinstance(turn.get("content"), str) and turn["content"].strip() != ""
        and ("from_case" not in turn or (isinstance(turn["from_case"], str) and turn["from_case"].strip() != ""))
    )
    if not valid:
        raise HistoryError(CASE_FIELD_INVALID, f"{where}: 'history' must be a list of turns {{role: user or assistant, content, from_case?}}")
    return Turn(turn["role"], turn["content"], turn.get("from_case"))


def _history(row: dict, earlier: set[str], where: str) -> tuple[Turn, ...]:
    """The Case's history, checked against what the Cases file alone shows: never a turn whose source is the Case itself, and every source an earlier Case of the file."""
    if "history" not in row:
        return ()
    if not isinstance(row["history"], list):
        raise HistoryError(CASE_FIELD_INVALID, f"{where}: 'history' must be a list of turns {{role: user or assistant, content, from_case?}}")
    turns = tuple(_turn(turn, where) for turn in row["history"])
    for number, turn in enumerate(turns):
        if turn.from_case == row["case_id"]:
            raise HistoryError(HISTORY_SHOWS_OWN_REFERENCE, f"{where}: the history of Case {row['case_id']} shows its own Reference (turn {number}, from_case {turn.from_case!r})")
        if turn.from_case is not None and turn.from_case not in earlier:
            raise HistoryError(HISTORY_SOURCE_MISMATCH, f"{where}: turn {number} of the history of Case {row['case_id']} names {turn.from_case!r}, which is not an earlier Case of its Partition")
    return turns


def history_source(case: Case) -> str:
    """What a line for `case` declares in `metadata.history_source`: `scripted` when its frozen history is sent, `none` when it has none."""
    return SCRIPTED if case.history else NONE


def check_declared_history(declared, cases: list[Case], replayed, where: str) -> None:
    """A replaying adapter whose file declares `history_source` `none` holds no line for a Case that has a history: its answer would claim none was given. `HistoryError` (`HISTORY_SOURCE_INCONSISTENT`) otherwise, before the run is recorded."""
    if declared != NONE:
        return
    followed = sorted({case.case_id for case in cases if case.history and replayed(case.case_id)})
    if followed:
        raise HistoryError(HISTORY_SOURCE_INCONSISTENT, f"{where} declares history_source none but holds answers for follow-up Cases with a history: {', '.join(followed)}")


def read_json_lines(path: Path) -> list[dict]:
    try:
        text = path.read_text(encoding="utf-8")
        rows = [json.loads(line) for line in text.splitlines() if line.strip()]
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise WorkloadError(f"{path}: {error}") from error
    if not all(isinstance(row, dict) for row in rows):
        raise WorkloadError(f"{path}: every line must be a JSON object")
    return rows


def configuration_text(workload_dir: Path, name: str) -> str:
    """The system text the Workload declares for its Configuration `name`; `WorkloadError` when it declares none."""
    try:
        text = json.loads((workload_dir / "workload.json").read_text(encoding="utf-8"))["configurations"][name]["system_text"]
    except (OSError, UnicodeDecodeError, ValueError, KeyError, TypeError) as error:
        raise WorkloadError(f"{workload_dir}: no configurations.{name}.system_text in workload.json ({type(error).__name__}: {error})") from error
    if not isinstance(text, str):
        raise WorkloadError(f"{workload_dir}: configurations.{name}.system_text is not text")
    return text


def read_cases(workload_dir: Path, partition: str) -> list[Case]:
    """The Cases of `partition`, in file order. The held-out Partition is refused outside the evaluator entry point."""
    if partition not in PARTITIONS:
        raise WorkloadError(f"no Partition {partition!r}: only {', '.join(PARTITIONS)}")
    if partition == evaluator.HELD_OUT and not evaluator.inside():
        raise evaluator.refusal()
    try:
        workload = json.loads((workload_dir / "workload.json").read_text(encoding="utf-8"))
        relative = workload["cases"][partition]
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, KeyError, TypeError) as error:
        raise WorkloadError(f"{workload_dir}: no {partition} Cases in workload.json ({error})") from error
    cases = []
    for number, row in enumerate(read_json_lines(workload_dir / relative), start=1):
        try:
            case_id, question, group, family = row["case_id"], row["question"], row["group"], row["family"]
        except KeyError as error:
            raise WorkloadError(f"{workload_dir / relative}: a Case has no {error}") from error
        history = _history(row, {case.case_id for case in cases}, f"{workload_dir / relative} line {number}")
        cases.append(Case(case_id=case_id, question=question, group=group, family=family, history=history))
    ids = [case.case_id for case in cases]
    if len(set(ids)) != len(ids):
        raise WorkloadError(f"{workload_dir / relative}: a case_id is repeated")
    return cases
