"""Two indexes for the filters of the tool-call log page (WP-19C).

`/logs/tool-calls` lists rows newest first (by `id`) and filters by `tool` or by `status`.
`(tool, id)` and `(status, id)` let a filter on a rare tool or status read the newest rows of that
value and stop, instead of scanning the table backwards for them. Nothing else changes.

Revision ID: 0003
Revises: 0002
"""

from __future__ import annotations

from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index("ix_tool_call_log_tool_id", "tool_call_log", ["tool", "id"])
    op.create_index("ix_tool_call_log_status_id", "tool_call_log", ["status", "id"])


def downgrade() -> None:
    op.drop_index("ix_tool_call_log_status_id", table_name="tool_call_log")
    op.drop_index("ix_tool_call_log_tool_id", table_name="tool_call_log")
