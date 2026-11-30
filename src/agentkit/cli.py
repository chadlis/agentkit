"""The `agentkit` command. The run ledger is `ledger/` of the working directory."""

import argparse
import json
import os
import sys
from pathlib import Path

from agentkit import budget, conductor, decisions, evaluator_job, evaluator_local, harness, ledger, markers, readings, stops, trace
from agentkit.adapters import agent, external, live
from agentkit.adapters.scripted import ScriptedAdapter
from agentkit.cases import DEV, WorkloadError
from agentkit.evaluator import HeldOutRefused
from agentkit.export import export

EXIT_RUN_FAILED = 1
EXIT_INVALID_INPUT = 2
EXIT_STOP = 3
EXIT_OPEN_STOP = 5
EXIT_BUDGET = 8
EXIT_HELD_OUT_REFUSED = 9
RUN_OPTIONS = ("workload_dir", "partition", "adapter")
ADAPTER_OPTIONS = ("fixture", "model", "repeats", "script", "database", "command", "url", "python", "timeout", "configuration", "trace_results", "trace_entry_bytes")
EXTERNAL_OPTIONS = ("command", "url", "python", "timeout", "configuration")
TRACE_OPTIONS = ("trace_results", "trace_entry_bytes")
INVALID = (WorkloadError, ledger.LedgerError, budget.BudgetError, stops.StopsError, decisions.DecisionError, markers.MarkerError, readings.RecordError)


