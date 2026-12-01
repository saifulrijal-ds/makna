"""The reference check (ARCHITECTURE section 5.3, SEM-4): definitions against the synced catalog.

Codes:

- R01  `source.table` of an entity is not in the synced catalog.
- R02  A column read by a primary key, relationship key, `expr`, or `filter` is not in the table.
- R03  A dimension reads a column whose catalog tags map to a stricter sensitivity than the
       dimension declares.
- R06  The `primary_key` of an entity is not the primary key the catalog reports for its table
       (a declared column the catalog does not mark as a key, or a key column the entity leaves
       out). A relationship joins a target on its declared key (V21), so a wrong declared key
       lets a join multiply rows (ARCHITECTURE 7.3). Raised only when the catalog marks a key
       for the table at all.

An expression that does not parse reads columns nobody can list, so its part gets an R02 finding
(and, for a dimension, an R03 finding): the check fails closed (docs/notes/an-expression-that-
does-not-parse-must-stop-the-check.md).
- R04  `catalog_term` of a glossary term does not exist in the catalog (matched against the
       catalog id or the name of a catalog glossary term).

- R07  A personal dimension has a `bucket` mask over a column the catalog types as something
       other than a number, or a `truncate_date` mask over a column that is not a date or a
       timestamp. The mask casts the column, and when a value does not cast PostgreSQL prints
       the value in its error message, which an agent that runs the SQL sees (open question 5,
       docs/notes/engine-error-text-can-carry-a-personal-value.md).

`R05` (a metric reads a column the catalog marks personal where personal data is not allowed) is
found by the indexer, not by this check: it needs the planner. Its rows share the table, and
`plan_changes` leaves every open issue whose code is not R01 to R04 as it is.

`find_issues` is a pure function of model objects and a `CatalogView`. `plan_changes` compares
its findings with the open rows of `reference_issue`; `apply_changes` writes the difference.
An issue is identified by (object, part, code): while it stays true its row stays open and
untouched, and when it stops being true the row is closed (`closed_at` set), not deleted.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime

from sqlalchemy import Connection, and_, insert, select, update

from makna.index.tables import catalog_column, catalog_dataset, catalog_glossary_term
from makna.index.tables import reference_issue as issue_table
from makna.model.definitions import Dimension, Entity, GlossaryTerm
from makna.model.expressions import ExpressionError, bare_column, columns_read, dimension_columns
from makna.model.sensitivity import rank

CHECK_CODES = ("R01", "R02", "R03", "R04", "R06", "R07")
"""The codes this check finds and therefore may close."""


@dataclass(frozen=True)
class Finding:
    object_id: str
    part: str
    code: str
    message: str

    @property
    def key(self) -> tuple[str, str, str]:
        return (self.object_id, self.part, self.code)


@dataclass(frozen=True)
class CatalogView:
    """What the check needs from the synced catalog."""

    tables: Mapping[str, Mapping[str, str | None]] = field(default_factory=dict)
    """engine_fqn -> {lower-case column name -> derived sensitivity or None}, active tables only."""
    terms: frozenset[str] = frozenset()
    """Catalog ids and names of the catalog glossary terms."""
    primary_keys: Mapping[str, frozenset[str]] = field(default_factory=dict)
    """engine_fqn -> lower-case names of the columns the catalog marks as primary key. A table
    with no entry, or an empty one, has no key in the catalog, and R06 says nothing about it."""
    column_types: Mapping[str, Mapping[str, str]] = field(default_factory=dict)
    """engine_fqn -> {lower-case column name -> the catalog's data_type}, for R07."""


@dataclass(frozen=True)
class Changes:
    to_open: tuple[Finding, ...] = ()
    to_close: tuple[int, ...] = ()
    """Ids of open `reference_issue` rows that are no longer true."""
    to_reword: tuple[tuple[int, str], ...] = ()
    """(id, new message) for open rows that are still true but now say something else."""

    @property
    def opened(self) -> int:
        return len(self.to_open)

    @property
    def closed(self) -> int:
        return len(self.to_close)

    @property
    def reworded(self) -> int:
        return len(self.to_reword)

    @property
    def is_empty(self) -> bool:
        return not (self.to_open or self.to_close or self.to_reword)


def _declared(entity: Entity, dimension: Dimension) -> str:
    return dimension.sensitivity or entity.sensitivity


NAMES_SHOWN = 10
NAME_CLIP = 64


def _names(names: Iterable[str]) -> str:
    """Catalog names for a message: at most `NAMES_SHOWN`, each cut to `NAME_CLIP` characters,
    then "and N more". An outside catalog chooses these names (how many, how long), so a message
    that listed them all could be megabytes long."""
    listed = list(names)
    shown = [n if len(n) <= NAME_CLIP else n[:NAME_CLIP] + "..." for n in listed[:NAMES_SHOWN]]
    more = len(listed) - len(shown)
    return ", ".join(shown) + (f" and {more} more" if more > 0 else "")


def _unreadable(what: str, error: ExpressionError) -> str:
    return f"{what}: its expression {error}, so the columns it reads cannot be checked"


def _missing_columns(
    object_id: str, part: str, needed: Iterable[str], fqn: str, where: Mapping[str, str | None]
) -> Finding | None:
    absent = sorted({name.lower() for name in needed} - set(where))
    if not absent:
        return None
    return Finding(object_id, part, "R02", f"column {', '.join(absent)} is not in table {fqn}")


def _key_findings(
    entity: Entity, view: CatalogView, columns: Mapping[str, str | None]
) -> list[Finding]:
    """R06: the declared primary key against the one the catalog reports for the table."""
    table = entity.source.table
    catalog_key = view.primary_keys.get(table)
    declared = {name.lower() for name in entity.primary_key}
    if not catalog_key or not declared <= set(columns):
        return []  # the catalog knows no key, or a declared column is missing (R02 says so)
    if declared == catalog_key:
        return []
    not_keys = sorted(declared - catalog_key)
    left_out = sorted(catalog_key - declared)
    reasons = []
    if not_keys:
        reasons.append(f"the catalog does not mark {', '.join(not_keys)} as a primary key column")
    if left_out:
        reasons.append(f"the catalog also marks {_names(left_out)} as a primary key column")
    return [
        Finding(
            f"entity:{entity.name}",
            "primary_key",
            "R06",
            f"the declared primary key ({', '.join(entity.primary_key)}) is not the primary key of "
            f"table {table}: " + "; ".join(reasons),
        )
    ]


_MASK_COLUMN_TYPES = {
    "bucket": ("integer", "decimal", "float"),
    "truncate_date": ("date", "timestamp"),
}


def _mask_finding(
    entity: Entity,
    dimension: Dimension,
    column: str,
    level: str | None,
    types: Mapping[str, str],
) -> Finding | None:
    """R07: a mask that casts a column whose catalog type it cannot take."""
    masking = dimension.masking
    if masking is None or masking.method not in _MASK_COLUMN_TYPES:
        return None
    if "personal" not in (_declared(entity, dimension), level):
        return None
    data_type = types.get(column)
    if data_type is None or data_type == "other" or data_type in _MASK_COLUMN_TYPES[masking.method]:
        return None
    return Finding(
        f"entity:{entity.name}",
        f"dimension:{dimension.name}",
        "R07",
        f"dimension {dimension.name} has a {masking.method} mask over column {column}, which the "
        f"catalog types as {data_type}; the mask casts the column, and a value that does not cast "
        "would be printed in the error of the engine",
    )


def _entity_findings(
    entity: Entity, by_name: Mapping[str, Entity], view: CatalogView
) -> list[Finding]:
    object_id = f"entity:{entity.name}"
    table = entity.source.table
    columns = view.tables.get(table)
    if columns is None:
        return [Finding(object_id, "source.table", "R01", f"table {table} is not in the catalog")]
    findings: list[Finding] = []

    def report_missing(
        part: str,
        needed: Iterable[str],
        fqn: str = table,
        where: Mapping[str, str | None] = columns,
    ) -> None:
        if finding := _missing_columns(object_id, part, needed, fqn, where):
            findings.append(finding)

    report_missing("primary_key", entity.primary_key)
    findings.extend(_key_findings(entity, view, columns))
    for dimension in entity.dimensions:
        part = f"dimension:{dimension.name}"
        try:
            read = set(dimension_columns(dimension))
        except ExpressionError as error:
            # The columns cannot be listed, so neither "all in the table" (R02) nor "none tagged
            # stricter than declared" (R03) can be shown: both are reported.
            for code in ("R02", "R03"):
                findings.append(
                    Finding(
                        object_id, part, code, _unreadable(f"dimension {dimension.name}", error)
                    )
                )
            continue
        report_missing(part, read)
        own = bare_column(dimension.expr) if dimension.expr else dimension.name.lower()
        if own is None and dimension.masking is not None:
            # a mask over an expression hides the column type from this check; V23 refuses it
            # when the definition declares the dimension personal, and the catalog may have
            # made it so
            if dimension.masking.method in _MASK_COLUMN_TYPES and any(
                columns.get(c) == "personal" for c in read
            ):
                findings.append(
                    Finding(
                        object_id,
                        part,
                        "R07",
                        f"dimension {dimension.name} has a {dimension.masking.method} mask over "
                        "an expression of a column that the catalog tags personal; the mask "
                        "needs a bare column, so that the catalog type of the column can be "
                        "checked",
                    )
                )
        if own is not None and own in columns:
            found = _mask_finding(
                entity, dimension, own, columns[own], view.column_types.get(table, {})
            )
            if found is not None:
                findings.append(found)
        declared = _declared(entity, dimension)
        stricter = []
        for column in sorted(read & set(columns)):
            level = columns[column]
            if level is not None and rank(level) > rank(declared):
                stricter.append(f"{column} ({level})")
        if stricter:
            findings.append(
                Finding(
                    object_id,
                    part,
                    "R03",
                    f"dimension {dimension.name} is declared {declared} but reads "
                    f"{', '.join(stricter)} according to the catalog tags",
                )
            )
    for measure in entity.measures or []:
        part = f"measure:{measure.name}"
        try:
            report_missing(part, (*columns_read(measure.expr), *columns_read(measure.filter)))
        except ExpressionError as error:
            findings.append(
                Finding(object_id, part, "R02", _unreadable(f"measure {measure.name}", error))
            )
    for rule in entity.rules or []:
        part = f"rule:{rule.name}"
        try:
            report_missing(part, columns_read(rule.expr))
        except ExpressionError as error:
            findings.append(
                Finding(object_id, part, "R02", _unreadable(f"rule {rule.name}", error))
            )
    for relationship in entity.relationships or []:
        part = f"relationship:{relationship.name}"
        report_missing(part, (k.from_ for k in relationship.keys))
        target = by_name.get(relationship.to)
        target_columns = view.tables.get(target.source.table) if target else None
        if target is not None and target_columns is not None:
            report_missing(
                part, (k.to for k in relationship.keys), target.source.table, target_columns
            )
    return findings


def find_issues(
    entities: Iterable[Entity], terms: Iterable[GlossaryTerm], view: CatalogView
) -> list[Finding]:
    """All reference issues R01 to R04 of these objects against this catalog."""
    entity_list = list(entities)
    by_name = {e.name: e for e in entity_list}
    findings: list[Finding] = []
    for entity in entity_list:
        findings.extend(_entity_findings(entity, by_name, view))
    for term in terms:
        if term.catalog_term is not None and term.catalog_term not in view.terms:
            findings.append(
                Finding(
                    f"glossary_term:{term.name}",
                    "catalog_term",
                    "R04",
                    f"catalog term {term.catalog_term!r} is not in the catalog",
                )
            )
    return _merge(findings)


def _merge(findings: list[Finding]) -> list[Finding]:
    """One finding per (object, part, code); messages of repeated keys are joined."""
    merged: dict[tuple[str, str, str], Finding] = {}
    for finding in findings:
        existing = merged.get(finding.key)
        if existing is None:
            merged[finding.key] = finding
        else:
            merged[finding.key] = Finding(*finding.key, f"{existing.message}; {finding.message}")
    return list(merged.values())


def load_view(connection: Connection) -> CatalogView:
    """The catalog view from the catalog tables (datasets not marked removed)."""
    tables: dict[str, dict[str, str | None]] = {}
    keys: dict[str, set[str]] = {}
    types: dict[str, dict[str, str]] = {}
    rows = connection.execute(
        select(
            catalog_dataset.c.engine_fqn,
            catalog_column.c.name,
            catalog_column.c.derived_sensitivity,
            catalog_column.c.is_primary_key,
            catalog_column.c.data_type,
        )
        .select_from(
            catalog_dataset.outerjoin(
                catalog_column, catalog_column.c.dataset_id == catalog_dataset.c.id
            )
        )
        .where(catalog_dataset.c.removed_at.is_(None))
    )
    for fqn, name, derived, is_key, data_type in rows:
        columns = tables.setdefault(fqn, {})
        if name is not None:
            columns[name.lower()] = derived
            types.setdefault(fqn, {})[name.lower()] = data_type
            if is_key:
                keys.setdefault(fqn, set()).add(name.lower())
    terms: set[str] = set()
    for catalog_id, name in connection.execute(
        select(catalog_glossary_term.c.catalog_id, catalog_glossary_term.c.name)
    ):
        terms.update(value for value in (catalog_id, name) if value)
    return CatalogView(tables, frozenset(terms), {k: frozenset(v) for k, v in keys.items()}, types)


def open_issues(connection: Connection) -> list[Finding]:
    """The open issues, in the order they were opened."""
    return [
        Finding(r.object_id, r.part, r.code, r.message)
        for r in connection.execute(
            select(issue_table).where(issue_table.c.closed_at.is_(None)).order_by(issue_table.c.id)
        )
    ]


def plan_changes(
    connection: Connection,
    entities: Iterable[Entity],
    terms: Iterable[GlossaryTerm],
    keep: Collection[str] = (),
) -> Changes:
    """Compare the findings against the catalog tables with the open rows. Writes nothing.

    Open issues of the objects in `keep` (object ids whose definition file could not be read)
    are left exactly as they are.
    """
    found = {f.key: f for f in find_issues(entities, terms, load_view(connection))}
    still_open: set[tuple[str, str, str]] = set()
    to_close: list[int] = []
    to_reword: list[tuple[int, str]] = []
    for row in connection.execute(
        select(issue_table).where(issue_table.c.closed_at.is_(None)).order_by(issue_table.c.id)
    ):
        if row.object_id in keep or row.code not in CHECK_CODES:
            continue
        key = (row.object_id, row.part, row.code)
        current = found.get(key)
        if current is None or key in still_open:
            to_close.append(row.id)
            continue
        still_open.add(key)
        if current.message != row.message:
            to_reword.append((row.id, current.message))
    to_open = tuple(f for k, f in found.items() if k not in still_open)
    return Changes(to_open, tuple(to_close), tuple(to_reword))


def apply_changes(connection: Connection, changes: Changes, now: datetime | None = None) -> None:
    moment = now or datetime.now(UTC)
    if changes.to_open:
        connection.execute(
            insert(issue_table),
            [
                {
                    "object_id": f.object_id,
                    "part": f.part,
                    "code": f.code,
                    "message": f.message,
                    "opened_at": moment,
                }
                for f in changes.to_open
            ],
        )
    for issue_id in changes.to_close:
        connection.execute(
            update(issue_table)
            .where(and_(issue_table.c.id == issue_id, issue_table.c.closed_at.is_(None)))
            .values(closed_at=moment)
        )
    for issue_id, message in changes.to_reword:
        connection.execute(
            update(issue_table).where(issue_table.c.id == issue_id).values(message=message)
        )


def check(
    connection: Connection,
    entities: Iterable[Entity],
    terms: Iterable[GlossaryTerm],
    now: datetime | None = None,
    keep: Collection[str] = (),
) -> Changes:
    """Run the reference check and write `reference_issue`. Returns what changed."""
    entity_list, term_list = list(entities), list(terms)
    changes = plan_changes(connection, entity_list, term_list, keep)
    apply_changes(connection, changes, now)
    return changes
