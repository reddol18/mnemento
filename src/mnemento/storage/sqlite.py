"""SQLite implementation of the storage interface (JSON1 + WAL, ADR-0001)."""

from __future__ import annotations

import json
import sqlite3
import threading
import weakref
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any, Iterator

from ..schema.definition import NAME_RE
from .base import EntityState, Event, SchemaRecord, Storage

MIN_SQLITE = (3, 31, 0)  # generated columns

_DDL = """
CREATE TABLE IF NOT EXISTS schemas (
    name        TEXT    NOT NULL,
    version     INTEGER NOT NULL,
    definition  TEXT    NOT NULL CHECK (json_valid(definition)),
    json_schema TEXT    NOT NULL CHECK (json_valid(json_schema)),
    created_at  TEXT    NOT NULL,
    PRIMARY KEY (name, version)
);

CREATE TABLE IF NOT EXISTS events (
    seq             INTEGER PRIMARY KEY AUTOINCREMENT,
    id              TEXT    NOT NULL UNIQUE,
    entity_id       TEXT    NOT NULL,
    entity_type     TEXT    NOT NULL,
    kind            TEXT    NOT NULL,
    payload         TEXT    NOT NULL CHECK (json_valid(payload)),
    at              TEXT    NOT NULL,
    at_utc          TEXT    NOT NULL,
    recorded_at     TEXT    NOT NULL,
    by              TEXT    NOT NULL,
    evidence        TEXT,
    schema_version  INTEGER NOT NULL,
    target_event_id TEXT,
    at_precision    TEXT    NOT NULL DEFAULT 'time'
);
CREATE INDEX IF NOT EXISTS ix_events_entity ON events (entity_id, seq);
CREATE INDEX IF NOT EXISTS ix_events_target ON events (target_event_id);
CREATE INDEX IF NOT EXISTS ix_events_type_at ON events (entity_type, at_utc);

-- append-only (ADR-0003). Physical purge (ADR-0007) will be a separate, explicit command.
CREATE TRIGGER IF NOT EXISTS events_no_update BEFORE UPDATE ON events
BEGIN SELECT RAISE(ABORT, 'events are append-only'); END;
CREATE TRIGGER IF NOT EXISTS events_no_delete BEFORE DELETE ON events
BEGIN SELECT RAISE(ABORT, 'events are append-only'); END;

CREATE TABLE IF NOT EXISTS entities (
    id             TEXT    PRIMARY KEY,
    type           TEXT    NOT NULL,
    schema_version INTEGER NOT NULL,
    doc            TEXT    NOT NULL CHECK (json_valid(doc)),
    retracted      INTEGER NOT NULL DEFAULT 0,
    created_at     TEXT,
    updated_at     TEXT,
    last_event_seq INTEGER,
    event_ids      TEXT    NOT NULL DEFAULT '[]',
    reached        TEXT    NOT NULL DEFAULT '[]'
);
CREATE INDEX IF NOT EXISTS ix_entities_type ON entities (type, retracted);

-- fields that write requests tried to use but the schema does not define (PLAN 5-1 B)
CREATE TABLE IF NOT EXISTS schema_observations (
    entity_type TEXT NOT NULL,
    field       TEXT NOT NULL,
    sample      TEXT NOT NULL,
    seen_at     TEXT NOT NULL,
    by          TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_obs_type_field ON schema_observations (entity_type, field);

-- schema organize approvals (ADR-0014): who approved which proposal, with the user's own answer
CREATE TABLE IF NOT EXISTS schema_changes (
    entity_type TEXT NOT NULL,
    version     INTEGER NOT NULL,
    proposal_id TEXT NOT NULL,
    approved_by TEXT NOT NULL,
    user_answer TEXT NOT NULL,
    applied_at  TEXT NOT NULL,
    summary     TEXT NOT NULL CHECK (json_valid(summary))
);

-- interpreted question patterns -> QuerySpec templates (derived data; safe to clear)
CREATE TABLE IF NOT EXISTS query_cache (
    key        TEXT PRIMARY KEY,
    plan       TEXT NOT NULL CHECK (json_valid(plan)),
    created_at TEXT NOT NULL,
    hits       INTEGER NOT NULL DEFAULT 0
);

-- one row per question asked (ADR-0015). Local only; bounded by QueryLog's retention limits.
CREATE TABLE IF NOT EXISTS query_log (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    asked_at        TEXT    NOT NULL,
    caller          TEXT    NOT NULL,
    question        TEXT    NOT NULL,
    question_norm   TEXT    NOT NULL,
    path            TEXT    NOT NULL,
    status          TEXT    NOT NULL,
    interpretation  TEXT,
    spec            TEXT,
    sql             TEXT,
    params          TEXT,
    result_total    INTEGER,
    evidence        TEXT,
    warnings        TEXT,
    stages_ms       TEXT,
    llm             TEXT,
    error           TEXT,
    schema_versions TEXT,
    diverging       INTEGER NOT NULL DEFAULT 0,
    size            INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ix_query_log_norm ON query_log (question_norm);

-- series (ADR-0016): one row per (type, key, time point) holding several measures; re-ingesting a point updates
-- it, and the batch that did so keeps the previous values so the whole batch can be reverted
CREATE TABLE IF NOT EXISTS series_points (
    type     TEXT NOT NULL,
    key      TEXT NOT NULL,
    t        TEXT NOT NULL,
    doc      TEXT NOT NULL CHECK (json_valid(doc)),
    batch_id TEXT NOT NULL,
    PRIMARY KEY (type, key, t)
);
CREATE INDEX IF NOT EXISTS ix_series_type_t ON series_points (type, t);

CREATE TABLE IF NOT EXISTS ingest_batches (
    id          TEXT PRIMARY KEY,
    type        TEXT NOT NULL,
    at          TEXT NOT NULL,
    by          TEXT NOT NULL,
    source      TEXT NOT NULL,
    inserted    INTEGER NOT NULL,
    updated     INTEGER NOT NULL,
    unchanged   INTEGER NOT NULL,
    changes     TEXT NOT NULL CHECK (json_valid(changes)),
    reverted_at TEXT
);

-- ADR-0017/0025: mixed-text ingest — the preview a user approves, the applied batches, and which chunk (span) each
-- record came from (siblings: records from the same span)
CREATE TABLE IF NOT EXISTS ingest_previews (
    id          TEXT PRIMARY KEY,
    created_at  TEXT NOT NULL,
    content     TEXT NOT NULL CHECK (json_valid(content)),
    applied_as  TEXT
);
CREATE TABLE IF NOT EXISTS text_ingests (
    id             TEXT PRIMARY KEY,
    preview_id     TEXT NOT NULL,
    at             TEXT NOT NULL,
    by             TEXT NOT NULL,
    approved_by    TEXT NOT NULL,
    user_answer    TEXT NOT NULL,
    entity_ids     TEXT NOT NULL CHECK (json_valid(entity_ids)),
    series_batches TEXT NOT NULL CHECK (json_valid(series_batches)),
    new_types      TEXT NOT NULL CHECK (json_valid(new_types)),
    notes          TEXT NOT NULL CHECK (json_valid(notes)),
    reverted_at    TEXT
);
CREATE TABLE IF NOT EXISTS ingest_spans (
    span_id   TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    batch_id  TEXT NOT NULL,
    PRIMARY KEY (span_id, entity_id)
);
CREATE INDEX IF NOT EXISTS ix_ingest_spans_entity ON ingest_spans (entity_id);
-- answers of ingest LLM calls by (model, prompt) hash: a preview that stopped part way resumes without paying twice
CREATE TABLE IF NOT EXISTS ingest_llm_cache (
    key  TEXT PRIMARY KEY,
    data TEXT NOT NULL CHECK (json_valid(data))
);

-- ADR-0024: a field of an imported record that not every source has, or that the sources disagree on
CREATE TABLE IF NOT EXISTS source_coverage (
    entity_id   TEXT NOT NULL,
    field       TEXT NOT NULL,
    sources     INTEGER NOT NULL,
    present     INTEGER NOT NULL,
    detail      TEXT NOT NULL CHECK (json_valid(detail)),
    checked_at  TEXT NOT NULL,
    PRIMARY KEY (entity_id, field)
);
"""