def add_run_options(parser: argparse.ArgumentParser, required: bool) -> None:
    parser.add_argument("--workload-dir", required=required, type=Path, metavar="DIR", help="the Workload directory of a Hypotrail checkout (for example hypotrail/examples/chinook_prose)")
    parser.add_argument("--set", required=required, choices=["dev", "public_check"], dest="partition", help="the Partition to run; the held-out set (public_check) is refused with exit 9 outside the evaluator job")
    parser.add_argument("--adapter", required=required, choices=["scripted", "live", *agent.NAMES, external.NAME], help="scripted: replays the answers of an authored fixture, with no model; live: calls a model, opt-in and bounded by budget.json; scripted-tools and live-tools: the tool-using agent, with read-only SQL tools on --database, its model turns scripted by --script or asked of a model as live does; inspect-tools: the same tools and script in Inspect's loop (the optional inspect extra), with no live model; external: a team's own assistant through agent-call/1, given by --command, --url or --python, bounded by the unpriced entry external of budget.json")
    parser.add_argument("--fixture", metavar="NAME", help="scripted only: the fixture it replays, fixtures/answers-NAME.jsonl of the Workload")
    parser.add_argument("--model", metavar="ID", help="live only: the Anthropic model id; there is no default")
    parser.add_argument("--live", action="store_true", help="live only: allow paid model calls, under the ceiling of budget.json")
    parser.add_argument("--script", type=Path, metavar="FILE", help="scripted-tools and inspect-tools only: the authored script of model turns it plays")
    parser.add_argument("--database", type=Path, metavar="FILE", help="the tool-using adapters only: the SQLite file of the Workload's data, checked against its data-manifest.json (for chinook_prose, examples/chinook/data/Chinook_Sqlite.sqlite)")
    parser.add_argument("--command", metavar="COMMAND", help="external only: the assistant's command line, started once per run, one JSON line per call on stdin and stdout")
    parser.add_argument("--url", metavar="URL", help="external only: the http or https URL the assistant answers one POST per call at")
    parser.add_argument("--python", metavar="MODULE:CLASS", help="external only: an importable class with a name and answer(case, repeat) -> Answer | None")
    parser.add_argument("--timeout", type=float, metavar="SECONDS", help=f"external only, --command and --url: the most one call may take (default {external.DEFAULT_TIMEOUT:g})")
    parser.add_argument("--configuration", metavar="NAME", help="external only: send the Workload's Configuration NAME and its system text with every request")
    parser.add_argument("--trace-results", metavar="MODE", help="the adapters with a trace (the tool-using adapters and external): content keeps each tool result (the default), hash keeps only its SHA-256 and size")
    parser.add_argument("--trace-entry-bytes", type=int, metavar="N", help=f"the adapters with a trace: the most bytes one trace entry may hold, its result then its arguments cut beyond, and flagged (default {trace.DEFAULT_ENTRY_BYTES}, at least {trace.MIN_ENTRY_BYTES})")
    parser.add_argument("--repeats", type=int, metavar="N", help="run every Case N times, repeat 0 to N-1 (default 1)")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="agentkit", description="Run a free-text agent over a Workload's Cases and export its answers for Hypotrail.")
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    run = commands.add_parser("run", help="run an adapter over one set, counted in the ledger before its first call")
    add_run_options(run, required=True)
    run.set_defaults(handler=_run)
    export = commands.add_parser(
        "export",
        help="write answers.jsonl and population.json for `hypotrail import agent` from a closed ledger run: the one given by --run, or a new run of the options",
    )
    export.add_argument("--run", metavar="RUN_ID", help="the completed ledger run to export, instead of a new run")
    add_run_options(export, required=False)
    export.add_argument("--out", required=True, type=Path, metavar="OUT", help="the directory to write answers.jsonl and population.json in")
    export.set_defaults(handler=_export)
    status = commands.add_parser("status", help="print, read-only, the ledger's runs per set and per status, the open stops and the decisions with their marks")
    status.add_argument("--json", action="store_true", help="print kit-status/1")
    status.set_defaults(handler=_status)
    decide = commands.add_parser("decide", help="append a HUMAN, RELAYED or PROXY decision to decisions/log.jsonl")
    decide.add_argument("--question", required=True, metavar="TEXT", help="what is decided: which Configuration to keep trying, whether to resume after a stop")
    decide.add_argument("--option", required=True, metavar="TEXT", help="the option kept")
    decide.add_argument("--mark", required=True, choices=["proxy", "human", "relayed"])
    decide.add_argument("--rule", metavar="NAME@VERSION", help="PROXY only, required: the rule applied")
    decide.add_argument("--words-file", type=Path, metavar="FILE", help="HUMAN only, required: a file the person wrote, read whole")
    decide.add_argument("--words", metavar="TEXT", help="RELAYED only, required: the owner's words, verbatim")
    decide.add_argument("--source", metavar="HTTPS_URL", help="RELAYED only, required: the message that contains the words")
    decide.add_argument("--relayed-by", metavar="NAME", help="RELAYED only, required: the agent that copied the words")
    decide.add_argument("--run", metavar="RUN_ID", help="cite a run of the ledger")
    decide.add_argument("--stop", metavar="STOP_ID", help="cite a stop of stops/")
    decide.add_argument("--pull-request", metavar="URL@COMMIT", help="cite a pull request: https://github.com/<owner>/<repo>/pull/<n>@<40-hex commit>, its merge commit or reviewed head")
    decide.set_defaults(handler=_decide)
    cite = commands.add_parser("cite", help="print the kit-citation/1 line of a decision that exists at the commit checked out")
    cite.add_argument("id", metavar="K-NNNN")
    cite.set_defaults(handler=_cite)
    conduct = commands.add_parser("conduct", help="the automatic mode: run each Configuration on the dev set under the budget and the stops, compare each with the Control in Hypotrail, write PROXY decisions, and park on a stop or a limit")
    conduct.add_argument("--workload-dir", required=True, type=Path, metavar="DIR", help="the Workload directory of a Hypotrail checkout (for example hypotrail/examples/chinook_prose)")
    conduct.add_argument("--set", required=True, choices=["dev", "public_check"], dest="partition", help="dev; the held-out set (public_check) is refused with exit 9")
    conduct.add_argument("--configurations", required=True, metavar="A,B", help="the scripted fixtures to try, in order; the first is the Control")
    conduct.add_argument("--adapter", choices=["scripted", "live"], default="scripted", help="scripted only: the conductor makes no live call, and live is refused with exit 2")
    conduct.set_defaults(handler=_conduct)
    evaluate = commands.add_parser("evaluate", help="the evaluator job's held-out reading of one frozen Configuration; it records its verdict as a proxy Decision in its Hypotrail Study, publishes an aggregate report and its review receipt only, and is refused with exit 9 outside a job of evaluator.yml, unless --local: the local mode for a confidential held-out set, a guard in code and not a wall")
    evaluate.add_argument("--workload-dir", required=True, type=Path, metavar="DIR", help="the Workload directory of a Hypotrail checkout (for example hypotrail/examples/chinook_prose)")
    evaluate.add_argument("--candidate", required=True, metavar="NAME", help="the frozen Configuration to read: the scripted fixture fixtures/answers-NAME.jsonl of the Workload")
    evaluate.add_argument("--out", required=True, type=Path, metavar="OUT", help="an empty or new directory for the published files: aggregate.json, aggregate.md, review.json and reading.jsonl; with --local, aggregate.json, review.json and reading.jsonl")
    evaluate.add_argument("--reservations-checkout", type=Path, metavar="DIR", help="the current Agentkit main checkout used to verify the job's reservation")
    evaluate.add_argument("--local", action="store_true", help="the local mode, for a confidential held-out set that cannot go through GitHub Actions: a guard in code, not a wall. --workload-dir is the held-out folder, outside the repository; it needs --work-dir and --reservations-dir, and publishes aggregate.json, review.json and reading.jsonl only")
    evaluate.add_argument("--work-dir", type=Path, metavar="DIR", help="--local only: the held-out working folder, outside the repository, where the pairs live during the reading, in a temporary directory deleted when it ends")
    evaluate.add_argument("--reservations-dir", type=Path, metavar="DIR", help="--local only: the folder the team chose for reservations.local.jsonl, the append-only local reservations")
    evaluate.set_defaults(handler=_evaluate)
    verify = commands.add_parser("verify-reservation", help="the evaluator workflow checks its reservation before retrieving the Workload")
    verify.add_argument("--candidate", required=True, metavar="NAME", help="the Candidate named by the reservation")
    verify.add_argument("--hypotrail-commit", required=True, metavar="SHA", help="the pinned Hypotrail commit")
    verify.add_argument("--reservations-checkout", required=True, type=Path, metavar="DIR", help="the current Agentkit main checkout")
    verify.set_defaults(handler=_verify_reservation)
    return parser


