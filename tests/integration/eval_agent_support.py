"""WP-22B integration pieces: a scratch copy of the sample database (small scale), a read-only
role on it as the stack's `lending_reader`, and the tools of the agent harness on top of both."""

from __future__ import annotations

import secrets
import tempfile
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import psycopg
from psycopg import sql
from sqlalchemy.engine import URL

from data.generator import DEFAULT_SEED, generate, write_parquet
from data.lending_loader import load_all

SCALE = 0.05
"""The scale of the sample data in the scratch database (docs/EVALS.md: the scan reads the same)."""


@dataclass(frozen=True)
class EngineWorld:
    admin_url: str
    """A superuser's URL on the scratch database (for checks and for loading)."""
    reader_url: str
    """The read-only role's URL: what `MAKNA_ENGINE_URL` is in a real run."""
    role: str
    database: str
    password: str = ""
    base: str = ""
    """The URL of the cluster's maintenance database, as the test server gives it."""


def _url(base: URL, database: str, user: str | None = None, password: str | None = None) -> str:
    url = base.set(drivername="postgresql", database=database)
    if user is not None:
        url = url.set(username=user, password=password)
    return url.render_as_string(hide_password=False)


@contextmanager
def engine_world(test_database_url: URL) -> Iterator[EngineWorld]:
    """Create the scratch database with the sample data (`SCALE`, the default seed) and a role
    that may only read it; drop both afterwards."""
    suffix = uuid.uuid4().hex[:10]
    database, role = f"makna_test_{suffix}_lending", f"makna_test_{suffix}_reader"
    password = secrets.token_hex(8)
    admin = _url(test_database_url, "postgres")
    with psycopg.connect(admin, autocommit=True) as connection:
        connection.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database)))
        connection.execute(
            sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                sql.Identifier(role), sql.Literal(password)
            )
        )
    try:
        scratch = _url(test_database_url, database)
        with tempfile.TemporaryDirectory() as directory:
            write_parquet(generate(DEFAULT_SEED, SCALE), Path(directory))
            load_all(scratch, Path(directory))
        with psycopg.connect(scratch, autocommit=True) as connection:
            for statement in (
                "ALTER ROLE {role} SET default_transaction_read_only = on",
                "GRANT CONNECT ON DATABASE {db} TO {role}",
                "GRANT USAGE ON SCHEMA core TO {role}",
                "GRANT SELECT ON ALL TABLES IN SCHEMA core TO {role}",
            ):
                connection.execute(
                    sql.SQL(statement).format(
                        role=sql.Identifier(role), db=sql.Identifier(database)
                    )
                )
        yield EngineWorld(
            scratch,
            _url(test_database_url, database, role, password),
            role,
            database,
            password,
            admin,
        )
    finally:
        with psycopg.connect(admin, autocommit=True) as connection:
            connection.execute(
                sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(database))
            )
            connection.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(role)))


def row_counts(url: str) -> dict[str, int]:
    """The row count of every table of schema core: what a test compares before and after."""
    with psycopg.connect(url) as connection:
        names = [
            r[0]
            for r in connection.execute(
                "SELECT tablename FROM pg_tables WHERE schemaname = 'core' ORDER BY 1"
            ).fetchall()
        ]
        return {
            name: int(
                connection.execute(
                    sql.SQL("SELECT count(*) FROM core.{}").format(sql.Identifier(name))
                ).fetchone()[0]  # type: ignore[index]
            )
            for name in names
        }


@contextmanager
def extra_role(world: EngineWorld, grants: tuple[str, ...]) -> Iterator[str]:
    """A second login role on the scratch database with the given statements run as the
    superuser (`{role}` and `{db}` are replaced by quoted names); yields its URL, drops it."""
    name = f"{world.role}_x{secrets.token_hex(3)}"
    role, db = sql.Identifier(name), sql.Identifier(world.database)
    with psycopg.connect(world.base, autocommit=True) as connection:
        connection.execute(
            sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(role, sql.Literal(world.password))
        )
    try:
        with psycopg.connect(world.admin_url, autocommit=True) as connection:
            for statement in (
                "ALTER ROLE {role} SET default_transaction_read_only = on",
                "GRANT CONNECT ON DATABASE {db} TO {role}",
                "GRANT USAGE ON SCHEMA core TO {role}",
                "GRANT SELECT ON ALL TABLES IN SCHEMA core TO {role}",
                *grants,
            ):
                connection.execute(sql.SQL(statement).format(role=role, db=db))
        yield world.reader_url.replace(f"{world.role}:", f"{name}:", 1)
    finally:
        with psycopg.connect(world.admin_url, autocommit=True) as connection:
            connection.execute(sql.SQL("DROP OWNED BY {}").format(role))
            connection.execute(sql.SQL("DROP SCHEMA IF EXISTS side CASCADE"))
        with psycopg.connect(world.base, autocommit=True) as connection:
            connection.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(role))
