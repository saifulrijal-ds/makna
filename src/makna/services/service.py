"""The services: `search`, `get_definition`, `list_related`, `compile_query`, and `resolve`.

The first four are WP-12, `resolve` is WP-20.

`Services` holds the database engine, the embedding provider, the snapshot cache, and the
governance policy. Every method takes a `Caller` first, checks the permission of section 11,
validates its input before any work, and writes one `tool_call_log` row whatever the outcome.

- **Answers** are typed views (`makna.services.views`), or the compiler's `CompileResponse`.
- **Refusals** are `ServiceError` (`NOT_FOUND`, `PERMISSION_DENIED`, `INVALID_INPUT`,
  `CATALOG_NOT_SYNCED`) or the compiler's `QueryError`, which passes through with its own code.
- **Anything else** that goes wrong becomes `ServiceError(INTERNAL)` with a fixed message: no
  exception text leaves a service. A `GovernanceError` is the one exception that is understood:
  a metric that reads a personal column where that is not allowed is `BROKEN_REFERENCE` with the
  issue `R05` (ARCHITECTURE 5.3).

No service runs SQL on the engine or accepts SQL text (D-21): `compile_query` returns the SQL of
a structured request and nothing more.
"""

from __future__ import annotations

import datetime
import logging
import re
import threading
from collections.abc import Collection, Iterator, Mapping
from contextlib import contextmanager
from typing import Any, Literal

from pydantic import ValidationError
from sqlalchemy import Engine

from makna.compiler.compile import compile_plan
from makna.compiler.governance import GovernanceError
from makna.compiler.plan import QueryPlan, plan_request
from makna.compiler.snapshot import Model
from makna.model.definitions import NAME_PATTERN, Entity, GlossaryTerm, Metric, parse_definition
from makna.model.governance import GovernancePolicy
from makna.model.metrics import dependency_closure, metric_unit
from makna.model.request import CompileResponse, ErrorCode, QueryError, QueryRequest
from makna.model.search import EmbeddingProvider, SearchSettings
from makna.resolve import Resolution, resolve
from makna.search.confidence import AMBIGUOUS_GUIDANCE, LOW_GUIDANCE
from makna.search.embedding import EmbeddingError
from makna.search.hybrid import HybridSearch, SearchError
from makna.services import accounts, objects, permissions
from makna.services.accounts import AccountStore
from makna.services.approval import ApprovalSettings
from makna.services.call_reader import DEFAULT_CALL_PAGE, ToolCallPage, read_tool_calls
from makna.services.caller import Caller
from makna.services.calllog import CallLog, CallState
from makna.services.catalog_admin import CatalogAdmin, CatalogSyncConfig
from makna.services.definitions import DefinitionReader
from makna.services.derive import make_derive, personal_column_issue
from makna.services.discovery import Discovery
from makna.services.errors import ServiceError, ServiceErrorCode, invalid_input
from makna.services.filter_types import check_filter_types
from makna.services.lifecycle import Lifecycle
from makna.services.redact import redact_value
from makna.services.related import RELATIONS, list_related
from makna.services.snapshot import Snapshot, SnapshotCache
from makna.services.text_check import check_deep, check_request_bounds, check_text
from makna.services.views import (
    DefinitionView,
    RelatedOutcome,
    SearchHit,
    SearchOutcome,
    cut,
)

logger = logging.getLogger(__name__)

MAX_QUERY_LENGTH = 500
MAX_LIMIT = 10
DEFAULT_LIMIT = 5
_FIELD_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")
SEARCH_KINDS = ("metric", "glossary_term", "entity", "dimension", "column")
DETAILS = ("brief", "full")
SUPPORTED_DIALECTS = ("postgres", "duckdb")