def _start(args: argparse.Namespace) -> str:
    # Before the adapter is built: a held-out run is refused even when its fixture cannot be read, and records no configuration.
    harness.refuse_held_out(args.partition, args.adapter, None)
    if args.adapter != external.NAME and any(getattr(args, name) is not None for name in EXTERNAL_OPTIONS):
        raise WorkloadError("--command, --url, --python, --timeout and --configuration are for the external adapter")
    if args.adapter not in (*agent.NAMES, external.NAME) and any(getattr(args, name) is not None for name in TRACE_OPTIONS):
        raise WorkloadError("--trace-results and --trace-entry-bytes are for the adapters with a trace: the tool-using adapters and external")
    traces = trace.Options(
        results=trace.CONTENT if args.trace_results is None else args.trace_results,
        entry_bytes=trace.DEFAULT_ENTRY_BYTES if args.trace_entry_bytes is None else args.trace_entry_bytes,
    )
    if args.adapter in agent.NAMES:
        if args.database is None or args.fixture is not None:
            raise WorkloadError("the tool-using adapters need --database, and take no --fixture")
        if args.adapter == agent.INSPECT_NAME:
            if args.script is None or args.model is not None or args.live:
                raise WorkloadError("inspect-tools needs --script, and takes neither --model nor --live: it runs no live model")
            if traces.results == trace.HASH:
                raise WorkloadError("inspect-tools takes no --trace-results hash: Inspect's native log, kept under ledger/inspect/, holds every result")
            try:
                from agentkit.adapters import inspect_agent
            except ImportError as error:
                raise WorkloadError(f"inspect-tools needs Inspect, the optional inspect extra (uv sync --extra inspect): {error}") from error
            adapter = inspect_agent.build(args.script, args.workload_dir, args.database, traces)
        elif args.adapter == agent.SCRIPTED_NAME:
            if args.script is None or args.model is not None or args.live:
                raise WorkloadError("scripted-tools needs --script, and takes neither --model nor --live")
            adapter = agent.build_scripted(args.script, args.workload_dir, args.database, traces=traces)
        else:
            if args.script is not None:
                raise WorkloadError("--script is for scripted-tools")
            adapter = agent.build_live(live_flag=args.live, model=args.model, environ=os.environ, workload_dir=args.workload_dir, database=args.database, traces=traces)
    elif args.script is not None or args.database is not None:
        raise WorkloadError("--script and --database are for the tool-using adapters")
    elif args.adapter == external.NAME:
        if args.fixture is not None or args.model is not None or args.live:
            raise WorkloadError("the external adapter takes neither --fixture, --model nor --live: it calls the team's assistant, budgeted by the unpriced entry external")
        if args.python is not None and args.timeout is not None:
            raise WorkloadError("--timeout is for --command and --url: the python form runs in the kit's process")
        adapter = external.build(command=args.command, url=args.url, python=args.python, timeout=args.timeout, workload_dir=args.workload_dir, configuration=args.configuration, traces=traces)
    elif args.adapter == live.NAME:
        if args.fixture is not None:
            raise WorkloadError("--fixture is for the scripted adapter")
        adapter = live.build(live=args.live, model=args.model, environ=os.environ, workload_dir=args.workload_dir)
    else:
        if args.fixture is None or args.model is not None or args.live:
            raise WorkloadError("the scripted adapter needs --fixture, and takes neither --model nor --live")
        adapter = ScriptedAdapter(args.workload_dir / "fixtures" / f"answers-{args.fixture}.jsonl")
    return harness.run(args.workload_dir, args.partition, adapter, repeats=1 if args.repeats is None else args.repeats)


