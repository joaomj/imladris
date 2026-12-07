"""The archive reaches Imladris through `x-digest imladris-push`, against a running Imladris."""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

import pytest
from test_fulltext import URL as PAPER_URL
from test_fulltext import _scenario
from test_saved import _entry, _failure_outcome, _page_outcome, _pdf_outcome, _ScriptFetcher

from x_digest import cli, credentials, imladris_push, saved_pipeline
from x_digest.brave import write_export
from x_digest.bronze import BronzeWriter, BronzeWriteRequest
from x_digest.config import Settings
from x_digest.db import Database, utc_now
from x_digest.silver import SilverNormalizer

PAGE_URL = "https://example.com/a"
PDF_URL = "https://example.com/b.pdf"
FAILED_URL = "https://example.com/c"
LARGE_POSTS = 8
BRAVE_CREATION_US = 1_779_729_883_639_000  # 2026-05-25T17:24:43.639Z


def _seed_posts(vault: Path) -> None:
    """Write two pages of bookmarks the way the collector does: Bronze first, then Silver."""
    database = Database(vault / "silver.sqlite")
    database.initialize()
    run_id = str(uuid.uuid4())
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO runs(run_id, started_at, status) VALUES (?, ?, 'running')",
            (run_id, utc_now()),
        )
    writer = BronzeWriter(vault, database)
    normalizer = SilverNormalizer(database)
    normalizer.apply_folders(run_id, {"data": [{"id": "f1", "name": "Local LLMs"}]})
    folder_page = {
        "data": [
            {
                "id": "100",
                "author_id": "200",
                "conversation_id": "100",
                "created_at": "2026-07-22T12:00:00.000Z",
                "text": "A long post, cut…",
                "note_tweet": {"text": "A long post, in full: quantized models run locally."},
                "attachments": {"media_keys": ["3_1"]},
            },
            {"id": "102"},
        ],
        "includes": {
            "users": [{"id": "200", "username": "reader"}, {"id": "201", "username": "other"}],
            "media": [{"media_key": "3_1", "type": "photo"}, {"media_key": "3_9", "type": "photo"}],
        },
    }
    record = writer.write_json(
        BronzeWriteRequest(
            run_id, "folder-post-contents", folder_page, "/2/tweets", None, ["100", "102"], 1
        )
    )
    normalizer.apply_posts(run_id, record.object_id, folder_page, folder_id="f1")
    article_page = {
        "data": [
            {
                "id": "101",
                "author_id": "200",
                "created_at": "2026-07-22T13:00:00.000Z",
                "text": "Article preview",
                "article": {"title": "Why caches fail", "plain_text": "The article body."},
            }
        ],
        "includes": {"users": [{"id": "200", "username": "reader"}]},
    }
    record = writer.write_json(
        BronzeWriteRequest(
            run_id, "bookmarks-page", article_page, "/2/users/{id}/bookmarks", None, ["101"], 2
        )
    )
    normalizer.apply_posts(run_id, record.object_id, article_page)


def _seed_saved(vault: Path) -> None:
    """Save a page, a PDF, a page that failed, and a paper whose full text was fetched."""
    fulltext, _ = _scenario(vault, "fetched")
    fulltext.sync()
    settings = Settings(_env_file=None, vault_path=vault, saved_fulltext_enabled=False)
    entries = [_entry(PAGE_URL, "A page"), _entry(PDF_URL, "A PDF"), _entry(FAILED_URL, "Gone")]
    entries[0]["creationTime"] = BRAVE_CREATION_US / 1000
    page_text = "Notes on running models at home."
    write_export(settings.brave_export_path, [*entries, *_paper_entries(vault)])
    pipeline = saved_pipeline.SavedPipeline(settings)
    pipeline.fetcher = _ScriptFetcher(  # type: ignore[assignment]
        {
            PAGE_URL: [_page_outcome(PAGE_URL, page_text)],
            PDF_URL: [_pdf_outcome(PDF_URL)],
            FAILED_URL: [_failure_outcome(FAILED_URL)],
        }
    )
    pipeline.sync()


def _paper_entries(vault: Path) -> list[dict[str, Any]]:
    """The reading list keeps the paper that the full-text scenario saved."""
    settings = Settings(_env_file=None, vault_path=vault)
    return [
        e
        for e in json.loads(settings.brave_export_path.read_text())["entries"]
        if e["url"] == PAPER_URL
    ]


