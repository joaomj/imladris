"""Imladris through its real interface: an HTTP MCP server with bearer tokens."""

from __future__ import annotations

import socket
import sqlite3
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import anyio
import httpx2
import pytest
import uvicorn
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from imladris import server as imladris_server
from imladris import store as imladris_store
from imladris.server import TokenFile, build_app, main
from imladris.store import Item, QueryError, Store

HOST = "127.0.0.1"
UNAUTHORIZED = 401


def _item(**overrides: Any) -> dict[str, Any]:
    item = {
        "source": "x",
        "source_id": "1",
        "author": "other",
        "at": "2026-11-02T10:00:00-03:00",
        "text": "Escovar os dentes depois do café",
        "labels": ["saúde"],
        "raw": {"id": "1"},
    }
    return item | overrides


@pytest.fixture
def served(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> Iterator[dict[str, Any]]:
    tokens_path = tmp_path / "tokens.json"
    issued = {}
    for client, access in [("finrod", "read,write"), ("reader", "read"), ("writer", "write")]:
        main(["token-add", client, "--access", access, "--tokens", str(tokens_path)])
        issued[client] = capsys.readouterr().out.strip()

    with socket.socket() as probe:
        probe.bind((HOST, 0))
        port = probe.getsockname()[1]
    store = Store(tmp_path / "imladris.sqlite")
    app = build_app(store, TokenFile(tokens_path), HOST, port)
    uv = uvicorn.Server(uvicorn.Config(app, host=HOST, port=port, log_level="warning"))
    thread = threading.Thread(target=uv.run, daemon=True)
    thread.start()
    while not uv.started:
        time.sleep(0.01)
    yield {
        "url": f"http://{HOST}:{port}/mcp",
        "tokens": issued,
        "store": store,
        "tokens_path": tokens_path,
    }
    uv.should_exit = True
    thread.join()
    store.close()


def _call(served: dict[str, Any], client: str | None, tool: str, arguments: dict[str, Any]) -> Any:
    """Call a tool as a client; return its structured result, or the error text."""

    async def run() -> Any:
        headers = {} if client is None else {"Authorization": f"Bearer {served['tokens'][client]}"}
        async with (
            httpx2.AsyncClient(headers=headers) as http,
            Client(streamable_http_client(served["url"], http_client=http)) as mcp,
        ):
            result = await mcp.call_tool(tool, arguments)
            if result.is_error:
                return "error: " + " ".join(block.text for block in result.content)
            return result.structured_content

    return anyio.run(run)


def test_append_twice_stores_one_row(served: dict[str, Any]) -> None:
    first = _call(served, "finrod", "append", {"items": [_item(), _item(source_id="2")]})
    again = _call(served, "finrod", "append", {"items": [_item(), _item(source_id="2")]})

    assert first == {"added": 2, "skipped": 0}
    assert again == {"added": 0, "skipped": 2}
    rows = _call(served, "finrod", "sql", {"query": "SELECT count(*) FROM items"})
    assert rows["rows"] == [[2]]


def test_changed_item_is_a_new_row_and_latest_shows_it(served: dict[str, Any]) -> None:
    _call(served, "finrod", "append", {"items": [_item()]})
    moved = _call(served, "finrod", "append", {"items": [_item(labels=["dentes"])]})

    assert moved == {"added": 1, "skipped": 0}
    result = _call(
        served,
        "finrod",
        "sql",
        {"query": "SELECT (SELECT count(*) FROM items), labels, at FROM latest"},
    )
    assert result["rows"] == [[2, '["dentes"]', "2026-11-02T13:00:00.000Z"]]


def test_full_text_search_ignores_accents_and_word_endings(served: dict[str, Any]) -> None:
    _call(
        served,
        "finrod",
        "append",
        {
            "items": [
                _item(text="Meus filhos e o café"),
                _item(source_id="2", text="我喜欢喝咖啡和茶"),
            ]
        },
    )
    query = (
        "SELECT l.source_id FROM items_fts JOIN latest AS l ON l.id = items_fts.rowid"
        " WHERE items_fts MATCH ? ORDER BY l.source_id"
    )

    assert _call(served, "reader", "sql", {"query": query, "params": ["filho"]})["rows"] == [["1"]]
    assert _call(served, "reader", "sql", {"query": query, "params": ["cafe"]})["rows"] == [["1"]]
    assert _call(served, "reader", "sql", {"query": query, "params": ["喝咖啡"]})["rows"] == [["2"]]


def test_invalid_item_rejects_the_batch_and_names_the_field(served: dict[str, Any]) -> None:
    for bad, field in [
        (_item(author="someone"), "author"),
        (_item(at="2026-11-02 10:00"), "at"),
        (_item(at="yesterday"), "at"),
        ({k: v for k, v in _item().items() if k != "text"}, "text"),
    ]:
        result = _call(served, "finrod", "append", {"items": [_item(source_id="ok"), bad]})
        assert isinstance(result, str) and result.startswith("error")
        assert field in result

    assert _call(served, "finrod", "sql", {"query": "SELECT count(*) FROM items"})["rows"] == [[0]]


@pytest.mark.parametrize(
    "statement",
    [
        "INSERT INTO items (source, source_id, author, at, seen_at, text, sha256)"
        " VALUES ('x', '9', 'me', 'a', 'b', 'c', 'd')",
        "UPDATE items SET text = 'changed'",
        "DELETE FROM items",
        "DROP TABLE items",
        "CREATE TABLE evil (x)",
        "CREATE TEMP TABLE evil (x)",
        "ATTACH DATABASE ':memory:' AS other",
        "PRAGMA query_only = OFF",
        "PRAGMA journal_mode = DELETE",
        "PRAGMA writable_schema = ON",
        "SELECT * FROM pragma_wal_checkpoint",
        "INSERT INTO items_fts (items_fts) VALUES ('delete-all')",
        "VACUUM",
        "WITH x AS (SELECT 1) DELETE FROM items",
        "SELECT 1; DELETE FROM items",
    ],
)
def test_sql_refuses_every_write(served: dict[str, Any], statement: str) -> None:
    _call(served, "finrod", "append", {"items": [_item()]})

    result = _call(served, "finrod", "sql", {"query": statement})

    assert isinstance(result, str) and result.startswith("error")
    after = _call(served, "finrod", "sql", {"query": "SELECT count(*), max(text) FROM items"})
    assert after["rows"] == [[1, "Escovar os dentes depois do café"]]


def test_tokens_grant_only_their_access(served: dict[str, Any]) -> None:
    assert "no write access" in _call(served, "reader", "append", {"items": [_item()]})
    assert "no read access" in _call(served, "writer", "sql", {"query": "SELECT 1"})
    assert _call(served, "writer", "append", {"items": [_item()]}) == {"added": 1, "skipped": 0}


def test_requests_without_a_valid_token_are_refused(served: dict[str, Any]) -> None:
    for headers in [{}, {"Authorization": "Bearer wrong"}]:
        response = httpx2.post(served["url"], headers=headers, json={})
        assert response.status_code == UNAUTHORIZED


def test_a_revoked_client_is_refused_at_once(served: dict[str, Any]) -> None:
    main(["token-revoke", "reader", "--tokens", str(served["tokens_path"])])

    response = httpx2.post(
        served["url"], json={}, headers={"Authorization": f"Bearer {served['tokens']['reader']}"}
    )
    assert response.status_code == UNAUTHORIZED
    assert _call(served, "finrod", "sql", {"query": "SELECT 1"})["rows"] == [[1]]


def test_result_is_cut_at_the_row_limit(tmp_path: Path) -> None:
    store = Store(tmp_path / "db.sqlite")
    result = store.query(
        f"WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n"
        f" WHERE i < {imladris_store.MAX_ROWS + 50}) SELECT i FROM n"
    )

    assert len(result["rows"]) == imladris_store.MAX_ROWS
    assert "rows" in result["cut"]


def test_result_is_cut_at_the_character_limit(tmp_path: Path) -> None:
    store = Store(tmp_path / "db.sqlite")
    rows_asked = 100
    result = store.query(
        "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n"
        f" WHERE i < {rows_asked}) SELECT i, printf('%.1000c', 'a') FROM n"
    )

    size = sum(len(str(row)) for row in result["rows"])
    assert size <= imladris_store.MAX_CHARS
    assert len(result["rows"]) < rows_asked
    assert "characters" in result["cut"]


def test_a_long_query_stops_at_the_time_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(imladris_store, "QUERY_SECONDS", 0.2)
    store = Store(tmp_path / "db.sqlite")
    started = time.monotonic()

    with pytest.raises(QueryError, match="longer than"):
        store.query(
            "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n) SELECT count(*) FROM n"
        )
    assert time.monotonic() - started < 10 * imladris_store.QUERY_SECONDS


def test_sql_description_carries_the_schema() -> None:
    assert imladris_store.SCHEMA in imladris_server.SQL_DESCRIPTION
    assert "CREATE TRIGGER" not in imladris_server.SQL_DESCRIPTION


def test_read_connection_cannot_write_even_without_the_authorizer(tmp_path: Path) -> None:
    store = Store(tmp_path / "db.sqlite")
    store.append([Item.model_validate(_item())])
    reader = sqlite3.connect(f"{(tmp_path / 'db.sqlite').as_uri()}?mode=ro", uri=True)

    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        reader.execute("DELETE FROM items")