def _record(run_id: str) -> dict:
    return next(item for item in ledger.read_records() if item["run_id"] == run_id)


def _stopped(run_id: str) -> str | None:
    """The reason the harness stopped run `run_id` before its last pair, or None."""
    record = _record(run_id)
    return record.get("reason") if record["status"] == "failed" else None


def _fired(run_id: str) -> str | None:
    """The stop that the completed run `run_id` fired, or None; says so on stderr."""
    stop = _record(run_id).get("stop")
    if stop is not None:
        print(f"Run {run_id} fired a stop rule: {stops.STOPS_DIR / stop}.json. Every run exits {EXIT_OPEN_STOP} until a HUMAN decision cites {stop}", file=sys.stderr)
    return stop


def _run(args: argparse.Namespace) -> int:
    try:
        run_id = _start(args)
    except HeldOutRefused as error:
        print(f"refused: {error}", file=sys.stderr)
        return EXIT_HELD_OUT_REFUSED
    except stops.StopOpen as error:
        print(f"refused: {error}", file=sys.stderr)
        return EXIT_OPEN_STOP
    except budget.BudgetRefused as error:
        print(f"refused by the budget ({error.reason}): {error}", file=sys.stderr)
        return EXIT_BUDGET
    except INVALID as error:
        print(f"invalid input: {error}", file=sys.stderr)
        return EXIT_INVALID_INPUT
    reason = _stopped(run_id)
    if reason is not None:
        print(f"Run {run_id} stopped ({reason}) and is recorded failed (in {ledger.runs_file(ledger.LEDGER_DIR)})", file=sys.stderr)
        return EXIT_BUDGET if reason in budget.CEILING_REASONS else EXIT_RUN_FAILED
    print(f"Run {run_id} completed (in {ledger.runs_file(ledger.LEDGER_DIR)})")
    return EXIT_STOP if _fired(run_id) is not None else 0


