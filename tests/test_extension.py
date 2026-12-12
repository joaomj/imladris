"""The Brave extension's background script, run in Node against a real Imladris."""

from __future__ import annotations

import json
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
# The `sentThrough` the harness sets up: 2026-12-03T03:09:36.485Z.
SET_UP_THROUGH = 1796267376485

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="needs Node")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_extension_sends_only_new_pages_and_records_every_attempt(tmp_path: Path) -> None:
    tokens, db, port = tmp_path / "tokens.json", tmp_path / "db.sqlite", _free_port()
    imladris = [sys.executable, "-m", "imladris"]
    token = (
        subprocess.run(
            [
                *imladris,
                "token-add",
                "brave",
                "--access",
                "write",
                "--writes",
                "web:other",
                "--tokens",
                str(tokens),
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        .stdout.strip()
        .splitlines()[-1]
    )
    server_log = (tmp_path / "server.log").open("w")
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
        stderr=server_log,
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
        server_log.close()

    runs = [json.loads(step.split(": ", 1)[1]) for step in steps]
    assert "not set up" in runs[0]["run"]["error"] and runs[0]["badge"] == "!"
    assert "HTTP 401" in runs[1]["run"]["error"] and runs[1]["sentThrough"] == SET_UP_THROUGH
    assert [r["run"] for r in runs[2:]] == [
        {"trigger": "settings saved", "sent": 1, "added": 1, "skipped": 0},
        {"trigger": "daily", "sent": 0, "added": 0, "skipped": 0},
        {"trigger": "page saved", "sent": 1, "added": 1, "skipped": 0},
    ]
    assert all(r["badge"] == "" and r["errors"] == [] for r in runs[2:])
    # A run with nothing to send still reaches the server, so its log shows the extension ran.
    calls = [
        json.loads(line)
        for line in (tmp_path / "server.log").read_text().splitlines()
        if '"client": "brave"' in line
    ]
    assert [c["added"] for c in calls] == [1, 0, 1]
    rows = sqlite3.connect(db).execute("SELECT source_id, text, seen_at FROM items ORDER BY id")
    assert rows.fetchall() == [
        ("https://new.example/", "New", "2026-12-05T00:00:00.000Z"),
        ("https://untitled.example/", "https://untitled.example/", "2026-12-07T00:00:00.000Z"),
    ]
