"""The local mode of the evaluator, `agentkit evaluate --local` (`docs/design.md`, sections 3 and 5), for a team's confidential held-out set that cannot go through GitHub Actions.

It is a guard in code, not a wall, and it says so. It reads one frozen Configuration, a scripted fixture, on the held-out Partition of a folder given by path outside the repository. Before it reads a Case it appends its reservation to `reservations.local.jsonl` in a folder the team chooses (`agentkit.local_reservations`): one reading per Candidate, the total of `budget.json`, and a reservation spent even when the reading fails. The harness's pairs and answers, the export and Hypotrail's Study live in a temporary directory inside the team's held-out working folder (`--work-dir`), deleted when the reading ends, on an error or SIGTERM too; SIGKILL leaves it there. Three files leave the working folder: `aggregate.json` (`kit-aggregate/1`), `review.json` (`agent-evaluation-review/1`) and `reading.jsonl`, none of which holds a (Case, answer) pair. The verdict is one proxy Decision under `acceptance.json` of the working directory, as the job's; the process is marked `evaluator`, so it never writes a person's words.

Unlike the job, it follows `AGENTKIT_HYPOTRAIL_PYTHON`, since a team on Python 3.12 runs the pinned Hypotrail under a Python 3.13 of its own: the reservation records that interpreter's path and the SHA-256 of its file, the first reservation pins it, and the review's source names its digest.

The GitHub mode (`agentkit.evaluator_job`) is unchanged: the twin's held-out set is refused here (exit 9), and read by the evaluator job only."""

import hashlib
import json
import os
import shutil
import signal
import subprocess
import tempfile
from pathlib import Path

from agentkit import budget, conductor, decisions, evaluator, evaluator_job, local_reservations, readings, rules, stops
from agentkit.adapters.scripted import FixtureError, ScriptedAdapter
from agentkit.cases import WorkloadError, read_cases
from agentkit.conductor import CONFIGURATION, HypotrailFailed

# The public twin's Workload: its held-out set stays the GitHub mode's.
TWIN = "chinook_prose"
# Nothing authenticates a local process: the report names no person.
ACTOR = "local"
PUBLISHED = ("aggregate.json", "review.json")
KIT_ROOT = Path(__file__).resolve().parents[2]
TEMPORARY_VARIABLES = ("TMPDIR", "TEMP", "TMP")


def _git(*args: str) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(["git", *args], capture_output=True, text=True)
    except OSError:
        raise WorkloadError("the local mode needs git, to name the kit's commit and to find the repositories its folders must be outside of") from None


def _toplevel(directory: Path) -> Path | None:
    done = _git("-C", str(directory), "rev-parse", "--show-toplevel")
    return Path(done.stdout.strip()).resolve() if done.returncode == 0 and done.stdout.strip() else None


def repositories() -> list[Path]:
    """The repositories a held-out folder must be outside of: the kit's own, and the one that holds the working directory, if any."""
    found = []
    for directory in (KIT_ROOT, Path.cwd()):
        top = _toplevel(directory)
        if top is not None and top not in found:
            found.append(top)
    return found


def _outside_repositories(folder: Path, option: str) -> None:
    resolved = folder.resolve()
    for repository in repositories():
        if resolved.is_relative_to(repository):
            raise WorkloadError(f"{option} {folder} is inside the repository {repository}: the local mode reads a held-out folder, and works, outside it")


def kit_source() -> tuple[str, str]:
    """The kit's commit and the Hypotrail commit it is pinned to (`hypotrail.pin`), as the local report names them. Neither is verified against the code that runs."""
    head = _git("-C", str(KIT_ROOT), "rev-parse", "HEAD")
    commit = head.stdout.strip()
    if head.returncode != 0 or readings.COMMIT.fullmatch(commit) is None:
        raise WorkloadError("the local mode runs from a git checkout of agentkit: the report names its commit")
    try:
        pin = (KIT_ROOT / "hypotrail.pin").read_text(encoding="utf-8").strip()
    except OSError:
        pin = ""
    if readings.COMMIT.fullmatch(pin) is None:
        raise WorkloadError("the kit's hypotrail.pin names no 40-hex commit: the report names the Hypotrail it is pinned to")
    return commit, pin