def column_for(field_name: str) -> str:
    """Generated column name for an indexed document field (shared across entity types)."""
    if not NAME_RE.match(field_name):
        raise ValueError(f"invalid field name: {field_name!r}")
    return f"f_{field_name}"


class _Median:
    """MEDIAN(x) aggregate: the middle value (mean of the two middle ones), NULLs ignored."""

    def __init__(self) -> None:
        self.values: list[float] = []

    def step(self, value) -> None:
        if value is not None:
            self.values.append(value)

    def finalize(self):
        v = sorted(self.values)
        if not v:
            return None
        mid = len(v) // 2
        return v[mid] if len(v) % 2 else (v[mid - 1] + v[mid]) / 2


class _Rows:
    """A finished statement: every row is already read."""

    def __init__(self, cur: sqlite3.Cursor):
        self._rows, self.lastrowid, self.rowcount = cur.fetchall(), cur.lastrowid, cur.rowcount

    def fetchall(self) -> list[sqlite3.Row]:
        return self._rows

    def fetchone(self) -> sqlite3.Row | None:
        return self._rows[0] if self._rows else None

    def __iter__(self) -> Iterator[sqlite3.Row]:
        return iter(self._rows)


class _OneForAll(sqlite3.Connection):
    """The connection of a ":memory:" database, which cannot have a second one: a statement waits while another
    thread is in a transaction."""

    lock: Any = threading.RLock()  # replaced by the storage's own lock

    def execute(self, sql, params=()):
        with self.lock:
            return _Rows(super().execute(sql, params))

    def executemany(self, sql, params):
        with self.lock:
            return _Rows(super().executemany(sql, params))


