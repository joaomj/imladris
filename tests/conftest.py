"""Isolate tests from local dotenv credentials, and serve Imladris for tests that need it."""

import socket
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import uvicorn

from imladris.server import TokenFile, build_app, main
from imladris.store import Store

HOST = "127.0.0.1"


@pytest.fixture(autouse=True)
def _isolate_digest_credentials(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """Override dotenv-provided secrets with blank values.

    Pydantic-settings prioritizes environment variables over the `.env`
    file, and blank credentials normalize to missing. This keeps the
    developer's local `.env` from enabling Telegram/LLM delivery inside
    pipeline tests that construct bare Settings objects.
    """
    monkeypatch.setenv("XDIGEST_TELEGRAM_BOT_TOKEN", "")
    monkeypatch.setenv("XDIGEST_TELEGRAM_CHAT_ID", "")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "")
    monkeypatch.setenv("TELEGRAM_USER_ID", "")
    monkeypatch.setenv("XDIGEST_LLM_API_KEY", "")
    # Env vars outrank dotenv values, but a Proton Pass lookup bypasses both.
    # Blank the vault so tests never read developer secrets or call pass-cli.
    monkeypatch.setenv("XDIGEST_SECRETS_VAULT", "")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path_factory.mktemp("state-home")))


# A running Imladris with three clients: finrod (read and write), reader, and writer.
@pytest.fixture
def served(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> Iterator[dict[str, Any]]:
    root = tmp_path / "imladris"
    root.mkdir()
    tokens_path = root / "tokens.json"
    issued = {}
    for client, access in [("finrod", "read,write"), ("reader", "read"), ("writer", "write")]:
        main(["token-add", client, "--access", access, "--tokens", str(tokens_path)])
        issued[client] = capsys.readouterr().out.strip()

    with socket.socket() as probe:
        probe.bind((HOST, 0))
        port = probe.getsockname()[1]
    store = Store(root / "imladris.sqlite")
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
