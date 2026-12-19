"""Collect the owner's X bookmarks into Imladris.

`imladris-x collect` reads the newest bookmarks until it reaches a post Imladris already holds,
and appends the new ones. Posts in the excluded bookmark folder, and posts by their authors, never
reach Imladris: the folder is read first on every run, and what it holds joins a block list kept
next to the X token. X lists only the 20 posts most recently saved to a folder, so a run must come
before 20 more are saved.
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import sys
import time
import urllib.parse
from collections import Counter
from pathlib import Path
from typing import Any

import requests
from xdk import Client

from .client import Imladris, ImladrisError

API = "https://api.x.com"
REDIRECT_URI = "http://localhost:8080/callback"
SCOPE = "bookmark.read tweet.read users.read offline.access"
POST_PARAMS = {
    "tweet.fields": "article,attachments,author_id,conversation_id,created_at,entities,lang,"
    "note_tweet,public_metrics,referenced_tweets,text",
    "expansions": "article.cover_media,article.media_entities,attachments.media_keys,author_id,"
    "referenced_tweets.id",
    "media.fields": "alt_text,duration_ms,height,media_key,type,url,variants,width",
    "user.fields": "created_at,description,id,name,public_metrics,url,username",
}
ATTEMPTS = 4
HTTP_OK = 200
HTTP_TOO_MANY_REQUESTS = 429
HTTP_SERVER_ERROR = 500
TIMEOUT_SECONDS = 30
# X bills per post returned, not per request, so pages stay small: a probe of the
# newest bookmark stops a run with nothing new at one billed post, and later
# pages overshoot the first stored post by at most PAGE_RESULTS posts. A full
# run returns every post either way, so it keeps the largest page.
PROBE_RESULTS = 1
PAGE_RESULTS = 10
FULL_PAGE_RESULTS = 100


class XError(RuntimeError):
    """X refused a request, or the collector's local state is missing or wrong."""


