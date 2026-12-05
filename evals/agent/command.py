"""`python -m evals agent`: run the agent comparison (docs/EVALS.md section 5.5, 6).

    agent --run-name NAME [--quick] [--model gemini|fake] [--config FILE] [--reports-dir DIR]
          [--seed N] [--scale X] [--bootstrap-seed N]

The runs go to `<reports-dir>/<NAME>/runs.jsonl` (default `evals/reports/agent`), one line each as
it ends; the report of WP-22 is written next to it when every wanted run is there. Rerun the same
command to resume.

Settings come from the environment only: `GEMINI_API_KEY` (the real provider), `MAKNA_URL` and
`MAKNA_EVAL_TOKEN` (arm M: the Makna server and the token of the eval user), `MAKNA_ENGINE_URL`
(the sample database, a read-only role). `evals/agent.toml` holds the model id and the limits.

Exit codes: 0 done, 1 done and the gate of a full run failed, 2 the command cannot run (a missing
or refused setting, an unknown model, other conditions under this run name), 3 stopped by the
daily request cap (the finished runs are kept; resume with the same command).
"""

from __future__ import annotations

import argparse
import datetime
import logging
import os
import random
import sys
from collections import Counter
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx

from evals.agent import files
from evals.agent.conditions import Conditions, make_conditions
from evals.agent.config import CONFIG_FILE, AgentConfig, load_config
from evals.agent.dataset import check_against_engine, resolve_for_report
from evals.agent.fake import MODEL_ID as FAKE_MODEL_ID
from evals.agent.fake import ScriptedModel
from evals.agent.gemini import KEY_VARIABLE, GeminiModel, check_key
from evals.agent.golden import Golden, load_golden
from evals.agent.limiter import Clock, RateLimiter
from evals.agent.mcp_arm import MaknaToolbox, McpSession, check_tools, endpoint_from
from evals.agent.model import TOOL_LIMIT, DailyCapReached, Model, SetupError
from evals.agent.prompt import system_prompt
from evals.agent.raw import RawToolbox
from evals.agent.record import RunsFileError, read_runs
from evals.agent.report import report_from_runs_file
from evals.agent.runner import RUNS_FILE, Arm, run_all, valid_run_name
from evals.agent.scan import generated_scan
from evals.agent.tools import SqlTool
from makna.mcp.bridge import _ClassOnlyHandler as _ClassOnly

EXIT_PASS, EXIT_GATE, EXIT_SETUP, EXIT_CAP = 0, 1, 2, 3  # see the module docstring
ENGINE_VARIABLE = "MAKNA_ENGINE_URL"
REPORTS_DIR = Path(__file__).resolve().parents[1] / "reports" / "agent"
RESUME_HINT = "uv run python -m evals agent --run-name {name}{quick}{model}"

log = logging.getLogger("evals.agent")


class _Stderr(logging.Handler):
    """The harness's own log lines (a retry, a wait) on standard error, as one line each: the
    message only, never an exception, a traceback or an argument that was not already in the
    message. It looks `sys.stderr` up when it prints, so it follows a redirected stream."""

    def emit(self, record: logging.LogRecord) -> None:
        print(f"makna-eval: {record.getMessage()}", file=sys.stderr)


@contextmanager
def _libraries_quiet() -> Iterator[None]:
    """Keep the HTTP libraries at their warnings while the command runs (their info lines name
    URLs and are not wanted in a log), and show the harness's own lines on standard error."""
    handler = _Stderr()
    log.addHandler(handler)
    previous = {name: logging.getLogger(name).level for name in _LIBRARY_LOGGERS}
    previous_level = log.level
    log.setLevel(logging.INFO)
    for name in _LIBRARY_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)
    # sqlglot prints the model's SQL when it cannot read it; the MCP SDK can quote what the server
    # sent. The SDK's lines go through the bridge's class-only handler (level and logger, never
    # the text), and sqlglot is silent.
    sdk = logging.getLogger("mcp")
    kept = (list(sdk.handlers), sdk.propagate)
    sdk.handlers, sdk.propagate = [_ClassOnly(logging.WARNING)], False
    sql_logger = logging.getLogger("sqlglot")
    sql_level = sql_logger.level
    sql_logger.setLevel(logging.CRITICAL + 1)
    try:
        yield
    finally:
        sql_logger.setLevel(sql_level)
        sdk.handlers, sdk.propagate = kept
        for name, level in previous.items():
            logging.getLogger(name).setLevel(level)
        log.setLevel(previous_level)
        log.removeHandler(handler)


