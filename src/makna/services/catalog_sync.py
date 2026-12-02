"""One catalog sync, as `makna catalog sync` and the Sync button of `/admin/catalog` run it.

The command line and the web app both call these functions, so the two cannot drift apart in
which connector they build, which definitions the reference check reads, or what they refuse:

- `build_connector`: the file connector, or the OpenMetadata connector from `[catalog.openmetadata]`
  and the token (`ConfigError` for a missing section or token).
- `definitions_source`: the definitions directory the reference check reads, and whether it is the
  configured repository (`MAKNA_DEFINITIONS_REPO`).
- `sync_with`: the sync itself. In repository mode the check reads the official objects of the
  repository (what the application committed, `store.official_objects`); in plain-directory mode
  the plain reader. A configured repository that cannot be used is `DefinitionsUnusable`, never
  read as plain files (WP-18 C-1).

Errors are raised as they are (`ConnectorError`, `StoreError`, `SQLAlchemyError`, `SyncBusy`,
`ConfigError`, `DefinitionsUnusable`): each caller decides what to show. The messages of those can
hold a path, a URL, a catalog value, or SQL parameters, so the web app shows only their class.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from pydantic import SecretStr
from sqlalchemy import Engine

from makna.catalog.base import CatalogConnector
from makna.catalog.file import FileConnector
from makna.catalog.openmetadata import OpenMetadataConnector
from makna.catalog.sync import SyncResult, sync_catalog
from makna.config import DEFAULT_CATALOG_FILE, CatalogSettings, ConfigError
from makna.definitions.loader import official_objects
from makna.definitions.repo import GitRepo, RepoMode, RepoUnusable, repository_mode
from makna.model.definitions import Entity, GlossaryTerm
from makna.services import store

DEFAULT_DEFINITIONS = Path("semantic/definitions")
"""The sample definitions of the source tree: read as a plain directory when no repository is
configured and none is given."""

__all__ = [
    "DEFAULT_CATALOG_FILE",
    "DEFAULT_DEFINITIONS",
    "DefinitionsUnusable",
    "SyncOutcome",
    "build_connector",
    "definitions_source",
    "repository_mode_of",
    "sync_with",
]


class DefinitionsUnusable(Exception):
    """The definitions the reference check should read cannot be used: a directory that does not
    exist, or a configured repository that is broken. `message` is fixed text, but the first kind
    names the directory, so a web page shows only the class."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


@dataclass(frozen=True)
class SyncOutcome:
    result: SyncResult
    reference_check_skipped: bool
    """True when there was no definitions directory, so the reference check did not run."""
    skipped_tables: tuple[str, ...] = ()
    skipped_services: dict[str, int] = field(default_factory=dict)
    """What an OpenMetadata sync left out (names of tables and services of the catalog)."""


def build_connector(
    source: str,
    file: Path | None,
    catalog: CatalogSettings,
    token: SecretStr | None,
) -> CatalogConnector:
    """The connector of `source`: `openmetadata` (from `catalog.openmetadata` and `token`) or the
    file connector on `file` (the sample export when None). Raises `ConfigError` for a missing
    `[catalog.openmetadata]` section or token. The token is handed over as it is, never read
    from the environment here."""
    if source == "openmetadata":
        settings = catalog.openmetadata
        if settings is None:
            raise ConfigError("[catalog.openmetadata] is missing from config/makna.toml")
        if token is None:
            raise ConfigError("MAKNA_OPENMETADATA_TOKEN is not set")
        return OpenMetadataConnector(
            settings.base_url,
            token,
            services=settings.services,
            source_name=settings.source_name,
            page_size=settings.page_size,
            max_pages=settings.max_pages,
            timeout=settings.timeout_seconds,
            total_seconds=settings.total_seconds,
        )
    return FileConnector(file or DEFAULT_CATALOG_FILE)


def definitions_source(given: Path | None, configured_repo: str | None) -> tuple[Path | None, bool]:
    """The definitions directory and whether it is the configured repository. A directory given
    on the command line, and the sample directory of the source tree, are not "configured": they
    are read as plain directories unless they hold a `.git` of their own."""
    if given is not None:
        return given, False
    if configured_repo:
        return Path(configured_repo), True
    return (DEFAULT_DEFINITIONS if DEFAULT_DEFINITIONS.is_dir() else None), False


def repository_mode_of(directory: Path, configured: bool) -> RepoMode:
    """The mode of `directory`; `DefinitionsUnusable` when it is a broken repository (never a
    fallback to reading its files)."""
    try:
        return repository_mode(directory, configured=configured)
    except RepoUnusable as error:
        raise DefinitionsUnusable(error.message) from None


def sync_with(
    engine: Engine,
    connector: CatalogConnector,
    *,
    tag_map: dict[str, str],
    directory: Path | None,
    configured: bool,
) -> SyncOutcome:
    """Sync `connector` into the catalog copy and run the reference check against the definitions
    in `directory` (None: no check). Does not close the connector."""
    entities: list[Entity] | None = None
    terms: list[GlossaryTerm] = []
    unreadable: dict[str, str] = {}
    if directory is not None:
        if not directory.is_dir():
            raise DefinitionsUnusable(f"{directory} is not a directory")
        mode = repository_mode_of(directory, configured)
        if mode is RepoMode.REPOSITORY:
            # A definitions repository: only what the application committed is official.
            found = store.official_objects(GitRepo(directory), engine)
        else:
            found = official_objects(directory)
        entities, terms, unreadable = found.entities, found.terms, found.invalid
    result = sync_catalog(
        engine,
        connector,
        tag_map=tag_map,
        entities=entities,
        glossary_terms=terms,
        unreadable_objects=unreadable,
    )
    if isinstance(connector, OpenMetadataConnector):
        return SyncOutcome(
            result,
            directory is None,
            tuple(connector.skipped_tables),
            dict(connector.skipped_services),
        )
    return SyncOutcome(result, directory is None)
