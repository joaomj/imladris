"""Send the archive to Imladris through its `append` tool.

Every push sends the whole archive. Imladris skips items it already holds, so the
first push migrates the archive and each later push adds what changed.
"""

from __future__ import annotations

import gzip
import json
import xml.etree.ElementTree as ET
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import anyio
import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from . import credentials
from .config import Settings
from .db import Database
from .paths import resolve_stored_path

# Bronze kinds whose `data` holds full post objects.
POST_KINDS = (
    "bookmarks-page",
    "folder-post-contents",
    "bookmark-probe-page",
    "bookmark-probe-post",
)
BATCH_ITEMS = 50
# Imladris refuses request bodies over 4 MB; one post with its raw object can pass 700 KB.
BATCH_BYTES = 2_000_000
TOKEN_FIELD = "token"


class ImladrisError(RuntimeError):
    """Imladris refused a batch or could not be reached."""


@dataclass
class Collected:
    """Items built from the archive, and the archive rows that could not become items."""

    items: list[dict[str, Any]] = field(default_factory=list)
    left_out: list[str] = field(default_factory=list)


def collect_posts(database: Database, vault_path: Path) -> Collected:
    """Build one item per bookmarked post, with X's post object from the newest Bronze page."""
    collected = Collected()
    with database.connect() as connection:
        posts = connection.execute(
            "SELECT post_id, created_at, url, text, note_text, article_body, article_json,"
            " content_state, first_seen_at FROM posts ORDER BY first_seen_at, post_id"
        ).fetchall()
        labels = _current_folders(connection)
        raw = _raw_posts(connection, vault_path, {row["post_id"] for row in posts})
    for post in posts:
        post_id = post["post_id"]
        if post["content_state"] == "post_id_only" or not post["created_at"]:
            collected.left_out.append(f"x {post_id}: X returned only the post ID")
            continue
        article = json.loads(post["article_json"]) if post["article_json"] else {}
        body = post["note_text"] or post["text"]
        text = "\n\n".join(part for part in (body, post["article_body"]) if part)
        post_raw = raw.get(post_id)
        collected.items.append(
            {
                "source": "x",
                "source_id": post_id,
                "author": "other",
                "at": post["created_at"],
                "seen_at": post["first_seen_at"],
                "thread": (post_raw or {}).get("post", {}).get("conversation_id"),
                "labels": labels.get(post_id, []),
                "title": article.get("title"),
                "url": post["url"],
                "text": text,
                "raw": post_raw,
            }
        )
    return collected


def _current_folders(connection: Any) -> dict[str, list[str]]:
    """Return each post's folders as seen in the latest run that saw it in any folder."""
    rows = connection.execute(
        """SELECT m.post_id, f.name FROM bookmark_memberships AS m
           JOIN folders AS f ON f.folder_id = m.folder_id
           WHERE m.run_id = (SELECT run_id FROM bookmark_memberships
                             WHERE post_id = m.post_id ORDER BY observed_at DESC LIMIT 1)"""
    ).fetchall()
    folders: dict[str, list[str]] = {}
    for row in rows:
        folders.setdefault(row["post_id"], []).append(row["name"])
    return {post_id: sorted(names) for post_id, names in folders.items()}


def _raw_posts(connection: Any, vault_path: Path, post_ids: set[str]) -> dict[str, dict[str, Any]]:
    """Return X's object for each post, from the newest Bronze response that holds it in full.

    The result keeps the API's shape: the post, and the users, media, and quoted or
    replied-to posts it refers to from the response's `includes`.
    """
    objects = connection.execute(
        f"SELECT path FROM bronze_objects WHERE kind IN ({','.join('?' * len(POST_KINDS))})"
        " ORDER BY created_at",
        POST_KINDS,
    ).fetchall()
    found: dict[str, dict[str, Any]] = {}
    for row in objects:
        path = resolve_stored_path(vault_path, row["path"])
        payload = json.loads(gzip.decompress(path.read_bytes()))
        entries = payload.get("data") or []
        entries = [entries] if isinstance(entries, dict) else entries
        includes = payload.get("includes") or {}
        for entry in entries:
            if isinstance(entry, dict) and entry.get("id") in post_ids and set(entry) != {"id"}:
                found[entry["id"]] = {"post": entry, "includes": _includes_for(entry, includes)}
    return found


def _includes_for(post: dict[str, Any], includes: dict[str, Any]) -> dict[str, Any]:
    media_keys = set((post.get("attachments") or {}).get("media_keys") or [])
    referenced = {ref.get("id") for ref in post.get("referenced_tweets") or []}
    picked = {
        "users": [u for u in includes.get("users") or [] if u.get("id") == post.get("author_id")],
        "media": [m for m in includes.get("media") or [] if m.get("media_key") in media_keys],
        "tweets": [t for t in includes.get("tweets") or [] if t.get("id") in referenced],
    }
    return {name: values for name, values in picked.items() if values}


