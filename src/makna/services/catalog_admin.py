"""The reads and the two buttons of `/admin/catalog` (SEM-4, ARCHITECTURE section 13, WP-19C).

Everything here is for a caller who may manage (`MANAGE`: the admin; a token never). The permission
is checked here, before anything is read or started, and the web layer checks it again.

- `overview` reads the newest sync runs, the open reference issues, and the state of the
  definitions store. It takes no lock (the advisory lock of the write path is never taken to show a
  page) and writes nothing.
- `start_catalog_sync` and `start_index_sync` start a sync in a worker thread and return a
  `Future`. **One sync at a time per `CatalogAdmin`** (one per process): a lock is taken without
  waiting, and a second start while one runs is `CONFLICT`. The advisory locks of the two syncs
  keep two processes apart. A sync that is running is never stopped or interrupted; the caller
  decides how long it waits for the future.
- **Failures are classes with fixed messages.** The text of a `StoreError`, `RepoError`,
  `ConnectorError`, `ConfigError` or database error can hold a path, a URL, a catalog value, or SQL
  parameters, so none of it reaches the future's `ServiceError` or the log: only the class does.
  The index sync never passes `accept_rewritten_history`; that stays an operator's decision in the
  command line.
- One info line per sync: user id, which sync, outcome class, seconds.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from pydantic import SecretStr
from sqlalchemy import Engine, func, or_, select
from sqlalchemy.exc import SQLAlchemyError

from makna.catalog.base import ConnectorError
from makna.catalog.sync import SyncBusy
from makna.config import CatalogSettings, ConfigError, SensitivitySettings
from makna.definitions.repo import GitRepo, RepoError, RepoMode
from makna.index.tables import (
    audit_event,
    catalog_source,
    index_state,
    reference_issue,
    semantic_object,
    sync_run,
)
from makna.services import permissions, store
from makna.services.caller import Caller
from makna.services.catalog_sync import (
    DefinitionsUnusable,
    build_connector,
    definitions_source,
    sync_with,
)
from makna.services.errors import LifecycleErrorCode, ServiceError, ServiceErrorCode
from makna.services.lifecycle import Lifecycle

logger = logging.getLogger(__name__)

RUNS_SHOWN = 10
"""Sync runs listed, newest first."""
ISSUES_SHOWN = 200
"""Open reference issues listed (oldest first, as `makna catalog issues`); the total is counted."""
INTENTS_SHOWN = 50
"""Audit rows without a commit listed, newest first; the total is counted."""

# The fixed texts. None of them holds a path, a URL, a catalog value, or the text of an error.
ALREADY_RUNNING = "A sync is already running. Wait for it to finish, then reload this page."
CATALOG_BUSY = "A catalog sync is already running."
CONNECTOR_MESSAGE = (
    "The catalog source could not be reached, or it refused the request. "
    "Check the connection and the token, and the server log."
)
CONFIG_MESSAGE = (
    "A setting is missing or wrong. Check [catalog] of config/makna.toml and the environment of "
    "the server."
)
DEFINITIONS_MESSAGE = (
    "The definitions cannot be used for the reference check: the directory is missing or the "
    "repository is broken. Check the server log, then run `makna index sync`."
)
REWRITTEN_MESSAGE = (
    "The history of the definitions repository was rewritten; an operator must run "
    "`makna index sync --accept-rewritten-history`."
)
STORE_MESSAGE = (
    "The definitions repository could not be read or indexed. An operator must run "
    "`makna index sync` on the server and read its output."
)
DATABASE_MESSAGE = "The database could not be read or written. Check the server log."
OTHER_MESSAGE = "The sync failed for a reason Makna does not show here. Check the server log."
PLAIN_MESSAGE = (
    "The definitions are not a repository of their own, so there is nothing to sync. "
    "Use `makna index build` after a change."
)

CATALOG_SYNC = "catalog sync"
INDEX_SYNC = "index sync"


@dataclass(frozen=True)
class CatalogSyncConfig:
    """What the catalog sync button reads: `[catalog]` of the configuration, the OpenMetadata
    token, and the tag map. The form of the page carries none of it."""

    catalog: CatalogSettings = field(default_factory=CatalogSettings)
    openmetadata_token: SecretStr | None = None
    tag_map: dict[str, str] = field(default_factory=lambda: dict(SensitivitySettings().tag_map))


@dataclass(frozen=True)
class SummaryView:
    """The summary of a sync run: what it added, changed and removed, and the reference issues it
    opened, closed and reworded. A summary that is not shaped as `SyncSummary.as_dict` reads as
    zeros."""

    datasets_added: int = 0
    datasets_changed: int = 0
    datasets_removed: int = 0
    datasets_unchanged: int = 0
    columns_added: int = 0
    columns_changed: int = 0
    columns_removed: int = 0
    terms_added: int = 0
    terms_changed: int = 0
    terms_removed: int = 0
    issues_opened: int = 0
    issues_closed: int = 0
    issues_reworded: int = 0
    total_changes: int = 0


@dataclass(frozen=True)
class SyncRunView:
    id: int
    source: str
    connector: str
    started_at: datetime
    finished_at: datetime
    status: str
    summary: SummaryView


@dataclass(frozen=True)
class IssueView:
    """An open reference issue. `object_id`, `part` and `message` come from definitions and from
    the names of an outside catalog: untrusted text."""

    id: int
    object_id: str
    part: str
    code: str
    message: str
    opened_at: datetime
    has_page: bool
    """True when the object is approved or deprecated in the index, so its page exists."""


@dataclass(frozen=True)
class IntentView:
    """An audit row that no commit completed: a pending action or one that was given up."""

    id: int
    action: str
    object_id: str
    actor: str
    started_at: datetime
    failed: bool


@dataclass(frozen=True)
class StoreStatus:
    """The definitions store as `makna index sync` would find it, read without the lock.

    `mode`: `repository` (written by commits), `plain` (a directory inside another repository),
    `none` (no path configured), or `unusable` (a broken repository, never read as plain files).
    `relation` (repository mode only) is how `last_indexed_commit` stands to `HEAD`: `current`,
    `behind` (`behind_by` commits), `not_indexed` (no index yet), `empty` (no commit),
    `rewritten` (the indexed commit is not in the history: the rollback of WP-18 I-1), or
    `unreadable` (git could not be read)."""

    mode: str
    reason: str = ""
    """A short code for `unusable` (for example `git_entry_not_a_directory`), never git's text."""
    relation: str = ""
    head: str | None = None
    last_indexed: str | None = None
    behind_by: int | None = None
    intents: tuple[IntentView, ...] = ()
    intents_total: int = 0


