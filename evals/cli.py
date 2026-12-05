"""The `makna-eval` command: `uv run python -m evals <command>`.

    all         retrieval, compile, and the resolver score (no gate); writes report.md and
                report.json; exit 1 if a gate fails
    retrieval   the retrieval eval only (docs/EVALS.md section 3)
    compile     the compile correctness eval only (section 4)
    tune        grid over the weights on the tuned split; prints the setting the rule chooses
    freeze      re-run the reference SQL and rewrite evals/golden/expected/ (after a deliberate
                change of the data or of a definition)
    agent       the agent comparison (docs/EVALS.md section 5): runs the golden questions through
                a language model with arm M (Makna over MCP plus run_sql) and arm R (the raw
                schema plus run_sql), appends each run to evals/reports/agent/<run-name>/runs.jsonl
                and writes the report next to it. `--quick` is G01 to G20, one run per arm; rerun
                the same command to resume. Needs GEMINI_API_KEY (or `--model fake`, no network),
                MAKNA_URL, MAKNA_EVAL_TOKEN and MAKNA_ENGINE_URL; see evals/agent/command.py.
                Exit codes: 0 done, 1 the gate of a full run failed, 2 cannot run, 3 stopped by
                the daily request cap (the finished runs are kept)
    agent-report  build the agent comparison report from a runs file (no model, no database;
                `--clearances` names the file that clears short_fragment hits, D-39, default
                clearances.toml next to the runs file). Exit 1 when the gate of a full run fails,
                as `agent` does, 2 when the file or a clearance cannot be used

Exit codes of the other commands: 0 every gate passed, 1 a gate failed (each failing gate,
question, or request is named), 2 the evals could not run (a setting, database, or model
problem). `agent` is not part of `all`.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import psycopg
from sqlalchemy.exc import SQLAlchemyError

from evals import compile_eval, gates, heldout_eval, report, resolver_eval, retrieval, tune
from evals.agent.bootstrap import DEFAULT_SEED as DEFAULT_BOOTSTRAP_SEED
from evals.agent.dataset import resolve_for_report, verify_stored_digest
from evals.agent.golden import load_golden
from evals.agent.model import SetupError
from evals.agent.record import RunsFileError, read_runs
from evals.agent.report import report_from_runs_file
from evals.agent.scan import generated_scan
from evals.golden import freeze as freeze_module
from evals.golden.heldout import HeldoutFile, load_heldout_questions
from evals.golden.reference import EXPECTED_DIR, QUESTIONS_FILE, SEARCH_QUESTIONS_FILE
from evals.golden.schema import Question, SearchQuestion, load_questions, load_search_questions
from evals.runtime import (
    EvalSetupError,
    Runtime,
    describe_settings,
    open_runtime,
    require_engine_url,
)
from evals.sqlrun import SqlFailure, SqlRunner
from makna.search.embedding import EmbeddingError
from makna.search.hybrid import HybridSearch, SearchError
from makna.services import compile_on_snapshot, require_catalog
from makna.services.errors import ServiceError
from makna.services.snapshot import SnapshotCache

EXIT_PASS, EXIT_GATE, EXIT_SETUP = 0, 1, 2


def run_retrieval_eval(
    runtime: Runtime,
    questions: Sequence[Question],
    search_questions: Sequence[SearchQuestion],
    heldout: HeldoutFile,
) -> dict[str, Any]:
    searchers = retrieval.make_searchers(runtime.engine, runtime.provider, runtime.search)
    section = retrieval.run_retrieval(
        runtime.engine, searchers, questions, search_questions=search_questions
    )
    section["heldout"] = heldout_eval.run_heldout(runtime.engine, searchers, heldout)
    return section


def run_resolver_eval(runtime: Runtime, questions: Sequence[Question]) -> dict[str, Any]:
    """The resolver's exact-request accuracy on the golden questions (informative, no gate)."""
    snapshot, _ = SnapshotCache(runtime.engine).current()
    search = HybridSearch(runtime.engine, runtime.provider, runtime.search)
    return resolver_eval.run_resolver(search, runtime.engine, snapshot, runtime.policy, questions)


def log_for(verbose: bool) -> Callable[[str], None]:
    """Where engine error text and differing values go: standard error with `--verbose`, else
    nowhere."""
    return compile_eval.stderr_log if verbose else lambda message: None