INTERNAL_MESSAGE = (
    "Something went wrong in Makna and the request could not be answered. "
    "Try again; if it keeps happening, ask an administrator to check the server log."
)
NOT_SYNCED_MESSAGE = (
    "No catalog has been synced, so Makna cannot compile queries: column names are checked "
    "only against the catalog. Ask an administrator to run `makna catalog sync`."
)
SEARCH_UNAVAILABLE_MESSAGE = (
    "The search index is not ready. Ask an administrator to run `makna index build`."
)
KINDS_GUIDANCE = (
    "No definition clearly matches among the kinds searched ({kinds}); read the descriptions "
    "of the hits before deciding. If none of them is what the user asked for, say so and do not "
    "approximate it with a different one."
)


class Services:
    """The service layer of one process. Methods are safe to call from several threads."""

    def __init__(
        self,
        engine: Engine,
        provider: EmbeddingProvider,
        *,
        policy: GovernancePolicy,
        dialect: str = "postgres",
        search_settings: SearchSettings | None = None,
        definitions_repo: str | None = None,
        approval: ApprovalSettings | None = None,
        catalog_sync: CatalogSyncConfig | None = None,
    ) -> None:
        if dialect not in SUPPORTED_DIALECTS:
            raise ValueError(
                f"dialect must be one of {', '.join(SUPPORTED_DIALECTS)}, not {dialect!r}"
            )
        self._engine = engine
        self._dialect: Literal["postgres", "duckdb"] = (
            "duckdb" if dialect == "duckdb" else "postgres"
        )
        self._policy = policy
        self._search = HybridSearch(engine, provider, search_settings)
        self._cache = SnapshotCache(engine)
        self._calls = CallLog(engine)
        self._discovery = Discovery(engine, self._cache)
        self._warned: set[tuple[str, str]] = set()
        self._warn_lock = threading.Lock()
        self._reader = DefinitionReader(self, self._warn_stale_policy)
        self._lifecycle = Lifecycle(
            engine,
            provider,
            derive=make_derive(policy, dialect),
            repo_path=definitions_repo,
            settings=approval or ApprovalSettings(governance_team="data-governance"),
            policy=policy,
            dialect=dialect,
        )
        self._catalog_admin = CatalogAdmin(
            engine, self._lifecycle, definitions_repo=definitions_repo, config=catalog_sync
        )

    @property
    def policy(self) -> GovernancePolicy:
        """The governance policy of the server configuration, read-only after construction."""
        return self._policy

    @property
    def accounts(self) -> AccountStore:
        """Users and tokens on this database, for the web app (it holds no engine)."""
        return AccountStore(self._engine)

    @property
    def lifecycle(self) -> Lifecycle:
        """The write path of the definition store (WP-18): the seven lifecycle actions and the
        index sync. Refuses every action when the definitions are a plain directory."""
        return self._lifecycle

    @property
    def catalog_admin(self) -> CatalogAdmin:
        """The page reads and the two sync buttons of `/admin/catalog` (WP-19C); admin only."""
        return self._catalog_admin

    @property
    def discovery(self) -> Discovery:
        """The reads the discovery pages need besides the four services (WP-17)."""
        return self._discovery

    @property
    def snapshots(self) -> SnapshotCache:
        return self._cache

    def dispose(self) -> None:
        """Release the database connections."""
        self._engine.dispose()

    # --- the log pages (WP-19C) -----------------------------------------------------------

    def tool_calls(
        self,
        caller: Caller,
        *,
        tool: str | None = None,
        status: str | None = None,
        before: int | None = None,
        size: int = DEFAULT_CALL_PAGE,
    ) -> ToolCallPage:
        """A page of `tool_call_log`, newest first, for `/logs/tool-calls`: approvers and admins
        only (`PERMISSION_DENIED` for anyone else, a token included). It reads and writes no
        row, and logs nothing (see `makna.services.call_reader`)."""
        return read_tool_calls(
            self._engine, caller, tool=tool, status=status, before=before, size=size
        )

    # --- logging and errors --------------------------------------------------------------

    def _warn_stale_policy(self, stored: str, running: str) -> None:
        """One warning per pair: the index holds dimensions made under another policy."""
        with self._warn_lock:
            if (stored, running) in self._warned:
                return
            self._warned.add((stored, running))
        logger.warning(
            "the index holds available dimensions computed under another governance policy "
            "(stored %s, running %s); they are computed from the snapshot instead. Run "
            "`makna index build` to store them again.",
            stored,
            running,
        )

    @contextmanager
    def _logged(self, caller: Caller, tool: str) -> Iterator[CallState]:
        """Time the call and write its `tool_call_log` row, whatever happens in the body.

        No answer of any kind without a log row (ARCHITECTURE section 14): a call, refused or not,
        whose row cannot be written is `INTERNAL` with no details. Only `INTERNAL` itself, when even
        it cannot be logged, is returned without a row. The failed write is logged.
        """
        call = CallState(caller, tool)
        try:
            yield call
        except ServiceError as error:
            internal = error.code == ServiceErrorCode.INTERNAL
            call.fail("error" if internal else "refused", str(error.code))
            if not self._calls.write(call) and not internal:
                raise ServiceError(ServiceErrorCode.INTERNAL, INTERNAL_MESSAGE) from None
            raise
        except QueryError as error:
            call.fail("refused", str(error.code))
            if not self._calls.write(call):
                raise ServiceError(ServiceErrorCode.INTERNAL, INTERNAL_MESSAGE) from None
            raise
        except Exception as error:
            logger.error("service call failed: tool=%s error=%s", tool, type(error).__name__)
            call.fail("error", str(ServiceErrorCode.INTERNAL))
            self._calls.write(call)
            raise ServiceError(ServiceErrorCode.INTERNAL, INTERNAL_MESSAGE) from None
        else:
            call.status = "ok"
            if not self._calls.write(call):
                raise ServiceError(ServiceErrorCode.INTERNAL, INTERNAL_MESSAGE) from None

    def refuse_input(
        self, caller: Caller, tool: str, fields: Collection[object], allowed: Collection[str]
    ) -> None:
        """Refuse a `search`, `get_definition`, or `list_related` call that names fields the tool
        does not have, so the refusal gets its log row like every other (section 14). Always
        raises `INVALID_INPUT`. Only the names of the fields are kept, and only names that look
        like names (at most 10); no value is ever passed in."""
        if tool not in ("search", "get_definition", "list_related"):
            raise ValueError(f"unknown tool {tool!r}")
        with self._logged(caller, tool) as call:
            names = sorted({f for f in fields if isinstance(f, str) and _FIELD_NAME.fullmatch(f)})
            # Redacted like every logged string: a key can be an account number.
            call.request = {"unknown_fields": [redact_value(n, 64) for n in names[:10]]}
            raise ServiceError(
                ServiceErrorCode.INVALID_INPUT,
                f"{tool} has no field {', '.join(names[:10]) if names else 'with that name'}. "
                f"Use only: {', '.join(sorted(allowed))}.",
                {"field": "arguments", "fields": names[:10], "allowed": sorted(allowed)},
            )

    # --- search --------------------------------------------------------------------------

    def search(
        self,
        caller: Caller,
        query: str,
        *,
        kinds: Collection[str] | None = None,
        domain: str | None = None,
        include_deprecated: bool = False,
        limit: int = DEFAULT_LIMIT,
    ) -> SearchOutcome:
        """Find objects by meaning. Viewers and tokens see approved objects only (deprecated
        ones when `include_deprecated`); curators and above also see drafts and proposals."""
        with self._logged(caller, "search") as call:
            call.request = CallLog.search_request(query, kinds, domain, include_deprecated, limit)
            text = self._check_search(query, kinds, domain, include_deprecated, limit)
            permissions.require(caller, permissions.Permission.READ_APPROVED)
            role = "curator" if permissions.can_see_drafts(caller) else "viewer"
            chosen = list(kinds) if kinds else None
            try:
                found = self._search.search(
                    text,
                    role=role,
                    kinds=chosen,
                    domain=domain,
                    include_deprecated=include_deprecated,
                    limit=limit,
                )
            except (SearchError, EmbeddingError) as error:
                logger.warning("search is not available: %s", type(error).__name__)
                raise ServiceError(ServiceErrorCode.INTERNAL, SEARCH_UNAVAILABLE_MESSAGE) from None
            with self._engine.connect() as connection:
                rows = objects.fetch_objects(
                    connection, [_owner_id(h.object_id) for h in found.hits]
                )
            hits = [_search_hit(hit, rows) for hit in found.hits]
            guidance = found.confidence.guidance
            if guidance == LOW_GUIDANCE and chosen and "metric" not in chosen:
                guidance = KINDS_GUIDANCE.format(kinds=", ".join(chosen))
            if found.ambiguous_between:
                guidance = AMBIGUOUS_GUIDANCE
            outcome = SearchOutcome(
                confidence=found.confidence.band,
                ambiguous_between=list(found.ambiguous_between),
                guidance=guidance,
                hits=hits,
            )
            call.result = {"ids": [hit.id for hit in hits], "confidence": outcome.confidence}
            if outcome.ambiguous_between:
                call.result["ambiguous_between"] = outcome.ambiguous_between
            return outcome

    @staticmethod
    def _check_search(
        query: object,
        kinds: object,
        domain: object,
        include_deprecated: object,
        limit: object,
    ) -> str:
        if not isinstance(query, str) or not query.strip():
            raise invalid_input("query", "give the words to search for; it must not be empty")
        check_text("query", query)
        if len(query) > MAX_QUERY_LENGTH:
            raise invalid_input(
                "query", f"at most {MAX_QUERY_LENGTH} characters", maximum=MAX_QUERY_LENGTH
            )
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= MAX_LIMIT:
            raise invalid_input("limit", f"a whole number from 1 to {MAX_LIMIT}", maximum=MAX_LIMIT)
        if kinds is not None:
            allowed = list(SEARCH_KINDS)
            if (
                isinstance(kinds, str)
                or not isinstance(kinds, (list, tuple, set, frozenset))
                or not kinds
                or any(k not in allowed for k in kinds)
            ):
                raise invalid_input(
                    "kinds", "a non-empty list of kinds from the allowed list", allowed=allowed
                )
        if domain is not None and (
            not isinstance(domain, str) or not re.fullmatch(NAME_PATTERN, domain)
        ):
            raise invalid_input("domain", "a domain name such as lending")
        if not isinstance(include_deprecated, bool):
            raise invalid_input("include_deprecated", "true or false")
        return query.strip()

    # --- resolve -------------------------------------------------------------------------

    def resolve(self, caller: Caller, question: str, today: datetime.date) -> Resolution:
        """Read a question as a request, by rules (ARCHITECTURE 8.4): the test bench's resolver.

        `today` is the date the question counts as today; nothing here reads the clock. The search
        covers approved metrics and glossary terms for every role, and the answer is a candidate
        request, never a compiled query: the bench compiles it separately through `compile_query`.
        Only callers who may use the test bench (not a token) may call it.
        """
        with self._logged(caller, "resolve") as call:
            call.request = CallLog.resolve_request(question, today)
            text = self._check_question(question, today)
            permissions.require(caller, permissions.Permission.USE_TEST_BENCH)
            snapshot, _ = self._cache.current()
            try:
                resolution = resolve_on_snapshot(
                    self._search, self._engine, snapshot, text, today, self._policy
                )
            except (SearchError, EmbeddingError) as error:
                logger.warning("search is not available: %s", type(error).__name__)
                raise ServiceError(ServiceErrorCode.INTERNAL, SEARCH_UNAVAILABLE_MESSAGE) from None
            call.result = {
                "ids": [c.id for c in resolution.candidates],
                "status": resolution.status,
                "confidence": resolution.confidence,
            }
            return resolution

    @staticmethod
    def _check_question(question: object, today: object) -> str:
        if not isinstance(question, str) or not question.strip():
            raise invalid_input("question", "give the question to resolve; it must not be empty")
        check_text("question", question)
        if len(question) > MAX_QUERY_LENGTH:
            raise invalid_input(
                "question", f"at most {MAX_QUERY_LENGTH} characters", maximum=MAX_QUERY_LENGTH
            )
        if not isinstance(today, datetime.date):
            raise invalid_input("today", "a date")
        return question.strip()

    # --- get_definition ------------------------------------------------------------------

    def get_definition(self, caller: Caller, id: str, *, detail: str = "full") -> DefinitionView:
        """The full definition of one object by id. An object the caller may not see is
        `NOT_FOUND`, exactly like an id that does not exist."""
        with self._logged(caller, "get_definition") as call:
            call.request = CallLog.id_request(id, detail=detail)
            self._check_id(id)
            if detail not in DETAILS:
                raise invalid_input("detail", "brief or full", allowed=list(DETAILS))
            permissions.require(caller, permissions.Permission.READ_APPROVED)
            sees_drafts = permissions.can_see_drafts(caller)
            snapshot, _ = self._cache.current()
            with self._engine.connect() as connection:
                view = self._reader.read(
                    connection, snapshot, id, sees_drafts=sees_drafts, detail=detail
                )
                if view is None:
                    raise _not_found(connection, id, sees_drafts)
            call.result = {"ids": [view.id]}
            return view

    @staticmethod
    def _check_id(object_id: object) -> None:
        if not isinstance(object_id, str) or not object_id:
            raise invalid_input("id", "an id of the form kind:name, for example metric:npf_ratio")
        if len(object_id) > objects.MAX_ID_LENGTH:
            raise invalid_input(
                "id", f"at most {objects.MAX_ID_LENGTH} characters", maximum=objects.MAX_ID_LENGTH
            )
        if objects.ID_PATTERN.fullmatch(object_id) is None:
            raise invalid_input(
                "id",
                "an id of the form kind:name, for example metric:npf_ratio",
                kinds=list(objects.ID_KINDS),
            )

    # --- list_related --------------------------------------------------------------------

    def list_related(
        self,
        caller: Caller,
        id: str,
        *,
        relation: str | None = None,
        include_deprecated: bool = False,
    ) -> RelatedOutcome:
        """Up to 20 objects related to one object, with one-line descriptions. Objects the
        caller may not see are never listed."""
        with self._logged(caller, "list_related") as call:
            call.request = CallLog.id_request(
                id, relation=relation, include_deprecated=include_deprecated
            )
            self._check_id(id)
            if relation is not None and relation not in RELATIONS:
                raise invalid_input(
                    "relation", "one of the allowed relations", allowed=list(RELATIONS)
                )
            if not isinstance(include_deprecated, bool):
                raise invalid_input("include_deprecated", "true or false")
            permissions.require(caller, permissions.Permission.READ_APPROVED)
            sees_drafts = permissions.can_see_drafts(caller)
            with self._engine.connect() as connection:
                if not self._reader.exists(connection, id, sees_drafts=sees_drafts):
                    raise _not_found(connection, id, sees_drafts)
                items = list_related(
                    connection,
                    id,
                    sees_drafts=sees_drafts,
                    include_deprecated=include_deprecated,
                    relation=relation,
                )
            call.result = {"ids": [item.id for item in items]}
            return RelatedOutcome(related=items)

    # --- compile_query -------------------------------------------------------------------

    def compile_query(
        self, caller: Caller, request: QueryRequest | Mapping[str, Any]
    ) -> CompileResponse:
        """Turn a structured request into SQL for the configured dialect, using only the
        approved snapshot, whatever the caller's role. Nothing is run."""
        with self._logged(caller, "compile_query") as call:
            snapshot: Snapshot | None = None
            parsed: QueryRequest | None = None
            try:
                call.request = CallLog.compile_request(request, None)
                raw = request.model_dump() if isinstance(request, QueryRequest) else request
                check_deep("", raw)
                if isinstance(raw, Mapping):
                    check_request_bounds(raw)
                parsed = self._parse_request(request)
                permissions.require(caller, permissions.Permission.COMPILE)
                # D-30 and the covered tables come from the snapshot the compile uses.
                snapshot, _ = self._cache.current()
                require_catalog(snapshot)
                call.request = CallLog.compile_request(parsed, snapshot.model)
                response = self._compile(caller, snapshot, parsed)
            except QueryError as error:
                if error.code == ErrorCode.PERSONAL_DATA_REFUSED:
                    call.request = CallLog.refusal_request(
                        parsed, snapshot.model if snapshot is not None else None
                    )
                raise
            call.result = {"ids": [response.metric.id], "dialect": response.dialect}
            return response

    @staticmethod
    def _parse_request(request: object) -> QueryRequest:
        if isinstance(request, QueryRequest):
            return request
        if not isinstance(request, Mapping):
            raise invalid_input("request", "a structured request: a metric and its options")
        try:
            return QueryRequest.model_validate(dict(request))
        except ValidationError as error:
            fields = sorted(
                {".".join(str(p) for p in e["loc"]) or "request" for e in error.errors()}
            )
            raise ServiceError(
                ServiceErrorCode.INVALID_INPUT,
                "The request does not have the shape of section 7.1: check the fields "
                f"{', '.join(fields)}.",
                {"fields": fields},
            ) from None

    def _compile(
        self, caller: Caller, snapshot: Snapshot, request: QueryRequest
    ) -> CompileResponse:
        if request.metric not in snapshot.model.metrics:
            self._refuse_unapproved(caller, request.metric)
        return compile_on_snapshot(snapshot, request, policy=self._policy, dialect=self._dialect)

    def _refuse_unapproved(self, caller: Caller, metric: str) -> None:
        """A curator who asks for a draft learns it is not approved; everyone else gets the
        compiler's `UNKNOWN_METRIC`, which is the answer for an id that does not exist."""
        if not permissions.can_see_drafts(caller):
            return
        with self._engine.connect() as connection:
            row = objects.fetch_object(connection, f"metric:{metric}")
        if row is not None and row.status in ("draft", "in_review"):
            raise QueryError(
                ErrorCode.NOT_APPROVED,
                f"Metric {metric} is {row.status.replace('_', ' ')} and cannot be used until it "
                "is approved. Choose an approved metric.",
                {"metric": metric, "status": row.status},
            )


