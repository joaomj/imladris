"""The item store: one SQLite table that is only appended to, with full-text search.

Reads are purpose-built methods (`search`, `get_item`, `get_thread`, `list_items`):
callers never write SQL. Every read runs on the read-only connection for the
caller's scope, so a `trusted` reader physically cannot reach other rows.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import math
import re
import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field

SCHEMA = """\
CREATE TABLE IF NOT EXISTS items (
    id          INTEGER PRIMARY KEY,
    source      TEXT NOT NULL,   -- finrod, x, web, paper
    source_id   TEXT NOT NULL,   -- the source's own ID: message number, post ID, or URL
    source_seq  INTEGER,         -- source_id as an integer, when it is all digits
    author      TEXT NOT NULL CHECK (author IN ('me', 'finrod', 'other')),
    at          TEXT NOT NULL,   -- when it was said or published, ISO 8601 UTC
    seen_at     TEXT NOT NULL,   -- when the owner saved or received it, ISO 8601 UTC
    thread      TEXT,            -- the conversation, X thread, or paper it belongs to
    labels      TEXT NOT NULL DEFAULT '[]',  -- JSON array, such as X folder names
    title       TEXT,
    url         TEXT,
    text        TEXT NOT NULL,
    raw         TEXT,            -- the source's payload as JSON
    sha256      TEXT NOT NULL,   -- of title, url, labels, and text
    client      TEXT,            -- the token that wrote the row, set by the server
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
_SOURCES = ("finrod", "x", "web", "paper")
_AUTHORS = ("me", "finrod", "other")


def valid_read_scope(scope: Any) -> bool:
    """A read scope: `all`, `trusted`, or `source:<source>` (that source's replica)."""
    return scope in ("all", "trusted") or (
        isinstance(scope, str)
        and scope.startswith("source:")
        and scope.removeprefix("source:") in _SOURCES
    )


def _scope_where(scope: str) -> tuple[str, tuple[Any, ...]]:
    """The rows of a replica scope, as a WHERE clause and its parameters."""
    if scope == "trusted":
        return "author IN (?, ?)", TRUSTED_AUTHORS
    return "source = ?", (scope.removeprefix("source:"),)


def _scope_alias(scope: str) -> str:
    return scope.replace(":", "_")


_COLUMNS = (
    "id, source, source_id, source_seq, author, at, seen_at, thread, labels, title, url, text,"
    " raw, sha256, client"
)

QUERY_SECONDS = 5.0
MAX_CHARS = 20_000
MAX_SEARCH = 50
MAX_LIST = 50
MAX_THREAD = 200
# The largest string or blob a query may read or build. It caps what one query can
# allocate before the result is cut to MAX_CHARS, so it must stay above the largest
# stored value: SQLite refuses to pass a longer stored value to any function.
MAX_VALUE_BYTES = 32_000_000

_PREVIEW_CHARS = 200
_SNIPPET_TOKENS = 32
_MIN_FTS_TERM = 3
_MAX_MATCH_TERMS = 12
# Filler words in a natural question carry no search signal; dropping them
# server-side keeps the real terms (and the 12-term budget) for content.
# NOTE(2026-12-28): these lists are provisional hardcoded stopgaps; see
# "Future work" in docs/second-brain.md before extending them.
_STOPWORDS = frozenset(
    [
        "what", "when", "where", "who", "whom", "which", "why", "how", "was", "were",
        "are", "is", "did", "does", "do", "done", "have", "has", "had", "the", "and",
        "that", "this", "those", "these", "with", "about", "from", "into", "been", "being",
        "tell", "please", "remember", "again", "lately", "know", "said", "i", "me", "my",
        "we", "you", "your", "he", "she", "they", "it", "am", "an", "a", "of", "to", "in",
        "on", "at", "for", "or",
    ]
)
_MAX_SNIPPET_TOKENS = 500
# Small hand-built synonym groups: the asking model should not have to guess
# the stored wording, and no learned component belongs in retrieval.
_SYNONYMS: dict[str, tuple[str, ...]] = {
    "job": ("work", "employment"),
    "work": ("job", "employment"),
    "buy": ("purchase", "bought"),
    "bought": ("buy", "purchase"),
    "car": ("automobile", "vehicle"),
    "trip": ("travel", "travelled", "traveled"),
    "travel": ("trip", "travelled", "traveled"),
    "house": ("home",),
    "home": ("house",),
    "cost": ("price", "money"),
    "price": ("cost", "money"),
    "doctor": ("physician",),
    "kid": ("child",),
    "child": ("kid",),
    "dog": ("puppy",),
    "diet": ("vegetarian", "vegan", "food"),
}
_SQLITE_INT_MAX = (1 << 63) - 1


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


def _bound(value: str, before: bool) -> tuple[str, str]:
    """One side of a date filter as (operator, UTC text); a bare date means the whole day."""
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        try:
            day = datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=UTC)
        except ValueError as error:
            raise ValueError(
                f"not a date: {value!r}; use YYYY-MM-DD or a full ISO 8601 time"
            ) from error
        if before:
            return "<", _format_utc(day + timedelta(days=1))
        return ">=", _format_utc(day)
    return ("<=" if before else ">="), _utc_iso(value)


