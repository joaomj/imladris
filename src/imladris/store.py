"""The item store: one SQLite table that is only appended to, with full-text search."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field

SCHEMA = """\
CREATE TABLE IF NOT EXISTS items (
    id        INTEGER PRIMARY KEY,
    source    TEXT NOT NULL,   -- finrod, x, web, paper
    source_id TEXT NOT NULL,   -- the source's own ID: message number, post ID, or URL
    author    TEXT NOT NULL CHECK (author IN ('me', 'finrod', 'other')),
    at        TEXT NOT NULL,   -- when it was said or published, ISO 8601 UTC
    seen_at   TEXT NOT NULL,   -- when the owner saved or received it, ISO 8601 UTC
    thread    TEXT,            -- the conversation, X thread, or paper it belongs to
    labels    TEXT NOT NULL DEFAULT '[]',  -- JSON array, such as X folder names
    title     TEXT,
    url       TEXT,
    text      TEXT NOT NULL,
    raw       TEXT,            -- the source's payload as JSON
    sha256    TEXT NOT NULL,   -- of title, url, labels, and text
    client    TEXT,            -- the token that wrote the row, set by the server
    UNIQUE (source, source_id, sha256)
);
CREATE VIRTUAL TABLE IF NOT EXISTS items_fts USING fts5(
    title, text, content = 'items', content_rowid = 'id',
    tokenize = 'trigram remove_diacritics 1'
);
-- The newest version of each item.
CREATE VIEW IF NOT EXISTS latest AS
SELECT * FROM items WHERE id IN (SELECT max(id) FROM items GROUP BY source, source_id);
"""

# Keeps the index in step with the table. Not part of what agents need to read.
_TRIGGERS = """\
CREATE TRIGGER IF NOT EXISTS items_fts_insert AFTER INSERT ON items BEGIN
    INSERT INTO items_fts (rowid, title, text) VALUES (new.id, new.title, new.text);
END;
CREATE TRIGGER IF NOT EXISTS items_fts_delete AFTER DELETE ON items BEGIN
    INSERT INTO items_fts (items_fts, rowid, title, text)
    VALUES ('delete', old.id, old.title, old.text);