# --- authentication for an interface ---


def authenticate_bearer_token(services: Services, raw: str, channel: str) -> Caller:
    """The `Caller` of a bearer token on `channel`, on the database of `services`: what an
    interface that authenticates each request (the MCP endpoint) calls, so it never holds the
    database engine. It is `makna.services.accounts.authenticate_token` and raises what that
    raises: `AuthenticationError` for any token that cannot act, and `AccountStoreError` when the
    user store is down. Synchronous: it reads the database."""
    return accounts.authenticate_token(services._engine, raw, channel)


# --- the compile path shared with the evals ---


def require_catalog(snapshot: Snapshot) -> None:
    """D-30: no synced catalog, no compiling. Raises `CATALOG_NOT_SYNCED`."""
    if not snapshot.catalog_synced:
        # No catalog, so the levels the catalog derives are unknown: keep no value.
        raise ServiceError(ServiceErrorCode.CATALOG_NOT_SYNCED, NOT_SYNCED_MESSAGE)


def compile_on_snapshot(
    snapshot: Snapshot,
    request: QueryRequest,
    *,
    policy: GovernancePolicy,
    dialect: Literal["postgres", "duckdb"],
) -> CompileResponse:
    """Plan and compile `request` against the approved snapshot: the part of `compile_query`
    that follows its input checks, permission check, and catalog check, and precedes its log row.

    It is the one compile path of the product. `compile_query` calls it, and so do the compile
    evals (`evals/`), which log nothing and so must not go through the service. Raises
    `QueryError`, or `ServiceError` for `CATALOG_NOT_SYNCED` (a table the plan reads is not in
    the catalog, D-30) and `INTERNAL`.
    """
    model = snapshot.model
    if request.metric in model.metrics:
        _refuse_broken_metric(model, snapshot, request.metric)
    try:
        plan = plan_request(model, request, enforce_status=True, governance=policy)
        missing = sorted(_plan_tables(model, plan) - snapshot.tables)
        if missing:
            # D-30 per table: the catalog levels of a table the plan reads must be there.
            raise ServiceError(
                ServiceErrorCode.CATALOG_NOT_SYNCED,
                "The catalog has no data about the table(s) this query reads "
                f"({', '.join(missing)}), so Makna cannot check them: column names and "
                "personal-data tags come only from the catalog. Ask an administrator to "
                "run `makna catalog sync` with an export that covers them.",
                {"tables": missing},
            )
        check_filter_types(model, plan, snapshot.column_types)
        return compile_plan(model, plan, dialect)
    except GovernanceError as error:
        raise _personal_column_error(error, model, request.metric) from None


