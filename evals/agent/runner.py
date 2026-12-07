"""Running the questions and keeping the runs file (docs/EVALS.md section 5.5).

`run_all` plays every wanted (question, arm, run index) that the runs file does not hold yet, in
the order question, run index, arm, and appends each finished run as one line the moment it ends
(written, flushed and synced), so a stop at any time loses at most the run in progress.

**Resuming.** Run it again with the same run directory: the finished runs are skipped, and the
last line is dropped when it is cut off (it has no end of line: the process stopped inside the
write), and that run is made again. A line that is complete but invalid is an error, not a cut. A
runs file made under other conditions (model id, prompt, tools, golden set, generation settings),
or holding runs that this mode does not want (a full run restarted with `--quick`), is refused
before any model call.

**Stopping cleanly.** `DailyCapReached` from the model ends the loop. The run in progress is
dropped (it is made again on resume) and every finished run stays in the file. A `SetupError` in
the middle of a run (a key that was revoked) drops it the same way and then stops the command. The
dropped run's tool calls so far are appended to `discarded.jsonl`, because their results already
went to the provider: the report scans them and counts their exposures (docs/EVALS.md 5.3).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from evals.agent import files
from evals.agent.conditions import Conditions, check_manifest
from evals.agent.golden import Golden
from evals.agent.loop import run_question
from evals.agent.model import TOOL_LIMIT, DailyCapReached, Model, SetupError
from evals.agent.record import (
    ARMS,
    DISCARDED_FILE,
    FULL_RUNS,
    RUN_SCHEMA,
    RunRecord,
    RunsFileError,
    TokenCounts,
    dump_line,
    parse_lines,
)
from evals.agent.tools import Toolbox

RUNS_FILE = "runs.jsonl"
QUICK_QUESTIONS = 20


@dataclass(frozen=True)
class Arm:
    """What one arm needs to run a question."""

    toolbox: Toolbox
    system: str


@dataclass
class RunSummary:
    wanted: int
    already_done: int
    executed: int = 0
    harness_errors: int = 0
    tool_limit_runs: int = 0
    """Runs in which the agent went past the tool limit: not harness errors."""
    stopped: DailyCapReached | None = None
    messages: list[str] = field(default_factory=list)

    @property
    def complete(self) -> bool:
        return self.stopped is None and self.already_done + self.executed == self.wanted


def plan(golden: Golden, *, quick: bool) -> list[tuple[str, str, int]]:
    """The runs wanted, in the order they are made."""
    questions = golden.order[:QUICK_QUESTIONS] if quick else golden.order
    runs = 1 if quick else FULL_RUNS
    return [(q, arm, i) for q in questions for i in range(runs) for arm in ARMS]


def valid_run_name(name: str) -> bool:
    """Letters, digits, `-` and `_`: no path separator, no dot, so no `..`."""
    return (
        bool(name)
        and len(name) <= 64
        and all(c.isascii() and (c.isalnum() or c in "-_") for c in name)
    )


def read_finished(runs_path: Path, conditions: Conditions) -> list[RunRecord]:
    """The finished runs of `runs_path`, after dropping a cut-off last line (the file is cut back
    to its last complete line). Raises `SetupError` for a file made under other conditions."""
    files.check_not_link(runs_path)
    if not runs_path.exists():
        return []
    data = files.read_bytes(runs_path)
    cut = bool(data) and not data.endswith(b"\n")
    if cut:
        data = data[: data.rfind(b"\n") + 1]
    try:
        records = parse_lines(data.decode("utf-8").splitlines())
    except (RunsFileError, UnicodeDecodeError) as error:
        raise SetupError(f"the runs file cannot be resumed: {error}") from None
    for record in records:
        if record.model_id != conditions.model_id:
            raise SetupError(
                "the runs file was made with another model id; a report never mixes "
                "conditions. Use a new --run-name."
            )
        if record.prompt_hash != conditions.prompt_hash:
            raise SetupError(
                "the runs file was made with another prompt; a report never mixes conditions. "
                "Use a new --run-name."
            )
        if record.conditions != conditions.hash:
            raise SetupError(
                "the runs file was made with other tools or another golden set; a report never "
                "mixes conditions. Use a new --run-name."
            )
    if cut:  # only a file that has been validated is cut back to its last complete line
        files.write_atomic(runs_path, data)
    return records


def _append(path: Path, record: RunRecord) -> None:
    files.append_line(path, dump_line(record).encode("utf-8") + b"\n")


DISCARDED_MARK = "discarded"


def _keep_discarded(
    run_dir: Path,
    question: str,
    arm: str,
    index: int,
    conditions: Conditions,
    stopped: Exception,
) -> None:
    """The run in progress when the command stops is not a run (it is made again on resume), but
    its tool results already went to the provider. Its tool calls are appended to
    `discarded.jsonl`, which the report scans (WP-22B safety review M5)."""
    partial = getattr(stopped, "partial_outcome", None)
    if partial is None or not partial.tool_calls:
        return
    record = RunRecord.model_validate(
        {
            "schema": RUN_SCHEMA,
            "question": question,
            "arm": arm,
            "run": index,
            "model_id": conditions.model_id,
            "prompt_hash": conditions.prompt_hash,
            "conditions": conditions.hash,
            "tool_calls": partial.tool_calls,
            "tokens": TokenCounts(input=partial.input_tokens, output=partial.output_tokens),
            "reply": "",
            "harness_error": DISCARDED_MARK,
        }
    )
    files.append_line(run_dir / DISCARDED_FILE, dump_line(record).encode("utf-8") + b"\n")


def run_all(
    run_dir: Path,
    golden: Golden,
    model: Model,
    arms: Mapping[str, Arm],
    conditions: Conditions,
    *,
    quick: bool,
    progress: Callable[[str], None] = lambda text: None,
) -> RunSummary:
    """Make the runs the file lacks. Raises `SetupError` before any model call when the directory
    holds runs of other conditions or of another mode."""
    run_dir.mkdir(parents=True, exist_ok=True)
    wanted = plan(golden, quick=quick)
    wanted_keys = set(wanted)
    check_manifest(run_dir, conditions)
    runs_path = run_dir / RUNS_FILE
    done = read_finished(runs_path, conditions)
    outside = [r for r in done if r.key not in wanted_keys]
    if outside:
        raise SetupError(
            f"the runs file holds {len(outside)} run(s) that this mode does not want (a full "
            "run restarted with --quick?); use a new --run-name"
        )
    finished = {r.key for r in done}
    summary = RunSummary(wanted=len(wanted), already_done=len(finished))
    for question, arm, index in wanted:
        if (question, arm, index) in finished:
            continue
        setup = arms[arm]
        label = f"{question}/{arm}/{index}"
        try:
            outcome = run_question(
                model,
                setup.toolbox,
                setup.system,
                golden[question].question.question,
                label=label,
            )
        except (DailyCapReached, SetupError) as stopped:
            _keep_discarded(run_dir, question, arm, index, conditions, stopped)
            if isinstance(stopped, DailyCapReached):
                summary.stopped = stopped
                return summary
            raise
        record = RunRecord.model_validate(
            {
                "schema": RUN_SCHEMA,
                "question": question,
                "arm": arm,
                "run": index,
                "model_id": conditions.model_id,
                "prompt_hash": conditions.prompt_hash,
                "conditions": conditions.hash,
                "tool_calls": outcome.tool_calls,
                "tokens": TokenCounts(input=outcome.input_tokens, output=outcome.output_tokens),
                "reply": outcome.reply,
                "harness_error": outcome.harness_error,
            }
        )
        _append(runs_path, record)
        summary.executed += 1
        if outcome.harness_error == TOOL_LIMIT:
            summary.tool_limit_runs += 1
        elif outcome.harness_error:
            summary.harness_errors += 1
        progress(
            f"{label}: {outcome.harness_error or 'finished'} "
            f"({len(outcome.tool_calls)} tool calls, "
            f"{outcome.input_tokens + outcome.output_tokens} tokens)"
        )
    return summary