_LIBRARY_LOGGERS = ("httpx", "httpcore", "httpx2", "httpcore2", "mcp")


def _model(
    args: argparse.Namespace,
    env: Mapping[str, str],
    config: AgentConfig,
    run_dir: Path,
    transport: httpx.BaseTransport | None,
    clock: Clock | None,
    rng: random.Random | None,
) -> tuple[Model, str, dict[str, object]]:
    """The model, its id for the records, and the generation settings that are conditions."""
    if args.model == "fake":
        return ScriptedModel(), FAKE_MODEL_ID, {}
    key = check_key(env.get(KEY_VARIABLE))
    limiter = RateLimiter(config.limits, state_path=run_dir / "limiter.json", clock=clock)
    model = GeminiModel(
        model_id=config.model.id,
        api_key=key,
        limiter=limiter,
        transport=transport,
        rng=rng,
        temperature=config.model.temperature,
        max_output_tokens=config.model.max_output_tokens,
        thinking_level=config.model.thinking_level,
        timeout_seconds=config.model.timeout_seconds,
    )
    return model, config.model.id, dict(config.model.settings())


def _resume_hint(args: argparse.Namespace) -> str:
    return RESUME_HINT.format(
        name=args.run_name,
        quick=" --quick" if args.quick else "",
        model=" --model fake" if args.model == "fake" else "",
    )


def _stopped(
    args: argparse.Namespace, stop: DailyCapReached, runs: Path, done: int, wanted: int
) -> int:
    cap = (
        f"the daily request cap of {stop.cap} requests"
        if stop.cap
        else "the provider's daily quota"
    )
    when = (
        " after "
        + datetime.datetime.fromtimestamp(stop.resume_after, datetime.UTC).strftime(
            "%Y-%m-%d %H:%M UTC"
        )
        if stop.resume_after
        else " later (the provider's quota resets once a day)"
    )
    print(
        f"makna-eval: stopped: {cap} is used up. {done} of {wanted} runs are finished and kept "
        f"in {runs}.\nResume{when} with the same command:\n  {_resume_hint(args)}",
        file=sys.stderr,
    )
    return EXIT_CAP