# --- the resolve path shared with the evals ---

RESOLVE_KINDS = ("metric", "glossary_term")
RESOLVE_HITS = 10


def resolve_on_snapshot(
    search: HybridSearch,
    engine: Engine,
    snapshot: Snapshot,
    question: str,
    today: datetime.date,
    policy: GovernancePolicy,
) -> Resolution:
    """Search approved metrics and glossary terms, read the related metrics of the glossary hits,
    and resolve the question against the approved snapshot: what `Services.resolve` does after its
    input and permission checks and before its log row.

    The one resolve path of the product, as `compile_on_snapshot` is the one compile path: the
    resolver evals (`evals/`) call it, and log nothing. Search is for role `viewer`, so a draft is
    never a candidate, whoever asks. Raises what the search raises (`SearchError`,
    `EmbeddingError`).
    """
    found = search.search(question, role="viewer", kinds=list(RESOLVE_KINDS), limit=RESOLVE_HITS)
    terms = [hit.object_id for hit in found.hits if hit.kind == "glossary_term"]
    related: dict[str, list[str]] = {}
    if terms:
        with engine.connect() as connection:
            rows = objects.fetch_objects(connection, terms)
        for term_id, row in rows.items():
            official = parse_definition(row.official) if row.official is not None else None
            if row.status == "approved" and isinstance(official, GlossaryTerm):
                related[term_id] = list(official.related or [])
    return resolve(
        question, today, found=found, model=snapshot.model, policy=policy, glossary_related=related
    )