def _export(args: argparse.Namespace) -> int:
    given = [name for name in RUN_OPTIONS if getattr(args, name) is not None]
    if args.run is not None and (given or args.live or any(getattr(args, name) is not None for name in ADAPTER_OPTIONS)):
        print("invalid input: --run exports an existing run and takes none of --workload-dir, --set, --adapter, --fixture, --model, --live, --repeats, --script, --database, --command, --url, --python, --timeout, --configuration, --trace-results, --trace-entry-bytes", file=sys.stderr)
        return EXIT_INVALID_INPUT
    if args.run is None and len(given) != len(RUN_OPTIONS):
        print("invalid input: give --run, or all of --workload-dir, --set, --adapter and the adapter's options", file=sys.stderr)
        return EXIT_INVALID_INPUT
    try:
        run_id = args.run if args.run is not None else _start(args)
        counts = export(run_id, args.out)
    except HeldOutRefused as error:
        print(f"refused: {error}", file=sys.stderr)
        return EXIT_HELD_OUT_REFUSED
    except stops.StopOpen as error:
        print(f"refused: {error}", file=sys.stderr)
        return EXIT_OPEN_STOP
    except budget.BudgetRefused as error:
        print(f"refused by the budget ({error.reason}): {error}", file=sys.stderr)
        return EXIT_BUDGET
    except INVALID as error:
        print(f"invalid input: {error}", file=sys.stderr)
        return EXIT_INVALID_INPUT
    print(f"Exported run {run_id}: {counts.total()} lines ({counts['produced']} produced, {counts['failed']} failed, {counts['missing']} missing) to {args.out}")
    return EXIT_STOP if args.run is None and _fired(run_id) is not None else 0


def _status(args: argparse.Namespace) -> int:
    try:
        table = ledger.counts(ledger.read_records())
        blocking = stops.open_stops()
        lines = decisions.lines()
        if args.json:
            limits = {}
            if budget.BUDGET_FILE.is_file():
                dev = table.get(DEV, {})
                limits["dev_runs"] = {
                    "allowed": budget.load().dev_runs,
                    "spent": sum(dev.values()) - dev.get("refused", 0),
                }
            print(json.dumps({
                "schema_version": "kit-status/1",
                "kit_commit": decisions.kit_commit(),
                "budget": limits,
                "runs": table,
                "open_stops": blocking,
                "gate": None,
                "decisions": [
                    {**{key: line[key] for key in ("id", "mark", "question", "option")}, "level": decisions.level(line)}
                    for line in lines
                ],
            }, ensure_ascii=False))
            return 0
    except INVALID as error:
        print(f"invalid input: {error}", file=sys.stderr)
        return EXIT_INVALID_INPUT
    if not table:
        print(f"No runs in {ledger.runs_file(ledger.LEDGER_DIR)}")
    for partition, row in table.items():
        total = sum(row.values())
        detail = ", ".join(f"{count} {status}" for status, count in row.items())
        print(f"{partition}: {total} {'run' if total == 1 else 'runs'} ({detail})")
    print("Open stops: " + (", ".join(f"{stop['id']} ({stop['rule']}, run {stop['run']})" for stop in blocking) or "none"))
    if not lines:
        print(f"No decisions in {decisions.LOG}")
    for line in lines:
        rule = f", rule {line['rule']}" if "rule" in line else ""
        print(f"{line['id']} {line['mark']} (level {decisions.level(line)}{rule}): {line['question']} -> {line['option']}")
    return 0


def _decide(args: argparse.Namespace) -> int:
    source = {"run": args.run, "stop": args.stop, "pull_request": args.pull_request}
    mark = args.mark.upper()
    try:
        if mark in decisions.OWNER_MARKS:
            for marker in markers.read()[1]:
                print(f"stale conductor marker, ignored: {marker} names a process that is gone", file=sys.stderr)
        line = decisions.append(
            question=args.question, option=args.option, mark=mark, source=source, by=decisions.process(),
            rule=args.rule, words_file=args.words_file, words=args.words, source_url=args.source, relayed_by=args.relayed_by,
        )
    except INVALID as error:
        print(f"refused ({getattr(error, 'code', 'INVALID_INPUT')}): {error}", file=sys.stderr)
        return EXIT_INVALID_INPUT
    print(f"{line['id']} {line['mark']} by {line['by']}: {line['option']} (in {decisions.LOG})")
    return 0


def _cite(args: argparse.Namespace) -> int:
    try:
        citation = decisions.cite(args.id)
    except decisions.DecisionError as error:
        print(f"refused ({error.code}): {error}", file=sys.stderr)
        return EXIT_INVALID_INPUT
    print(citation)
    return 0