def _relative_window(query_lower: str, now: datetime) -> tuple[str | None, str | None, str]:
    """Relative date phrases in a query become an `at` window.

    Returns (after, before, query with the phrase removed). `before` is a bare
    date, which `_bound` reads as end-of-day, so whole days stay whole.
    """
    day = now.date()
    first = day.replace(day=1)
    prev_first = (first - timedelta(days=1)).replace(day=1)
    windows: list[tuple[str, str, str | None]] = [
        ("last month", prev_first.isoformat(), first.isoformat()),
        ("last year", f"{day.year - 1}-01-01", f"{day.year}-01-01"),
        ("yesterday", (day - timedelta(days=1)).isoformat(), day.isoformat()),
        ("today", day.isoformat(), None),
        ("last week", (day - timedelta(days=7)).isoformat(), None),
        ("this week", (day - timedelta(days=7)).isoformat(), None),
    ]
    for phrase, after, before in windows:
        if phrase in query_lower:
            return after, before, query_lower.replace(phrase, " ", 1)
    return None, None, query_lower


def _prepare_query(query: str) -> tuple[list[str], str | None, str | None]:
    """Clean a natural question into search terms plus a relative-date window.

    Lowercases, drops filler words, expands synonyms (core terms first, so
    expansion never pushes a asked-for word past the term budget), and
    turns phrases like "last month" into date bounds. Falls back to the
    raw words when cleaning would leave nothing.
    """
    after, before, lowered = _relative_window(query.lower(), datetime.now(UTC))
    found = list(dict.fromkeys(re.findall(r"[^\W_]+", lowered, flags=re.UNICODE)))
    core = [term for term in found if term not in _STOPWORDS]
    if not core:
        core = found
    extra: list[str] = []
    for term in core:
        for synonym in _SYNONYMS.get(term, ()):
            if synonym not in core and synonym not in extra:
                extra.append(synonym)
    return [*core, *extra], after, before