@dataclass(frozen=True)
class CatalogOverview:
    source: str
    """`file` or `openmetadata`: what the Sync button reads (`[catalog] source`)."""
    runs: tuple[SyncRunView, ...]
    runs_total: int
    issues: tuple[IssueView, ...]
    issues_total: int
    store: StoreStatus


@dataclass(frozen=True)
class SyncDone:
    """What a finished sync reports: which one, and how many changes it made (a catalog sync) or
    whether anything was indexed (an index sync, `changes` is the number of objects touched)."""

    kind: str
    changes: int


def _whole(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def _counts(summary: dict[str, Any], group: str) -> tuple[int, int, int]:
    found = summary.get(group)
    found = found if isinstance(found, dict) else {}
    return _whole(found.get("added")), _whole(found.get("changed")), _whole(found.get("removed"))


def summary_view(raw: object) -> SummaryView:
    summary: dict[str, Any] = raw if isinstance(raw, dict) else {}
    datasets = summary.get("datasets")
    datasets = datasets if isinstance(datasets, dict) else {}
    issues = summary.get("reference_issues")
    issues = issues if isinstance(issues, dict) else {}
    d_added, d_changed, d_removed = _counts(summary, "datasets")
    c_added, c_changed, c_removed = _counts(summary, "columns")
    t_added, t_changed, t_removed = _counts(summary, "glossary_terms")
    return SummaryView(
        d_added,
        d_changed,
        d_removed,
        _whole(datasets.get("unchanged")),
        c_added,
        c_changed,
        c_removed,
        t_added,
        t_changed,
        t_removed,
        _whole(issues.get("opened")),
        _whole(issues.get("closed")),
        _whole(issues.get("reworded")),
        _whole(summary.get("total_changes")),
    )


class _OneAtATime:
    """Runs one piece of work at a time in a thread of its own."""

    def __init__(self) -> None:
        self._lock = threading.Lock()

    def start[T](self, name: str, work: Callable[[], T]) -> Future[T]:
        """Start `work` in a new thread and return its future. `ServiceError(CONFLICT)` when
        another piece of work is running; nothing is started then. The future cannot be
        cancelled, and the lock is free again before it is resolved, so a caller that has the
        result can start the next one at once."""
        if not self._lock.acquire(blocking=False):
            raise ServiceError(LifecycleErrorCode.CONFLICT, ALREADY_RUNNING)
        future: Future[T] = Future()
        future.set_running_or_notify_cancel()

        def run() -> None:
            result: T | None = None
            failure: BaseException | None = None
            try:
                result = work()
            except BaseException as error:  # the thread must always resolve the future
                failure = error
            finally:
                self._lock.release()
            if failure is not None:
                future.set_exception(failure)
            else:
                future.set_result(result)  # type: ignore[arg-type]

        try:
            threading.Thread(
                target=run, name=f"makna-{name.replace(' ', '-')}", daemon=True
            ).start()
        except BaseException:
            self._lock.release()
            raise
        return future


class CatalogAdmin:
    """The page reads and the two syncs of `/admin/catalog`, for one database and one
    definitions path."""

    def __init__(
        self,
        engine: Engine,
        lifecycle: Lifecycle,
        *,
        definitions_repo: str | None,
        config: CatalogSyncConfig | None = None,
    ) -> None:
        self._engine = engine
        self._lifecycle = lifecycle
        self._definitions_repo = definitions_repo
        self._config = config or CatalogSyncConfig()
        self._runner = _OneAtATime()

    # --- the page ------------------------------------------------------------------------

    def overview(self, caller: Caller) -> CatalogOverview:
        """The newest `RUNS_SHOWN` sync runs, the first `ISSUES_SHOWN` open reference issues with
        the total, and the state of the definitions store. `PERMISSION_DENIED` unless the caller
        may manage; `INTERNAL` (fixed message) when the database cannot be read."""
        permissions.require(caller, permissions.Permission.MANAGE)
        try:
            with self._engine.connect() as connection:
                runs = tuple(
                    SyncRunView(
                        row.id,
                        row.source,
                        row.connector,
                        row.started_at,
                        row.finished_at,
                        row.status,
                        summary_view(row.summary),
                    )
                    for row in connection.execute(
                        select(
                            sync_run.c.id,
                            sync_run.c.started_at,
                            sync_run.c.finished_at,
                            sync_run.c.status,
                            sync_run.c.summary,
                            catalog_source.c.name.label("source"),
                            catalog_source.c.connector,
                        )
                        .join(catalog_source, catalog_source.c.id == sync_run.c.source_id)
                        .order_by(sync_run.c.id.desc())
                        .limit(RUNS_SHOWN)
                    )
                )
                runs_total = connection.execute(
                    select(func.count()).select_from(sync_run)
                ).scalar_one()
                issues_total = connection.execute(
                    select(func.count())
                    .select_from(reference_issue)
                    .where(reference_issue.c.closed_at.is_(None))
                ).scalar_one()
                found = connection.execute(
                    select(reference_issue)
                    .where(reference_issue.c.closed_at.is_(None))
                    .order_by(reference_issue.c.id)
                    .limit(ISSUES_SHOWN)
                ).all()
                served = set(
                    connection.execute(
                        select(semantic_object.c.id).where(
                            semantic_object.c.id.in_({row.object_id for row in found}),
                            semantic_object.c.status.in_(("approved", "deprecated")),
                        )
                    ).scalars()
                )
                issues = tuple(
                    IssueView(
                        row.id,
                        row.object_id,
                        row.part,
                        row.code,
                        row.message,
                        row.opened_at,
                        row.object_id in served,
                    )
                    for row in found
                )
                state = self._store_status(connection)
        except SQLAlchemyError as error:
            logger.error("catalog admin: the page cannot be read (%s)", type(error).__name__)
            raise ServiceError(
                ServiceErrorCode.INTERNAL, "The catalog pages cannot be read."
            ) from None
        return CatalogOverview(
            self._config.catalog.source, runs, runs_total, issues, issues_total, state
        )

    def _store_status(self, connection: Any) -> StoreStatus:
        """The definitions store, with the connection of the page. Takes no lock."""
        if not self._definitions_repo:
            return StoreStatus("none")
        try:
            mode = self._lifecycle.mode()
        except ServiceError as error:
            reason = error.details.get("unusable")
            return StoreStatus("unusable", str(reason) if isinstance(reason, str) else "")
        if mode is not RepoMode.REPOSITORY:
            return StoreStatus("plain")
        last = connection.execute(
            select(index_state.c.value).where(index_state.c.key == "last_indexed_commit")
        ).scalar_one_or_none()
        last = last or None
        rows = connection.execute(
            select(audit_event)
            .where(or_(audit_event.c.commit_sha.is_(None), audit_event.c.commit_sha == ""))
            .order_by(audit_event.c.id.desc())
            .limit(INTENTS_SHOWN)
        ).all()
        intents_total = connection.execute(
            select(func.count())
            .select_from(audit_event)
            .where(or_(audit_event.c.commit_sha.is_(None), audit_event.c.commit_sha == ""))
        ).scalar_one()
        intents = tuple(
            IntentView(
                row.id,
                row.action,
                row.object_id,
                row.actor_label,
                row.at,
                row.failed_at is not None,
            )
            for row in rows
        )
        relation, head, behind = self._relation(last)
        return StoreStatus("repository", "", relation, head, last, behind, intents, intents_total)

    def _relation(self, last: str | None) -> tuple[str, str | None, int | None]:
        """`last_indexed_commit` against the repository's `HEAD`, with the store's own check of a
        rewritten history (`store.check_history`)."""
        try:
            commits = GitRepo(Path(self._definitions_repo or "")).log()
        except RepoError:
            logger.error("catalog admin: the definitions repository cannot be read")
            return "unreadable", None, None
        if not commits:
            return "empty", None, None
        head = commits[-1].sha
        try:
            store.check_history(
                store.AuditView({}, (), frozenset(), last), {commit.sha for commit in commits}
            )
        except store.StoreError:
            return "rewritten", head, None
        if last is None:
            return "not_indexed", head, None
        if last == head:
            return "current", head, 0
        shas = [commit.sha for commit in commits]
        return "behind", head, len(shas) - 1 - shas.index(last)

    # --- the two syncs -------------------------------------------------------------------

    def start_catalog_sync(self, caller: Caller) -> Future[SyncDone]:
        """Start a catalog sync from the configured source (`[catalog]`), with the reference check
        against the definitions the application serves. `PERMISSION_DENIED` unless the caller may
        manage; `CONFLICT` when a sync of this process is running. The future's error is a
        `ServiceError` with a fixed message."""
        permissions.require(caller, permissions.Permission.MANAGE)
        user = caller.user_id
        return self._runner.start(
            CATALOG_SYNC, lambda: self._timed(CATALOG_SYNC, user, self._catalog_sync)
        )

    def start_index_sync(self, caller: Caller) -> Future[SyncDone]:
        """Start `makna index sync` (never with `accept_rewritten_history`). Refused with
        `CONFLICT` and a fixed message when the definitions are not a repository the application
        writes; the same for a sync that is running."""
        permissions.require(caller, permissions.Permission.MANAGE)
        try:
            mode = self._lifecycle.mode()
        except ServiceError:
            raise ServiceError(LifecycleErrorCode.CONFLICT, DEFINITIONS_MESSAGE) from None
        if mode is not RepoMode.REPOSITORY:
            raise ServiceError(LifecycleErrorCode.CONFLICT, PLAIN_MESSAGE, {"read_only": True})
        user = caller.user_id
        return self._runner.start(
            INDEX_SYNC, lambda: self._timed(INDEX_SYNC, user, self._index_sync)
        )

    def _timed(self, kind: str, user: int | None, work: Callable[[], SyncDone]) -> SyncDone:
        started = time.monotonic()
        outcome = "ok"
        try:
            return work()
        except _Failed as failed:
            outcome = failed.outcome
            raise failed.error from None
        finally:
            logger.info(
                "catalog admin: %s: user=%s outcome=%s seconds=%.1f",
                kind,
                user,
                outcome,
                time.monotonic() - started,
            )

    def _catalog_sync(self) -> SyncDone:
        connector = None
        try:
            config = self._config
            connector = build_connector(
                config.catalog.source,
                config.catalog.file,
                config.catalog,
                config.openmetadata_token,
            )
            directory, configured = definitions_source(None, self._definitions_repo)
            outcome = sync_with(
                self._engine,
                connector,
                tag_map=config.tag_map,
                directory=directory,
                configured=configured,
            )
            return SyncDone(CATALOG_SYNC, outcome.result.summary.total_changes)
        except SyncBusy:
            raise _Failed("busy", LifecycleErrorCode.CONFLICT, CATALOG_BUSY) from None
        except ConfigError:
            raise _Failed("config", ServiceErrorCode.INTERNAL, CONFIG_MESSAGE) from None
        except ConnectorError:
            raise _Failed("connector", ServiceErrorCode.INTERNAL, CONNECTOR_MESSAGE) from None
        except DefinitionsUnusable:
            raise _Failed("definitions", LifecycleErrorCode.CONFLICT, DEFINITIONS_MESSAGE) from None
        except store.StoreError as error:
            if error.fatal and str(error) == store.HISTORY_REWRITTEN:
                raise _Failed("rewritten", LifecycleErrorCode.CONFLICT, REWRITTEN_MESSAGE) from None
            raise _Failed("store", LifecycleErrorCode.CONFLICT, STORE_MESSAGE) from None
        except SQLAlchemyError:
            raise _Failed("database", ServiceErrorCode.INTERNAL, DATABASE_MESSAGE) from None
        except Exception as error:
            # Anything else, a ValueError from a file included: the class goes to the log below.
            logger.error("catalog admin: the catalog sync failed (%s)", type(error).__name__)
            raise _Failed("other", ServiceErrorCode.INTERNAL, OTHER_MESSAGE) from None
        finally:
            close = getattr(connector, "close", None)
            if callable(close):
                close()

    def _index_sync(self) -> SyncDone:
        try:
            done = self._lifecycle.sync()
        except ServiceError as error:
            if error.message == store.HISTORY_REWRITTEN:
                raise _Failed("rewritten", LifecycleErrorCode.CONFLICT, REWRITTEN_MESSAGE) from None
            if error.message == store.LOCK_BUSY:
                raise _Failed("busy", LifecycleErrorCode.CONFLICT, store.LOCK_BUSY) from None
            if error.details.get("unusable"):
                raise _Failed(
                    "definitions", LifecycleErrorCode.CONFLICT, DEFINITIONS_MESSAGE
                ) from None
            if error.details.get("read_only"):
                raise _Failed("plain", LifecycleErrorCode.CONFLICT, PLAIN_MESSAGE) from None
            raise _Failed("store", LifecycleErrorCode.CONFLICT, STORE_MESSAGE) from None
        except SQLAlchemyError:
            raise _Failed("database", ServiceErrorCode.INTERNAL, DATABASE_MESSAGE) from None
        except Exception as error:
            logger.error("catalog admin: the index sync failed (%s)", type(error).__name__)
            raise _Failed("other", ServiceErrorCode.INTERNAL, OTHER_MESSAGE) from None
        if done is None:
            raise _Failed("plain", LifecycleErrorCode.CONFLICT, PLAIN_MESSAGE)
        result = done[1]
        return SyncDone(
            INDEX_SYNC, result.objects_added + result.objects_changed + result.objects_removed
        )


class _Failed(Exception):
    """A sync failure with its outcome class and the `ServiceError` to show. Internal to this
    module: `_timed` logs the class and raises the error."""

    def __init__(
        self, outcome: str, code: ServiceErrorCode | LifecycleErrorCode, message: str
    ) -> None:
        super().__init__(outcome)
        self.outcome = outcome
        self.error = ServiceError(code, message)


__all__ = [
    "ALREADY_RUNNING",
    "CatalogAdmin",
    "CatalogOverview",
    "CatalogSyncConfig",
    "IntentView",
    "IssueView",
    "StoreStatus",
    "SyncDone",
    "SyncRunView",
    "SummaryView",
]