def _write_private(path: Path, payload: Any) -> None:
    """Replace a file atomically, readable only by the owner."""
    temporary = path.with_name(path.name + ".tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        json.dump(payload, handle)
    os.replace(temporary, path)


def _client(client_id: str, client_secret: str, token: dict[str, Any] | None = None) -> Client:
    # A refresh returns the scopes granted at login, and OAuthLib rejects a reply whose scopes
    # differ from the client's after X has spent the refresh token, so expect the granted ones.
    scope = (token or {}).get("scope") or SCOPE
    return Client(
        client_id=client_id,
        client_secret=client_secret,
        redirect_uri=REDIRECT_URI,
        token=token,
        scope=scope.split() if isinstance(scope, str) else scope,
    )


class X:
    """Read-only calls to the X API as the owner, refreshing the saved token when it expires."""

    def __init__(self, state: Path, client_id: str, client_secret: str) -> None:
        token_path = state / "oauth2.json"
        if not token_path.exists():
            raise XError(f"no X token in {token_path}; run imladris-x auth")
        token = json.loads(token_path.read_text(encoding="utf-8"))
        client = _client(client_id, client_secret, token)
        if client.is_token_expired():
            try:
                token = client.refresh_token()
            except Exception as error:
                raise XError(
                    f"X refused to refresh the token ({error}); run imladris-x auth"
                ) from error
            _write_private(token_path, token)
        self.session = requests.Session()
        self.session.headers["Authorization"] = f"Bearer {token['access_token']}"
        self.requests = 0

    def get(self, path: str, **params: Any) -> dict[str, Any]:
        """GET one API path, retrying rate limits and server errors a bounded number of times."""
        params = {key: value for key, value in params.items() if value is not None}
        for attempt in range(ATTEMPTS):
            self.requests += 1
            response = self.session.get(API + path, params=params, timeout=TIMEOUT_SECONDS)
            if response.status_code == HTTP_OK:
                return response.json()
            retry = (
                response.status_code == HTTP_TOO_MANY_REQUESTS
                or response.status_code >= HTTP_SERVER_ERROR
            )
            if not retry or attempt == ATTEMPTS - 1:
                raise XError(f"X answered {response.status_code} to {path}: {response.text[:300]}")
            reset = response.headers.get("x-rate-limit-reset")
            wait = int(reset) - time.time() if reset and reset.isdigit() else 2**attempt
            time.sleep(min(max(wait, 1), 900))
        raise AssertionError("unreachable")


class Blocklist:
    """Post IDs and author IDs that never reach Imladris."""

    def __init__(self, path: Path) -> None:
        self.path = path
        data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        self.posts: set[str] = set(data.get("posts", []))
        self.authors: set[str] = set(data.get("authors", []))

    def save(self) -> None:
        _write_private(self.path, {"posts": sorted(self.posts), "authors": sorted(self.authors)})


def _ids(payload: dict[str, Any]) -> list[str]:
    return [entry["id"] for entry in payload.get("data") or []]


def _includes_for(post: dict[str, Any], includes: dict[str, Any]) -> dict[str, Any]:
    """Keep the users, media, and referenced posts from a response that this post refers to."""
    media_keys = set((post.get("attachments") or {}).get("media_keys") or [])
    referenced = {ref.get("id") for ref in post.get("referenced_tweets") or []}
    picked = {
        "users": [u for u in includes.get("users") or [] if u.get("id") == post.get("author_id")],
        "media": [m for m in includes.get("media") or [] if m.get("media_key") in media_keys],
        "tweets": [t for t in includes.get("tweets") or [] if t.get("id") in referenced],
    }
    return {name: values for name, values in picked.items() if values}


def _item(post: dict[str, Any], includes: dict[str, Any], labels: list[str]) -> dict[str, Any]:
    users = includes.get("users") or []
    username = users[0]["username"] if users else None
    url = f"https://x.com/{username or 'i'}/status/{post['id']}"
    article = post.get("article") or {}
    body = (post.get("note_tweet") or {}).get("text") or post.get("text")
    text = "\n\n".join(part for part in (body, article.get("plain_text")) if part)
    return {
        "source": "x",
        "source_id": post["id"],
        "author": "other",
        "at": post["created_at"],
        "thread": post.get("conversation_id"),
        "labels": labels,
        "title": article.get("title"),
        "url": url,
        "text": text or url,
        "raw": {"post": post, "includes": includes},
    }


def collect(
    x: X, imladris: Imladris, blocklist: Blocklist, excluded_folder: str | None, full: bool = False
) -> dict[str, Any]:
    """Append new bookmarks to Imladris and return what the run did.

    `full` reads every bookmark X lists instead of stopping at the first page with a stored post.
    """
    me = x.get("/2/users/me")["data"]["id"]
    folders = {
        f["id"]: f["name"] for f in x.get(f"/2/users/{me}/bookmarks/folders").get("data") or []
    }
    excluded = [
        fid
        for fid, name in folders.items()
        if excluded_folder and name.casefold() == excluded_folder.casefold()
    ]
    if excluded_folder and not excluded:
        raise XError(f"there is no bookmark folder named {excluded_folder!r}")

    for folder_id in excluded:
        new = [
            i
            for i in _ids(x.get(f"/2/users/{me}/bookmarks/folders/{folder_id}"))
            if i not in blocklist.posts
        ]
        if new:
            # Authors come from the posts; a deleted post has none and stays blocked by its ID.
            posts = x.get("/2/tweets", ids=",".join(new), **{"tweet.fields": "author_id"})
            blocklist.authors.update(
                p["author_id"] for p in posts.get("data") or [] if p.get("author_id")
            )
            blocklist.posts.update(new)
            blocklist.save()

    known = {row["source_id"] for row in imladris.list_items(source="x")}
    found: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
    blocked_authors: Counter[str] = Counter()
    cursor = None
    max_results = FULL_PAGE_RESULTS if full else PROBE_RESULTS
    while True:
        page = x.get(
            f"/2/users/{me}/bookmarks",
            max_results=max_results,
            pagination_token=cursor,
            **POST_PARAMS,
        )
        max_results = FULL_PAGE_RESULTS if full else PAGE_RESULTS
        reached_known = False
        for post in page.get("data") or []:
            reached_known = reached_known or post["id"] in known
            if post["id"] in blocklist.posts or post["id"] in known or post["id"] in found:
                continue
            includes = _includes_for(post, page.get("includes") or {})
            if post.get("author_id") in blocklist.authors:
                blocked_authors[
                    (includes.get("users") or [{}])[0].get("username", post["author_id"])
                ] += 1
                continue
            found[post["id"]] = (post, includes)
        cursor = (page.get("meta") or {}).get("next_token")
        # Bookmarks come newest first, so a stored post means earlier runs read everything older.
        if not cursor or (reached_known and not full):
            break

    labels: dict[str, list[str]] = {}
    if found:
        for folder_id, name in folders.items():
            if folder_id not in excluded:
                for post_id in _ids(x.get(f"/2/users/{me}/bookmarks/folders/{folder_id}")):
                    labels.setdefault(post_id, []).append(name)
    items = [
        _item(post, includes, sorted(labels.get(post_id, [])))
        for post_id, (post, includes) in found.items()
    ]
    added, skipped = imladris.append(items) if items else (0, 0)
    return {
        "added": added,
        "skipped": skipped,
        "blocked_by_author": dict(blocked_authors),
        "x_requests": x.requests,
    }


def _authorize(state: Path, client_id: str, client_secret: str, callback: str | None) -> None:
    pkce_path = state / "pkce.json"
    if callback is None:
        client = _client(client_id, client_secret)
        state_value = secrets.token_urlsafe(32)
        url = client.get_authorization_url(state=state_value)
        _write_private(
            pkce_path, {"verifier": client.oauth2_auth.code_verifier, "state": state_value}
        )
        print(
            "Open this URL and approve. Then run imladris-x auth --callback with the address"
            " the browser lands on:"
        )
        print(url)
        return
    query = urllib.parse.parse_qs(urllib.parse.urlparse(callback).query)
    exchange = json.loads(pkce_path.read_text(encoding="utf-8")) if pkce_path.exists() else {}
    if not exchange or query.get("state", [None])[0] != exchange["state"] or "code" not in query:
        raise XError("the callback address does not match the last authorization URL; start again")
    token = _client(client_id, client_secret).exchange_code(query["code"][0], exchange["verifier"])
    _write_private(state / "oauth2.json", token)
    pkce_path.unlink()
    print(f"X token saved in {state / 'oauth2.json'}")


def _secret(directory: Path, name: str) -> str:
    path = directory / name
    if not path.exists():
        raise XError(f"missing credential {path}; see deploy/x-setup")
    return path.read_text(encoding="utf-8").strip()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="imladris-x", description=__doc__.splitlines()[0])
    parser.add_argument(
        "--state",
        type=Path,
        default=Path.home() / ".local/state/imladris-x",
        help="holds the X token and the block list",
    )
    parser.add_argument(
        "--credentials",
        type=Path,
        default=os.environ.get("CREDENTIALS_DIRECTORY"),
        help="holds the files x-client-secret and imladris-token",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    auth = commands.add_parser("auth", help="log in to X once and save the token")
    auth.add_argument("--callback", help="the address the browser landed on after approval")
    run = commands.add_parser("collect", help="append new bookmarks to Imladris")
    run.add_argument("--full", action="store_true", help="read every bookmark, not only the newest")
    args = parser.parse_args(argv)

    client_id = os.environ.get("X_CLIENT_ID")
    try:
        if not client_id:
            raise XError("set X_CLIENT_ID")
        if args.credentials is None:
            raise XError("pass --credentials or run under systemd with its credentials")
        args.state.mkdir(mode=0o700, parents=True, exist_ok=True)
        client_secret = _secret(args.credentials, "x-client-secret")
        if args.command == "auth":
            _authorize(args.state, client_id, client_secret, args.callback)
            return 0
        url = os.environ.get("IMLADRIS_URL")
        if not url:
            raise XError("set IMLADRIS_URL")
        imladris = Imladris(url, _secret(args.credentials, "imladris-token"))
        x = X(args.state, client_id, client_secret)
        result = collect(
            x,
            imladris,
            Blocklist(args.state / "blocked.json"),
            os.environ.get("X_EXCLUDED_FOLDER") or None,
            args.full,
        )
    except (XError, ImladrisError, requests.RequestException) as error:
        print(f"imladris-x: {error}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