def run_compile_eval(
    runtime: Runtime,
    questions: Sequence[Question],
    *,
    verbose: bool,
    expected_dir: Path = EXPECTED_DIR,
) -> dict[str, Any]:
    cache = SnapshotCache(runtime.engine)
    snapshot, _ = cache.current()
    require_catalog(snapshot)

    def compile_fn(request: Any) -> Any:
        return compile_on_snapshot(
            snapshot, request, policy=runtime.policy, dialect=runtime.dialect
        )

    log = log_for(verbose)
    rows = compile_eval.approved_metric_rows(runtime.engine)
    try:
        requests = compile_eval.part_b_requests(rows, runtime.policy.fingerprint())
    except ValueError as error:
        raise EvalSetupError(str(error)) from None
    url = require_engine_url(runtime)
    try:
        with SqlRunner(url, runtime.statement_timeout_seconds) as runner:
            part_a = compile_eval.run_part_a(
                questions, compile_fn, runner, expected_dir=expected_dir, log=log
            )
            part_b = compile_eval.run_part_b(requests, compile_fn, runner, log=log)
    except SqlFailure as failure:
        if verbose:
            print(failure.message, file=sys.stderr)
        raise EvalSetupError(f"cannot use the engine database: {failure}") from None
    part_c = compile_eval.run_part_c(
        questions, compile_fn, compile_eval.metric_status_reader(runtime.engine)
    )
    return {
        "part_a": compile_eval.part_summary(part_a),
        "part_b": {
            **compile_eval.part_summary(part_b),
            "by_kind": {
                kind: sum(1 for r in requests if r.kind == kind)
                for kind in ("plain", "default_grain", "dimension")
            },
        },
        "part_c": compile_eval.part_summary(part_c),
        "part_b_without_default_grain": [
            row["name"] for row in rows if not (row["official"] or {}).get("default_grain")
        ],
    }


def evaluate_command(args: argparse.Namespace) -> int:
    """`all`, `retrieval`, and `compile`: run, score against the gates, write the report."""
    try:
        thresholds = gates.load_gates(Path(args.gates) if args.gates else gates.GATES_FILE)
        questions = load_questions(QUESTIONS_FILE)
        search_questions = load_search_questions(SEARCH_QUESTIONS_FILE)
        heldout = load_heldout_questions()
    except (gates.GateError, ValueError) as error:
        print(f"makna-eval: {error}", file=sys.stderr)
        return EXIT_SETUP
    runtime: Runtime | None = None
    try:
        runtime = open_runtime()
        retrieval_section = compile_section = resolver_section = None
        if args.command in ("all", "retrieval"):
            print("makna-eval: retrieval ...", flush=True)
            retrieval_section = run_retrieval_eval(runtime, questions, search_questions, heldout)
        if args.command in ("all", "compile"):
            print("makna-eval: compile ...", flush=True)
            compile_section = run_compile_eval(runtime, questions, verbose=args.verbose)
        if args.command == "all":
            print("makna-eval: resolver ...", flush=True)
            resolver_section = run_resolver_eval(runtime, questions)
        settings = describe_settings(runtime)
    except (EvalSetupError, SearchError, EmbeddingError, ServiceError) as error:
        print(f"makna-eval: cannot run: {error}", file=sys.stderr)
        return EXIT_SETUP
    except (SQLAlchemyError, psycopg.Error) as error:
        # Driver text can carry the connection parameters
        # (docs/notes/database-error-text-carries-the-query-parameters.md): the class only.
        print(
            f"makna-eval: cannot run: the database failed ({type(error).__name__}); "
            "check MAKNA_DATABASE_URL and that the database is up",
            file=sys.stderr,
        )
        return EXIT_SETUP
    finally:
        if runtime is not None:
            runtime.dispose()
    partial: dict[str, Any] = {}
    if retrieval_section is not None:
        partial["retrieval"] = retrieval_section
    if compile_section is not None:
        partial["compile"] = compile_section
    results = gates.evaluate(partial, thresholds)
    document = report.build_report(
        args.command,
        settings,
        results,
        retrieval=retrieval_section,
        compile_section=compile_section,
        resolver=resolver_section,
    )
    out_dir = Path(args.out) if args.out else report.default_out_dir()
    json_path, md_path = report.write_report(document, out_dir)
    print_summary(results)
    print(f"makna-eval: wrote {md_path} and {json_path}")
    return gates.exit_code(results)


