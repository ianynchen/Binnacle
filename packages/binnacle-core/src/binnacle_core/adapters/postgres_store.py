"""PostgreSQL store adapter (ARCHITECTURE.md §4 / §4.1; docs/binnacle-core/components/02-store-and-migrations.md).

The only place binnacle touches PostgreSQL: migrations, transactions, and the
write primitives the Lifecycle Engine composes above this layer. All objects
live under a constructor-supplied `schema_name` (§4.1's ownership boundary).

Migration mechanics (both documented here since they're exercised directly by
tests/db/test_migrations.py, not only through `migrate()`):

- yoyo is sync; `migrate()` is async, so the actual work runs via
  `asyncio.to_thread` (stdlib — the plan's controller notes suggested
  `anyio.to_thread.run_sync`, but anyio isn't a project dependency and adding one
  for a single blocking call is unjustified per GUIDELINES.md §7; the stdlib
  equivalent does the same job with the same semantics for one self-contained
  blocking operation).
- `{schema}`/`{embedding_dim}` are templated into the packaged .sql files by
  plain `str.replace` (not `.format` — the JSONB defaults in 0001_schema.sql
  contain literal `{}` that `.format` would misparse as a field reference) into
  a temp directory yoyo reads from.
- Two schemas coexisting in one database requires yoyo's OWN bookkeeping tables
  (migration/lock/log/version) to be schema-scoped too, or applying migrations
  for schema B would see schema A's migration ids already marked applied and
  skip them. yoyo's psycopg backend supports exactly this via a `schema` URI
  query param that runs `SET search_path TO {schema}` on connect — used here via
  `_yoyo_uri` — which is why the schema must already exist (a preflight step)
  before the yoyo connection is opened.
"""

import asyncio
import re
import tempfile
from collections import defaultdict
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, overload
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from uuid import UUID

import psycopg
from pgvector import Vector
from pgvector.psycopg import register_vector_async
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool
from yoyo import get_backend, read_migrations

from binnacle_core.application.cursors import decode_cursor, encode_cursor
from binnacle_core.application.ports import DecisionRow, InsertOutcome, StorePort, Tx
from binnacle_core.domain.errors import (
    ConfigError,
    DecisionNotFound,
    EmbeddingDimensionMismatch,
    IdempotencyConflict,
    InvalidSort,
    ItemAlreadyResolved,
    ItemNotFound,
)
from binnacle_core.domain.models import (
    Actor,
    CompactDecision,
    Decision,
    DomainRecord,
    DomainSummary,
    ExportBundle,
    HistoryRecord,
    Link,
    LinkKind,
    OptionConsidered,
    Page,
    PartialReplacement,
    QueueItem,
    QueueItemView,
    QueueKind,
    Ref,
    Tier,
    Transition,
)

MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"

_QUEUE_DEDUP_TARGET = (
    "(kind, decision_id, COALESCE(target_id, '00000000-0000-0000-0000-000000000000'::uuid))"
    " WHERE NOT resolved"
)

# FR-6.7 default compact-projection truncation length.
_DEFAULT_COMPACT_CHARS = 200

# FR-6.1 default relevance status set — "current" only, unless widened by an
# explicit `status` filter or `include_archived`.
_DEFAULT_RELEVANT_STATUS = frozenset({"current"})

# `relevant()`'s four closed sort keys, mapped to their SQL expression.
_SORT_EXPRESSIONS: dict[str, str] = {
    "decided_at": "d.decided_at",
    "recorded_at": "d.recorded_at",
    "valid_until": "d.valid_until",
    "last_touched_at": "lt.last_touched_at",
}

# `open_queue()`'s three closed orderings, mapped to their leading sort
# expression (the value the keyset cursor carries).
_QUEUE_SORT_EXPRESSIONS: dict[str, str] = {
    "oldest": "q.proposed_at",
    "shakiest": "COALESCE(q.confidence, d.confidence, 1.0)",
    "domain": "d.domain",
}

# FR-6.6 export document schema version (the bundle's own JSON shape, distinct
# from `decisions.schema_version`).
_EXPORT_SCHEMA_VERSION = 1

# history()'s supersession-chain CTEs walk `links` kind SUPERSEDES, which the
# Lifecycle Engine keeps acyclic by construction (docs/binnacle-core/ARCHITECTURE.md §4: "checked
# in Lifecycle Engine via chain walk, not a DB constraint") — but that engine
# doesn't exist yet, and even once it does, a read path shouldn't trust writes it
# didn't validate itself (defense-in-depth). Both CTEs below track visited ids and
# stop on revisit (correct termination for any finite graph, cyclic or not); this
# cap is an extra hard stop in case that tracking is ever wrong.
_HISTORY_MAX_DEPTH = 64

# `self._schema` is interpolated directly into every DDL/DML f-string below
# (psycopg has no bind-parameter syntax for identifiers), so an unvalidated
# value is a SQL-injection vector. `BinnacleConfig` validates this same
# pattern, but `PostgresStore` is constructible directly (bypassing that
# config object entirely, e.g. in tests), so it re-validates here rather than
# trusting every caller to have gone through `BinnacleConfig` first.
_SCHEMA_NAME_RE = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")


class _PgTx(Tx):
    """Concrete `Tx`: carries the psycopg connection for one write transaction."""

    __slots__ = ("conn",)

    def __init__(self, conn: "psycopg.AsyncConnection[Any]") -> None:
        self.conn = conn


def _yoyo_uri(dsn: str, schema: str) -> str:
    """A yoyo connection URI for the psycopg3 backend (`postgresql+psycopg`), scoped
    to `schema` via yoyo's built-in `schema` query param (see module docstring).

    `public` stays on the search_path behind `schema` so unqualified type lookups
    (the `vector` type from pgvector, typically installed in `public` by the
    provisioning operator per §4.1) keep resolving — our own DDL never relies on
    search_path for table/index names (those are always `{schema}`-qualified), only
    yoyo's own bookkeeping tables and Postgres's built-in type lookups do.
    """
    parts = urlsplit(dsn)
    query = dict(parse_qsl(parts.query))
    query["schema"] = f"{schema}, public"
    return urlunsplit(("postgresql+psycopg", parts.netloc, parts.path, urlencode(query), ""))


def _render_migrations(dest: Path, schema: str, embedding_dim: int) -> None:
    """Copy the packaged migration files into `dest`, substituting `{schema}` and
    `{embedding_dim}` placeholders (plain string replacement — see module docstring)."""
    for src in sorted(MIGRATIONS_DIR.glob("*.sql")):
        text = src.read_text()
        text = text.replace("{schema}", schema).replace("{embedding_dim}", str(embedding_dim))
        (dest / src.name).write_text(text)


def _row_to_queue_item(row: dict[str, Any]) -> QueueItem:
    return QueueItem(
        item_id=row["item_id"],
        kind=row["kind"],
        decision_id=row["decision_id"],
        target_id=row["target_id"],
        proposed_by=Actor.from_str(row["proposed_by"]),
        proposed_at=row["proposed_at"],
        rationale=row["rationale"],
        confidence=row["confidence"],
        resolved=row["resolved"],
    )


def _row_to_transition(row: dict[str, Any]) -> Transition:
    return Transition(
        transition_id=row["transition_id"],
        decision_id=row["decision_id"],
        action=row["action"],
        actor=Actor.from_str(row["actor"]),
        at=row["at"],
        reason=row["reason"],
        new_status=row["new_status"],
        payload=row["payload"],
    )


def _partially_replaced_sql(schema: str) -> str:
    """SQL for `CompactDecision.partially_replaced` (FR-3.1c): whether any later
    decision replaced part of `d` (alias `d` in every compact projection below).

    Computed IN SQL, like `outcome_truncated`, for the same reason
    (docs/binnacle-core/components/04-query-and-assist.md's "compact projections
    are SQL-level" contract point) — a per-row follow-up query would make every
    listing N+1. `idx_links_to(to_id, kind)` serves the lookup directly.

    Every compact projection uses this one expression rather than hardcoding
    `False` where the flag is inconvenient: a listing that claims nothing was
    replaced is the misleading read FR-3.1c exists to prevent, and a hardcoded
    `False` is exactly that claim.
    """
    return (
        f"EXISTS (SELECT 1 FROM {schema}.links pl "
        "WHERE pl.to_id = d.decision_id AND pl.kind = 'PARTIALLY_SUPERSEDES')"
    )


