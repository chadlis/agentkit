"""The pre-flight check of a run's frozen histories against the References, in a separate Hypotrail process (`docs/design.md`, section 2.5).

The owner's specification of PR 6 asks the kit to refuse « un tour qui contient la Reference de la Case elle-même ». A turn can hold its Case's own `reference_text` without naming a source, and only the References file shows it. The kit never opens that file. So before any run whose Cases hold a history, the harness asks the pinned Hypotrail, the component that reads References, to run its own check, `study.check_histories`, the one `init` runs, on the run's Partition only. The child process prints one JSON line: `{"ok": true}`, or the refusal's code with the Case, the turn and the named source, never a text of the Workload. A refusal, or a check that cannot run, raises `HistoryError` before the run is recorded (exit 2, no call).

The child runs under `AGENTKIT_HYPOTRAIL_PYTHON` when it is set, else under the kit's own Python, as the conductor runs Hypotrail (`conductor.hypotrail_command`)."""

import json
import os
import subprocess
import sys
from pathlib import Path

from agentkit.cases import HistoryError

HYPOTRAIL_PYTHON = "AGENTKIT_HYPOTRAIL_PYTHON"
# The check cannot run (no Hypotrail, a Workload it cannot read, a reply it cannot parse): the run is refused, since its histories are unchecked.
HISTORY_CHECK_UNAVAILABLE = "HISTORY_CHECK_UNAVAILABLE"
TIMEOUT_SECONDS = 120
# What the child may report of a refusal: never its message, which a later Hypotrail could fill with a text of the Workload.
REPORTED = ("case_id", "turn", "from_case")
# Hypotrail's codes for a history it refuses (`study.check_histories`); any other code means the check could not run.
REFUSALS = ("HISTORY_SHOWS_OWN_REFERENCE", "HISTORY_SOURCE_MISMATCH")

# Run by the child Hypotrail process: the Workload restricted to the run's Partition (its Cases file and its References), then Hypotrail's own check.
CHILD = r'''
import json, sys
from pathlib import Path

def report(value):
    print(json.dumps(value))
    sys.exit(0)

try:
    from hypotrail.agentic.declaration import Workload
    from hypotrail.agentic.study import check_histories
    from hypotrail.core.errors import HypotrailError
except Exception as error:
    report({"ok": False, "code": "HISTORY_CHECK_UNAVAILABLE", "why": "hypotrail cannot be imported: " + type(error).__name__})
directory, partition = Path(sys.argv[1]), sys.argv[2]
try:
    declaration = json.loads((directory / "workload.json").read_text(encoding="utf-8"))
    declaration = dict(declaration, cases={partition: declaration["cases"][partition]})
    if not isinstance(declaration.get("references"), str):
        report({"ok": False, "code": "HISTORY_CHECK_UNAVAILABLE", "why": "the Workload declares no References file"})
    check_histories(Workload(directory, declaration))
except HypotrailError as error:
    details = {key: error.details[key] for key in ("case_id", "turn", "from_case") if key in error.details}
    report({"ok": False, "code": error.code, **details})
except Exception as error:
    report({"ok": False, "code": "HISTORY_CHECK_UNAVAILABLE", "why": "the check failed: " + type(error).__name__})
report({"ok": True})
'''


def python() -> str:
    return os.environ.get(HYPOTRAIL_PYTHON) or sys.executable


def run_check(workload_dir: Path, partition: str) -> dict:
    """The child's verdict on the histories of `partition`: `{"ok": True}`, or a refusal `{"ok": False, "code", ...}`."""
    try:
        done = subprocess.run(
            [python(), "-c", CHILD, str(Path(workload_dir).resolve()), partition],
            capture_output=True, text=True, timeout=TIMEOUT_SECONDS, stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return {"ok": False, "code": HISTORY_CHECK_UNAVAILABLE, "why": f"Hypotrail could not be run: {type(error).__name__}"}
    lines = done.stdout.strip().splitlines()
    try:
        verdict = json.loads(lines[-1]) if lines else None
    except ValueError:
        verdict = None
    if not isinstance(verdict, dict) or not isinstance(verdict.get("ok"), bool) or (not verdict["ok"] and not isinstance(verdict.get("code"), str)):
        return {"ok": False, "code": HISTORY_CHECK_UNAVAILABLE, "why": f"Hypotrail gave no verdict (exit {done.returncode})"}
    return verdict


def check(workload_dir: Path, partition: str, cases) -> None:
    """Before a run: when a Case of `cases` holds a history, Hypotrail checks it against the References; `HistoryError` with its code otherwise. Nothing is run when no Case has a history."""
    if not any(case.history for case in cases):
        return
    verdict = run_check(workload_dir, partition)
    if verdict["ok"]:
        return
    code = verdict["code"]
    if code not in REFUSALS:
        # Hypotrail could not check the histories for another reason (a Workload it cannot read): they are unchecked.
        verdict = {"why": verdict.get("why") or f"Hypotrail refused the Workload with {code}"}
        code = HISTORY_CHECK_UNAVAILABLE
    if code == HISTORY_CHECK_UNAVAILABLE:
        raise HistoryError(code, f"the histories of the {partition} Cases cannot be checked against the References by Hypotrail ({verdict.get('why', 'no reason given')}); a run that sends a history needs Hypotrail, under {HYPOTRAIL_PYTHON} or the kit's own Python")
    where = ", ".join(f"{key} {verdict[key]!r}" for key in REPORTED if key in verdict)
    raise HistoryError(code, f"Hypotrail refuses the history of a {partition} Case before the run ({where})")