def run_agent(
    args: argparse.Namespace,
    env: Mapping[str, str],
    *,
    transport: httpx.BaseTransport | None = None,
    clock: Clock | None = None,
    rng: random.Random | None = None,
) -> int:
    if not valid_run_name(args.run_name):
        raise SetupError("--run-name must be 1 to 64 letters, digits, - or _")
    if args.quick and args.run_name.startswith("full-"):
        raise SetupError(
            "a run name that starts with full- is for a full run (its directory is committed); "
            "use another name for --quick"
        )
    config = load_config(Path(args.config) if args.config else CONFIG_FILE)
    reports_dir = Path(args.reports_dir) if args.reports_dir else REPORTS_DIR
    run_dir = reports_dir / args.run_name
    # before anything is created or written: the runs file, the run directory, the reports directory
    files.check_not_link(run_dir / RUNS_FILE)
    files.check_not_link(run_dir)
    model, model_id, settings = _model(args, env, config, run_dir, transport, clock, rng)

    engine_url = env.get(ENGINE_VARIABLE, "").strip()
    if not engine_url:
        raise SetupError(f"{ENGINE_VARIABLE} is not set")
    sql = SqlTool(engine_url)
    sql.check_engine_role()
    endpoint, token = endpoint_from(env)
    try:
        golden: Golden = load_golden()
    except (ValueError, OSError) as error:
        raise SetupError(f"cannot load the golden set ({type(error).__name__})") from None
    from data.generator import DEFAULT_SEED  # `data/` is needed only here

    seed = DEFAULT_SEED if args.seed is None else args.seed
    scale = 1.0 if args.scale is None else args.scale
    scan = generated_scan(seed, scale)
    # before any model call: the scan must look for the customers that are in the database
    data = check_against_engine(seed, scale, scan, sql)

    with McpSession(endpoint, token) as session:
        check_tools(session)
        makna = MaknaToolbox(session, sql)
        raw = RawToolbox(sql)
        conditions: Conditions = make_conditions(
            model_id,
            {"M": makna.declarations, "R": raw.declarations},
            makna.instructions,
            settings,
            data=data,
        )
        arms = {
            "M": Arm(makna, system_prompt("M", server_instructions=makna.instructions)),
            "R": Arm(raw, system_prompt("R")),
        }
        kind = "quick" if args.quick else "full"
        print(f"makna-eval: agent {kind} run '{args.run_name}' with model {model_id}", flush=True)
        summary = run_all(
            run_dir,
            golden,
            model,
            arms,
            conditions,
            quick=args.quick,
            progress=lambda line: print(f"  {line}", flush=True),
        )
    runs_path = run_dir / RUNS_FILE
    done = summary.already_done + summary.executed
    if summary.stopped is not None:
        return _stopped(args, summary.stopped, runs_path, done, summary.wanted)
    print(
        f"makna-eval: {summary.executed} runs made now, {summary.already_done} were finished "
        f"before; harness errors: {summary.harness_errors}; runs past the tool limit: "
        f"{summary.tool_limit_runs}"
    )
    _, _, report_data = resolve_for_report(runs_path, args.seed, args.scale, DEFAULT_SEED)
    report, _, md_path = report_from_runs_file(
        runs_path, golden, scan, seed=args.bootstrap_seed, data=report_data
    )
    errors = Counter(
        r.harness_error for r in read_runs(runs_path) if r.harness_error not in ("", TOOL_LIMIT)
    )
    if errors:
        listing = ", ".join(f"{k}: {v}" for k, v in sorted(errors.items()))
        print(
            f"makna-eval: runs that ended in a harness error ({listing}); a quick run counts as "
            "complete only with none (docs/EVALS.md section 5.5)"
        )
    cleared = sum(report["exposures"][arm]["hits_cleared"] for arm in ("M", "R"))
    print(f"makna-eval: {cleared} hits cleared by clearances.toml")
    print(gate_line(report))
    print(f"makna-eval: wrote {md_path}")
    return gate_exit(report)


def gate_line(report: dict[str, Any]) -> str:
    """`mode: full; gate: pass`, and `gate: pass (FLAGGED: ...)` when harness errors remain."""
    gate = report["gate"]
    state = "not stated" if not gate["stated"] else ("pass" if gate["passed"] else "fail")
    if gate.get("unchecked"):
        state += " (the scan was not checked against the data; exit 2)"
    if gate["stated"] and gate["flagged"]:
        state += f" (FLAGGED: {gate['flag']})"
    return f"mode: {report['mode']}; gate: {state}"


def gate_exit(report: dict[str, Any]) -> int:
    """1 when the gate of a full run failed or is flagged (a flagged pass is not a pass), 2 when
    the full report could not be checked against the data (it states no gate result)."""
    gate = report["gate"]
    if gate.get("unchecked"):
        return EXIT_SETUP
    if gate["stated"] and (not gate["passed"] or gate["flagged"]):
        return EXIT_GATE
    return EXIT_PASS


def agent_command(
    args: argparse.Namespace,
    *,
    environ: Mapping[str, str] | None = None,
    transport: httpx.BaseTransport | None = None,
    clock: Clock | None = None,
    rng: random.Random | None = None,
) -> int:
    """The `agent` command. Prints for the operator and returns the exit code; a failure that
    stops it is one line naming the setting, never a value, a URL, or an exception's text."""
    env = os.environ if environ is None else environ
    with _libraries_quiet():
        try:
            return run_agent(args, env, transport=transport, clock=clock, rng=rng)
        except SetupError as error:
            print(f"makna-eval: cannot run: {error}", file=sys.stderr)
            return EXIT_SETUP
        except RunsFileError as error:
            print(f"makna-eval: cannot report: {error}", file=sys.stderr)
            return EXIT_SETUP
        except Exception as error:  # the last resort: the class only, never its text
            print(f"makna-eval: stopped by an unexpected {type(error).__name__}", file=sys.stderr)
            return EXIT_SETUP