def _row_to_link(row: dict[str, Any]) -> Link:
    """A `links` row as a `Link`, `part` included — the one projection every
    link read goes through, so no read can drop the `part` that distinguishes a
    partial replacement from a whole one (FR-3.1c)."""
    return Link(from_id=row["from_id"], to_id=row["to_id"], kind=row["kind"], part=row["part"])


def _row_to_decision(
    row: dict[str, Any], refs: list[Ref], links: list[tuple[UUID, str]]
) -> Decision:
    return Decision(
        decision_id=row["decision_id"],
        domain=row["domain"],
        tier=row["tier"],
        status=row["status"],
        scenario=row["scenario"],
        outcome=row["outcome"],
        reasoning=row["reasoning"],
        source=row["source"],
        recorded_by=Actor.from_str(row["recorded_by"]),
        recorded_at=row["recorded_at"],
        decided_at=row["decided_at"],
        options_considered=[
            OptionConsidered(option=o["option"], why_rejected=o["why_rejected"])
            for o in row["options_considered"]
        ],
        consequences=row["consequences"],
        confidence=row["confidence"],
        valid_from=row["valid_from"],
        valid_until=row["valid_until"],
        refs=refs,
        supersedes=[to_id for to_id, kind in links if kind == "SUPERSEDES"],
        supplements=[to_id for to_id, kind in links if kind == "SUPPLEMENTS"],
        metadata=row["metadata"],
        schema_version=row["schema_version"],
    )