def hypotrail_python() -> tuple[str, str]:
    """The Python that runs Hypotrail (`AGENTKIT_HYPOTRAIL_PYTHON`, which the local mode follows, or the kit's own) and the SHA-256 of its file, as the local reservation pins them. The digest names the interpreter's file, not the Hypotrail installed for it."""
    path = conductor.hypotrail_command()[0]
    try:
        digest = hashlib.sha256(Path(path).resolve(strict=True).read_bytes()).hexdigest()
    except OSError:
        raise WorkloadError(f"the Python that runs Hypotrail, {path}, cannot be read: set {conductor.HYPOTRAIL_PYTHON} to a Python with the pinned Hypotrail") from None
    return path, digest


def acceptance() -> rules.Acceptance:
    """The acceptance rule of the working directory, `acceptance.json`; without the file, no reading is admitted, as no reservation is on `main`."""
    path = Path(rules.ACCEPTANCE_FILE)
    if not path.is_file():
        raise budget.BudgetRefused("reading_reservation", f"the working directory holds no {rules.ACCEPTANCE_FILE}: no reading is admitted without an acceptance rule")
    try:
        content = path.read_bytes()
    except OSError as error:
        raise budget.BudgetError(f"{path}: {error}") from None
    return rules.parse_acceptance(content, path)


def _refuse_twin(workload_dir: Path) -> None:
    try:
        workload_id = json.loads((workload_dir / "workload.json").read_text(encoding="utf-8")).get("workload_id")
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, AttributeError) as error:
        raise WorkloadError(f"{workload_dir}: no readable workload.json ({type(error).__name__})") from None
    if workload_id == TWIN:
        raise evaluator.HeldOutRefused(f"the {TWIN} twin's {evaluator.HELD_OUT} Partition is read only by the GitHub mode, in a job of {evaluator.WORKFLOW}")


def _readable(workload_dir: Path, out: Path) -> None:
    read_cases(workload_dir, evaluator.HELD_OUT)
    try:
        references = json.loads((workload_dir / "workload.json").read_text(encoding="utf-8"))["references"]
        found = (workload_dir / references).is_file()
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, KeyError, TypeError):
        found = False
    if not found:
        raise WorkloadError(f"{workload_dir}: workload.json names no References file that exists")
    existing = out.resolve()
    while not existing.exists():
        existing = existing.parent
    if not existing.is_dir() or not os.access(existing, os.W_OK | os.X_OK):
        raise WorkloadError(f"--out {out} cannot be made: {existing} is not a writable directory")


def check(workload_dir: Path, candidate: str, out: Path, work_dir: Path, reservations_dir: Path) -> None:
    """The checks made before anything is read or written; a refusal records nothing."""
    if CONFIGURATION.fullmatch(candidate) is None:
        raise WorkloadError(f"--candidate is a fixture name, not {candidate!r}")
    for option, folder in (("--workload-dir", workload_dir), ("--work-dir", work_dir), ("--reservations-dir", reservations_dir)):
        if not folder.is_dir():
            raise WorkloadError(f"{option} {folder} is not a directory: the team chooses and creates it")
    _outside_repositories(workload_dir, "--workload-dir")
    _outside_repositories(work_dir, "--work-dir")
    if out.resolve().is_relative_to(work_dir.resolve()):
        raise WorkloadError(f"--out {out} is inside --work-dir, which the reading empties")
    if reservations_dir.resolve().is_relative_to(out.resolve()):
        raise WorkloadError(f"--reservations-dir {reservations_dir} is inside --out, where only the three published files go")
    if out.exists() and (not out.is_dir() or any(out.iterdir())):
        raise WorkloadError(f"{out} holds files: the published directory is empty or new, so that only the aggregate report leaves the reading")
    _refuse_twin(workload_dir)


