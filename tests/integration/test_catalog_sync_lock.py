"""WP-19C (SEM-4): two catalog syncs never run at once, whoever starts them (integration tier).

`sync_catalog` takes a transaction-level advisory lock before it reads the source or writes the
copy. The second sync is refused with `SyncBusy`, not queued; the command line says so and exits 1.
"""

from __future__ import annotations

import threading
from collections.abc import Iterator
from typing import Any

import pytest
from sqlalchemy import Engine, func, select
from sqlalchemy.engine import URL

from makna.catalog.file import FileConnector
from makna.catalog.sync import BUSY_MESSAGE, SyncBusy, sync_catalog
from makna.cli.main import main
from makna.index.tables import sync_run
from tests.catalog_support import EXPORT, TAG_MAP


class HeldConnector(FileConnector):
    """A file connector that stops while it lists the datasets, until the test lets it go."""

    def __init__(self) -> None:
        super().__init__(EXPORT)
        self.inside = threading.Event()
        self.release = threading.Event()

    def list_datasets(self) -> Iterator[Any]:
        self.inside.set()
        assert self.release.wait(30), "the test never released the first sync"
        yield from super().list_datasets()


def run_count(engine: Engine) -> int:
    with engine.connect() as connection:
        return connection.execute(select(func.count()).select_from(sync_run)).scalar_one()


def test_a_second_sync_is_refused_while_the_first_one_runs(migrated_engine: Engine) -> None:
    first = HeldConnector()
    outcome: dict[str, Any] = {}

    def run_first() -> None:
        try:
            outcome["result"] = sync_catalog(migrated_engine, first, tag_map=TAG_MAP)
        except BaseException as error:
            outcome["error"] = error

    thread = threading.Thread(target=run_first)
    thread.start()
    try:
        assert first.inside.wait(30)
        second = FileConnector(EXPORT)
        with pytest.raises(SyncBusy) as raised:
            sync_catalog(migrated_engine, second, tag_map=TAG_MAP)
        assert str(raised.value) == BUSY_MESSAGE
        assert second._parsed is None  # the refused sync did not even read its source
        assert run_count(migrated_engine) == 0
    finally:
        first.release.set()
        thread.join(30)
    assert "error" not in outcome and outcome["result"].run_id is not None
    assert run_count(migrated_engine) == 1
    # The lock ended with the first transaction: a sync works again.
    assert sync_catalog(migrated_engine, FileConnector(EXPORT), tag_map=TAG_MAP).run_id
    assert run_count(migrated_engine) == 2


def test_a_failed_sync_frees_the_lock(migrated_engine: Engine, tmp_path: Any) -> None:
    from makna.catalog.base import ConnectorError

    with pytest.raises(ConnectorError):
        sync_catalog(migrated_engine, FileConnector(tmp_path / "none.yaml"), tag_map=TAG_MAP)
    assert sync_catalog(migrated_engine, FileConnector(EXPORT), tag_map=TAG_MAP).run_id


def test_the_command_line_refuses_too_and_exits_1(
    migrated_url: URL,
    migrated_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("MAKNA_DATABASE_URL", migrated_url.render_as_string(hide_password=False))
    first = HeldConnector()
    thread = threading.Thread(target=lambda: sync_catalog(migrated_engine, first, tag_map=TAG_MAP))
    thread.start()
    try:
        assert first.inside.wait(30)
        code = main(["catalog", "sync", "--file", str(EXPORT)])
        captured = capsys.readouterr()
        assert code == 1
        assert captured.err.strip() == f"makna catalog sync: {BUSY_MESSAGE}"
        assert run_count(migrated_engine) == 0
    finally:
        first.release.set()
        thread.join(30)
    assert main(["catalog", "sync", "--file", str(EXPORT)]) == 0
