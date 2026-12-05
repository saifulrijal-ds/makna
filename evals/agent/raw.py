"""Arm R: the raw schema (docs/EVALS.md section 5.1).

`list_tables`, `describe_table` and `run_sql`. What the catalog holds is all the agent learns of
the business: the table and column descriptions of the committed catalog export
(`data/catalog/lending.catalog.yaml`, the realistic catalog of docs/SAMPLE_DOMAIN.md section 6.1:
most are good, some are missing, vague, abbreviated or in Indonesian). They are read from that
file, not written here. Tags and owners are not shown: the section asks for columns, types and
descriptions only.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from evals.agent.model import ToolDecl
from evals.agent.tools import RUN_SQL, SCHEMA, SqlTool, error_result
from makna.catalog.file import FileConnector
from makna.model.catalog import CatalogDataset

CATALOG_FILE = Path(__file__).resolve().parents[2] / "data" / "catalog" / "lending.catalog.yaml"

LIST_TABLES = ToolDecl(
    name="list_tables",
    description=(
        "List the tables of the database (schema core) with the description the data catalog "
        "holds for each. A description can be empty."
    ),
    parameters={"type": "object", "properties": {}},
)
DESCRIBE_TABLE = ToolDecl(
    name="describe_table",
    description=(
        "Show the columns of one table: name, type, and the description the data catalog holds "
        "for the column (it can be empty). Takes the table name, for example contracts."
    ),
    parameters={
        "type": "object",
        "properties": {"name": {"type": "string", "description": "A table name."}},
        "required": ["name"],
    },
)
DECLARATIONS = (LIST_TABLES, DESCRIBE_TABLE, RUN_SQL)


def _dumps(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


class RawToolbox:
    """The tools of arm R over one catalog export and one `run_sql`."""

    declarations = DECLARATIONS

    def __init__(self, sql: SqlTool, catalog_file: Path = CATALOG_FILE) -> None:
        self._sql = sql
        self._datasets: dict[str, CatalogDataset] = {
            dataset.name: dataset for dataset in FileConnector(catalog_file).list_datasets()
        }

    def _table_name(self, value: object) -> str:
        """`contracts` from `contracts`, `core.contracts` or `lending.core.contracts`."""
        text = str(value).strip().strip('"').lower()
        parts = [p.strip('"') for p in text.split(".")]
        if len(parts) > 1 and parts[-2] != SCHEMA:
            return text
        return parts[-1]

    def call(self, name: str, arguments: dict[str, Any]) -> str:
        if name == "list_tables":
            return _dumps(
                [
                    {"table": f"{SCHEMA}.{dataset.name}", "description": dataset.description}
                    for dataset in self._datasets.values()
                ]
            )
        if name == "describe_table":
            table = self._table_name(arguments.get("name", ""))
            dataset = self._datasets.get(table)
            if dataset is None:
                return error_result(f"there is no table named {table!r}; call list_tables")
            return _dumps(
                {
                    "table": f"{SCHEMA}.{dataset.name}",
                    "description": dataset.description,
                    "columns": [
                        {
                            "name": column.name,
                            "type": column.native_type or column.data_type,
                            "description": column.description,
                        }
                        for column in dataset.columns
                    ],
                }
            )
        if name == "run_sql":
            return self._sql.call(arguments)
        return error_result(f"there is no tool named {name!r}")
