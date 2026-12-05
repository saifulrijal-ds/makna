"""WP-22B safety review M8: the reader role of the stack is hardened against what a read-only
transaction does not stop. The stack itself is not started here (no Docker); the stack job of CI
runs the script, and `tests/integration/test_eval_agent_sql.py` applies its statements to a
scratch database."""

from __future__ import annotations

from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "deploy" / "postgres-init" / "01-roles.sh"


def test_the_reader_has_a_temp_file_limit_and_nobody_can_emit_logical_messages() -> None:
    text = SCRIPT.read_text()
    assert "ALTER ROLE lending_reader SET temp_file_limit = '256MB';" in text
    # no argument list is named: PostgreSQL 17 has fewer forms of the function than 16
    assert "pg_catalog.pg_logical_emit_message(" not in text
    assert "p.proname = 'pg_logical_emit_message'" in text
    assert "REVOKE EXECUTE ON FUNCTION %s FROM PUBLIC" in text
    # privileges on a function are kept for each database: the revoke runs in `lending`
    assert text.index("\\connect lending") < text.index("pg_logical_emit_message")
    assert text.index("ALTER ROLE lending_reader SET temp_file_limit") < text.index(
        "\\connect makna"
    )