def print_summary(results: Sequence[gates.GateResult]) -> None:
    for result in results:
        value = "n/a" if result.value is None else f"{result.value:.3f}"
        status = "pass" if result.passed else "FAIL"
        print(f"  {status:4}  {result.label}: {value} (required {result.op} {result.threshold:g})")
        for entry in result.failures:
            print(f"          {entry}")


def tune_command(args: argparse.Namespace) -> int:
    """`tune`: the weight, glossary term weight, and `low` grids over the tuned split only; prints
    the setting the rule of `evals/tune.py` chooses and writes `tuning.md` and `tuning.json`."""
    try:
        thresholds = gates.load_gates()["retrieval"]
        questions, search_questions = tune.load_tuned_questions()
    except (gates.GateError, ValueError) as error:
        print(f"makna-eval: {error}", file=sys.stderr)
        return EXIT_SETUP
    runtime: Runtime | None = None
    try:
        runtime = open_runtime()
        tuner = tune.Tuner(
            runtime.engine,
            tune.QueryCache(runtime.provider),
            runtime.search,
            questions,
            search_questions,
            thresholds,
        )
        result = tune.tune(tuner, log=lambda message: print(f"makna-eval: {message}", flush=True))
    except (EvalSetupError, SearchError, EmbeddingError, ServiceError, RuntimeError) as error:
        print(f"makna-eval: cannot run: {error}", file=sys.stderr)
        return EXIT_SETUP
    except (SQLAlchemyError, psycopg.Error) as error:
        print(
            f"makna-eval: cannot run: the database failed ({type(error).__name__}); "
            "check MAKNA_DATABASE_URL and that the database is up",
            file=sys.stderr,
        )
        return EXIT_SETUP
    finally:
        if runtime is not None:
            runtime.dispose()
    out_dir = Path(args.out) if args.out else report.default_out_dir()
    _, md_path = tune.write_result(result, out_dir)
    chosen = result["chosen"]
    print(
        f"chosen: w_keyword {chosen['w_keyword']}, w_vector {chosen['w_vector']:g}, "
        f"glossary_term weight {chosen['glossary_term_weight']}, low {chosen['low']}"
    )
    print(f"makna-eval: wrote {md_path}")
    return EXIT_PASS


def freeze_command(args: argparse.Namespace) -> int:
    del args
    return freeze_module.main([])


def agent_report_command(args: argparse.Namespace) -> int:
    """Score a runs file and write `report.json` and `report.md` (next to it by default)."""
    from data.generator import DEFAULT_SEED  # `data/` is not needed by the other commands

    runs = Path(args.runs)
    try:
        golden = load_golden()
        # the scan looks for the customers of the data the runs were made on (conditions.json)
        run_conditions = read_runs(runs)[0].conditions
        seed, scale, data = resolve_for_report(
            runs, args.seed, args.scale, DEFAULT_SEED, run_conditions
        )
        scan = generated_scan(seed, scale)
        verify_stored_digest(data, scan)
        report, _, md_path = report_from_runs_file(
            runs,
            golden,
            scan,
            out_dir=Path(args.out) if args.out else None,
            seed=args.bootstrap_seed,
            clearances_path=Path(args.clearances) if args.clearances else None,
            data=data,
        )
    except (RunsFileError, SetupError, ValueError, OSError) as error:
        print(f"makna-eval: cannot report: {error}", file=sys.stderr)
        return EXIT_SETUP
    except Exception as error:  # the last resort: the class only, never its text
        print(f"makna-eval: stopped by an unexpected {type(error).__name__}", file=sys.stderr)
        return EXIT_SETUP
    from evals.agent.command import gate_exit, gate_line

    cleared = sum(report["exposures"][arm]["hits_cleared"] for arm in ("M", "R"))
    print(f"makna-eval: {cleared} hits cleared by clearances.toml")
    print(gate_line(report))
    print(f"makna-eval: wrote {md_path}")
    return gate_exit(report)


def agent_run_command(args: argparse.Namespace) -> int:
    from evals.agent.command import agent_command  # the harness is loaded only when it is used

    return agent_command(args)


