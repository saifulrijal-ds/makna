"""WP-22B: arm R's tools read the committed catalog (docs/SAMPLE_DOMAIN.md section 6.1) and the
MCP settings of arm M (docs/EVALS.md section 5.1). No database: `run_sql` is not called here."""

from __future__ import annotations

import json
from typing import Any

import pytest
import yaml

from evals.agent.mcp_arm import endpoint_from
from evals.agent.model import SetupError
from evals.agent.raw import CATALOG_FILE, DECLARATIONS, RawToolbox
from evals.agent.tools import RUN_SQL, SqlTool


@pytest.fixture(scope="module")
def toolbox() -> RawToolbox:
    return RawToolbox(SqlTool("postgresql://unused.invalid/db"))


def call(box: RawToolbox, tool: str, /, **arguments: Any) -> Any:
    return json.loads(box.call(tool, arguments))


def test_arm_r_has_exactly_three_tools_and_shares_run_sql_with_arm_m() -> None:
    assert [d.name for d in DECLARATIONS] == ["list_tables", "describe_table", "run_sql"]
    assert DECLARATIONS[2] is RUN_SQL
    assert "makna" not in " ".join(d.description.lower() for d in DECLARATIONS)


def test_list_tables_gives_the_nine_tables_with_the_catalog_descriptions(
    toolbox: RawToolbox,
) -> None:
    tables = {t["table"]: t["description"] for t in call(toolbox, "list_tables")}
    assert len(tables) == 9 and all(name.startswith("core.") for name in tables)
    # the deliberate defects of docs/SAMPLE_DOMAIN.md section 6.1 are what the agent sees
    assert tables["core.loan_applications"] == "LOS extract"
    assert tables["core.installment_schedules"] == ""
    assert tables["core.collection_actions"] == ""
    assert tables["core.contract_monthly_snapshots"] == "Data bulanan kontrak"
    assert tables["core.branches"] == "Branch offices, one row per branch."


def test_describe_table_gives_name_type_and_description_of_every_column(
    toolbox: RawToolbox,
) -> None:
    contracts = call(toolbox, "describe_table", name="contracts")
    by_name = {c["name"]: c for c in contracts["columns"]}
    assert set(by_name["servicing_branch_id"]) == {"name", "type", "description"}
    assert by_name["servicing_branch_id"]["description"] == "Cabang"
    assert by_name["disbursement_date"]["description"] == "Tanggal pencairan dana"
    snapshots = call(toolbox, "describe_table", name="contract_monthly_snapshots")
    columns = {c["name"]: c for c in snapshots["columns"]}
    assert (
        columns["days_past_due"]["description"] == "DPD"
        and columns["collectibility"]["description"] == "Kol"
    )
    actions = call(toolbox, "describe_table", name="collection_actions")
    assert actions["description"] == "" and {c["description"] for c in actions["columns"]} == {""}


def test_every_description_comes_from_the_committed_catalog_file(toolbox: RawToolbox) -> None:
    catalog = yaml.safe_load(CATALOG_FILE.read_text())
    assert CATALOG_FILE.parts[-3:] == ("data", "catalog", "lending.catalog.yaml")
    for dataset in catalog["datasets"]:
        shown = call(toolbox, "describe_table", name=dataset["name"])
        assert shown["description"] == dataset.get("description", "")
        assert [(c["name"], c.get("description", "")) for c in shown["columns"]] == [
            (c["name"], c.get("description", "")) for c in dataset["columns"]
        ]
        assert [c["type"] for c in shown["columns"]] == [
            c.get("native_type") or c["data_type"] for c in dataset["columns"]
        ]


def test_the_catalogs_tags_are_not_shown(toolbox: RawToolbox) -> None:
    text = toolbox.call("describe_table", {"name": "customers"})
    assert "PII" not in text and "tags" not in text and "owners" not in text


@pytest.mark.parametrize(
    "name", ["contracts", "core.contracts", "lending.core.contracts", "CONTRACTS", ' "contracts" ']
)
def test_a_table_may_be_named_with_its_schema_and_database_or_in_capitals(
    toolbox: RawToolbox, name: str
) -> None:
    assert call(toolbox, "describe_table", name=name)["table"] == "core.contracts"


@pytest.mark.parametrize("name", ["nope", "", "other.contracts", "core.", "a.b.c.d", None, 7])
def test_describe_table_of_an_unknown_name_is_a_short_error_result_not_an_exception(
    toolbox: RawToolbox, name: Any
) -> None:
    body = call(toolbox, "describe_table", name=name)
    assert set(body) == {"error"} and "list_tables" in body["error"]
    assert "error" in call(toolbox, "describe_table")


def test_an_unknown_tool_is_an_error_result(toolbox: RawToolbox) -> None:
    assert "error" in call(toolbox, "makna_search", query="x")


# --- the settings of arm M ---


def test_the_endpoint_comes_from_makna_url_and_makna_eval_token() -> None:
    env = {"MAKNA_URL": "http://localhost:8000/", "MAKNA_EVAL_TOKEN": "tok-123"}
    assert endpoint_from(env) == ("http://localhost:8000/mcp", "tok-123")
    assert endpoint_from({**env, "MAKNA_URL": "https://makna.example/mcp"})[0] == (
        "https://makna.example/mcp"
    )
    # the bridge's own variable is not read
    with pytest.raises(SetupError, match="MAKNA_EVAL_TOKEN not set"):
        endpoint_from({"MAKNA_URL": "http://localhost:8000", "MAKNA_TOKEN": "tok"})


@pytest.mark.parametrize(
    ("env", "message"),
    [
        ({}, "MAKNA_URL and MAKNA_EVAL_TOKEN not set"),
        ({"MAKNA_URL": "http://localhost:1"}, "MAKNA_EVAL_TOKEN not set"),
        ({"MAKNA_EVAL_TOKEN": "t"}, "MAKNA_URL not set"),
        ({"MAKNA_URL": "http://makna.example", "MAKNA_EVAL_TOKEN": "t"}, "https://"),
        ({"MAKNA_URL": "ftp://x", "MAKNA_EVAL_TOKEN": "t"}, "http:// or https://"),
        ({"MAKNA_URL": "http://u:p@localhost:1", "MAKNA_EVAL_TOKEN": "t"}, "user name"),
        ({"MAKNA_URL": "http://localhost:1", "MAKNA_EVAL_TOKEN": "a b"}, "MAKNA_EVAL_TOKEN holds"),
    ],
)
def test_a_missing_or_unusable_setting_names_the_variable(
    env: dict[str, str], message: str
) -> None:
    with pytest.raises(SetupError, match=message) as error:
        endpoint_from(env)
    assert "MAKNA_TOKEN" not in str(error.value)
