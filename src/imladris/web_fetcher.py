"""Fetch the text of saved web pages into Imladris.

`imladris-web fetch` asks Imladris for saved pages whose text is still only their title or URL,
gets their text from Exa, and appends it as a new version of each page. X and Reddit links are
not fetched. A page Exa cannot read keeps its title and is tried again on the next run.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.parse
from pathlib import Path
from typing import Any

import requests

from .client import Imladris, ImladrisError

EXA = "https://api.exa.ai/contents"
BATCH = 25
# Exa does not read these sites well, and their posts reach Imladris by other routes.
NOT_FETCHED = ("x.com", "twitter.com", "reddit.com")
# Pages saved with only a title or a URL as their text: what the Brave extension sends.
PENDING = """\
SELECT source_id, title, url, at, seen_at, labels FROM latest
WHERE source = 'web' AND text IN (title, url) ORDER BY id"""


class FetchError(RuntimeError):
    """Exa refused a request, or a setting is missing."""


def fetch(exa: requests.Session, imladris: Imladris, limit: int | None = None) -> dict[str, Any]:
    """Append the text of pending pages to Imladris and return what the run did."""
    pages = [
        dict(zip(["source_id", "title", "url", "at", "seen_at", "labels"], row, strict=True))
        for row in imladris.sql(PENDING)
    ]
    fetchable = [p for p in pages if not _not_fetched(p["url"] or p["source_id"])]
    wanted = fetchable[:limit]
    items, failed, cost = [], {}, 0.0
    for start in range(0, len(wanted), BATCH):
        batch = {p["url"] or p["source_id"]: p for p in wanted[start : start + BATCH]}
        response = exa.post(EXA, json={"urls": list(batch), "text": True}, timeout=120)
        if not response.ok:
            raise FetchError(f"Exa answered {response.status_code}: {response.text[:300]}")
        answer = response.json()
        cost += (answer.get("costDollars") or {}).get("total", 0)
        # A result's ID is usually the requested URL; for a paper it can be Exa's own record,
        # and then `url` holds the requested URL.
        texts = {
            key: r
            for r in answer.get("results") or []
            if (r.get("text") or "").strip()
            for key in [r["id"] if r["id"] in batch else r.get("url")]
            if key in batch
        }
        for status in answer.get("statuses") or []:
            if status["id"] not in texts:
                failed[status["id"]] = (status.get("error") or {}).get("tag", "no text")
        for url, result in texts.items():
            page = batch[url]
            items.append(
                {
                    "source": "web",
                    "source_id": page["source_id"],
                    "author": "other",
                    # The save time stood in for the publication date; Exa often knows the real one.
                    "at": result.get("publishedDate") or page["at"],
                    "seen_at": page["seen_at"],
                    "labels": json.loads(page["labels"]),
                    "title": page["title"] or result.get("title"),
                    "url": page["url"],
                    "text": result["text"],
                    "raw": {"exa": {k: v for k, v in result.items() if k != "text"}},
                }
            )
    added, skipped = imladris.append(items) if items else (0, 0)
    return {
        "pending": len(pages),
        "not_fetched": len(pages) - len(fetchable),
        "added": added,
        "skipped": skipped,
        "failed": failed,
        "exa_dollars": round(cost, 4),
    }


def _not_fetched(url: str) -> bool:
    host = (urllib.parse.urlsplit(url).hostname or "").removeprefix("www.").removeprefix("old.")
    return any(host == site or host.endswith("." + site) for site in NOT_FETCHED)


def _secret(directory: Path, name: str) -> str:
    path = directory / name
    if not path.exists():
        raise FetchError(f"missing credential {path}; see deploy/imladris-web.service")
    return path.read_text(encoding="utf-8").strip()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="imladris-web", description=__doc__.splitlines()[0])
    parser.add_argument("--imladris", default=os.environ.get("IMLADRIS_URL"), help="Imladris URL")
    parser.add_argument(
        "--credentials",
        type=Path,
        default=os.environ.get("CREDENTIALS_DIRECTORY"),
        help="holds the files exa-key and imladris-token",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("fetch", help="append the text of pending pages to Imladris")
    run.add_argument("--limit", type=int, help="fetch at most this many pages")
    args = parser.parse_args(argv)

    try:
        if not args.imladris:
            raise FetchError("pass --imladris or set IMLADRIS_URL")
        if args.credentials is None:
            raise FetchError("pass --credentials or run under systemd with its credentials")
        imladris = Imladris(args.imladris, _secret(args.credentials, "imladris-token"))
        exa = requests.Session()
        exa.headers["x-api-key"] = _secret(args.credentials, "exa-key")
        result = fetch(exa, imladris, args.limit)
    except (FetchError, ImladrisError, requests.RequestException) as error:
        print(f"imladris-web: {error}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