COMMANDS: dict[str, Callable[[argparse.Namespace], int]] = {
    "all": evaluate_command,
    "retrieval": evaluate_command,
    "compile": evaluate_command,
    "tune": tune_command,
    "freeze": freeze_command,
    "agent-report": agent_report_command,
    "agent": agent_run_command,
}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="makna-eval", description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", metavar="<command>", required=True)
    for name, text in (
        ("all", "retrieval and compile evals, with the gates"),
        ("retrieval", "the retrieval eval only"),
        ("compile", "the compile correctness eval only"),
    ):
        command = commands.add_parser(name, help=text, description=text)
        command.add_argument("--out", help="report directory (default: evals/reports/<date>)")
        command.add_argument("--gates", help="gates file (default: evals/gates.toml)")
        command.add_argument(
            "--verbose",
            action="store_true",
            help="print engine error text and differing values to standard error "
            "(they can hold personal data: never in a shared log)",
        )
    tuning = commands.add_parser(
        "tune",
        help="grid over the search weights on the tuned split only (never the held-out one)",
        description="Choose the search weights by the rule of evals/tune.py, reading only the "
        "golden and search questions. Prints the setting; changes no file but the report.",
    )
    tuning.add_argument("--out", help="report directory (default: evals/reports/<date>)")
    scoring = commands.add_parser(
        "agent-report",
        help="build the agent comparison report from a runs file",
        description="Score a runs file (docs/EVALS.md section 5) and write report.json and "
        "report.md next to it. Calls no model and needs no database; the personal data scan "
        "generates the sample customers again from the seed and scale.",
    )
    scoring.add_argument("runs", help="the runs.jsonl of a run")
    scoring.add_argument("--out", help="report directory (default: the runs file's directory)")
    scoring.add_argument(
        "--seed",
        type=int,
        help="seed the sample data was generated with (default: the data generator's)",
    )
    scoring.add_argument(
        "--scale",
        type=float,
        help="scale the sample data was generated with (default 1.0; refused when it differs "
        "from the scale recorded in conditions.json next to the runs file)",
    )
    scoring.add_argument(
        "--bootstrap-seed", type=int, default=DEFAULT_BOOTSTRAP_SEED, help="seed of the bootstrap"
    )
    scoring.add_argument(
        "--clearances",
        help="clearances of short_fragment hits (default: clearances.toml next to the runs file; "
        "none when there is no such file)",
    )
    agent = commands.add_parser(
        "agent",
        help="run the agent comparison: Makna (arm M) against the raw schema (arm R)",
        description="Run the golden questions through a language model and append each run to "
        "<reports-dir>/<run-name>/runs.jsonl; write the report when every run is there. Rerun "
        "the same command to resume. Settings come from the environment (GEMINI_API_KEY, "
        "MAKNA_URL, MAKNA_EVAL_TOKEN, MAKNA_ENGINE_URL) and evals/agent.toml; there is no "
        "option for a key or a token.",
    )
    agent.add_argument("--run-name", required=True, help="letters, digits, - and _ (the directory)")
    agent.add_argument(
        "--quick",
        action="store_true",
        help="G01 to G20, one run per arm (finds harness, prompt and quota problems)",
    )
    agent.add_argument(
        "--model",
        choices=("gemini", "fake"),
        default="gemini",
        help="gemini: the provider of evals/agent.toml; fake: a scripted model, no network, "
        "for a dry run",
    )
    agent.add_argument("--config", help="settings file (default: evals/agent.toml)")
    agent.add_argument(
        "--reports-dir", help="where run directories go (default: evals/reports/agent)"
    )
    agent.add_argument(
        "--seed",
        type=int,
        help="seed the sample data was generated with (default: the generator's)",
    )
    agent.add_argument(
        "--scale",
        type=float,
        help="scale the sample data was generated with (default 1.0; refused when it differs "
        "from the scale recorded in conditions.json next to the runs file)",
    )
    agent.add_argument(
        "--bootstrap-seed", type=int, default=DEFAULT_BOOTSTRAP_SEED, help="seed of the bootstrap"
    )
    commands.add_parser(
        "freeze",
        help="rewrite evals/golden/expected/ from the reference SQL",
        description="Rewrite the expected CSVs from the reference SQL (needs MAKNA_ENGINE_URL).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return COMMANDS[args.command](args)