def _fts_page(  # noqa: PLR0913, PLR0917
    connection: sqlite3.Connection,
    columns: str,
    clauses: list[str],
    params: list[Any],
    long_terms: list[str],
    short_terms: list[str],
    snippet_tokens: int,
    start: dict[str, Any] | None,
    fingerprint: str,
    terms: list[str],
    limit: int,
) -> Page:
    """The FTS branch of `search`: ranked hits, short terms unioned after them."""
    used_long = long_terms[:_MAX_MATCH_TERMS]
    dropped_long = set(long_terms[_MAX_MATCH_TERMS:])
    used_short = short_terms[:_MAX_MATCH_TERMS]
    dropped_short = set(short_terms[_MAX_MATCH_TERMS:])
    match = " OR ".join('"' + term.replace('"', '""') + '"' for term in used_long)
    inner_clauses = ["items_fts MATCH ?", *clauses]
    inner_params = [match, *params]
    fts_sql = (
        f"SELECT {columns},"
        f" snippet(items_fts, 1, '', '', '…', {snippet_tokens}) AS snippet,"
        " bm25(items_fts) AS score"
        f" FROM items_fts JOIN latest AS l ON l.id = items_fts.rowid"
        f"{_where(inner_clauses)}"
    )
    extra_params: list[Any] = []
    if used_short:
        short_sql, extra_params = _short_union_sql(
            columns, used_short, clauses, params, inner_clauses, inner_params
        )
        fts_sql = f"{fts_sql} UNION ALL {short_sql}"
    sql = f"SELECT * FROM ({fts_sql})"
    outer, outer_params = [], []
    if start is not None:
        outer = ["score > ? OR (score = ? AND id > ?)"]
        outer_params = [start["score"], start["score"], start["id"]]
    sql += _where(outer) + " ORDER BY score, id LIMIT ?"
    rows = connection.execute(
        sql, [*inner_params, *extra_params, *outer_params, limit + 1]
    ).fetchall()
    items = [_record(row) for row in rows]
    truncated = len(items) > limit
    items = items[:limit]
    next_cursor = None
    if truncated and items:
        next_cursor = _encode_cursor(_cursor_payload(fingerprint, "score", items[-1]))
    ignored = [term for term in terms if term in dropped_long or term in dropped_short]
    return Page(
        items,
        next_cursor,
        truncated,
        ignored_terms=ignored,
        fingerprint=fingerprint,
        cursor_kind="score",
    )


def _short_union_sql(  # noqa: PLR0913, PLR0917
    columns: str,
    short_terms: list[str],
    clauses: list[str],
    params: list[Any],
    inner_clauses: list[str],
    inner_params: list[Any],
) -> tuple[str, list[Any]]:
    """Substring branch for short terms, unioned after the FTS hits (score 0.0).

    Acronyms and units cannot match the trigram index; searching them by
    substring keeps them from being silently dropped when mixed into a
    longer query, without duplicating any FTS hit.
    """
    like = " OR ".join(
        "(l.title LIKE ? ESCAPE '\\' OR l.text LIKE ? ESCAPE '\\')" for _ in short_terms
    )
    like_params = [f"%{_escape_like(term)}%" for term in short_terms for _ in (1, 2)]
    sql = (
        f"SELECT {columns}, substr(l.text, 1, {_PREVIEW_CHARS}) AS snippet,"
        f" 0.0 AS score FROM latest AS l{_where([*clauses, f'({like})'])}"
        " AND l.id NOT IN (SELECT l.id FROM items_fts"
        " JOIN latest AS l ON l.id = items_fts.rowid"
        f"{_where(inner_clauses)})"
    )
    return sql, [*params, *like_params, *inner_params]


def _source_seq(source_id: str) -> int | None:
    """The integer form of an all-digits source ID, bounded to SQLite's signed 64 bits."""
    if re.fullmatch(r"[0-9]+", source_id):
        value = int(source_id)
        if value <= _SQLITE_INT_MAX:
            return value
    return None