def collect_saved(database: Database, vault_path: Path) -> Collected:
    """Build one item per saved page, and one per paper whose full text was fetched."""
    collected = Collected()
    with database.connect() as connection:
        pages = connection.execute(
            "SELECT url, entry_id, title, brave_creation_us, brave_update_us, brave_status,"
            " profile, source, fetch_state, fetch_error, content_type, final_url, truncated,"
            " content_text, first_seen_at, fetched_at FROM saved_items ORDER BY url"
        ).fetchall()
        papers = connection.execute(
            "SELECT f.url, f.provider, f.source_url, f.final_url, f.content_type, f.license,"
            " f.version, f.identifiers_json, f.archive_path, f.checked_at, s.title,"
            " s.brave_creation_us, s.first_seen_at"
            " FROM saved_fulltext AS f JOIN saved_items AS s ON s.url = f.url"
            " WHERE f.state = 'fetched' ORDER BY f.url"
        ).fetchall()
    for page in pages:
        saved_at = _saved_at(page["brave_creation_us"], page["first_seen_at"])
        raw = {key: page[key] for key in page.keys() if key != "content_text"}  # noqa: SIM118
        collected.items.append(
            {
                "source": "web",
                "source_id": page["url"],
                "author": "other",
                # A saved page rarely says when it was published; the save time stands in.
                "at": saved_at,
                "seen_at": saved_at,
                "title": page["title"],
                "url": page["url"],
                # A page whose text was not fetched keeps its title, so a search can find it.
                "text": page["content_text"] or page["title"] or page["url"],
                "raw": raw,
            }
        )
    for paper in papers:
        text = _paper_text(resolve_stored_path(vault_path, paper["archive_path"]))
        if not text:
            collected.left_out.append(f"paper {paper['url']}: no text in {paper['content_type']}")
            continue
        saved_at = _saved_at(paper["brave_creation_us"], paper["first_seen_at"])
        raw = {key: paper[key] for key in paper.keys() if key not in ("title", "archive_path")}  # noqa: SIM118
        raw["identifiers"] = json.loads(raw.pop("identifiers_json"))
        collected.items.append(
            {
                "source": "paper",
                "source_id": paper["url"],
                "author": "other",
                "at": saved_at,
                "seen_at": saved_at,
                "title": paper["title"],
                "url": paper["url"],
                "text": text,
                "raw": raw,
            }
        )
    return collected


def _saved_at(brave_creation_us: int | None, first_seen_at: str) -> str:
    """Return when the owner saved a page: Brave's time if known, else when the archive saw it."""
    if brave_creation_us:
        return datetime.fromtimestamp(brave_creation_us / 1_000_000, UTC).isoformat()
    return first_seen_at


def _paper_text(path: Path) -> str:
    """Return the readable text of a fetched full text. Only JATS XML is fetched today."""
    if path.suffix != ".xml":
        raise ValueError(f"no text extraction for full text {path.name}")
    root = ET.fromstring(path.read_bytes())
    parts = []
    for section in (".//article-meta/title-group", ".//article-meta/abstract", ".//body"):
        parts.extend(" ".join(" ".join(e.itertext()).split()) for e in root.iterfind(section))
    return "\n\n".join(part for part in parts if part)


def read_token(settings: Settings, item: str) -> str:
    """Return a client token for Imladris from Proton Pass."""
    if not settings.secrets_vault:
        raise ValueError("XDIGEST_SECRETS_VAULT must name the Proton Pass vault with the tokens")
    return credentials.read_field(settings.secrets_vault, item, TOKEN_FIELD)


def append(url: str, token: str, items: list[dict[str, Any]]) -> tuple[int, int]:
    """Send items to Imladris in batches and return how many it added and skipped."""

    async def refused(response: httpx2.Response) -> None:
        # The MCP client reports a refused token only as a generic error, so it is caught here.
        if response.status_code in (401, 403):
            raise ImladrisError(f"Imladris refused the token (HTTP {response.status_code})")

    async def run() -> tuple[int, int]:
        added = skipped = 0
        async with (
            httpx2.AsyncClient(
                headers={"Authorization": f"Bearer {token}"},
                event_hooks={"response": [refused]},
            ) as http,
            Client(streamable_http_client(url, http_client=http)) as client,
        ):
            for batch in _batches(items):
                result = await client.call_tool("append", {"items": batch})
                if result.is_error:
                    message = " ".join(getattr(block, "text", "") for block in result.content)
                    raise ImladrisError(f"Imladris refused a batch: {message}")
                added += result.structured_content["added"]
                skipped += result.structured_content["skipped"]
        return added, skipped

    try:
        return anyio.run(run)
    except* ImladrisError as group:
        raise group.exceptions[0] from None
    except* httpx2.HTTPError as group:
        raise ImladrisError(f"could not reach Imladris at {url}: {group.exceptions[0]}") from None


def _batches(items: list[dict[str, Any]]) -> Iterable[list[dict[str, Any]]]:
    """Yield batches of at most BATCH_ITEMS items and, unless one item is larger, BATCH_BYTES."""
    batch: list[dict[str, Any]] = []
    size = 0
    for item in items:
        item_size = len(json.dumps(item, ensure_ascii=False).encode())
        if batch and (len(batch) == BATCH_ITEMS or size + item_size > BATCH_BYTES):
            yield batch
            batch, size = [], 0
        batch.append(item)
        size += item_size
    if batch:
        yield batch