def _escape_ilike(text: str) -> str:
    """Escape `text` for use inside an ILIKE pattern (`relevant()`'s lexical
    filter, FR-6.1): backslash first (so it doesn't double-escape the `%`/`_`
    escapes it introduces), then `%` and `_`, Postgres's ILIKE metacharacters.
    Postgres's default `ESCAPE` character is already backslash, so callers just
    wrap the result in `%...%` — no explicit `ESCAPE` clause needed."""
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class PostgresStore:
    """The only adapter touching PostgreSQL. See docs/binnacle-core/components/02-store-and-migrations.md."""

    def __init__(
        self,
        *,
        dsn: str | None = None,
        pool: AsyncConnectionPool | None = None,
        schema_name: str = "binnacle",
        embedding_dim: int = 768,
    ) -> None:
        """Construct with exactly one of `dsn` or `pool`.

        Raises:
            ConfigError: both or neither of `dsn`/`pool` were supplied, or
                `schema_name` is not a valid identifier.
        """
        if (dsn is None) == (pool is None):
            msg = "PostgresStore requires exactly one of dsn or pool"
            raise ConfigError(msg)
        if not _SCHEMA_NAME_RE.match(schema_name):
            msg = (
                f"schema_name {schema_name!r} is not a valid identifier "
                f"(must match {_SCHEMA_NAME_RE.pattern!r})"
            )
            raise ConfigError(msg)
        self._dsn = dsn
        self._pool = pool
        self._owns_pool = pool is None
        self._schema = schema_name
        self._embedding_dim = embedding_dim

    async def aclose(self) -> None:
        """Close the pool this store opened itself; a no-op given a caller-supplied pool."""
        if self._owns_pool and self._pool is not None:
            await self._pool.close()
            self._pool = None

    async def _ensure_pool(self) -> AsyncConnectionPool:
        if self._pool is None:
            assert self._dsn is not None
            pool = AsyncConnectionPool(
                self._dsn,
                kwargs={"row_factory": dict_row},
                min_size=1,
                max_size=4,
                open=False,
            )
            await pool.open()
            self._pool = pool
        return self._pool

    @staticmethod
    def _conn(tx: Tx) -> "psycopg.AsyncConnection[Any]":
        assert isinstance(tx, _PgTx)
        return tx.conn

    # -- migrations -----------------------------------------------------------

    async def migrate(self) -> None:
        """Apply pending migrations, then verify the migrated VECTOR(n) dimension
        matches `embedding_dim` (docs/binnacle-core/components/02-store-and-migrations.md).

        Raises:
            ConfigError: the pgvector extension is not installed (a provisioning
                precondition binnacle checks and reports, never performs — §4.1).
            EmbeddingDimensionMismatch: the migrated `embeddings.embedding` column's
                dimension does not equal the configured `embedding_dim`.
        """
        assert self._dsn is not None, "migrate() requires a dsn (yoyo needs its own connection)"
        await asyncio.to_thread(self._migrate_sync, self._dsn, self._schema, self._embedding_dim)

    @staticmethod
    def _migrate_sync(dsn: str, schema: str, embedding_dim: int) -> None:
        with psycopg.connect(dsn, autocommit=True) as conn, conn.cursor() as cur:
            cur.execute("SELECT 1 FROM pg_extension WHERE extname = 'vector'")
            if cur.fetchone() is None:
                msg = (
                    "pgvector extension not installed — provisioning precondition; "
                    "ask the database operator to run CREATE EXTENSION vector"
                )
                raise ConfigError(msg)
            # Must exist before the yoyo connection below sets search_path to it.
            cur.execute(f"CREATE SCHEMA IF NOT EXISTS {schema}")

        with tempfile.TemporaryDirectory() as tmp:
            _render_migrations(Path(tmp), schema, embedding_dim)
            backend = get_backend(_yoyo_uri(dsn, schema))
            try:
                migrations = read_migrations(tmp)
                with backend.lock():
                    backend.apply_migrations(backend.to_apply(migrations))
            finally:
                backend.connection.close()

        with psycopg.connect(dsn, autocommit=True) as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT a.atttypmod FROM pg_attribute a "
                "JOIN pg_class c ON a.attrelid = c.oid "
                "JOIN pg_namespace n ON c.relnamespace = n.oid "
                "WHERE n.nspname = %s AND c.relname = 'embeddings' AND a.attname = 'embedding'",
                (schema,),
            )
            row = cur.fetchone()
            actual = row[0] if row else None
            if actual != embedding_dim:
                msg = f"embeddings.embedding is VECTOR({actual}), configured embedding_dim={embedding_dim}"
                raise EmbeddingDimensionMismatch(msg)

    # -- transactions -----------------------------------------------------------

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[Tx]:
        """Open one write transaction. Use as `async with store.transaction() as tx:`."""
        pool = await self._ensure_pool()
        async with pool.connection() as conn, conn.transaction():
            yield _PgTx(conn)

    @asynccontextmanager
    async def _read_conn(self) -> AsyncIterator["psycopg.AsyncConnection[Any]"]:
        """A plain pooled connection for one read (no transaction/lock needed —
        the reads in this module never mutate). Declared `AsyncConnection[Any]`
        (matching `_conn`'s cast for writes) since `AsyncConnectionPool` isn't
        parameterized with the pool's actual `dict_row` row factory (set at
        runtime via `kwargs`, invisible to the type checker)."""
        pool = await self._ensure_pool()
        async with pool.connection() as conn:
            yield conn

    # -- write primitives -----------------------------------------------------------

    async def lock_decisions(self, tx: Tx, ids: Sequence[UUID]) -> dict[UUID, DecisionRow]:
        ordered = sorted(set(ids))
        if not ordered:
            return {}
        conn = self._conn(tx)
        cur = await conn.execute(
            f"SELECT decision_id, tier, domain, status FROM {self._schema}.decisions "
            "WHERE decision_id = ANY(%s) ORDER BY decision_id FOR UPDATE",
            (ordered,),
        )
        return {
            row["decision_id"]: DecisionRow(
                decision_id=row["decision_id"],
                tier=row["tier"],
                domain=row["domain"],
                status=row["status"],
            )
            async for row in cur
        }

    async def predecessor_chain(self, tx: Tx, decision_id: UUID) -> list[UUID]:
        conn = self._conn(tx)
        cur = await conn.execute(
            f"WITH RECURSIVE pred AS ("
            f"  SELECT to_id AS decision_id, 1 AS depth, ARRAY[from_id, to_id] AS visited"
            f"  FROM {self._schema}.links WHERE from_id = %(id)s AND kind = 'SUPERSEDES'"
            "  UNION ALL"
            f"  SELECT l.to_id, p.depth + 1, p.visited || l.to_id"
            f"  FROM {self._schema}.links l JOIN pred p ON l.from_id = p.decision_id"
            "   WHERE l.kind = 'SUPERSEDES' AND NOT (l.to_id = ANY(p.visited))"
            "   AND p.depth < %(max_depth)s"
            ") SELECT decision_id FROM pred ORDER BY depth",
            {"id": decision_id, "max_depth": _HISTORY_MAX_DEPTH},
        )
        return [row["decision_id"] async for row in cur]

    async def get_decision_tx(self, tx: Tx, decision_id: UUID) -> Decision | None:
        conn = self._conn(tx)
        cur = await conn.execute(
            f"SELECT * FROM {self._schema}.decisions WHERE decision_id = %s", (decision_id,)
        )
        row = await cur.fetchone()
        if row is None:
            return None
        decisions = await self._hydrate_decisions(conn, [row])
        return decisions[0]

    async def transitions_for(self, tx: Tx, decision_id: UUID) -> list[Transition]:
        conn = self._conn(tx)
        cur = await conn.execute(
            f"SELECT * FROM {self._schema}.transitions WHERE decision_id = %s "
            "ORDER BY at ASC, transition_id ASC",
            (decision_id,),
        )
        return [_row_to_transition(row) async for row in cur]

    async def insert_decision(self, tx: Tx, d: Decision, content_hash: str) -> InsertOutcome:
        conn = self._conn(tx)
        decided_at = d.decided_at if d.decided_at is not None else d.recorded_at
        options = Jsonb(
            [{"option": o.option, "why_rejected": o.why_rejected} for o in d.options_considered]
        )
        cur = await conn.execute(
            f"INSERT INTO {self._schema}.decisions ("
            "  decision_id, tier, domain, status, scenario, outcome, reasoning,"
            "  options_considered, consequences, confidence, source, content_hash,"
            "  recorded_by, decided_at, recorded_at, valid_from, valid_until,"
            "  metadata, schema_version"
            ") VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
            "ON CONFLICT (decision_id) DO NOTHING",
            (
                d.decision_id,
                d.tier,
                d.domain,
                d.status,
                d.scenario,
                d.outcome,
                d.reasoning,
                options,
                d.consequences,
                d.confidence,
                d.source,
                content_hash,
                d.recorded_by.as_str(),
                decided_at,
                d.recorded_at,
                d.valid_from,
                d.valid_until,
                Jsonb(d.metadata),
                d.schema_version,
            ),
        )
        if cur.rowcount == 1:
            return "inserted"
        existing = await conn.execute(
            f"SELECT content_hash FROM {self._schema}.decisions WHERE decision_id = %s",
            (d.decision_id,),
        )
        row = await existing.fetchone()
        assert row is not None, "ON CONFLICT fired, so a row with this decision_id must exist"
        if row["content_hash"] == content_hash:
            return "exists_identical"
        msg = f"decision {d.decision_id} already recorded with a different content hash"
        raise IdempotencyConflict(msg)

    async def apply_transition(
        self,
        tx: Tx,
        decision_id: UUID,
        action: str,
        actor: str,
        reason: str | None,
        payload: dict[str, Any] | None,
        new_status: str | None,
    ) -> None:
        conn = self._conn(tx)
        await conn.execute(
            f"INSERT INTO {self._schema}.transitions "
            "(decision_id, action, actor, reason, new_status, payload) "
            "VALUES (%s, %s, %s, %s, %s, %s)",
            (
                decision_id,
                action,
                actor,
                reason,
                new_status,
                Jsonb(payload) if payload is not None else None,
            ),
        )
        if new_status is not None:
            await conn.execute(
                f"UPDATE {self._schema}.decisions SET status = %s WHERE decision_id = %s",
                (new_status, decision_id),
            )

    async def insert_link(
        self, tx: Tx, from_id: UUID, to_id: UUID, kind: LinkKind, *, part: str | None = None
    ) -> None:
        conn = self._conn(tx)
        await conn.execute(
            f"INSERT INTO {self._schema}.links (from_id, to_id, kind, part) "
            "VALUES (%s, %s, %s, %s) ON CONFLICT (from_id, kind, to_id) DO NOTHING",
            (from_id, to_id, kind, part),
        )

    async def links_between(self, tx: Tx, a: UUID, b: UUID) -> list[Link]:
        conn = self._conn(tx)
        cur = await conn.execute(
            f"SELECT from_id, to_id, kind, part FROM {self._schema}.links "
            "WHERE (from_id = %(a)s AND to_id = %(b)s) OR (from_id = %(b)s AND to_id = %(a)s)",
            {"a": a, "b": b},
        )
        return [_row_to_link(row) async for row in cur]

    async def insert_refs(self, tx: Tx, decision_id: UUID, refs: Sequence[Ref]) -> None:
        if not refs:
            return
        conn = self._conn(tx)
        async with conn.cursor() as cur:
            await cur.executemany(
                f"INSERT INTO {self._schema}.refs (decision_id, role, kind, identifier, note) "
                "VALUES (%s, %s, %s, %s, %s) "
                "ON CONFLICT (decision_id, role, kind, identifier) DO NOTHING",
                [(decision_id, r.role, r.kind, r.identifier, r.note) for r in refs],
            )

    async def enqueue(
        self,
        tx: Tx,
        kind: QueueKind,
        decision_id: UUID,
        target_id: UUID | None,
        proposed_by: Actor,
        rationale: str | None,
        confidence: float | None,
    ) -> int | None:
        conn = self._conn(tx)
        cur = await conn.execute(
            f"INSERT INTO {self._schema}.queue "
            "(kind, decision_id, target_id, proposed_by, proposed_at, rationale, confidence) "
            "VALUES (%s, %s, %s, %s, now(), %s, %s) "
            f"ON CONFLICT {_QUEUE_DEDUP_TARGET} DO NOTHING "
            "RETURNING item_id",
            (kind, decision_id, target_id, proposed_by.as_str(), rationale, confidence),
        )
        row = await cur.fetchone()
        return row["item_id"] if row is not None else None

    async def resolve_item(self, tx: Tx, item_id: int) -> QueueItem:
        conn = self._conn(tx)
        cur = await conn.execute(
            f"UPDATE {self._schema}.queue SET resolved = TRUE "
            "WHERE item_id = %s AND NOT resolved RETURNING *",
            (item_id,),
        )
        row = await cur.fetchone()
        if row is None:
            exists = await conn.execute(
                f"SELECT 1 FROM {self._schema}.queue WHERE item_id = %s", (item_id,)
            )
            if await exists.fetchone() is None:
                msg = f"queue item {item_id} not found"
                raise ItemNotFound(msg)
            msg = f"queue item {item_id} already resolved"
            raise ItemAlreadyResolved(msg)
        return _row_to_queue_item(row)

    async def get_open_item(self, item_id: int) -> QueueItem | None:
        async with self._read_conn() as conn:
            cur = await conn.execute(
                f"SELECT * FROM {self._schema}.queue WHERE item_id = %s AND NOT resolved",
                (item_id,),
            )
            row = await cur.fetchone()
        return _row_to_queue_item(row) if row is not None else None

    async def open_items_for(self, tx: Tx, decision_id: UUID) -> list[QueueItem]:
        conn = self._conn(tx)
        cur = await conn.execute(
            f"SELECT * FROM {self._schema}.queue "
            "WHERE decision_id = %s AND NOT resolved ORDER BY proposed_at",
            (decision_id,),
        )
        return [_row_to_queue_item(row) async for row in cur]

    async def domain_exists(self, conn_or_tx: Tx, name: str) -> bool:
        conn = self._conn(conn_or_tx)
        cur = await conn.execute(f"SELECT 1 FROM {self._schema}.domains WHERE name = %s", (name,))
        return await cur.fetchone() is not None

    async def domain_active(self, conn_or_tx: Tx, name: str) -> bool | None:
        conn = self._conn(conn_or_tx)
        cur = await conn.execute(
            f"SELECT active FROM {self._schema}.domains WHERE name = %s", (name,)
        )
        row = await cur.fetchone()
        return row["active"] if row is not None else None

    async def upsert_domain(
        self,
        tx: Tx,
        name: str,
        description: str,
        active: bool,
        actor: str,
        action: str,
        reason: str | None,
    ) -> None:
        conn = self._conn(tx)
        await conn.execute(
            f"INSERT INTO {self._schema}.domains (name, description, active) VALUES (%s, %s, %s) "
            "ON CONFLICT (name) DO UPDATE SET "
            "description = EXCLUDED.description, active = EXCLUDED.active",
            (name, description, active),
        )
        await conn.execute(
            f"INSERT INTO {self._schema}.domain_transitions (domain, action, actor, reason) "
            "VALUES (%s, %s, %s, %s)",
            (name, action, actor, reason),
        )

    async def upsert_embedding(self, tx: Tx, decision_id: UUID, vector: list[float]) -> None:
        if len(vector) != self._embedding_dim:
            msg = f"embedding has {len(vector)} dims, expected {self._embedding_dim}"
            raise EmbeddingDimensionMismatch(msg)
        conn = self._conn(tx)
        await register_vector_async(conn)
        await conn.execute(
            f"INSERT INTO {self._schema}.embeddings (decision_id, embedding, embedded_at, discovered_at) "
            "VALUES (%s, %s, now(), NULL) "
            "ON CONFLICT (decision_id) DO UPDATE SET "
            "embedding = EXCLUDED.embedding, embedded_at = EXCLUDED.embedded_at",
            (decision_id, Vector(vector)),
        )

    async def mark_discovered(self, tx: Tx, decision_ids: Sequence[UUID]) -> None:
        if not decision_ids:
            return
        conn = self._conn(tx)
        await conn.execute(
            f"UPDATE {self._schema}.embeddings SET discovered_at = now() "
            "WHERE decision_id = ANY(%s)",
            (list(decision_ids),),
        )

    # -- reads -----------------------------------------------------------------
    # Read-only: a plain pooled connection is enough, no transaction/lock needed.

    async def _hydrate_decisions(
        self, conn: "psycopg.AsyncConnection[Any]", rows: Sequence[dict[str, Any]]
    ) -> list[Decision]:
        """Batch-attach refs and declared supersedes/supplements links to `rows`
        (each a full `decisions` row), preserving `rows`' order."""
        if not rows:
            return []
        ids = [r["decision_id"] for r in rows]
        refs_by_id: dict[UUID, list[Ref]] = defaultdict(list)
        cur = await conn.execute(
            f"SELECT decision_id, role, kind, identifier, note FROM {self._schema}.refs "
            "WHERE decision_id = ANY(%s)",
            (ids,),
        )
        async for r in cur:
            refs_by_id[r["decision_id"]].append(
                Ref(role=r["role"], kind=r["kind"], identifier=r["identifier"], note=r["note"])
            )
        links_by_id: dict[UUID, list[tuple[UUID, str]]] = defaultdict(list)
        cur = await conn.execute(
            f"SELECT from_id, to_id, kind FROM {self._schema}.links "
            "WHERE from_id = ANY(%s) AND kind IN ('SUPERSEDES', 'SUPPLEMENTS')",
            (ids,),
        )
        async for r in cur:
            links_by_id[r["from_id"]].append((r["to_id"], r["kind"]))
        return [
            _row_to_decision(
                r, refs_by_id.get(r["decision_id"], []), links_by_id.get(r["decision_id"], [])
            )
            for r in rows
        ]

    async def _decisions_by_id_ordered(
        self, conn: "psycopg.AsyncConnection[Any]", ids: list[UUID]
    ) -> list[Decision]:
        """`get_many`, but preserving `ids`' order (for the supersession chains,
        where order is nearest-to-farthest, not incidental)."""
        if not ids:
            return []
        cur = await conn.execute(
            f"SELECT * FROM {self._schema}.decisions WHERE decision_id = ANY(%s)", (ids,)
        )
        rows_by_id = {r["decision_id"]: r async for r in cur}
        ordered_rows = [rows_by_id[i] for i in ids if i in rows_by_id]
        return await self._hydrate_decisions(conn, ordered_rows)

    async def _fetch_subject_refs(
        self, conn: "psycopg.AsyncConnection[Any]", ids: Sequence[UUID]
    ) -> dict[UUID, list[Ref]]:
        refs_by_id: dict[UUID, list[Ref]] = defaultdict(list)
        if not ids:
            return refs_by_id
        cur = await conn.execute(
            f"SELECT decision_id, kind, identifier, note FROM {self._schema}.refs "
            "WHERE decision_id = ANY(%s) AND role = 'subject'",
            (list(ids),),
        )
        async for r in cur:
            refs_by_id[r["decision_id"]].append(
                Ref(role="subject", kind=r["kind"], identifier=r["identifier"], note=r["note"])
            )
        return refs_by_id

    async def list_domains(self) -> list[DomainRecord]:
        async with self._read_conn() as conn:
            cur = await conn.execute(
                f"SELECT name, description, active FROM {self._schema}.domains ORDER BY name"
            )
            rows = await cur.fetchall()
        return [
            DomainRecord(name=r["name"], description=r["description"], active=r["active"])
            for r in rows
        ]

    async def domain_summary(self) -> list[DomainSummary]:
        schema = self._schema
        sql = (
            f"SELECT dm.name, dm.description, dm.active, "
            f"COUNT(d.decision_id) AS decision_count "
            f"FROM {schema}.domains dm "
            f"LEFT JOIN {schema}.decisions d ON d.domain = dm.name "
            "GROUP BY dm.name, dm.description, dm.active ORDER BY dm.name"
        )
        async with self._read_conn() as conn:
            cur = await conn.execute(sql)
            rows = await cur.fetchall()
        return [
            DomainSummary(
                name=r["name"],
                description=r["description"],
                active=r["active"],
                decision_count=int(r["decision_count"]),
            )
            for r in rows
        ]

    async def get_decision(self, decision_id: UUID) -> Decision | None:
        async with self._read_conn() as conn:
            cur = await conn.execute(
                f"SELECT * FROM {self._schema}.decisions WHERE decision_id = %s", (decision_id,)
            )
            row = await cur.fetchone()
            if row is None:
                return None
            decisions = await self._hydrate_decisions(conn, [row])
        return decisions[0]

    async def get_many(self, ids: Sequence[UUID]) -> list[Decision]:
        if not ids:
            return []
        async with self._read_conn() as conn:
            cur = await conn.execute(
                f"SELECT * FROM {self._schema}.decisions WHERE decision_id = ANY(%s) "
                "ORDER BY decision_id",
                (list(ids),),
            )
            rows = await cur.fetchall()
            return await self._hydrate_decisions(conn, rows)

    async def get_many_compact(
        self, ids: Sequence[UUID], *, compact_chars: int = 200
    ) -> list[CompactDecision]:
        if not ids:
            return []
        schema = self._schema
        params: dict[str, Any] = {"ids": list(ids), "compact_chars": compact_chars}
        sql = (
            f"SELECT d.decision_id, d.domain, d.tier, d.status, "
            f"LEFT(d.outcome, %(compact_chars)s) AS outcome_truncated, "
            f"{_partially_replaced_sql(schema)} AS partially_replaced "
            f"FROM {schema}.decisions d WHERE d.decision_id = ANY(%(ids)s)"
        )
        async with self._read_conn() as conn:
            cur = await conn.execute(sql, params)
            rows = await cur.fetchall()
            subject_refs_by_id = await self._fetch_subject_refs(
                conn, [r["decision_id"] for r in rows]
            )
        return [
            CompactDecision(
                id=r["decision_id"],
                domain=r["domain"],
                tier=r["tier"],
                status=r["status"],
                outcome_truncated=r["outcome_truncated"],
                subject_refs=subject_refs_by_id.get(r["decision_id"], []),
                partially_replaced=r["partially_replaced"],
            )
            for r in rows
        ]

    def _relevant_where(
        self,
        *,
        domains: Sequence[str] | None,
        status: Sequence[str] | None,
        tier: Tier | None,
        subject: tuple[str, str] | None,
        evidence: tuple[str, str] | None,
        as_of: datetime | None,
        expiring_before: datetime | None,
        text: str | None,
        include_archived: bool,
    ) -> tuple[str, dict[str, Any]]:
        """The FR-6.1 filter set as SQL. Shared verbatim by `relevant()` and
        `relevant_count()` so the two can never disagree about what a filter
        means -- a divergence would make counts silently contradict the pages
        they describe."""
        schema = self._schema
        statuses = set(status) if status is not None else set(_DEFAULT_RELEVANT_STATUS)
        if include_archived:
            statuses.add("archived")
        effective_as_of = as_of if as_of is not None else datetime.now(UTC)

        conditions = ["d.status = ANY(%(statuses)s)"]
        params: dict[str, Any] = {"statuses": list(statuses), "as_of": effective_as_of}
        conditions.append("(d.valid_from IS NULL OR d.valid_from <= %(as_of)s)")
        conditions.append("(d.valid_until IS NULL OR d.valid_until > %(as_of)s)")
        if domains is not None:
            conditions.append("d.domain = ANY(%(domains)s)")
            params["domains"] = list(domains)
        if tier is not None:
            conditions.append("d.tier = %(tier)s")
            params["tier"] = tier
        if subject is not None:
            subj_kind, subj_id = subject
            conditions.append(
                f"(EXISTS (SELECT 1 FROM {schema}.refs r WHERE r.decision_id = d.decision_id "
                "AND r.role = 'subject' AND r.kind = %(subj_kind)s AND r.identifier = %(subj_id)s) "
                f"OR NOT EXISTS (SELECT 1 FROM {schema}.refs r2 "
                "WHERE r2.decision_id = d.decision_id AND r2.role = 'subject'))"
            )
            params["subj_kind"] = subj_kind
            params["subj_id"] = subj_id
        if evidence is not None:
            ev_kind, ev_id = evidence
            conditions.append(
                f"EXISTS (SELECT 1 FROM {schema}.refs re "
                "WHERE re.decision_id = d.decision_id AND re.role = 'evidence' "
                "AND re.kind = %(ev_kind)s AND re.identifier = %(ev_id)s)"
            )
            params["ev_kind"] = ev_kind
            params["ev_id"] = ev_id
        if expiring_before is not None:
            conditions.append("(d.valid_until IS NOT NULL AND d.valid_until < %(expiring_before)s)")
            params["expiring_before"] = expiring_before
        if text is not None:
            conditions.append(
                "(d.scenario ILIKE %(text)s OR d.outcome ILIKE %(text)s OR d.reasoning ILIKE %(text)s)"
            )
            params["text"] = f"%{_escape_ilike(text)}%"
        return " AND ".join(conditions), params

    def _relevant_order(self, sort: str, order: str) -> tuple[str, str, str]:
        """Returns (join_sql, sort_expression, order_by_sql).

        The tiebreaker stays `d.decision_id ASC` in both directions, preserving
        the ordering that shipped before this parameter existed. Its direction
        deliberately differs from the primary sort's -- see the keyset predicate
        in `_relevant_keyset`, which is written out longhand for that reason.

        `relevant()` calls this before it ever calls `_relevant_keyset` (which
        indexes `_SORT_EXPRESSIONS` with the same `sort`), so validating here
        is the one choke point that guards both lookups.

        Raises:
            InvalidSort: `sort` is not one of `_SORT_EXPRESSIONS`'s closed
                keys -- e.g. a value that bypassed the `Literal` type check
                (a REST layer deserializing an untyped request body). Without
                this, the dict lookup below would raise a bare `KeyError`.
        """
        if sort not in _SORT_EXPRESSIONS:
            msg = f"unknown sort {sort!r}; expected one of {sorted(_SORT_EXPRESSIONS)}"
            raise InvalidSort(msg)
        expr = _SORT_EXPRESSIONS[sort]
        join_sql = ""
        if sort == "last_touched_at":
            join_sql = (
                f" LEFT JOIN LATERAL (SELECT MAX(t.at) AS last_touched_at "
                f"FROM {self._schema}.transitions t "
                "WHERE t.decision_id = d.decision_id) lt ON TRUE"
            )
        direction = "DESC" if order == "desc" else "ASC"
        return join_sql, expr, f"ORDER BY {expr} {direction}, d.decision_id ASC"

    def _relevant_keyset(self, *, sort: str, order: str, after: str, params: dict[str, Any]) -> str:
        """The 'resume after this row' condition.

        Written longhand rather than as the compact row comparison
        `(a, b) < (x, y)`, because that form requires both columns to sort in
        the same direction and this ordering's tiebreaker deliberately runs
        opposite to its primary sort.
        """
        value, _value2, tiebreaker = decode_cursor(after, sort=sort, order=order)
        expr = _SORT_EXPRESSIONS[sort]
        params["cursor_value"] = value
        params["cursor_id"] = tiebreaker
        comparison = "<" if order == "desc" else ">"
        return (
            f"(({expr} {comparison} %(cursor_value)s) "
            f"OR ({expr} = %(cursor_value)s AND d.decision_id > %(cursor_id)s))"
        )

    @overload
    async def relevant(
        self,
        *,
        domains: Sequence[str] | None = None,
        status: Sequence[str] | None = None,
        tier: Tier | None = None,
        subject: tuple[str, str] | None = None,
        evidence: tuple[str, str] | None = None,
        as_of: datetime | None = None,
        expiring_before: datetime | None = None,
        text: str | None = None,
        include_archived: bool = False,
        sort: Literal[
            "decided_at", "recorded_at", "last_touched_at", "valid_until"
        ] = "recorded_at",
        order: Literal["asc", "desc"] = "desc",
        limit: int = 50,
        after: str | None = None,
        compact_chars: int = 200,
    ) -> Page[CompactDecision]: ...

    @overload
    async def relevant(
        self,
        *,
        domains: Sequence[str] | None = None,
        status: Sequence[str] | None = None,
        tier: Tier | None = None,
        subject: tuple[str, str] | None = None,
        evidence: tuple[str, str] | None = None,
        as_of: datetime | None = None,
        expiring_before: datetime | None = None,
        text: str | None = None,
        include_archived: bool = False,
        sort: Literal[
            "decided_at", "recorded_at", "last_touched_at", "valid_until"
        ] = "recorded_at",
        order: Literal["asc", "desc"] = "desc",
        limit: int = 50,
        after: str | None = None,
        compact_chars: None,
    ) -> Page[Decision]: ...

    async def relevant(
        self,
        *,
        domains: Sequence[str] | None = None,
        status: Sequence[str] | None = None,
        tier: Tier | None = None,
        subject: tuple[str, str] | None = None,
        evidence: tuple[str, str] | None = None,
        as_of: datetime | None = None,
        expiring_before: datetime | None = None,
        text: str | None = None,
        include_archived: bool = False,
        sort: Literal[
            "decided_at", "recorded_at", "last_touched_at", "valid_until"
        ] = "recorded_at",
        order: Literal["asc", "desc"] = "desc",
        limit: int = 50,
        after: str | None = None,
        compact_chars: int | None = 200,
    ) -> "Page[CompactDecision] | Page[Decision]":
        schema = self._schema
        where_sql, params = self._relevant_where(
            domains=domains,
            status=status,
            tier=tier,
            subject=subject,
            evidence=evidence,
            as_of=as_of,
            expiring_before=expiring_before,
            text=text,
            include_archived=include_archived,
        )

        join_sql, _sort_expr, order_sql = self._relevant_order(sort, order)
        if sort == "valid_until":
            where_sql = f"{where_sql} AND d.valid_until IS NOT NULL"

        if after is not None:
            where_sql = f"{where_sql} AND {
                self._relevant_keyset(sort=sort, order=order, after=after, params=params)
            }"
        params["limit"] = limit + 1  # one extra row tells us whether more remain

        if compact_chars is not None:
            params["compact_chars"] = compact_chars
            sql = (
                f"SELECT d.decision_id, d.domain, d.tier, d.status, "
                f"LEFT(d.outcome, %(compact_chars)s) AS outcome_truncated, "
                f"{_partially_replaced_sql(schema)} AS partially_replaced, "
                f"{_sort_expr} AS _sort_value "
                f"FROM {schema}.decisions d{join_sql} WHERE {where_sql} "
                f"{order_sql} LIMIT %(limit)s"
            )
            async with self._read_conn() as conn:
                cur = await conn.execute(sql, params)
                rows = await cur.fetchall()
                has_more = len(rows) > limit
                rows = rows[:limit]
                subject_refs_by_id = await self._fetch_subject_refs(
                    conn, [r["decision_id"] for r in rows]
                )
            next_cursor = (
                encode_cursor(
                    sort=sort,
                    order=order,
                    value=rows[-1]["_sort_value"],
                    tiebreaker=str(rows[-1]["decision_id"]),
                )
                if has_more and rows
                else None
            )
            return Page(
                items=[
                    CompactDecision(
                        id=r["decision_id"],
                        domain=r["domain"],
                        tier=r["tier"],
                        status=r["status"],
                        outcome_truncated=r["outcome_truncated"],
                        subject_refs=subject_refs_by_id.get(r["decision_id"], []),
                        partially_replaced=r["partially_replaced"],
                    )
                    for r in rows
                ],
                next_cursor=next_cursor,
            )

        sql = (
            f"SELECT d.*, {_sort_expr} AS _sort_value FROM {schema}.decisions d{join_sql} "
            f"WHERE {where_sql} {order_sql} LIMIT %(limit)s"
        )
        async with self._read_conn() as conn:
            cur = await conn.execute(sql, params)
            rows = await cur.fetchall()
            has_more = len(rows) > limit
            rows = rows[:limit]
            decisions = await self._hydrate_decisions(conn, rows)
        next_cursor = (
            encode_cursor(
                sort=sort,
                order=order,
                value=rows[-1]["_sort_value"],
                tiebreaker=str(rows[-1]["decision_id"]),
            )
            if has_more and rows
            else None
        )
        return Page(items=decisions, next_cursor=next_cursor)

    async def relevant_count(
        self,
        *,
        domains: Sequence[str] | None = None,
        status: Sequence[str] | None = None,
        tier: Tier | None = None,
        subject: tuple[str, str] | None = None,
        evidence: tuple[str, str] | None = None,
        as_of: datetime | None = None,
        expiring_before: datetime | None = None,
        text: str | None = None,
        include_archived: bool = False,
    ) -> int:
        where_sql, params = self._relevant_where(
            domains=domains,
            status=status,
            tier=tier,
            subject=subject,
            evidence=evidence,
            as_of=as_of,
            expiring_before=expiring_before,
            text=text,
            include_archived=include_archived,
        )
        sql = f"SELECT COUNT(*) AS n FROM {self._schema}.decisions d WHERE {where_sql}"
        async with self._read_conn() as conn:
            cur = await conn.execute(sql, params)
            row = await cur.fetchone()
        return int(row["n"]) if row is not None else 0

    async def history(self, decision_id: UUID) -> HistoryRecord:
        schema = self._schema
        async with self._read_conn() as conn:
            cur = await conn.execute(
                f"SELECT * FROM {schema}.decisions WHERE decision_id = %s", (decision_id,)
            )
            row = await cur.fetchone()
            if row is None:
                msg = f"decision {decision_id} not found"
                raise DecisionNotFound(msg)
            decision = (await self._hydrate_decisions(conn, [row]))[0]

            cur = await conn.execute(
                f"SELECT * FROM {schema}.transitions WHERE decision_id = %s "
                "ORDER BY at ASC, transition_id ASC",
                (decision_id,),
            )
            transitions = [_row_to_transition(r) async for r in cur]

            cur = await conn.execute(
                f"SELECT from_id, to_id, kind, part FROM {schema}.links "
                "WHERE from_id = %s OR to_id = %s",
                (decision_id, decision_id),
            )
            links = [_row_to_link(r) async for r in cur]

            cur = await conn.execute(
                f"WITH RECURSIVE pred AS ("
                f"  SELECT to_id AS decision_id, 1 AS depth, ARRAY[from_id, to_id] AS visited"
                f"  FROM {schema}.links WHERE from_id = %(id)s AND kind = 'SUPERSEDES'"
                "  UNION ALL"
                f"  SELECT l.to_id, p.depth + 1, p.visited || l.to_id"
                f"  FROM {schema}.links l JOIN pred p ON l.from_id = p.decision_id"
                "   WHERE l.kind = 'SUPERSEDES' AND NOT (l.to_id = ANY(p.visited))"
                "   AND p.depth < %(max_depth)s"
                ") SELECT decision_id FROM pred ORDER BY depth",
                {"id": decision_id, "max_depth": _HISTORY_MAX_DEPTH},
            )
            predecessor_ids = [r["decision_id"] async for r in cur]

            cur = await conn.execute(
                f"WITH RECURSIVE succ AS ("
                f"  SELECT from_id AS decision_id, 1 AS depth, ARRAY[to_id, from_id] AS visited"
                f"  FROM {schema}.links WHERE to_id = %(id)s AND kind = 'SUPERSEDES'"
                "  UNION ALL"
                f"  SELECT l.from_id, s.depth + 1, s.visited || l.from_id"
                f"  FROM {schema}.links l JOIN succ s ON l.to_id = s.decision_id"
                "   WHERE l.kind = 'SUPERSEDES' AND NOT (l.from_id = ANY(s.visited))"
                "   AND s.depth < %(max_depth)s"
                ") SELECT decision_id FROM succ ORDER BY depth",
                {"id": decision_id, "max_depth": _HISTORY_MAX_DEPTH},
            )
            successor_ids = [r["decision_id"] async for r in cur]

            cur = await conn.execute(
                f"SELECT from_id FROM {schema}.links WHERE to_id = %s AND kind = 'SUPPLEMENTS'",
                (decision_id,),
            )
            supplement_ids = [r["from_id"] async for r in cur]

            # FR-3.1c: partial replacers are read as their OWN relation, never
            # folded into the successor chain above -- a decision whose part was
            # replaced is still the authority for the rest, so calling its
            # partial replacer a successor would report it as dead (FR-3.1a).
            cur = await conn.execute(
                f"SELECT from_id, part FROM {schema}.links "
                "WHERE to_id = %s AND kind = 'PARTIALLY_SUPERSEDES'",
                (decision_id,),
            )
            partial_rows = [(r["from_id"], r["part"]) async for r in cur]

            # CONFLICTS_WITH is symmetric (unlike SUPERSEDES/SUPPLEMENTS, which
            # are directional) -- `resolve_conflict`'s accept path inserts it
            # `(from=item.decision_id, to=item.target_id)`, but either side
            # asking for its history wants the OTHER side back.
            cur = await conn.execute(
                f"SELECT CASE WHEN from_id = %(id)s THEN to_id ELSE from_id END AS other_id "
                f"FROM {schema}.links WHERE kind = 'CONFLICTS_WITH' "
                "AND (from_id = %(id)s OR to_id = %(id)s)",
                {"id": decision_id},
            )
            conflict_ids = [r["other_id"] async for r in cur]

            predecessors = await self._decisions_by_id_ordered(conn, predecessor_ids)
            successors = await self._decisions_by_id_ordered(conn, successor_ids)
            supplements = await self._decisions_by_id_ordered(conn, supplement_ids)
            conflicts = await self._decisions_by_id_ordered(conn, conflict_ids)
            # `partial_rows` and this hydration stay index-aligned: the FK on
            # `links.from_id` means no id here can be missing a `decisions` row
            # (the one case `_decisions_by_id_ordered` would drop), and the
            # `links` PK makes a repeated (from_id, kind, to_id) impossible.
            replacers = await self._decisions_by_id_ordered(conn, [r[0] for r in partial_rows])
            partial_replacers = [
                PartialReplacement(decision=replacer, part=part)
                for replacer, (_, part) in zip(replacers, partial_rows, strict=True)
            ]

        return HistoryRecord(
            decision=decision,
            transitions=transitions,
            links=links,
            predecessors=predecessors,
            successors=successors,
            supplements=supplements,
            partial_replacers=partial_replacers,
            conflicts=conflicts,
        )

    async def changes(
        self,
        since: datetime | None = None,
        actions: Sequence[str] | None = None,
        actor: Actor | None = None,
        limit: int = 500,
        after_id: int | None = None,
    ) -> list[tuple[Transition, CompactDecision]]:
        schema = self._schema
        conditions = []
        params: dict[str, Any] = {"compact_chars": _DEFAULT_COMPACT_CHARS, "limit": limit}
        if after_id is not None:
            # `t.transition_id < after_id` alone is not a valid tiebreaker:
            # Postgres's `now()` (the `at` default) is transaction *start*
            # time, so two overlapping transactions can commit in an order
            # that disagrees with which one started, and therefore with
            # which one got the lower `transition_id`. A row whose `at` is
            # earlier than the boundary row's sorts *after* it under this
            # feed's own `ORDER BY t.at DESC, t.transition_id DESC` even if
            # its `transition_id` is higher -- `id < after_id` would then
            # exclude it forever. `since` is required alongside `after_id`
            # here to supply that boundary row's own `at`, so the two-clause
            # form below agrees with the `ORDER BY`.
            if since is None:
                msg = (
                    "changes() requires `since` (the boundary row's `at`) when `after_id` is given"
                )
                raise ValueError(msg)
            conditions.append(
                "((t.at < %(since)s) OR (t.at = %(since)s AND t.transition_id < %(after_id)s))"
            )
            params["since"] = since
            params["after_id"] = after_id
        elif since is not None:
            conditions.append("t.at >= %(since)s")
            params["since"] = since
        if actions is not None:
            conditions.append("t.action = ANY(%(actions)s)")
            params["actions"] = list(actions)
        if actor is not None:
            conditions.append("t.actor = %(actor)s")
            params["actor"] = actor.as_str()
        where_sql = f" WHERE {' AND '.join(conditions)}" if conditions else ""
        sql = (
            "SELECT t.*, d.domain AS d_domain, d.tier AS d_tier, d.status AS d_status, "
            f"LEFT(d.outcome, %(compact_chars)s) AS d_outcome_truncated, "
            f"{_partially_replaced_sql(schema)} AS d_partially_replaced "
            f"FROM {schema}.transitions t JOIN {schema}.decisions d ON d.decision_id = t.decision_id"
            f"{where_sql} ORDER BY t.at DESC, t.transition_id DESC LIMIT %(limit)s"
        )
        async with self._read_conn() as conn:
            cur = await conn.execute(sql, params)
            rows = await cur.fetchall()
            subject_refs_by_id = await self._fetch_subject_refs(
                conn, [r["decision_id"] for r in rows]
            )
        return [
            (
                _row_to_transition(r),
                CompactDecision(
                    id=r["decision_id"],
                    domain=r["d_domain"],
                    tier=r["d_tier"],
                    status=r["d_status"],
                    outcome_truncated=r["d_outcome_truncated"],
                    subject_refs=subject_refs_by_id.get(r["decision_id"], []),
                    partially_replaced=r["d_partially_replaced"],
                ),
            )
            for r in rows
        ]

    def _queue_keyset(self, *, order: str, after: str, params: dict[str, Any]) -> str:
        """The 'resume after this row' condition for `open_queue()`, mirroring
        `_relevant_keyset`'s longhand predicate shape. All three queue
        orderings ascend, so (unlike `_relevant_keyset`) there's only one
        comparison direction and no tiebreaker-direction mismatch to work
        around.

        `oldest` and `domain` are genuinely a single leading value plus the
        `item_id` tiebreaker -- the two-clause predicate below is exact for
        them. `shakiest`'s `ORDER BY` is a three-column composite (leading
        COALESCE expression, then `q.proposed_at`, then `q.item_id`), so a
        cursor that encoded only the leading value and `item_id` would skip
        rows tied on the leading value whose `proposed_at`/`item_id` orderings
        disagree (a lower `item_id` but a later `proposed_at` sorts after the
        cursor position in `ORDER BY` but fails the two-clause predicate) --
        see docs/superpowers/specs/2026-09-05-binnacle-core-query-additions-design.md
        §3.2. `shakiest` therefore builds the full three-clause predicate over
        all three components instead.
        """
        value, value2, tiebreaker = decode_cursor(after, sort=order, order="asc")
        expr = _QUEUE_SORT_EXPRESSIONS[order]
        params["cursor_value"] = value
        params["cursor_id"] = tiebreaker
        if order == "shakiest":
            params["cursor_proposed_at"] = value2
            return (
                f"(({expr} > %(cursor_value)s) "
                f"OR ({expr} = %(cursor_value)s AND q.proposed_at > %(cursor_proposed_at)s) "
                f"OR ({expr} = %(cursor_value)s AND q.proposed_at = %(cursor_proposed_at)s "
                f"AND q.item_id > %(cursor_id)s))"
            )
        return (
            f"(({expr} > %(cursor_value)s) "
            f"OR ({expr} = %(cursor_value)s AND q.item_id > %(cursor_id)s))"
        )

    async def open_queue(
        self,
        kinds: Sequence[str] | None = None,
        order: Literal["oldest", "shakiest", "domain"] = "oldest",
        limit: int = 50,
        after: str | None = None,
    ) -> Page[QueueItemView]:
        schema = self._schema
        conditions = ["NOT q.resolved"]
        params: dict[str, Any] = {}
        if kinds is not None:
            conditions.append("q.kind = ANY(%(kinds)s)")
            params["kinds"] = list(kinds)
        order_sql = {
            "oldest": "q.proposed_at ASC, q.item_id ASC",
            # Ascending confidence: the fallback chain's ceiling (1.0, "absent")
            # naturally sorts last since confidence never exceeds 1.0.
            "shakiest": "COALESCE(q.confidence, d.confidence, 1.0) ASC, q.proposed_at ASC, q.item_id ASC",
            "domain": "d.domain ASC, q.proposed_at ASC, q.item_id ASC",
        }[order]
        if after is not None:
            conditions.append(self._queue_keyset(order=order, after=after, params=params))
        params["limit"] = limit + 1  # one extra row tells us whether more remain
        sort_expr = _QUEUE_SORT_EXPRESSIONS[order]
        sql = (
            f"SELECT q.*, d.domain AS d_domain, d.confidence AS d_confidence, "
            f"{sort_expr} AS _sort_value "
            f"FROM {schema}.queue q JOIN {schema}.decisions d ON d.decision_id = q.decision_id "
            f"WHERE {' AND '.join(conditions)} ORDER BY {order_sql} LIMIT %(limit)s"
        )
        async with self._read_conn() as conn:
            cur = await conn.execute(sql, params)
            rows = await cur.fetchall()
        has_more = len(rows) > limit
        rows = rows[:limit]
        now = datetime.now(UTC)
        items = [
            QueueItemView(
                item=_row_to_queue_item(r),
                domain=r["d_domain"],
                decision_confidence=r["d_confidence"],
                age=now - r["proposed_at"],
            )
            for r in rows
        ]
        next_cursor = (
            encode_cursor(
                sort=order,
                order="asc",
                value=rows[-1]["_sort_value"],
                # `shakiest`'s ORDER BY is a three-column composite; its cursor
                # must carry `proposed_at` too, or replaying it would skip
                # rows tied on the leading value (see `_queue_keyset`). The
                # other two orderings are single-key plus `item_id`, so they
                # leave `value2` at its default (`None`).
                value2=rows[-1]["proposed_at"] if order == "shakiest" else None,
                tiebreaker=str(rows[-1]["item_id"]),
            )
            if has_more and rows
            else None
        )
        return Page(items=items, next_cursor=next_cursor)

    async def queue_summary(self, domains: Sequence[str] | None = None) -> dict[str, int]:
        schema = self._schema
        conditions = ["NOT q.resolved"]
        params: dict[str, Any] = {}
        if domains is not None:
            conditions.append("d.domain = ANY(%(domains)s)")
            params["domains"] = list(domains)
        sql = (
            f"SELECT q.kind, COUNT(*) AS n FROM {schema}.queue q "
            f"JOIN {schema}.decisions d ON d.decision_id = q.decision_id "
            f"WHERE {' AND '.join(conditions)} GROUP BY q.kind"
        )
        async with self._read_conn() as conn:
            cur = await conn.execute(sql, params)
            rows = await cur.fetchall()
        return {r["kind"]: int(r["n"]) for r in rows}

    async def by_source(self, source: str, **filters: Any) -> list[CompactDecision]:
        status = filters.pop("status", None)
        tier = filters.pop("tier", None)
        limit = filters.pop("limit", 50)
        compact_chars = filters.pop("compact_chars", _DEFAULT_COMPACT_CHARS)
        if filters:
            msg = f"by_source() received unknown filters: {sorted(filters)}"
            raise TypeError(msg)

        schema = self._schema
        conditions = ["d.source = %(source)s"]
        params: dict[str, Any] = {
            "source": source,
            "compact_chars": compact_chars,
            "limit": limit,
        }
        if status is not None:
            conditions.append("d.status = ANY(%(status)s)")
            params["status"] = list(status)
        if tier is not None:
            conditions.append("d.tier = %(tier)s")
            params["tier"] = tier
        sql = (
            f"SELECT d.decision_id, d.domain, d.tier, d.status, "
            f"LEFT(d.outcome, %(compact_chars)s) AS outcome_truncated, "
            f"{_partially_replaced_sql(schema)} AS partially_replaced "
            f"FROM {schema}.decisions d WHERE {' AND '.join(conditions)} "
            "ORDER BY d.recorded_at DESC, d.decision_id ASC LIMIT %(limit)s"
        )
        async with self._read_conn() as conn:
            cur = await conn.execute(sql, params)
            rows = await cur.fetchall()
            subject_refs_by_id = await self._fetch_subject_refs(
                conn, [r["decision_id"] for r in rows]
            )
        return [
            CompactDecision(
                id=r["decision_id"],
                domain=r["domain"],
                tier=r["tier"],
                status=r["status"],
                outcome_truncated=r["outcome_truncated"],
                subject_refs=subject_refs_by_id.get(r["decision_id"], []),
                partially_replaced=r["partially_replaced"],
            )
            for r in rows
        ]

    async def knn(
        self, vector: list[float], k: int, *, exclude_ids: Sequence[UUID] = ()
    ) -> list[tuple[UUID, float]]:
        schema = self._schema
        conditions = ["d.status NOT IN ('archived', 'discarded')"]
        params: dict[str, Any] = {"vector": Vector(vector), "limit": k * 4}
        if exclude_ids:
            conditions.append("e.decision_id != ALL(%(exclude_ids)s)")
            params["exclude_ids"] = list(exclude_ids)
        sql = (
            "SELECT e.decision_id, e.embedding <=> %(vector)s AS distance "
            f"FROM {schema}.embeddings e JOIN {schema}.decisions d ON d.decision_id = e.decision_id "
            f"WHERE {' AND '.join(conditions)} "
            "ORDER BY e.embedding <=> %(vector)s LIMIT %(limit)s"
        )
        async with self._read_conn() as conn:
            await register_vector_async(conn)
            cur = await conn.execute(sql, params)
            rows = await cur.fetchall()
        results = [(r["decision_id"], 1.0 - r["distance"]) for r in rows]
        return results[:k]

    async def unembedded(self, limit: int) -> list[Decision]:
        schema = self._schema
        sql = (
            f"SELECT d.* FROM {schema}.decisions d "
            f"LEFT JOIN {schema}.embeddings e ON e.decision_id = d.decision_id "
            "WHERE e.decision_id IS NULL "
            "ORDER BY d.recorded_at ASC, d.decision_id ASC LIMIT %s"
        )
        async with self._read_conn() as conn:
            cur = await conn.execute(sql, (limit,))
            rows = await cur.fetchall()
            return await self._hydrate_decisions(conn, rows)

    async def undiscovered(self, limit: int) -> list[UUID]:
        schema = self._schema
        sql = (
            f"SELECT decision_id FROM {schema}.embeddings "
            "WHERE discovered_at IS NULL ORDER BY embedded_at ASC LIMIT %s"
        )
        async with self._read_conn() as conn:
            cur = await conn.execute(sql, (limit,))
            rows = await cur.fetchall()
        return [r["decision_id"] for r in rows]

    async def aging_unrecommended(self, older_than: datetime, limit: int) -> list[CompactDecision]:
        schema = self._schema
        sql = (
            f"SELECT d.decision_id, d.domain, d.tier, d.status, "
            f"LEFT(d.outcome, %(compact_chars)s) AS outcome_truncated, "
            f"{_partially_replaced_sql(schema)} AS partially_replaced "
            f"FROM {schema}.decisions d "
            "WHERE d.tier = 'short_term' AND d.status = 'current' "
            "AND d.recorded_at < %(older_than)s "
            f"AND NOT EXISTS (SELECT 1 FROM {schema}.queue q WHERE q.kind = 'promote' "
            "AND q.decision_id = d.decision_id AND NOT q.resolved) "
            "ORDER BY d.recorded_at ASC, d.decision_id ASC LIMIT %(limit)s"
        )
        params = {
            "older_than": older_than,
            "limit": limit,
            "compact_chars": _DEFAULT_COMPACT_CHARS,
        }
        async with self._read_conn() as conn:
            cur = await conn.execute(sql, params)
            rows = await cur.fetchall()
            subject_refs_by_id = await self._fetch_subject_refs(
                conn, [r["decision_id"] for r in rows]
            )
        return [
            CompactDecision(
                id=r["decision_id"],
                domain=r["domain"],
                tier=r["tier"],
                status=r["status"],
                outcome_truncated=r["outcome_truncated"],
                subject_refs=subject_refs_by_id.get(r["decision_id"], []),
                partially_replaced=r["partially_replaced"],
            )
            for r in rows
        ]

    async def archival_eligible(self, cutoff: datetime) -> list[UUID]:
        schema = self._schema
        sql = (
            f"SELECT d.decision_id FROM {schema}.decisions d "
            "WHERE d.tier = 'short_term' AND d.status IN ('current', 'not_promoted') "
            "AND d.recorded_at < %(cutoff)s "
            f"AND NOT EXISTS (SELECT 1 FROM {schema}.queue q WHERE NOT q.resolved "
            "AND (q.decision_id = d.decision_id OR q.target_id = d.decision_id)) "
            # FR-3.4 "untouched": `recorded_at` alone doesn't see a later act
            # (e.g. `reactivate()`) that writes a fresh transition without
            # changing `recorded_at` — without this, the next sweep would
            # immediately re-archive a decision a human just reactivated.
            # `action <> 'recorded'` excludes the row's own origination
            # transition (not a "touch since" by definition — every row has
            # exactly one, and relying on it coinciding with `recorded_at`
            # to stay before `cutoff` would make this fragile rather than
            # correct-by-construction). idx_trans_decision(decision_id)
            # supports this per-row lookup.
            f"AND NOT EXISTS (SELECT 1 FROM {schema}.transitions t "
            "WHERE t.decision_id = d.decision_id AND t.action <> 'recorded' "
            "AND t.at >= %(cutoff)s) "
            "ORDER BY d.recorded_at ASC, d.decision_id ASC"
        )
        async with self._read_conn() as conn:
            cur = await conn.execute(sql, {"cutoff": cutoff})
            rows = await cur.fetchall()
        return [r["decision_id"] for r in rows]

    async def export_rows(
        self,
        *,
        domains: Sequence[str] | None = None,
        tier: Tier | None = None,
        status: Sequence[str] | None = None,
    ) -> ExportBundle:
        schema = self._schema
        conditions = []
        params: dict[str, Any] = {}
        if domains is not None:
            conditions.append("d.domain = ANY(%(domains)s)")
            params["domains"] = list(domains)
        if tier is not None:
            conditions.append("d.tier = %(tier)s")
            params["tier"] = tier
        if status is not None:
            conditions.append("d.status = ANY(%(status)s)")
            params["status"] = list(status)
        where_sql = f" WHERE {' AND '.join(conditions)}" if conditions else ""
        sql = f"SELECT d.* FROM {schema}.decisions d{where_sql} ORDER BY d.decision_id"

        async with self._read_conn() as conn:
            cur = await conn.execute(sql, params)
            decision_rows = await cur.fetchall()
            decisions = await self._hydrate_decisions(conn, decision_rows)
            ids = [r["decision_id"] for r in decision_rows]

            links: list[Link] = []
            if ids:
                cur = await conn.execute(
                    f"SELECT from_id, to_id, kind, part FROM {schema}.links "
                    "WHERE from_id = ANY(%s) OR to_id = ANY(%s)",
                    (ids, ids),
                )
                links = [_row_to_link(r) async for r in cur]

            transitions: list[Transition] = []
            if ids:
                cur = await conn.execute(
                    f"SELECT * FROM {schema}.transitions WHERE decision_id = ANY(%s) "
                    "ORDER BY at ASC, transition_id ASC",
                    (ids,),
                )
                transitions = [_row_to_transition(r) async for r in cur]

        domain_records = await self.list_domains()

        return ExportBundle(
            schema_version=_EXPORT_SCHEMA_VERSION,
            decisions=decisions,
            links=links,
            transitions=transitions,
            domains=domain_records,
        )


if TYPE_CHECKING:
    # Static-only check that PostgresStore actually satisfies StorePort — never
    # constructed at runtime, just gives mypy a chance to catch signature drift
    # between the two (§8: extension points are explicit interfaces).
    _store_port_check: StorePort = PostgresStore(dsn="")