def _fingerprint(*parts: Any) -> str:
    encoded = json.dumps(parts, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(encoded.encode()).hexdigest()[:16]


def _encode_cursor(payload: dict[str, Any]) -> str:
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(encoded).decode().rstrip("=")


def _cursor_payload(fingerprint: str, kind: str, record: Record) -> dict[str, Any]:
    payload: dict[str, Any] = {"v": 1, "fp": fingerprint}
    if kind == "score":
        payload.update(score=record.score, id=record.id)
    elif kind == "at":
        payload.update(at=record.at, id=record.id)
    elif kind == "seen_at":
        payload.update(seen_at=record.seen_at, id=record.id)
    else:  # pragma: no cover - kinds are set only by search/list_items below
        raise ValueError(f"unknown cursor kind {kind!r}")
    return payload


def _decode_cursor(
    cursor: str, fingerprint: str, required: dict[str, type | tuple[type, ...]]
) -> dict[str, Any]:
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded.encode()))
    except (binascii.Error, ValueError, UnicodeDecodeError) as error:
        raise ValueError(
            "this cursor is invalid; restart the search or list without a cursor"
        ) from error
    if not isinstance(payload, dict) or payload.get("fp") != fingerprint:
        raise ValueError(
            "this cursor belongs to a different search or list; restart without a cursor"
        )
    for key, types in required.items():
        value = payload.get(key)
        # bool is an int subclass, but never a valid cursor value.
        if isinstance(value, bool) or not isinstance(value, types):
            raise ValueError("this cursor is invalid; restart the search or list without a cursor")
        if isinstance(value, int) and abs(value) > _SQLITE_INT_MAX:
            raise ValueError("this cursor is invalid; restart the search or list without a cursor")
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError("this cursor is invalid; restart the search or list without a cursor")
    return payload


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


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


@dataclass(frozen=True)
class Record:
    """One latest item as read tools return it. `text` is set only by get_item/get_thread."""

    id: int
    source: str
    source_id: str
    source_seq: int | None
    author: str
    at: str
    seen_at: str
    thread: str | None
    labels: list[str]
    title: str | None
    url: str | None
    text: str | None = None
    snippet: str | None = None
    score: float | None = None


@dataclass(frozen=True)
class Page:
    items: list[Record]
    next_cursor: str | None = None
    truncated: bool = False
    ignored_terms: list[str] = field(default_factory=list)
    # How to mint a cursor after any kept item (see cursor_after); set by search/list.
    fingerprint: str | None = field(default=None, repr=False)
    cursor_kind: str | None = field(default=None, repr=False)

    def cursor_after(self, record: Record) -> str | None:
        """A cursor resuming just after `record`, or None if this page cannot mint one.

        The renderer may keep fewer items than the page holds (character limit);
        paging must resume after the last kept item, not drop the rest.
        """
        if self.fingerprint is None or self.cursor_kind is None:
            return None
        return _encode_cursor(_cursor_payload(self.fingerprint, self.cursor_kind, record))


@dataclass(frozen=True)
class ItemFilters:
    """Author/source/label and date filters shared by the read methods.

    `after`/`before` bound the column each method names: `at` for search,
    `seen_at` for list_items.
    """

    author: str | None = None
    source: str | None = None
    label: str | None = None
    after: str | None = None
    before: str | None = None


class QueryError(Exception):
    """A read failed internally; the message is safe to show the caller."""


def _record(row: sqlite3.Row) -> Record:
    labels = json.loads(row["labels"] or "[]")
    keys = set(row.keys())
    return Record(
        id=row["id"],
        source=row["source"],
        source_id=row["source_id"],
        source_seq=row["source_seq"],
        author=row["author"],
        at=row["at"],
        seen_at=row["seen_at"],
        thread=row["thread"],
        labels=labels if isinstance(labels, list) else [],
        title=row["title"],
        url=row["url"],
        text=row["text"] if "text" in keys else None,
        snippet=row["snippet"] if "snippet" in keys else None,
        score=row["score"] if "score" in keys else None,
    )


def _check_limit(limit: int, maximum: int) -> int:
    if not 1 <= limit <= maximum:
        raise ValueError(f"limit must be between 1 and {maximum}")
    return limit


def _check_word(value: str | None, allowed: tuple[str, ...], name: str) -> None:
    if value is not None and value not in allowed:
        raise ValueError(f"{name} must be one of {', '.join(allowed)}; got {value!r}")