class _Connection:
    """Closes its connection when the thread that owns it is gone."""

    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    def __del__(self) -> None:
        self.conn.close()


class SQLiteStorage(Storage):
    """Safe to call from many threads (ADR-0032). Every thread has its own connection, so what it reads is committed or
    its own, and what it writes is in no transaction but its own. Write transactions of one process take turns by a
    lock, those of several processes by SQLite's (each waits up to 5 seconds)."""

    def __init__(self, path: str | Path = ":memory:"):
        if sqlite3.sqlite_version_info < MIN_SQLITE:
            raise RuntimeError(f"SQLite >= {'.'.join(map(str, MIN_SQLITE))} required")
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._depth = 0  # of the thread that holds the lock
        self._mine = threading.local()
        self._open: weakref.WeakSet[_Connection] = weakref.WeakSet()
        self._open_lock = threading.Lock()  # not the other one: a new thread may read during a transaction
        self._closed = False
        self._memory = self._connect() if self.path == ":memory:" else None
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.executescript(_DDL)
        ev_cols = {r["name"] for r in self._conn.execute("PRAGMA table_xinfo(events)")}
        if "at_precision" not in ev_cols:  # before ADR-0013 every event time was exact
            self._conn.execute("ALTER TABLE events ADD COLUMN at_precision TEXT NOT NULL DEFAULT 'time'")
        cols = {r["name"] for r in self._conn.execute("PRAGMA table_xinfo(entities)")}
        if "reached" not in cols:  # database created before ADR-0012: add, then rebuild from events
            self._conn.execute("ALTER TABLE entities ADD COLUMN reached TEXT NOT NULL DEFAULT '[]'")
            self.needs_rebuild = True

    def _connect(self) -> _Connection:
        # isolation_level=None: we manage transactions explicitly (BEGIN IMMEDIATE).
        # check_same_thread=False: close() closes the connections of all threads
        conn = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False,
                               factory=_OneForAll if self.path == ":memory:" else sqlite3.Connection)
        if isinstance(conn, _OneForAll):
            conn.lock = self._lock
        conn.row_factory = sqlite3.Row
        conn.create_aggregate("MEDIAN", 1, _Median)  # ADR-0029: SQLite has no median
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        return _Connection(conn)

    @property
    def _conn(self) -> sqlite3.Connection:
        """The connection of this thread."""
        if self._memory is not None:
            return self._memory.conn
        mine = getattr(self._mine, "own", None)
        if mine is None:
            with self._open_lock:
                if self._closed:
                    raise sqlite3.ProgrammingError("the database is closed")
                mine = self._mine.own = self._connect()
                self._open.add(mine)
        return mine.conn

    # ---- transactions -------------------------------------------------------------------

    @contextmanager
    def transaction(self) -> Iterator[None]:
        with self._lock:
            conn, outer, mark = self._conn, self._depth == 0, f"depth_{self._depth}"
            conn.execute("BEGIN IMMEDIATE" if outer else f"SAVEPOINT {mark}")
            self._depth += 1
            try:
                yield
                conn.execute("COMMIT" if outer else f"RELEASE {mark}")
            except BaseException:  # a failed COMMIT as well: it can leave the transaction open
                if conn.in_transaction:  # some errors (disk full) have ended it already
                    if outer:
                        conn.execute("ROLLBACK")
                    else:
                        conn.execute(f"ROLLBACK TO {mark}")
                        conn.execute(f"RELEASE {mark}")
                raise
            finally:
                self._depth -= 1

    # ---- schemas ------------------------------------------------------------------------

    def insert_schema(self, record: SchemaRecord) -> None:
        self._conn.execute(
            "INSERT INTO schemas (name, version, definition, json_schema, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (record.name, record.version, _dumps(record.definition),
             _dumps(record.json_schema), record.created_at),
        )

    def get_schema(self, name: str, version: int | None = None) -> SchemaRecord | None:
        if version is None:
            row = self._conn.execute(
                "SELECT * FROM schemas WHERE name = ? ORDER BY version DESC LIMIT 1", (name,)
            ).fetchone()
        else:
            row = self._conn.execute(
                "SELECT * FROM schemas WHERE name = ? AND version = ?", (name, version)
            ).fetchone()
        return _schema_from_row(row) if row else None

    def list_schema_versions(self, name: str) -> list[SchemaRecord]:
        rows = self._conn.execute(
            "SELECT * FROM schemas WHERE name = ? ORDER BY version", (name,)
        ).fetchall()
        return [_schema_from_row(r) for r in rows]

    def list_schema_names(self) -> list[str]:
        return [r[0] for r in self._conn.execute("SELECT DISTINCT name FROM schemas ORDER BY name")]

    def ensure_indexed_field(self, field_name: str) -> None:
        col = column_for(field_name)
        existing = {r["name"] for r in self._conn.execute("PRAGMA table_xinfo(entities)")}
        if col not in existing:
            # Only VIRTUAL generated columns can be added with ALTER TABLE.
            self._conn.execute(
                f"ALTER TABLE entities ADD COLUMN {col} "
                f"GENERATED ALWAYS AS (json_extract(doc, '$.{field_name}')) VIRTUAL"
            )
        self._conn.execute(
            f"CREATE INDEX IF NOT EXISTS ix_entities_{field_name} ON entities (type, {col})"
        )

    # ---- events -------------------------------------------------------------------------

    def append_event(self, event: Event) -> Event:
        cur = self._conn.execute(
            "INSERT INTO events (id, entity_id, entity_type, kind, payload, at, at_utc, "
            "recorded_at, by, evidence, schema_version, target_event_id, at_precision) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (event.id, event.entity_id, event.entity_type, event.kind, _dumps(event.payload),
             event.at, event.at_utc, event.recorded_at, event.by, event.evidence,
             event.schema_version, event.target_event_id, event.at_precision),
        )
        return replace(event, seq=cur.lastrowid)

    def get_event(self, event_id: str) -> Event | None:
        row = self._conn.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()
        return _event_from_row(row) if row else None

    def events_for_entity(self, entity_id: str) -> list[Event]:
        rows = self._conn.execute(
            "SELECT * FROM events WHERE entity_id = ? ORDER BY seq", (entity_id,)
        ).fetchall()
        return [_event_from_row(r) for r in rows]

    def entity_ids_with_events(self) -> Iterator[str]:
        rows = self._conn.execute(
            "SELECT entity_id FROM events GROUP BY entity_id ORDER BY MIN(seq)"
        ).fetchall()
        return iter([r[0] for r in rows])

    # ---- entities -----------------------------------------------------------------------

    def put_entity(self, state: EntityState) -> None:
        self._conn.execute(
            "INSERT INTO entities (id, type, schema_version, doc, retracted, created_at, "
            "updated_at, last_event_seq, event_ids, reached) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET type=excluded.type, "
            "schema_version=excluded.schema_version, doc=excluded.doc, "
            "retracted=excluded.retracted, created_at=excluded.created_at, "
            "updated_at=excluded.updated_at, last_event_seq=excluded.last_event_seq, "
            "event_ids=excluded.event_ids, reached=excluded.reached",
            (state.id, state.type, state.schema_version, _dumps(state.doc), int(state.retracted),
             state.created_at, state.updated_at, state.last_event_seq, _dumps(state.event_ids),
             _dumps(state.reached)),
        )

    def get_entity(self, entity_id: str) -> EntityState | None:
        row = self._conn.execute(
            "SELECT id, type, schema_version, doc, retracted, created_at, updated_at, "
            "last_event_seq, event_ids, reached FROM entities WHERE id = ?", (entity_id,)
        ).fetchone()
        return _entity_from_row(row) if row else None

    def find_entities(
        self,
        entity_type: str,
        filters: dict[str, Any],
        *,
        indexed_fields: set[str],
        include_retracted: bool = False,
    ) -> list[EntityState]:
        where = ["type = ?"]
        params: list[Any] = [entity_type]
        if not include_retracted:
            where.append("retracted = 0")
        for fname, value in filters.items():
            expr = column_for(fname) if fname in indexed_fields else (
                f"json_extract(doc, '$.{_checked(fname)}')"
            )
            if value is None:
                where.append(f"{expr} IS NULL")
            else:
                where.append(f"{expr} = ?")
                params.append(_sql_value(value))
        sql = (
            "SELECT id, type, schema_version, doc, retracted, created_at, updated_at, "
            "last_event_seq, event_ids, reached FROM entities WHERE " + " AND ".join(where) + " ORDER BY id"
        )
        return [_entity_from_row(r) for r in self._conn.execute(sql, params).fetchall()]

    def explain_find(self, entity_type: str, filters: dict[str, Any], indexed_fields: set[str]) -> str:
        """EXPLAIN QUERY PLAN text for a find (diagnostics/tests)."""
        where = ["type = ?"]
        params: list[Any] = [entity_type]
        for fname, value in filters.items():
            expr = column_for(fname) if fname in indexed_fields else (
                f"json_extract(doc, '$.{_checked(fname)}')"
            )
            where.append(f"{expr} = ?")
            params.append(_sql_value(value))
        rows = self._conn.execute(
            "EXPLAIN QUERY PLAN SELECT id FROM entities WHERE " + " AND ".join(where), params
        ).fetchall()
        return "\n".join(r["detail"] for r in rows)

    def fetch_all(self, sql: str, params: list[Any] | tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        if not sql.lstrip().upper().startswith(("SELECT", "WITH", "EXPLAIN")):
            raise ValueError("fetch_all is read-only")
        return [dict(r) for r in self._conn.execute(sql, list(params)).fetchall()]

    def note_unknown_fields(self, entity_type: str, fields: dict[str, Any], seen_at: str, by: str) -> None:
        self._conn.executemany(
            "INSERT INTO schema_observations (entity_type, field, sample, seen_at, by) VALUES (?, ?, ?, ?, ?)",
            [(entity_type, f, _dumps(v), seen_at, by) for f, v in fields.items()],
        )

    def unknown_field_stats(self, entity_type: str | None = None) -> list[dict[str, Any]]:
        where, params = ("WHERE entity_type = ?", [entity_type]) if entity_type else ("", [])
        rows = self._conn.execute(
            "SELECT entity_type, field, COUNT(*) AS count, json_group_array(json(sample)) AS samples, "
            "MIN(seen_at) AS first_seen, MAX(seen_at) AS last_seen, "
            "json_group_array(DISTINCT by) AS agents "
            f"FROM schema_observations {where} GROUP BY entity_type, field ORDER BY count DESC, field",
            params,
        ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["samples"] = json.loads(d["samples"])[:5]
            d["agents"] = json.loads(d["agents"])
            out.append(d)
        return out

    def record_schema_change(self, change: dict[str, Any]) -> None:
        self._conn.execute(
            "INSERT INTO schema_changes (entity_type, version, proposal_id, approved_by, user_answer, applied_at, "
            "summary) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (change["entity_type"], change["version"], change["proposal_id"], change["approved_by"],
             change["user_answer"], change["applied_at"], _dumps(change.get("summary", {}))))

    def schema_changes(self, entity_type: str | None = None) -> list[dict[str, Any]]:
        where, params = ("WHERE entity_type = ?", [entity_type]) if entity_type else ("", [])
        rows = self._conn.execute(f"SELECT * FROM schema_changes {where} ORDER BY applied_at, rowid", params).fetchall()
        return [{**dict(r), "summary": json.loads(r["summary"])} for r in rows]

    def get_cached_plan(self, key: str) -> str | None:
        row = self._conn.execute("SELECT plan FROM query_cache WHERE key = ?", (key,)).fetchone()
        if row is None:
            return None
        with self.transaction():
            self._conn.execute("UPDATE query_cache SET hits = hits + 1 WHERE key = ?", (key,))
        return row[0]

    def put_cached_plan(self, key: str, plan: str, created_at: str) -> None:
        with self.transaction():
            self._conn.execute(
                "INSERT INTO query_cache (key, plan, created_at) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET plan = excluded.plan, created_at = excluded.created_at",
                (key, plan, created_at))

    def insert_query_log(self, row: dict[str, Any]) -> int:
        cols = list(row)
        with self.transaction():
            cur = self._conn.execute(
                f"INSERT INTO query_log ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})",
                [row[c] for c in cols])
        return cur.lastrowid

    def mark_query_log_diverging(self, question_norm: str) -> None:
        with self.transaction():
            self._conn.execute("UPDATE query_log SET diverging = 1 WHERE question_norm = ?", (question_norm,))

    def delete_query_log(self, ids: list[int]) -> int:
        n = 0
        with self.transaction():
            for i in range(0, len(ids), 500):
                chunk = ids[i:i + 500]
                n += self._conn.execute(
                    f"DELETE FROM query_log WHERE id IN ({', '.join('?' for _ in chunk)})", chunk).rowcount
        return n

    # ---- series (ADR-0016) -------------------------------------------------------------------

    def get_series_point(self, type_: str, key: str, t: str) -> dict[str, Any] | None:
        row = self._conn.execute("SELECT doc, batch_id FROM series_points WHERE type = ? AND key = ? AND t = ?",
                                 (type_, key, t)).fetchone()
        return {"doc": json.loads(row["doc"]), "batch_id": row["batch_id"]} if row else None

    def put_series_point(self, type_: str, key: str, t: str, doc: dict[str, Any], batch_id: str) -> None:
        self._conn.execute(
            "INSERT INTO series_points (type, key, t, doc, batch_id) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(type, key, t) DO UPDATE SET doc = excluded.doc, batch_id = excluded.batch_id",
            (type_, key, t, _dumps(doc), batch_id))

    def delete_series_point(self, type_: str, key: str, t: str) -> None:
        self._conn.execute("DELETE FROM series_points WHERE type = ? AND key = ? AND t = ?", (type_, key, t))

    def insert_batch(self, batch: dict[str, Any]) -> None:
        self._conn.execute(
            "INSERT INTO ingest_batches (id, type, at, by, source, inserted, updated, unchanged, changes) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (batch["id"], batch["type"], batch["at"], batch["by"], batch["source"], batch["inserted"],
             batch["updated"], batch["unchanged"], _dumps(batch["changes"])))

    def get_batch(self, batch_id: str) -> dict[str, Any] | None:
        row = self._conn.execute("SELECT * FROM ingest_batches WHERE id = ?", (batch_id,)).fetchone()
        return {**dict(row), "changes": json.loads(row["changes"])} if row else None

    def list_batches(self, type_: str | None = None) -> list[dict[str, Any]]:
        where, params = ("WHERE type = ?", [type_]) if type_ else ("", [])
        # rowid: batches written within one tick of the clock keep their order (ids are random)
        rows = self._conn.execute(f"SELECT id, type, at, by, source, inserted, updated, unchanged, reverted_at "
                                  f"FROM ingest_batches {where} ORDER BY at, rowid", params).fetchall()
        return [dict(r) for r in rows]

    def mark_batch_reverted(self, batch_id: str, at: str) -> None:
        self._conn.execute("UPDATE ingest_batches SET reverted_at = ? WHERE id = ?", (at, batch_id))

    def put_coverage(self, entity_id: str, field: str, sources: int, present: int, detail: dict[str, Any],
                     checked_at: str) -> None:
        self._conn.execute(
            "INSERT INTO source_coverage (entity_id, field, sources, present, detail, checked_at) VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (entity_id, field) DO UPDATE SET sources = excluded.sources, present = excluded.present, "
            "detail = excluded.detail, checked_at = excluded.checked_at",
            (entity_id, field, sources, present, _dumps(detail), checked_at))

    def delete_coverage(self, entity_id: str, field: str) -> None:
        self._conn.execute("DELETE FROM source_coverage WHERE entity_id = ? AND field = ?", (entity_id, field))

    def delete_all_entities(self) -> None:
        self._conn.execute("DELETE FROM entities")

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
        """One raw statement. Writes belong in transaction()."""
        return self._conn.execute(sql, params).fetchall()

    def close(self) -> None:
        with self._lock, self._open_lock:
            self._closed = True
            for c in [self._memory] if self._memory else list(self._open):
                c.conn.close()