CONDUCT_EXITS = {
    conductor.DONE: 0,
    conductor.STOP: EXIT_STOP,
    conductor.STOP_OPEN: EXIT_OPEN_STOP,
    conductor.BUDGET: EXIT_BUDGET,
    conductor.HELD_OUT: EXIT_HELD_OUT_REFUSED,
    conductor.RUN_STOPPED: EXIT_RUN_FAILED,
    conductor.HYPOTRAIL: EXIT_RUN_FAILED,
    conductor.INVALID_INPUT: EXIT_INVALID_INPUT,
}


def _conduct(args: argparse.Namespace) -> int:
    if args.adapter != "scripted":
        print("invalid input: the conductor runs scripted fixtures only and makes no live call", file=sys.stderr)
        return EXIT_INVALID_INPUT
    try:
        configurations = conductor.check_configurations(args.configurations)
    except WorkloadError as error:
        print(f"invalid input: {error}", file=sys.stderr)
        return EXIT_INVALID_INPUT
    journal = conductor.conduct(args.workload_dir, args.partition, configurations)
    print(f"Conductor {journal.conduct_id}: {journal.outcome}, {journal.detail} (note in {conductor.CONDUCTOR_DIR / journal.conduct_id}-note.md)", file=sys.stdout if journal.outcome == conductor.DONE else sys.stderr)
    return CONDUCT_EXITS[journal.outcome]


def _verify_reservation(args: argparse.Namespace) -> int:
    try:
        evaluator_job.verify_reservation(args.candidate, args.hypotrail_commit, args.reservations_checkout)
    except HeldOutRefused as error:
        print(f"refused: {error}", file=sys.stderr)
        return EXIT_HELD_OUT_REFUSED
    except budget.BudgetRefused as error:
        print(f"refused by the budget ({error.reason}): {error}", file=sys.stderr)
        return EXIT_BUDGET
    except INVALID as error:
        print(f"invalid input: {error}", file=sys.stderr)
        return EXIT_INVALID_INPUT
    return 0


def _evaluate(args: argparse.Namespace) -> int:
    if args.local:
        if args.work_dir is None or args.reservations_dir is None or args.reservations_checkout is not None:
            print("invalid input: --local needs --work-dir and --reservations-dir, and takes no --reservations-checkout", file=sys.stderr)
            return EXIT_INVALID_INPUT
    elif args.work_dir is not None or args.reservations_dir is not None:
        print("invalid input: --work-dir and --reservations-dir are for --local", file=sys.stderr)
        return EXIT_INVALID_INPUT
    try:
        if args.local:
            aggregate = evaluator_local.read(args.workload_dir, args.candidate, args.out, args.work_dir, args.reservations_dir)
        else:
            aggregate = evaluator_job.read(args.workload_dir, args.candidate, args.out, args.reservations_checkout)
    except HeldOutRefused as error:
        print(f"refused: {error}", file=sys.stderr)
        return EXIT_HELD_OUT_REFUSED
    except stops.StopOpen as error:
        print(f"refused: {error}", file=sys.stderr)
        return EXIT_OPEN_STOP
    except budget.BudgetRefused as error:
        print(f"refused by the budget ({error.reason}): {error}", file=sys.stderr)
        return EXIT_BUDGET
    except INVALID as error:
        print(f"invalid input: {error}", file=sys.stderr)
        return EXIT_INVALID_INPUT
    except (conductor.HypotrailFailed, evaluator_job.ReadingFailed) as error:
        print(f"the reading failed and is spent. Its record is {args.out / readings.LINE_FILE}: {error}", file=sys.stderr)
        return EXIT_RUN_FAILED
    reading = aggregate["reading"]
    published = evaluator_local.PUBLISHED if args.local else evaluator_job.PUBLISHED
    print(f"Held-out reading {reading['number']} of {reading['allowed']} of {args.candidate}: {aggregate['counts']['units']} pairs. Published {', '.join((*published, readings.LINE_FILE))} to {args.out}")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.handler(args)


if __name__ == "__main__":
    sys.exit(main())