# --- helpers ---


def _owner_id(object_id: str) -> str:
    kind, _, name = object_id.partition(":")
    return f"entity:{name.partition('.')[0]}" if kind in ("dimension", "rule") else object_id


def _search_hit(hit: Any, rows: Mapping[str, objects.ObjectRow]) -> SearchHit:
    kind = hit.kind
    row = rows.get(_owner_id(hit.object_id))
    label = hit.object_id.partition(":")[2]
    type_: str | None = None
    unit: str | None = None
    if row is not None and hit.object_id == row.id:
        label = row.label
        if kind == "metric":
            served = row.definition
            if isinstance(served, Metric):
                type_ = served.type
                unit = metric_unit(served)
    else:
        label = _part_label(hit, row)
    return SearchHit(
        id=hit.object_id,
        label=label,
        kind=kind,
        description=cut(hit.description),
        matched_terms=list(hit.matched_terms),
        type=type_,
        unit=unit,
        status=None if hit.status == "approved" else hit.status,
    )


def _part_label(hit: Any, row: objects.ObjectRow | None) -> str:
    """The label of a dimension, rule, column, or catalog term hit: the label the definition
    gives it, else the first of the document's names (its name with spaces)."""
    first = str(hit.names.split(" ; ")[0])
    if hit.kind not in ("dimension", "rule") or row is None:
        return first
    entity = row.definition
    if not isinstance(entity, Entity):
        return first
    part = hit.object_id.partition(":")[2].partition(".")[2]
    found: Any = None
    if hit.kind == "dimension":
        found = next((d for d in entity.dimensions if d.name == part), None)
    else:
        found = next((r for r in entity.rules or [] if r.name == part), None)
    return str(found.label) if found is not None and found.label else first