END;
"""

# Rows that a token with the `trusted` read scope sees. Everything else was written by
# strangers, or by a model from their text.
TRUSTED_AUTHORS = ("me", "finrod")
READ_SCOPES = ("all", "trusted")
_COLUMNS = (
    "id, source, source_id, author, at, seen_at, thread, labels, title, url, text, raw, sha256,"
    " client"
)

QUERY_SECONDS = 5.0
MAX_ROWS = 200
MAX_CHARS = 20_000
# The largest string or blob a query may read or build. It caps what one query can
# allocate before the result is cut to MAX_CHARS, so it must stay above the largest
# stored value: SQLite refuses to pass a longer stored value to any function.
MAX_VALUE_BYTES = 32_000_000


def _utc_iso(value: str) -> str:
    """Parse an ISO 8601 time with a time zone and return it in UTC, to the millisecond."""
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as error:
        raise ValueError(f"not an ISO 8601 time: {value!r}") from error
    if parsed.tzinfo is None:
        raise ValueError(f"time has no time zone: {value!r}")
    return _format_utc(parsed)


def _format_utc(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


NonEmpty = Annotated[str, Field(min_length=1)]


class Item(BaseModel):
    """One thing the owner said, read, or saved."""

    model_config = ConfigDict(extra="forbid")

    source: NonEmpty = Field(description="finrod, x, web, or paper")
    source_id: NonEmpty = Field(description="The source's own ID: message number, post ID, or URL")
    author: Literal["me", "finrod", "other"]
    at: Annotated[str, AfterValidator(_utc_iso)] = Field(
        description="When it was said or published, ISO 8601 with a time zone"
    )
    seen_at: Annotated[str, AfterValidator(_utc_iso)] | None = Field(
        default=None,
        description="When the owner saved or received it, if the source records it,"
        " ISO 8601 with a time zone. Defaults to the time of the append.",
    )
    text: NonEmpty
    thread: str | None = None
    labels: list[str] = Field(default_factory=list)
    title: str | None = None
    url: str | None = None
    raw: Any = Field(default=None, description="The source's payload, any JSON value")

    def sha256(self) -> str:
        content = [self.title, self.url, sorted(set(self.labels)), self.text]
        encoded = json.dumps(content, ensure_ascii=False, separators=(",", ":"))
        return hashlib.sha256(encoded.encode()).hexdigest()


@dataclass(frozen=True)
class AppendResult:
    added: int
    skipped: int


class Store:
    """Holds the one write connection. Reads open their own read-only connection.

    The trusted rows are copied to a second file, the replica that `trusted` reads open, so
    such a read cannot reach other rows however its query is written. The replica is derived:
    it is brought up to date at start and after each append, and deleting it rebuilds it.
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self.trusted_path = path.with_name(f"{path.stem}-trusted{path.suffix}")
        for file in (self.trusted_path, path):
            connection = sqlite3.connect(file, isolation_level=None)
            connection.execute("PRAGMA journal_mode = WAL")
            connection.executescript(SCHEMA + _TRIGGERS)
            columns = {row[1] for row in connection.execute("PRAGMA table_info(items)")}
            if "client" not in columns:
                connection.execute("ALTER TABLE items ADD COLUMN client TEXT")
            connection.close()
        self._write = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._write.execute("PRAGMA busy_timeout = 5000")
        self._write.execute("ATTACH DATABASE ? AS trusted", (str(self.trusted_path),))
        self._lock = threading.Lock()
        with self._lock:
            self._copy_trusted()

    def _copy_trusted(self) -> None:
        """Copy the trusted rows the replica lacks, in one transaction; a repeat adds nothing."""
        self._write.execute("BEGIN IMMEDIATE")
        try:
            self._write.execute(
                f"INSERT INTO trusted.items ({_COLUMNS}) SELECT {_COLUMNS} FROM main.items"
                f" WHERE author IN {TRUSTED_AUTHORS!r}"
                " AND id > (SELECT coalesce(max(id), 0) FROM trusted.items) ORDER BY id"
            )
        except BaseException:
            self._write.execute("ROLLBACK")
            raise
        self._write.execute("COMMIT")

    def close(self) -> None:
        self._write.close()

    def append(self, items: list[Item], client: str | None = None) -> AppendResult:
        now = _format_utc(datetime.now(UTC))
        rows = [
            (
                item.source,
                item.source_id,
                item.author,
                item.at,
                item.seen_at or now,
                item.thread,
                json.dumps(sorted(set(item.labels)), ensure_ascii=False),
                item.title,
                item.url,
                item.text,
                None if item.raw is None else json.dumps(item.raw, ensure_ascii=False),
                item.sha256(),
                client,
            )
            for item in items
        ]
        added = 0
        with self._lock:
            self._write.execute("BEGIN IMMEDIATE")
            try:
                for row in rows:
                    cursor = self._write.execute(
                        "INSERT OR IGNORE INTO items (source, source_id, author, at, seen_at,"
                        " thread, labels, title, url, text, raw, sha256, client)"
                        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        row,
                    )
                    added += cursor.rowcount
            except BaseException:
                self._write.execute("ROLLBACK")
                raise
            self._write.execute("COMMIT")
            # A crash before this copy leaves the replica behind until the next start.
            self._copy_trusted()
        return AppendResult(added=added, skipped=len(rows) - added)

    def query(
        self, sql: str, params: list[Any] | None = None, scope: str = "all"
    ) -> dict[str, Any]:
        """Run one read-only statement in `scope` and return its rows, cut to the limits."""
        if scope not in READ_SCOPES:
            raise ValueError(f"unknown read scope {scope!r}")
        path = self.trusted_path if scope == "trusted" else self.path
        connection = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
        try:
            connection.execute("PRAGMA query_only = ON")
            connection.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, MAX_VALUE_BYTES)
            connection.set_authorizer(_allow_reads)
            deadline = time.monotonic() + QUERY_SECONDS
            connection.set_progress_handler(lambda: time.monotonic() > deadline, 10_000)
            try:
                cursor = connection.execute(sql, params or [])
                return _collect(cursor)
            except sqlite3.OperationalError as error:
                if str(error) == "interrupted":
                    raise QueryError(
                        f"the query ran longer than {QUERY_SECONDS:g} seconds"
                    ) from None
                raise QueryError(str(error)) from None
            except (sqlite3.DatabaseError, sqlite3.ProgrammingError) as error:
                raise QueryError(str(error)) from None
        finally:
            connection.close()


class QueryError(Exception):
    """A query the agent sent failed; the message is for the agent."""


_ALLOWED = {
    sqlite3.SQLITE_SELECT,
    sqlite3.SQLITE_READ,
    sqlite3.SQLITE_FUNCTION,
    sqlite3.SQLITE_RECURSIVE,
}


# Pragmas that only report. FTS5 runs `data_version` itself on every search.
_READ_PRAGMAS = {
    "data_version",
    "table_info",
    "table_xinfo",
    "table_list",
    "index_list",
    "index_info",
}


def _allow_reads(action: int, name: str | None, *_: Any) -> int:
    if action in _ALLOWED or (action == sqlite3.SQLITE_PRAGMA and name in _READ_PRAGMAS):
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def _collect(cursor: sqlite3.Cursor) -> dict[str, Any]:
    columns = [column[0] for column in cursor.description or []]
    rows: list[list[Any]] = []
    chars = 0
    cut = None
    for row in cursor:
        if len(rows) == MAX_ROWS:
            cut = f"more than {MAX_ROWS} rows; showing the first {MAX_ROWS}"
            break
        values = [_jsonable(value) for value in row]
        size = len(json.dumps(values, ensure_ascii=False))
        if chars + size > MAX_CHARS:
            cut = (
                f"the result passed {MAX_CHARS} characters after {len(rows)} rows;"
                " select fewer columns, shorter passages, or fewer rows"
            )
            break
        rows.append(values)
        chars += size
    return {"columns": columns, "rows": rows, "cut": cut}


def _jsonable(value: Any) -> Any:
    if isinstance(value, bytes):
        return f"<{len(value)} bytes>"
    return value
