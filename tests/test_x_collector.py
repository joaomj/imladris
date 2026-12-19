"""The X collector against a fake X at the HTTP boundary and a real Imladris."""

import json
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest
import requests

from imladris.store import ItemFilters
from imladris.x_collector import main

EXCLUDED = "Hidden"
PRIVATE = 0o600
# users/me, folders, the excluded folder, and one probe post.
REQUESTS_WHEN_NOTHING_IS_NEW = 4


class FakeX:
    """X's bookmark endpoints, with bookmarks listed newest first."""

    def __init__(self) -> None:
        self.users = {"a1": "alice", "b1": "bob", "c1": "carol"}
        self.posts: dict[str, dict[str, Any]] = {}
        self.bookmarks: list[str] = []
        self.folders = {"f1": ("Reading", []), "f9": (EXCLUDED, [])}
        self.paths: list[str] = []
        # Every post the bookmarks endpoint returned, in order. X bills per post
        # returned, so this is what a run costs, however many requests it made.
        self.returned_posts: list[str] = []
        self.refreshed = False

    def bookmark(self, post_id: str, author: str, folder: str | None = None, **fields: Any) -> None:
        self.posts[post_id] = {
            "id": post_id,
            "author_id": author,
            "text": f"post {post_id}",
            "created_at": "2026-12-01T10:00:00.000Z",
            "conversation_id": f"c{post_id}",
            **fields,
        }
        self.bookmarks.insert(0, post_id)
        if folder:
            self.folders[folder][1].insert(0, post_id)

    def send(self, request: requests.PreparedRequest) -> requests.Response:
        url = urlparse(str(request.url))
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        self.paths.append(url.path)
        if url.path == "/2/oauth2/token":
            self.refreshed = True
            payload = {
                "access_token": "new",
                "refresh_token": "r2",
                "token_type": "bearer",
                "expires_in": 7200,
                "scope": "bookmark.read tweet.read users.read offline.access",
            }
        elif url.path == "/2/users/me":
            payload = {"data": {"id": "owner"}}
        elif url.path == "/2/users/owner/bookmarks/folders":
            payload = {
                "data": [{"id": fid, "name": name} for fid, (name, _) in self.folders.items()]
            }
        elif url.path.startswith("/2/users/owner/bookmarks/folders/"):
            ids = self.folders[url.path.rsplit("/", 1)[1]][1]
            payload = {"data": [{"id": i} for i in ids[:20]]}
        elif url.path == "/2/users/owner/bookmarks":
            start = int(query.get("pagination_token", 0))
            size = int(query.get("max_results", 2))
            ids = self.bookmarks[start : start + size]
            self.returned_posts.extend(ids)
            payload = self._posts(ids)
            if start + size < len(self.bookmarks):
                payload["meta"] = {"next_token": str(start + size)}
        elif url.path == "/2/tweets":
            payload = {
                "data": [
                    {"id": i, "author_id": self.posts[i]["author_id"]}
                    for i in query["ids"].split(",")
                ]
            }
        else:
            raise AssertionError(f"unexpected request {url.path}")
        response = requests.Response()
        response.status_code = 200
        response._content = json.dumps(payload).encode()
        response.headers["Content-Type"] = "application/json"
        response.request = request
        return response

    def _posts(self, ids: list[str]) -> dict[str, Any]:
        posts = [self.posts[i] for i in ids]
        users = [
            {"id": a, "username": self.users[a]} for a in sorted({p["author_id"] for p in posts})
        ]
        return {"data": posts, "includes": {"users": users}}


@pytest.fixture
def x(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, served: dict[str, Any]) -> FakeX:
    fake = FakeX()
    monkeypatch.setattr(requests.Session, "send", lambda _s, request, **_k: fake.send(request))
    state = tmp_path / "state"
    state.mkdir()
    token = {
        "access_token": "old",
        "refresh_token": "r1",
        "token_type": "bearer",
        "expires_at": time.time() + 3600,
        "scope": "bookmark.read tweet.read users.read offline.access",
    }
    (state / "oauth2.json").write_text(json.dumps(token))
    credentials = tmp_path / "credentials"
    credentials.mkdir()
    (credentials / "x-client-secret").write_text("secret")
    (credentials / "imladris-token").write_text(served["tokens"]["finrod"])
    monkeypatch.setenv("X_CLIENT_ID", "client")
    monkeypatch.setenv("IMLADRIS_URL", served["url"])
    monkeypatch.setenv("X_EXCLUDED_FOLDER", EXCLUDED.lower())
    fake.args = ["--state", str(state), "--credentials", str(credentials), "collect"]  # type: ignore[attr-defined]
    fake.state = state  # type: ignore[attr-defined]
    return fake