def _filters(filters: ItemFilters, column: str) -> tuple[list[str], list[Any]]:
    """WHERE clauses and params for the shared filters, against alias `l`."""
    _check_word(filters.author, _AUTHORS, "author")
    _check_word(filters.source, _SOURCES, "source")
    clauses: list[str] = []
    params: list[Any] = []
    if filters.author is not None:
        clauses.append("l.author = ?")
        params.append(filters.author)
    if filters.source is not None:
        clauses.append("l.source = ?")
        params.append(filters.source)
    if filters.label is not None:
        clauses.append("EXISTS (SELECT 1 FROM json_each(l.labels) WHERE value = ?)")
        params.append(filters.label)
    if filters.after is not None:
        op, bound = _bound(filters.after, before=False)
        clauses.append(f"l.{column} {op} ?")
        params.append(bound)
    if filters.before is not None:
        op, bound = _bound(filters.before, before=True)
        clauses.append(f"l.{column} {op} ?")
        params.append(bound)
    return clauses, params


def _where(clauses: list[str]) -> str:
    return (" WHERE " + " AND ".join(clauses)) if clauses else ""


class Store:
    """Holds the one write connection. Reads open their own read-only connection.

    Each narrower scope's rows are copied to a replica file that its reads open, so
    such a read cannot reach other rows however its query is written. A replica is derived:
    trusted is brought up to date at start and after each append, a source replica on its
    first use and after each append, and deleting a replica rebuilds it at the next start.
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self.trusted_path = path.with_name(f"{path.stem}-trusted{path.suffix}")
        self._lock = threading.RLock()
        self._replicas: dict[str, Path] = {}
        self._attached: dict[str, str] = {}
        for file in (self.trusted_path, path):
            self._init_file(file)
        self._write = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._write.execute("PRAGMA busy_timeout = 5000")
        self._attach("trusted", self.trusted_path)
        with self._lock:
            self._copy("trusted")

    @staticmethod
    def _init_file(file: Path) -> None:
        connection = sqlite3.connect(file, isolation_level=None)
        try:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.executescript(SCHEMA + _TRIGGERS)
            columns = {row[1] for row in connection.execute("PRAGMA table_info(items)")}
            if "client" not in columns:
                connection.execute("ALTER TABLE items ADD COLUMN client TEXT")
            if "source_seq" not in columns:
                connection.execute("ALTER TABLE items ADD COLUMN source_seq INTEGER")
            connection.execute(
                "UPDATE items SET source_seq = CAST(source_id AS INTEGER)"
                " WHERE source_seq IS NULL AND source_id NOT GLOB '*[^0-9]*'"
                " AND (length(source_id) <= 18"
                " OR (length(source_id) = 19 AND source_id <= '9223372036854775807'))"
            )
        finally:
            connection.close()

    def _attach(self, scope: str, path: Path) -> None:
        alias = _scope_alias(scope)
        self._write.execute(f"ATTACH DATABASE ? AS {alias}", (str(path),))
        self._attached[scope] = alias
        self._replicas[scope] = path

    def _ensure_replica(self, scope: str) -> Path:
        """The file for `scope`, created and brought up to date on first use."""
        with self._lock:
            if scope in self._replicas:
                return self._replicas[scope]
            replica = scope.replace(":", "-")
            path = self.path.with_name(f"{self.path.stem}-{replica}{self.path.suffix}")
            self._init_file(path)
            self._attach(scope, path)
            self._copy(scope)
            return path

    def _copy(self, scope: str) -> None:
        """Copy the rows of `scope` the replica lacks, in one transaction; a repeat adds nothing."""
        where, params = _scope_where(scope)
        alias = self._attached[scope]
        self._write.execute("BEGIN IMMEDIATE")
        try:
            self._write.execute(
                f"INSERT INTO {alias}.items ({_COLUMNS}) SELECT {_COLUMNS} FROM main.items"
                f" WHERE ({where})"
                f" AND id > (SELECT coalesce(max(id), 0) FROM {alias}.items) ORDER BY id",
                params,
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
                _source_seq(item.source_id),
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
                        "INSERT OR IGNORE INTO items (source, source_id, source_seq, author,"
                        " at, seen_at, thread, labels, title, url, text, raw, sha256, client)"
                        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        row,
                    )
                    added += cursor.rowcount
            except BaseException:
                self._write.execute("ROLLBACK")
                raise
            self._write.execute("COMMIT")
            # A crash before this copy leaves a replica behind until its next copy: at the
            # next start for trusted, on first use for a source replica created since.
            for scope in list(self._replicas):
                self._copy(scope)
        return AppendResult(added=added, skipped=len(rows) - added)

    @contextmanager
    def _read(self, scope: str) -> Iterator[sqlite3.Connection]:
        """A read-only connection on the file for `scope`, bounded in time and size."""
        if not valid_read_scope(scope):
            raise ValueError(f"unknown read scope {scope!r}")
        path = self.path if scope == "all" else self._ensure_replica(scope)
        connection = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
        try:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA query_only = ON")
            connection.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, MAX_VALUE_BYTES)
            connection.set_authorizer(_allow_reads)
            deadline = time.monotonic() + QUERY_SECONDS
            connection.set_progress_handler(lambda: time.monotonic() > deadline, 10_000)
            try:
                yield connection
            except sqlite3.OperationalError as error:
                if str(error) == "interrupted":
                    raise QueryError(
                        f"the search ran longer than {QUERY_SECONDS:g} seconds"
                    ) from None
                raise QueryError(str(error)) from None
            except (sqlite3.DatabaseError, OverflowError) as error:
                raise QueryError(str(error)) from None
        finally:
            connection.close()

    def search(  # noqa: PLR0913, PLR0917
        self,
        scope: str,
        query: str,
        filters: ItemFilters | None = None,
        limit: int = 10,
        cursor: str | None = None,
        snippet_tokens: int = _SNIPPET_TOKENS,
    ) -> Page:
        """Full-text search over the latest items, best matches first, passages only.

        The query is cleaned server-side (`_prepare_query`): filler words dropped,
        synonyms expanded, relative dates ("last month") turned into filters the
        caller did not set. Terms of three or more characters become quoted FTS5
        phrases joined with OR. Shorter terms cannot match under the trigram
        tokenizer, so they are searched by substring instead — alone, or unioned
        after the FTS hits when mixed in — and only reported in
        `Page.ignored_terms` once they pass the term budget. At most
        `_MAX_MATCH_TERMS` terms are searched in either mode; the rest are reported
        in `Page.ignored_terms` too. `snippet_tokens` widens each passage
        (the `recall` tool asks for more than the default).
        """
        _check_limit(limit, MAX_SEARCH)
        if not 1 <= snippet_tokens <= _MAX_SNIPPET_TOKENS:
            raise ValueError(f"snippet_tokens must be between 1 and {_MAX_SNIPPET_TOKENS}")
        terms, rel_after, rel_before = _prepare_query(query)
        if not terms:
            raise ValueError("the search query is empty; give one or more words to search for")
        filters = filters or ItemFilters()
        if rel_after is not None and filters.after is None:
            filters = replace(filters, after=rel_after)
        if rel_before is not None and filters.before is None:
            filters = replace(filters, before=rel_before)
        long_terms = [term for term in terms if len(term) >= _MIN_FTS_TERM]
        short_terms = [term for term in terms if len(term) < _MIN_FTS_TERM]
        clauses, params = _filters(filters, "at")
        fingerprint = _fingerprint("search", terms, filters)
        required: dict[str, type | tuple[type, ...]] = (
            {"score": (int, float), "id": int} if long_terms else {"at": str, "id": int}
        )
        start = _decode_cursor(cursor, fingerprint, required) if cursor else None
        columns = (
            "l.id, l.source, l.source_id, l.source_seq, l.author, l.at, l.seen_at, l.thread,"
            " l.labels, l.title, l.url"
        )
        with self._read(scope) as connection:
            if long_terms:
                return _fts_page(
                    connection,
                    columns,
                    clauses,
                    params,
                    long_terms,
                    short_terms,
                    snippet_tokens,
                    start,
                    fingerprint,
                    terms,
                    limit,
                )
            used_short = short_terms[:_MAX_MATCH_TERMS]
            dropped_short = short_terms[_MAX_MATCH_TERMS:]
            like_clauses = ["(l.title LIKE ? ESCAPE '\\' OR l.text LIKE ? ESCAPE '\\')"] * len(
                used_short
            )
            like_params = [f"%{_escape_like(term)}%" for term in used_short for _ in (1, 2)]
            all_clauses = (
                [*clauses, "(" + " OR ".join(like_clauses) + ")"] if like_clauses else clauses
            )
            if start is not None:
                all_clauses.append("(l.at < ? OR (l.at = ? AND l.id < ?))")
                like_params += [start["at"], start["at"], start["id"]]
            sql = (
                f"SELECT {columns}, substr(l.text, 1, {_PREVIEW_CHARS}) AS snippet, NULL AS score"
                f" FROM latest AS l{_where(all_clauses)} ORDER BY l.at DESC, l.id DESC LIMIT ?"
            )
            rows = connection.execute(sql, [*params, *like_params, limit + 1]).fetchall()
            items = [_record(row) for row in rows]
            truncated = len(items) > limit
            items = items[:limit]
            next_cursor = None
            if truncated and items:
                next_cursor = _encode_cursor(_cursor_payload(fingerprint, "at", items[-1]))
            return Page(
                items,
                next_cursor,
                truncated,
                ignored_terms=dropped_short,
                fingerprint=fingerprint,
                cursor_kind="at",
            )

    def recall(
        self, scope: str, query: str, saved_only: bool = False, limit: int = 5
    ) -> Page:
        """One-call, answer-ready recall for small models: cleaned query, wide passages.

        `saved_only` restricts to what the owner saved (`author='other'`); the
        caller's read scope already decides what is reachable at all.
        """
        filters = ItemFilters(author="other") if saved_only else None
        return self.search(scope, query, filters, limit=limit, snippet_tokens=120)

    def get_item(self, scope: str, item_id: int) -> Record | None:
        """The newest version of an item, by any of its version row ids; None if unseen."""
        columns = (
            "id, source, source_id, source_seq, author, at, seen_at, thread, labels, title,"
            " url, text"
        )
        with self._read(scope) as connection:
            row = connection.execute(
                f"SELECT {columns} FROM latest WHERE id = ?", (item_id,)
            ).fetchone()
            if row is None:
                identity = connection.execute(
                    "SELECT source, source_id FROM items WHERE id = ?", (item_id,)
                ).fetchone()
                if identity is None:
                    return None
                row = connection.execute(
                    f"SELECT {columns} FROM latest WHERE source = ? AND source_id = ?",
                    (identity["source"], identity["source_id"]),
                ).fetchone()
            return _record(row) if row is not None else None

    def get_thread(
        self,
        scope: str,
        source: str,
        thread: str,
        around_source_id: str | None = None,
        limit: int = 50,
    ) -> Page:
        """One thread's latest items in conversation order, full text.

        Without `around_source_id` the window starts at the thread's first message.
        With it, the window is centred on that message. `truncated` says the thread
        continues past the window on either side.
        """
        _check_limit(limit, MAX_THREAD)
        _check_word(source, _SOURCES, "source")
        if not thread:
            raise ValueError("thread must not be empty; give the thread id from a search result")
        columns = (
            "id, source, source_id, source_seq, author, at, seen_at, thread, labels, title,"
            " url, text"
        )
        key = "(at, coalesce(source_seq, -1), id)"
        with self._read(scope) as connection:
            if around_source_id is None:
                rows = connection.execute(
                    f"SELECT {columns} FROM latest WHERE source = ? AND thread = ?"
                    f" ORDER BY at, coalesce(source_seq, -1), id LIMIT ?",
                    (source, thread, limit + 1),
                ).fetchall()
                items = [_record(row) for row in rows]
                return Page(items[:limit], truncated=len(items) > limit)
            centre = connection.execute(
                "SELECT at, coalesce(source_seq, -1) AS seq, id FROM latest"
                " WHERE source = ? AND thread = ? AND source_id = ?",
                (source, thread, around_source_id),
            ).fetchone()
            if centre is None:
                raise ValueError(
                    f"message {around_source_id!r} is not in thread {thread!r} of {source!r}"
                    " in your read scope; call search_items first and use a source_id it returned"
                )
            centre_key = (centre["at"], centre["seq"], centre["id"])
            before_limit = limit // 2
            after_limit = limit - before_limit - 1
            before_rows = connection.execute(
                f"SELECT {columns} FROM latest WHERE source = ? AND thread = ?"
                f" AND {key} < (?, ?, ?)"
                " ORDER BY at DESC, coalesce(source_seq, -1) DESC, id DESC LIMIT ?",
                (source, thread, *centre_key, before_limit + 1),
            ).fetchall()
            centre_row = connection.execute(
                f"SELECT {columns} FROM latest WHERE id = ?", (centre["id"],)
            ).fetchone()
            after_rows = connection.execute(
                f"SELECT {columns} FROM latest WHERE source = ? AND thread = ?"
                f" AND {key} > (?, ?, ?)"
                " ORDER BY at, coalesce(source_seq, -1), id LIMIT ?",
                (source, thread, *centre_key, after_limit + 1),
            ).fetchall()
            before = [_record(row) for row in reversed(before_rows)]
            truncated = len(before_rows) > before_limit or len(after_rows) > after_limit
            if len(before_rows) > before_limit:
                items = before[-before_limit:] if before_limit else []
            else:
                items = before
            items.append(_record(centre_row))
            items.extend(_record(row) for row in after_rows[:after_limit])
            return Page(items, truncated=truncated)

    def list_items(
        self,
        scope: str,
        filters: ItemFilters | None = None,
        text_pending: bool = False,
        limit: int = 20,
        cursor: str | None = None,
    ) -> Page:
        """Latest items newest-first by `seen_at`, each with a short preview, no full text.

        `text_pending` keeps only items whose text is still their title or URL — the
        saved web pages the fetcher still has to fetch.
        """
        _check_limit(limit, MAX_LIST)
        filters = filters or ItemFilters()
        clauses, params = _filters(filters, "seen_at")
        if text_pending:
            clauses.append("(l.text = l.title OR l.text = l.url)")
        fingerprint = _fingerprint("list", filters, text_pending)
        start = _decode_cursor(cursor, fingerprint, {"seen_at": str, "id": int}) if cursor else None
        if start is not None:
            clauses.append("(l.seen_at < ? OR (l.seen_at = ? AND l.id < ?))")
            params += [start["seen_at"], start["seen_at"], start["id"]]
        columns = (
            "l.id, l.source, l.source_id, l.source_seq, l.author, l.at, l.seen_at, l.thread,"
            f" l.labels, l.title, l.url, substr(l.text, 1, {_PREVIEW_CHARS}) AS snippet"
        )
        with self._read(scope) as connection:
            rows = connection.execute(
                f"SELECT {columns} FROM latest AS l{_where(clauses)}"
                " ORDER BY l.seen_at DESC, l.id DESC LIMIT ?",
                [*params, limit + 1],
            ).fetchall()
            items = [_record(row) for row in rows]
            truncated = len(items) > limit
            items = items[:limit]
            next_cursor = None
            if truncated and items:
                next_cursor = _encode_cursor(_cursor_payload(fingerprint, "seen_at", items[-1]))
            return Page(
                items,
                next_cursor,
                truncated,
                fingerprint=fingerprint,
                cursor_kind="seen_at",
            )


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