def _not_found(connection: Any, object_id: str, sees_drafts: bool) -> ServiceError:
    close = objects.close_ids(connection, object_id, sees_drafts)
    return ServiceError(
        ServiceErrorCode.NOT_FOUND,
        f"There is no object with the id {object_id}."
        + (f" Did you mean {', '.join(close)}?" if close else "")
        + " Search for it and use the id exactly as the hit gives it.",
        {"id": object_id, "close_ids": close},
    )


def _plan_tables(model: Model, plan: QueryPlan) -> set[str]:
    """The tables (lower case `engine_fqn`) every entity of the plan reads, joins included."""
    names: set[str] = {d.entity for d in plan.dimensions} | {f.entity for f in plan.filters}
    names |= {g.entity for g in plan.guard}
    for item in plan.inputs:
        names.add(item.measure_entity)
        names |= {r.entity for r in item.measure_rules}
        names |= {f.entity for f in item.definition_filters}
        for entity_path in item.paths:
            names.add(entity_path.entity)
            for step in entity_path.steps:
                names.update((step.entity, step.to))
    return {model.entities[n].source.table.lower() for n in names if n in model.entities}


def _members(model: Model, name: str) -> list[Metric]:
    """The metric of this name and what it depends on; broken inputs are left out, because the
    planner reports them."""
    root = model.metrics.get(name)
    return [] if root is None else dependency_closure(model.metrics, root, strict=False)


