"""WP-22B acceptance 5: the CI agent job runs on manual trigger only, in quick mode, and is skipped
with a clear message when no `GEMINI_API_KEY` secret is configured. This is checked from the file:
a workflow cannot be run from here, and the job has never run on GitHub."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github" / "workflows" / "agent-eval.yml"
SKIP_MESSAGE = "GEMINI_API_KEY is not configured; the agent eval was skipped"


@pytest.fixture(scope="module")
def workflow() -> dict[str, Any]:
    data = yaml.safe_load(WORKFLOW.read_text())
    assert isinstance(data, dict)
    return data


def steps(workflow: dict[str, Any]) -> list[dict[str, Any]]:
    return list(workflow["jobs"]["agent-eval"]["steps"])


def test_the_job_is_only_on_manual_trigger_and_can_only_read_the_repository(
    workflow: dict[str, Any],
) -> None:
    raw: dict[Any, Any] = workflow
    triggers = raw[True] if True in raw else raw["on"]  # YAML 1.1 reads the key `on` as True
    assert set(triggers) == {"workflow_dispatch"}
    assert workflow["permissions"] == {"contents": "read"}
    assert set(workflow["jobs"]) == {"agent-eval"}
    assert isinstance(workflow["jobs"]["agent-eval"]["timeout-minutes"], int)


def test_the_existing_ci_workflow_does_not_mention_the_agent_eval() -> None:
    ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
    assert "agent" not in ci.lower() and "GEMINI" not in ci


def test_without_the_secret_the_job_says_so_and_runs_nothing_else(workflow: dict[str, Any]) -> None:
    all_steps = steps(workflow)
    gate = all_steps[0]
    assert gate["id"] == "key" and SKIP_MESSAGE in gate["run"]
    assert "configured=false" in gate["run"] and "$GITHUB_STEP_SUMMARY" in gate["run"]
    for step in all_steps[1:]:
        assert "steps.key.outputs.configured == 'true'" in step["if"], step.get("name")


def test_the_key_is_only_ever_an_env_entry_of_a_step_and_is_never_echoed_or_in_a_command(
    workflow: dict[str, Any],
) -> None:
    text = WORKFLOW.read_text()
    assert text.count("secrets.GEMINI_API_KEY") == 2  # the check and the run, nothing else
    for step in steps(workflow):
        uses_secret = "secrets.GEMINI_API_KEY" in yaml.safe_dump(step)
        if uses_secret:
            assert step["env"] == {
                **{k: v for k, v in step["env"].items() if k != "GEMINI_API_KEY"},
                "GEMINI_API_KEY": "${{ secrets.GEMINI_API_KEY }}",
            }
        run = step.get("run", "")
        if "GEMINI_API_KEY" in run:
            # read only to test that it is set, never printed or passed on a command line
            assert re.search(r'\[ -n "\$GEMINI_API_KEY" \]', run)
            assert not re.search(r"echo[^\n]*\$\{?GEMINI_API_KEY", run)
    assert "env:" not in text.split("jobs:")[0]  # no workflow-level env that holds it
    assert "GEMINI_API_KEY" not in yaml.safe_dump(workflow["jobs"]["agent-eval"].get("env", {}))


def test_the_eval_token_and_the_throwaway_secrets_are_masked_before_they_are_used(
    workflow: dict[str, Any],
) -> None:
    by_name = {s.get("name", ""): s for s in steps(workflow)}
    token_step = by_name["Create the eval user and its token"]["run"]
    assert token_step.index("::add-mask::$token") < token_step.index("MAKNA_EVAL_TOKEN=")
    assert token_step.index("::add-mask::$password") < token_step.index("makna user create")
    assert "--email agent-eval@eval.example" in token_step and "--role viewer" in token_step
    assert "--name agent-eval" in token_step and "--password-stdin" in token_step
    assert "::add-mask::$key" in by_name["Generate a throwaway application secret"]["run"]


def test_the_run_is_quick_mode_with_the_sample_database_read_only_and_uploads_the_directory(
    workflow: dict[str, Any],
) -> None:
    by_name = {s.get("name", ""): s for s in steps(workflow)}
    run = by_name["Quick agent run (20 questions, 1 run per arm)"]
    assert "python -m evals agent --quick --run-name" in run["run"]
    assert "lending_reader" in run["env"]["MAKNA_ENGINE_URL"]
    assert "--model" not in run["run"]  # the real provider
    # a stop on the daily cap (exit code 3) says so, and still fails the job
    assert '"$code" -eq 3' in run["run"] and "Daily request cap reached" in run["run"]
    assert 'exit "$code"' in run["run"]
    comments = WORKFLOW.read_text().split("name: Agent eval (manual)")[0]
    assert "evals/agent.toml to the tier of the key" in comments and "about 250 model" in comments
    upload = by_name["Upload the run directory"]
    assert upload["uses"].startswith("actions/upload-artifact@") and upload["if"].startswith(
        "always()"
    )
    assert upload["with"]["path"] == "evals/reports/agent/quick-${{ github.run_id }}"
    assert "docker compose -f deploy/docker-compose.yml down -v" in by_name["Stop the stack"]["run"]


def test_the_actions_are_pinned_by_commit_and_the_job_waits_for_an_environment(
    workflow: dict[str, Any],
) -> None:
    for step in steps(workflow):
        used = step.get("uses")
        if used:
            assert re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", used), used
    text = WORKFLOW.read_text()
    assert len(re.findall(r"@[0-9a-f]{40} # v\d+", text)) == 3  # the tag is in a comment
    assert workflow["jobs"]["agent-eval"]["environment"] == "agent-eval"
    comments = (
        text.split("name: Agent eval (manual)")[0] + text.split("name: Quick agent run")[1][:900]
    )
    assert "limited to the `main` branch" in comments and "required" in comments
    assert "reviewer" in comments and "pinned by commit SHA" in comments
