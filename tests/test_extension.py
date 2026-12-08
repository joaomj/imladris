"""The Brave extension's background script, run in Node against a real Imladris."""

from __future__ import annotations

import shutil
import socket
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="needs Node")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_extension_sends_only_pages_saved_after_the_last_send(tmp_path: Path) -> None:
    tokens, db, port = tmp_path / "tokens.json", tmp_path / "db.sqlite", _free_port()
    imladris = [sys.executable, "-m", "imladris"]
    token = (
        subprocess.run(
            [*imladris, "token-add", "brave", "--access", "write", "--tokens", str(tokens)],
            check=True,
            capture_output=True,
            text=True,
        )
        .stdout.strip()
        .splitlines()[-1]
    )
    server = subprocess.Popen(
        [
            *imladris,
            "serve",
            "--db",
            str(db),
            "--tokens",
            str(tokens),
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
        ],
        stderr=subprocess.DEVNULL,
    )
    try:
        for _ in range(100):
            try:
                socket.create_connection(("127.0.0.1", port), timeout=0.1).close()
                break
            except OSError:
                time.sleep(0.1)
        steps = subprocess.run(
            [
                "node",
                str(ROOT / "tests/extension/harness.mjs"),
                str(ROOT / "extension/background.js"),
                f"http://127.0.0.1:{port}/mcp",
                token,
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=60,
        ).stdout.splitlines()
    finally:
        server.terminate()
        server.wait()

    assert "not set up" in steps[0]
    assert "HTTP 401" in steps[1] and '"sentThrough":1796267376485' in steps[1]
    rows = sqlite3.connect(db).execute("SELECT source_id, text, seen_at FROM items ORDER BY id")
    assert rows.fetchall() == [
        ("https://new.example/", "New", "2026-12-05T00:00:00.000Z"),
        ("https://untitled.example/", "https://untitled.example/", "2026-12-07T00:00:00.000Z"),
    ]
    assert all('"errors":[]' in step for step in steps[2:])
