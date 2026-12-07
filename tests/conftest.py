"""Isolate tests from local state, and serve Imladris for tests that need it."""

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
def _isolate_state_home(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """Keep tests from reading or writing the developer's X token."""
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