@pytest.fixture
def vault(tmp_path: Path, served: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "vault"
    path.mkdir()
    _seed_posts(path)
    _seed_saved(path)
    tokens = {"imladris-x-collector": "writer", "imladris-brave-collector": "writer"}
    monkeypatch.setattr(
        credentials,
        "read_field",
        lambda _vault, item, _field: served["tokens"][tokens[item]],
    )
    monkeypatch.setenv("XDIGEST_VAULT_PATH", str(path))
    monkeypatch.setenv("XDIGEST_SECRETS_VAULT", "test")
    monkeypatch.setenv("XDIGEST_IMLADRIS_URL", served["url"])
    return path


def _push(capsys: pytest.CaptureFixture[str]) -> tuple[int, Any]:
    code = cli.main(["imladris-push"])
    captured = capsys.readouterr()
    return code, json.loads(captured.out) if code == 0 else captured.err


def _rows(served: dict[str, Any], sql: str) -> list[list[Any]]:
    return served["store"].query(sql)["rows"]


def test_first_push_migrates_and_second_push_adds_nothing(
    vault: Path, served: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    code, first = _push(capsys)
    assert code == 0, first
    again_code, again = _push(capsys)

    assert first["x"] == {
        "sent": 2,
        "added": 2,
        "skipped": 0,
        "left_out": ["x 102: X returned only the post ID"],
    }
    assert first["saved"]["sent"] == first["saved"]["added"]
    assert again_code == 0
    assert again["x"]["added"] == again["saved"]["added"] == 0
    assert again["saved"]["skipped"] == first["saved"]["sent"]
    with Database(vault / "silver.sqlite").connect() as connection:
        silver = {
            "x": connection.execute(
                "SELECT count(*) FROM posts WHERE content_state != 'post_id_only'"
            ).fetchone()[0],
            "web": connection.execute("SELECT count(*) FROM saved_items").fetchone()[0],
            "paper": connection.execute(
                "SELECT count(*) FROM saved_fulltext WHERE state = 'fetched'"
            ).fetchone()[0],
        }
    stored = dict(_rows(served, "SELECT source, count(*) FROM latest GROUP BY source"))
    assert stored == silver


@pytest.mark.usefixtures("vault")
def test_posts_keep_full_text_folders_and_their_x_objects(
    served: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    _push(capsys)

    rows = _rows(
        served,
        "SELECT source_id, at, thread, labels, title, text, raw FROM latest"
        " WHERE source = 'x' ORDER BY source_id",
    )
    post, article = rows
    assert post[:5] == ["100", "2026-07-22T12:00:00.000Z", "100", '["Local LLMs"]', None]
    assert post[5] == "A long post, in full: quantized models run locally."
    raw = json.loads(post[6])
    assert raw["post"]["id"] == "100"
    assert raw["includes"] == {
        "users": [{"id": "200", "username": "reader"}],
        "media": [{"media_key": "3_1", "type": "photo"}],
    }
    assert article[3:6] == ["[]", "Why caches fail", "Article preview\n\nThe article body."]


@pytest.mark.usefixtures("vault")
def test_saved_pages_carry_the_time_they_were_saved_and_papers_their_full_text(
    served: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    _push(capsys)

    pages = {
        row[0]: row[1:]
        for row in _rows(
            served, "SELECT source_id, at, seen_at, text FROM latest WHERE source = 'web'"
        )
    }
    assert pages[PAGE_URL] == [
        "2026-05-25T17:24:43.639Z",
        "2026-05-25T17:24:43.639Z",
        "Notes on running models at home.",
    ]
    assert pages[PDF_URL][2] == "A PDF"
    assert pages[FAILED_URL][2] == "Gone"
    [paper] = _rows(served, "SELECT source_id, text FROM latest WHERE source = 'paper'")
    assert paper[0] == PAPER_URL
    assert "The full article body." in paper[1]


@pytest.mark.usefixtures("vault")
def test_a_search_finds_migrated_items(
    served: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    _push(capsys)

    found = _rows(
        served,
        "SELECT l.source, l.source_id FROM items_fts JOIN latest AS l ON l.id = items_fts.rowid"
        " WHERE items_fts MATCH 'quantized OR \"running models\"' ORDER BY l.source",
    )
    assert found == [["web", PAGE_URL], ["x", "100"]]


@pytest.mark.usefixtures("vault")
def test_a_refused_token_or_an_unreachable_server_fails_the_push(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(credentials, "read_field", lambda *_: "not-a-token")
    code, error = _push(capsys)
    assert code != 0
    assert "Imladris refused the token (HTTP 401)" in error

    monkeypatch.setenv("XDIGEST_IMLADRIS_URL", "http://127.0.0.1:9/mcp")
    code, error = _push(capsys)
    assert code != 0
    assert "could not reach Imladris" in error


@pytest.mark.usefixtures("vault")
def test_large_items_are_sent_in_batches_under_the_request_limit(
    served: dict[str, Any], capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    collect = imladris_push.collect_posts

    def large_posts(database: Database, vault_path: Path) -> imladris_push.Collected:
        collected = collect(database, vault_path)
        big = collected.items[0]
        collected.items = [
            big | {"source_id": str(n), "raw": {"padding": "x" * 900_000}}
            for n in range(LARGE_POSTS)
        ]
        return collected

    monkeypatch.setattr(imladris_push, "collect_posts", large_posts)
    code, report = _push(capsys)

    assert code == 0, report
    assert report["x"]["added"] == LARGE_POSTS
    assert _rows(served, "SELECT count(*) FROM latest WHERE source = 'x'") == [[LARGE_POSTS]]