# ---- helpers ------------------------------------------------------------------------------

def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _checked(field_name: str) -> str:
    if not NAME_RE.match(field_name):
        raise ValueError(f"invalid field name: {field_name!r}")
    return field_name


def _sql_value(value: Any) -> Any:
    # json_extract returns JSON true/false as 1/0
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (str, int, float)):
        return value
    raise TypeError(f"unsupported filter value: {value!r}")


def _schema_from_row(row: sqlite3.Row) -> SchemaRecord:
    return SchemaRecord(
        name=row["name"], version=row["version"], definition=json.loads(row["definition"]),
        json_schema=json.loads(row["json_schema"]), created_at=row["created_at"],
    )


def _event_from_row(row: sqlite3.Row) -> Event:
    return Event(
        id=row["id"], entity_id=row["entity_id"], entity_type=row["entity_type"],
        kind=row["kind"], payload=json.loads(row["payload"]), at=row["at"], at_utc=row["at_utc"],
        recorded_at=row["recorded_at"], by=row["by"], evidence=row["evidence"],
        schema_version=row["schema_version"], target_event_id=row["target_event_id"],
        seq=row["seq"],
        at_precision=row["at_precision"],
    )


def _entity_from_row(row: sqlite3.Row) -> EntityState:
    return EntityState(
        id=row["id"], type=row["type"], schema_version=row["schema_version"],
        doc=json.loads(row["doc"]), retracted=bool(row["retracted"]),
        created_at=row["created_at"], updated_at=row["updated_at"],
        last_event_seq=row["last_event_seq"], event_ids=json.loads(row["event_ids"]),
        reached=json.loads(row["reached"]),
    )
