"""The web fetcher against a fake Exa at the HTTP boundary and a real Imladris."""

import json
from pathlib import Path
from typing import Any

import pytest
import requests

from imladris.store import Item
from imladris.web_fetcher import main


class FakeExa:
    """Exa's /contents endpoint: text for known pages, a crawl error for the rest."""

    def __init__(self) -> None:
        self.pages: dict[str, dict[str, Any]] = {}
        self.requested: list[list[str]] = []
        self.status = 200

    def send(self, request: requests.PreparedRequest) -> requests.Response:
        urls = json.loads(request.body or "{}")["urls"]
        self.requested.append(urls)
        results = [{"id": u, "url": u, **self.pages[u]} for u in urls if u in self.pages]
        for result in results:
            if result["url"].endswith(".pdf"):
                result["id"] = "https://exa.ai/library/publication/1"
        statuses = [
            {"id": u, "status": "success"}
            if u in self.pages
            else {"id": u, "status": "error", "error": {"tag": "CRAWL_NOT_FOUND"}}
            for u in urls
        ]
        response = requests.Response()
        response.status_code = self.status
        response._content = json.dumps(
            {
                "results": results,
                "statuses": statuses,
                "costDollars": {"total": 0.001 * len(results)},
            }
        ).encode()
        return response


@pytest.fixture
def exa(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, served: dict[str, Any]) -> FakeExa:
    fake = FakeExa()
    monkeypatch.setattr(requests.Session, "send", lambda _s, request, **_k: fake.send(request))
    credentials = tmp_path / "credentials"
    credentials.mkdir()
    (credentials / "exa-key").write_text("key")
    (credentials / "imladris-token").write_text(served["tokens"]["finrod"])
    fake.args = ["--imladris", served["url"], "--credentials", str(credentials), "fetch"]  # type: ignore[attr-defined]
    return fake


def save(served: dict[str, Any], url: str, text: str | None = None) -> None:
    """Store a page the way the Brave extension does: its title as its text."""
    served["store"].append(
        [
            Item(
                **{
                    "source": "web",
                    "source_id": url,
                    "author": "other",
                    "at": "2026-12-01T10:00:00Z",
                    "seen_at": "2026-12-01T10:00:00Z",
                    "labels": ["saved"],
                    "title": f"Title of {url}",
                    "url": url,
                    "text": text or f"Title of {url}",
                }
            )
        ]
    )


def run(exa: FakeExa, capsys: pytest.CaptureFixture[str], *extra: str) -> dict[str, Any]:
    exa.requested.clear()
    assert main([*exa.args, *extra]) == 0  # type: ignore[attr-defined]
    return json.loads(capsys.readouterr().out)


def latest(served: dict[str, Any]) -> dict[str, dict[str, Any]]:
    store = served["store"]
    result = {}
    for summary in store.list_items("all").items:
        detail = store.get_item("all", summary.id)
        assert detail is not None
        result[detail.source_id] = {
            "source_id": detail.source_id,
            "text": detail.text,
            "at": detail.at,
            "seen_at": detail.seen_at,
            "labels": detail.labels,
            "title": detail.title,
        }
    return result


def test_title_only_pages_get_their_text_once(
    exa: FakeExa, served: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    save(served, "https://a.example/")
    save(served, "https://b.example/", text="Text fetched before")
    exa.pages["https://a.example/"] = {
        "text": "Body of A",
        "publishedDate": "2026-11-20T00:00:00.000Z",
    }
    save(served, "https://c.example/paper.pdf")
    exa.pages["https://c.example/paper.pdf"] = {"text": "Body of the paper"}

    result = run(exa, capsys)

    assert sorted(exa.requested[0]) == ["https://a.example/", "https://c.example/paper.pdf"]
    assert (result["pending"], result["added"], result["failed"]) == (2, 2, {})
    assert latest(served)["https://c.example/paper.pdf"]["text"] == "Body of the paper"
    page = latest(served)["https://a.example/"]
    assert page["text"] == "Body of A"
    assert page["at"] == "2026-11-20T00:00:00.000Z"
    assert (page["seen_at"], page["labels"]) == ("2026-12-01T10:00:00.000Z", ["saved"])
    assert page["title"] == "Title of https://a.example/"
    assert latest(served)["https://b.example/"]["text"] == "Text fetched before"

    again = run(exa, capsys)
    assert (again["pending"], again["added"], exa.requested) == (0, 0, [])


def test_x_and_reddit_links_are_not_fetched(
    exa: FakeExa, served: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    for url in [
        "https://x.com/a/status/1",
        "https://www.reddit.com/r/a/",
        "https://mobile.twitter.com/b",
    ]:
        save(served, url)

    result = run(exa, capsys)

    assert (result["pending"], result["not_fetched"], exa.requested) == (3, 3, [])


def test_a_page_exa_cannot_read_keeps_its_title_and_is_tried_again(
    exa: FakeExa, served: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    save(served, "https://gone.example/")

    assert run(exa, capsys)["failed"] == {"https://gone.example/": "CRAWL_NOT_FOUND"}
    assert latest(served)["https://gone.example/"]["text"] == "Title of https://gone.example/"

    exa.pages["https://gone.example/"] = {"text": "Back online"}
    assert run(exa, capsys)["added"] == 1


def test_an_exa_error_fails_the_run_before_anything_is_stored(
    exa: FakeExa, served: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    save(served, "https://a.example/")
    exa.pages["https://a.example/"] = {"text": "Body of A"}
    exa.status = 402

    assert main(exa.args) == 1  # type: ignore[attr-defined]

    assert "Exa answered 402" in capsys.readouterr().err
    assert latest(served)["https://a.example/"]["text"] == "Title of https://a.example/"