def run(x: FakeX, capsys: pytest.CaptureFixture[str], *extra: str) -> dict[str, Any]:
    x.paths.clear()
    x.returned_posts.clear()
    assert main([*x.args, *extra]) == 0  # type: ignore[attr-defined]
    return json.loads(capsys.readouterr().out)


def stored(served: dict[str, Any]) -> dict[str, dict[str, Any]]:
    store = served["store"]
    result = {}
    for summary in store.list_items("all", ItemFilters(source="x")).items:
        detail = store.get_item("all", summary.id)
        assert detail is not None
        result[detail.source_id] = {
            "source_id": detail.source_id,
            "thread": detail.thread,
            "labels": detail.labels,
            "url": detail.url,
            "text": detail.text,
            "title": detail.title,
        }
    return result


def test_new_bookmarks_reach_imladris_once_with_folder_labels_and_threads(
    x: FakeX, served: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    x.bookmark("1", "a1")
    x.bookmark(
        "2",
        "b1",
        folder="f1",
        note_tweet={"text": "the long version"},
        article={"title": "An article", "plain_text": "Its body"},
    )
    assert run(x, capsys)["added"] == len("12")

    posts = stored(served)
    assert set(posts) == {"1", "2"}
    assert posts["2"]["labels"] == ["Reading"]
    assert posts["2"]["thread"] == "c2"
    assert posts["2"]["url"] == "https://x.com/bob/status/2"
    assert posts["2"]["text"] == "the long version\n\nIts body"
    assert posts["2"]["title"] == "An article"

    again = run(x, capsys)
    assert again["added"] == 0
    assert again["x_requests"] == REQUESTS_WHEN_NOTHING_IS_NEW


def test_a_run_stops_at_the_first_page_with_a_stored_post(
    x: FakeX, served: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    for post_id in "123456":
        x.bookmark(post_id, "a1")
    assert run(x, capsys)["added"] == len("123456")
    x.bookmark("7", "a1")
    assert run(x, capsys)["added"] == 1
    # The probe post, then one page that reaches a stored post.
    assert x.paths.count("/2/users/owner/bookmarks") == len("12")
    assert set(stored(served)) == set("1234567")


def test_a_run_with_nothing_new_reads_only_the_newest_bookmark(
    x: FakeX, capsys: pytest.CaptureFixture[str]
) -> None:
    x.bookmark("1", "a1")
    x.bookmark("2", "a1")
    run(x, capsys)
    assert run(x, capsys)["added"] == 0
    assert x.returned_posts == ["2"]


def test_excluded_folder_posts_and_their_authors_never_reach_imladris(
    x: FakeX, served: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    x.bookmark("1", "a1")
    x.bookmark("2", "c1", folder="f9")
    x.bookmark("3", "c1")
    result = run(x, capsys)
    assert set(stored(served)) == {"1"}
    assert result["blocked_by_author"] == {"carol": 1}

    # The folder later lists other posts, but carol stays blocked and post 2 stays out.
    x.folders["f9"] = (EXCLUDED, [])
    x.bookmark("4", "c1")
    x.bookmark("5", "b1")
    run(x, capsys, "--full")
    assert set(stored(served)) == {"1", "5"}
    blocked = json.loads((x.state / "blocked.json").read_text())  # type: ignore[attr-defined]
    assert blocked == {"posts": ["2"], "authors": ["c1"]}


def test_a_missing_excluded_folder_fails_the_run_before_anything_is_stored(
    x: FakeX,
    served: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    x.bookmark("1", "a1")
    monkeypatch.setenv("X_EXCLUDED_FOLDER", "Renamed")
    assert main(x.args) == 1  # type: ignore[attr-defined]
    assert "no bookmark folder named 'Renamed'" in capsys.readouterr().err
    assert stored(served) == {}


def test_an_expired_token_is_refreshed_and_saved(
    x: FakeX, capsys: pytest.CaptureFixture[str]
) -> None:
    path = x.state / "oauth2.json"  # type: ignore[attr-defined]
    path.write_text(json.dumps({**json.loads(path.read_text()), "expires_at": time.time() - 60}))
    run(x, capsys)
    assert x.refreshed
    assert json.loads(path.read_text())["refresh_token"] == "r2"
    assert path.stat().st_mode & 0o777 == PRIVATE


def test_an_imladris_token_without_read_access_fails_the_run(
    x: FakeX, served: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    credentials = Path(x.args[3])  # type: ignore[attr-defined]
    (credentials / "imladris-token").write_text(served["tokens"]["writer"])
    x.bookmark("1", "a1")
    assert main(x.args) == 1  # type: ignore[attr-defined]
    assert "imladris-x:" in capsys.readouterr().err
    assert stored(served) == {}
