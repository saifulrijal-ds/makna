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
from makna.catalog.sync import BUSY_MESSAGE, SYNC_LOCK_KEY, SyncBusy, sync_catalog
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


# --- a source that hangs (fix round 1, S-I1) ---------------------------------------------------


def drip_server() -> tuple[int, Any]:
    """A server that answers with header bytes one at a time, every 0.3 s, and never finishes."""
    import socket

    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(4)
    stop = threading.Event()

    def handle(conn: Any) -> None:
        try:
            conn.recv(65536)
            for byte in b"HTTP/1.1 200 OK\r\nX-Pad: " + b"a" * 100_000:
                if stop.is_set():
                    break
                conn.sendall(bytes([byte]))
                stop.wait(0.3)
        except OSError:
            pass
        finally:
            conn.close()

    def loop() -> None:
        server.settimeout(0.2)
        while not stop.is_set():
            try:
                conn, _ = server.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            threading.Thread(target=handle, args=(conn,), daemon=True).start()

    threading.Thread(target=loop, daemon=True).start()

    def close() -> None:
        stop.set()
        server.close()

    return server.getsockname()[1], close


def test_a_source_that_drips_its_headers_fails_the_sync_at_the_deadline_and_frees_everything(
    migrated_engine: Engine,
) -> None:
    import time

    from pydantic import SecretStr
    from sqlalchemy import text

    from makna.catalog.base import ConnectorError
    from makna.catalog.openmetadata import OpenMetadataConnector

    port, close = drip_server()
    connector = OpenMetadataConnector(
        f"http://127.0.0.1:{port}", SecretStr("tok"), services={"svc": "lending"}, timeout=1.0
    )
    began = time.monotonic()
    try:
        with pytest.raises(ConnectorError):
            sync_catalog(migrated_engine, connector, tag_map=TAG_MAP)
        elapsed = time.monotonic() - began
    finally:
        connector.close()
        close()
    assert elapsed < 6.0  # the deadline is 4 times the timeout, headers included
    with migrated_engine.connect() as connection:
        # The lock is free: another session may take it, and no session of the sync is
        # waiting inside a transaction.
        assert connection.execute(text(f"SELECT pg_try_advisory_lock({SYNC_LOCK_KEY})")).scalar()
        connection.execute(text(f"SELECT pg_advisory_unlock({SYNC_LOCK_KEY})"))
        idle = connection.execute(
            text(
                "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                "AND state = 'idle in transaction' AND pid <> pg_backend_pid()"
            )
        ).scalar_one()
        connection.rollback()
    assert idle == 0
    assert run_count(migrated_engine) == 0
    assert sync_catalog(migrated_engine, FileConnector(EXPORT), tag_map=TAG_MAP).run_id


def test_no_transaction_is_open_while_the_source_is_read(migrated_engine: Engine) -> None:
    from sqlalchemy import text

    first = HeldConnector()
    thread = threading.Thread(target=lambda: sync_catalog(migrated_engine, first, tag_map=TAG_MAP))
    thread.start()
    try:
        assert first.inside.wait(30)
        with migrated_engine.connect() as connection:
            states = connection.execute(
                text(
                    "SELECT state, backend_xmin FROM pg_stat_activity "
                    "WHERE datname = current_database() AND pid <> pg_backend_pid()"
                )
            ).all()
            connection.rollback()
        assert states and all(state != "idle in transaction" for state, _ in states)
        assert all(xmin is None for _, xmin in states)
    finally:
        first.release.set()
        thread.join(30)


def test_the_catalog_lock_is_not_the_lock_of_the_definition_store(migrated_engine: Engine) -> None:
    from sqlalchemy import text

    from makna.services import store

    assert SYNC_LOCK_KEY != store.ADVISORY_LOCK_KEY
    holder = migrated_engine.connect()
    try:
        holder.execute(text(f"SELECT pg_advisory_lock({store.ADVISORY_LOCK_KEY})"))
        assert sync_catalog(migrated_engine, FileConnector(EXPORT), tag_map=TAG_MAP).run_id
    finally:
        holder.execute(text(f"SELECT pg_advisory_unlock({store.ADVISORY_LOCK_KEY})"))
        holder.close()


# --- the lock and the write share one connection (fix round 2, N-1, N-5) -------------------


def test_a_sync_whose_lock_connection_is_lost_fails_and_writes_nothing(
    migrated_engine: Engine,
) -> None:
    from sqlalchemy import text
    from sqlalchemy.exc import SQLAlchemyError

    class Killing(FileConnector):
        def list_datasets(self) -> Iterator[Any]:
            with migrated_engine.connect() as other:
                pids = (
                    other.execute(
                        text(
                            "SELECT pid FROM pg_locks WHERE locktype = 'advisory' AND granted "
                            "AND ((classid::bigint << 32) | objid::bigint) = :key"
                        ),
                        {"key": SYNC_LOCK_KEY},
                    )
                    .scalars()
                    .all()
                )
                assert len(pids) == 1
                other.execute(text("SELECT pg_terminate_backend(:pid)"), {"pid": pids[0]})
                other.commit()
            return super().list_datasets()

    with pytest.raises(SQLAlchemyError):
        sync_catalog(migrated_engine, Killing(EXPORT), tag_map=TAG_MAP)
    assert run_count(migrated_engine) == 0  # it did not write without its lock, nor say "synced"
    assert sync_catalog(migrated_engine, FileConnector(EXPORT), tag_map=TAG_MAP).run_id


def test_a_connection_whose_unlock_is_interrupted_does_not_go_back_to_the_pool_locked(
    migrated_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    import makna.catalog.sync as sync_module

    real = sync_module.func  # type: ignore[attr-defined]

    class Interrupting:
        def __getattr__(self, name: str) -> Any:
            if name == "pg_advisory_unlock":
                raise KeyboardInterrupt
            return getattr(real, name)

    monkeypatch.setattr(sync_module, "func", Interrupting())
    with pytest.raises(KeyboardInterrupt):
        sync_catalog(migrated_engine, FileConnector(EXPORT), tag_map=TAG_MAP)
    monkeypatch.setattr(sync_module, "func", real)
    # A session lock is re-entrant for its own session, so a later sync that happens to get the
    # same pooled connection would not show the leak: ask `pg_locks` instead.
    from sqlalchemy import text

    with migrated_engine.connect() as other:
        held = other.execute(
            text(
                "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND granted "
                "AND ((classid::bigint << 32) | objid::bigint) = :key"
            ),
            {"key": SYNC_LOCK_KEY},
        ).scalar_one()
    assert held == 0
    assert sync_catalog(migrated_engine, FileConnector(EXPORT), tag_map=TAG_MAP).run_id
