"""A client for Imladris's tools, for collectors that run as programs."""

from __future__ import annotations

import json
from collections.abc import Iterable
from typing import Any

import anyio
import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

BATCH_ITEMS = 50
# Imladris refuses request bodies over 4 MB; one post with its raw object can pass 700 KB.
BATCH_BYTES = 2_000_000


class ImladrisError(RuntimeError):
    """Imladris refused a request or could not be reached."""


class Imladris:
    def __init__(self, url: str, token: str) -> None:
        self.url = url
        self.token = token

    def append(self, items: list[dict[str, Any]]) -> tuple[int, int]:
        """Send items in batches and return how many Imladris added and skipped."""
        added = skipped = 0
        for result in self._call("append", [{"items": batch} for batch in _batches(items)]):
            added += result["added"]
            skipped += result["skipped"]
        return added, skipped

    def list_items(self, **filters: Any) -> list[dict[str, Any]]:
        """Return every item matching the `list_items` filters, paging past the per-call limit.

        Filters are the tool's arguments (`author`, `source`, `label`, `after_seen`,
        `before_seen`, `text_pending`); `limit` is the page size, at most 50.
        """
        limit = filters.pop("limit", 50)
        cursor = filters.pop("cursor", None)
        items: list[dict[str, Any]] = []
        while True:
            [page] = self._call("list_items", [{**filters, "limit": limit, "cursor": cursor}])
            items.extend(page["items"])
            cursor = page["next_cursor"]
            if not cursor:
                if page["truncated"]:
                    raise ImladrisError(
                        "Imladris truncated list_items with no cursor to continue from; "
                        "an item exceeds the character limit and cannot be paged past"
                    )
                return items

    def _call(self, tool: str, calls: list[dict[str, Any]]) -> list[dict[str, Any]]:
        async def refused(response: httpx2.Response) -> None:
            # The MCP client reports a refused token only as a generic error, so it is caught here.
            if response.status_code in (401, 403):
                raise ImladrisError(f"Imladris refused the token (HTTP {response.status_code})")

        async def run() -> list[dict[str, Any]]:
            results = []
            async with (
                httpx2.AsyncClient(
                    headers={"Authorization": f"Bearer {self.token}"},
                    event_hooks={"response": [refused]},
                ) as http,
                Client(streamable_http_client(self.url, http_client=http)) as client,
            ):
                for arguments in calls:
                    result = await client.call_tool(tool, arguments)
                    if result.is_error:
                        message = " ".join(getattr(block, "text", "") for block in result.content)
                        raise ImladrisError(f"Imladris refused {tool}: {message}")
                    results.append(result.structured_content)
            return results

        try:
            return anyio.run(run)
        except* ImladrisError as group:
            raise _first(group) from None
        except* httpx2.HTTPError as group:
            raise ImladrisError(
                f"could not reach Imladris at {self.url}: {_first(group)}"
            ) from None


def _first(group: BaseExceptionGroup) -> BaseException:
    """Return the first error in a group, looking inside the groups that task groups nest."""
    error: BaseException = group
    while isinstance(error, BaseExceptionGroup):
        error = error.exceptions[0]
    return error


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