def read(workload_dir: Path, candidate: str, out: Path, work_dir: Path, reservations_dir: Path) -> dict:
    """Reads `candidate` on the held-out Partition of `workload_dir`, writes the three published files in `out`, and returns `aggregate.json`.

    Invalid input (exit 2) and the twin's Workload (`HeldOutRefused`, exit 9) are refused before anything is written. An open stop (exit 5) and a refusal of the local reservations (`BudgetRefused`, exit 8) append nothing. Once reserved, any error, SIGINT or SIGTERM leaves the reservation spent and `reading.jsonl` `failed`: a failing Hypotrail command raises `HypotrailFailed`, any other error `ReadingFailed`, named by its type only."""
    check(workload_dir, candidate, out, work_dir, reservations_dir)
    kit_commit, hypotrail_commit = kit_source()
    interpreter, interpreter_digest = hypotrail_python()
    with evaluator.local_entry_point():
        limits = budget.load()
        rule = acceptance()
        blocking = stops.open_stops()
        if blocking:
            raise stops.StopOpen([stop["id"] for stop in blocking])
        try:
            adapter = ScriptedAdapter(workload_dir / "fixtures" / f"answers-{candidate}.jsonl")
        except FixtureError as error:
            raise WorkloadError(error.keyless) from None
        configuration = readings.digest(adapter.settings)
        # What would fail the reading for want of input is checked before a place is spent: the held-out Cases can be read, the References file is there, and OUT can be made.
        _readable(workload_dir, out)
        reservation = local_reservations.reserve(
            reservations_dir, limits, rule, candidate=candidate, configuration_digest=configuration,
            kit_commit=kit_commit, hypotrail_commit=hypotrail_commit, hypotrail_python=interpreter, hypotrail_python_sha256=interpreter_digest,
        )
        reading_id = reservation.reading_id
        readings.write(out, candidate, configuration, kit_commit, reading_id, "failed", local=True)
        # SIGTERM raises, as SIGINT does, so that the `finally` below deletes the temporary directory.
        previous = signal.signal(signal.SIGTERM, evaluator_job._terminated)
        work = None
        saved = {name: os.environ.get(name) for name in TEMPORARY_VARIABLES}
        saved_tempdir = tempfile.tempdir
        try:
            work = Path(tempfile.mkdtemp(prefix="agentkit-evaluator-", dir=work_dir))
            # Every temporary file of the reading, and of the Hypotrail commands it starts, goes in the working folder too.
            (work / "tmp").mkdir()
            for name in TEMPORARY_VARIABLES:
                os.environ[name] = str(work / "tmp")
            tempfile.tempdir = str(work / "tmp")
            source = rules.local_proxy_source(decisions.KIT, kit_commit, reading_id, interpreter_digest, configuration, rule)
            counts, hypotrail, review = evaluator_job.study_reading(workload_dir, adapter, work, f"local-{reservation.number}", rule, source, candidate)
            aggregate = {
                "schema_version": evaluator_job.SCHEMA_VERSION,
                "kit": {"repository": decisions.KIT, "commit": kit_commit, "candidate": candidate},
                "partition": evaluator.HELD_OUT,
                "reading": {"number": 1, "allowed": 1, "job_run": reading_id, "actor": ACTOR},
                "counts": {"units": counts.total(), "produced": counts["produced"], "failed": counts["failed"], "missing": counts["missing"]},
                "aggregates": hypotrail.pop("aggregates"),
                "hypotrail": {"commit": hypotrail_commit, **hypotrail, "comparison_id": None},
                "decision": None,
            }
            (out / "aggregate.json").write_text(json.dumps(aggregate, indent=2) + "\n", encoding="utf-8")
            (out / "review.json").write_text(json.dumps(review, indent=2) + "\n", encoding="utf-8")
            readings.write(out, candidate, configuration, kit_commit, reading_id, "completed", local=True)
        except BaseException as error:
            for name in PUBLISHED:
                (out / name).unlink(missing_ok=True)
            if isinstance(error, (HypotrailFailed, KeyboardInterrupt, SystemExit)):
                raise
            # Its message, or a traceback, could name a held-out Case.
            raise evaluator_job.ReadingFailed(f"the reading failed on a {type(error).__name__}") from None
        finally:
            for name, value in saved.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value
            tempfile.tempdir = saved_tempdir
            if work is not None:
                shutil.rmtree(work, ignore_errors=True)
            signal.signal(signal.SIGTERM, previous)
        return aggregate