def _refuse_broken_metric(model: Model, snapshot: Snapshot, name: str) -> None:
    """`BROKEN_REFERENCE` for a metric (or an input) with an open `R05` issue, before any
    planning (ARCHITECTURE 5.3)."""
    problems = [
        {"code": issue.code, "object": f"metric:{member.name}", "message": issue.message}
        for member in _members(model, name)
        for issue in snapshot.metric_issues.get(member.name, ())
    ]
    if problems:
        raise _broken(problems)


def _broken(issues: list[dict[str, str]]) -> QueryError:
    """`BROKEN_REFERENCE` for `R05` issues: the message says what a curator must change."""
    return QueryError(
        ErrorCode.BROKEN_REFERENCE,
        "The definitions this metric depends on are broken: "
        + "; ".join(i["message"] for i in issues)
        + ". A curator must change the definition or the catalog tags.",
        {"issues": issues},
    )


def _personal_column_error(error: GovernanceError, model: Model, metric: str) -> Exception:
    """The structured refusal for a `GovernanceError` about a personal column, or `INTERNAL`
    for any other kind. The internal reason goes to the application log as names only."""
    if error.table is None or error.column is None:
        logger.warning(
            "compile: the final check failed for metric %s (%s)", metric, type(error).__name__
        )
        return ServiceError(ServiceErrorCode.INTERNAL, INTERNAL_MESSAGE)
    logger.warning(
        "compile: metric %s reads personal column %s of table %s where that is not allowed",
        metric,
        error.column,
        error.table,
    )
    _, message = personal_column_issue(error.table, error.column, model.derived_sensitivity)
    return _broken([{"code": "R05", "object": f"metric:{metric}", "message": message}])
