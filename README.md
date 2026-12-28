# Imladris

Imladris is a private second brain. It keeps what the owner says to Finrod,
and the X posts, web pages, and papers the owner saves, in one SQLite store
on a home server. Agents read it with the MCP tools `search_items`, `get_item`,
`get_thread`, and `list_items`, and write to it with `append`. Each client has
its own token, with read access, write access, or both.

[docs/second-brain.md](docs/second-brain.md) explains the design: the store,
the tools, the collectors, and the migration from the old archive.

## Parts

| Part | Where it runs | Code |
| --- | --- | --- |
| The server and the store | Home server, `imladris.service` | `src/imladris/server.py`, `store.py` |
| X collector, daily | Home server, `imladris-x.timer` | `src/imladris/x_collector.py` |
| Web fetcher, daily | Home server, `imladris-web.timer` | `src/imladris/web_fetcher.py` |
| Brave extension | Desktop Brave | `extension/` |

## Install on the home server

The server needs `gocryptfs`, `pass-cli`, `systemd-creds`, `uv`, and
`tailscale`.

1. From a checkout, copy a commit to the server. Set `IMLADRIS_SERVER` to
   its SSH target:

   ```bash
   IMLADRIS_SERVER=user@host deploy/push
   ```

2. On the server, install the code and the units, and start Imladris:

   ```bash
   ~/.local/share/imladris/src/deploy/setup
   ```

3. Install the X collector. It reads the X app's client ID and secret on
   stdin and prints the command that seals its Imladris token:

   ```bash
   ~/.local/share/imladris/src/deploy/x-setup "<excluded folder, or empty>" --enable-timer
   ```

4. Install the web fetcher. Seal its credentials with the commands in
   `deploy/imladris-web.service`, then:

   ```bash
   cd ~/.local/share/imladris/src
   install -m 644 deploy/imladris-web.service deploy/imladris-web.timer ~/.config/systemd/user/
   systemctl --user daemon-reload
   systemctl --user enable --now imladris-web.timer
   ```

## Back up

Each day at 04:45, `imladris-backup.timer` copies the encrypted data folder
to `gs://<bucket>/daily/imladris-data-<time>.tar.gz` and checks that the copy
opens. Imladris stops for the few seconds the copy takes. To turn it on, name
the bucket, then run `deploy/setup` again:

```bash
echo IMLADRIS_BACKUP_BUCKET=gs://<bucket> > ~/.local/share/imladris/backup.env
```

The server's `gcloud` login uploads. A failed backup sends a notice to
Finrod, which delivers it to Element.

To restore, stop `imladris.service` and `imladris-data.service`, move
`~/.local/share/imladris/data.crypt` aside, extract a copy into
`~/.local/share/imladris/`, and start `imladris-data.service` and
`imladris.service`. The copy opens with the passphrase in the Proton Pass
item `imladris-encryption-key`, or with its offline copy.

## Tokens

Each token has a read scope and a list of what it may write; see
[Trust](docs/second-brain.md#trust). Imladris refuses every request while a
token in `tokens.json` lacks them. Change a client without issuing a new token:

```bash
imladris=~/.local/share/imladris/src/.venv/bin/imladris
tokens=~/.local/share/imladris/data/tokens.json
$imladris token-set finrod --reads trusted \
  --writes finrod:me,finrod:finrod,finrod:other,chatgpt:me,chatgpt:other --tokens $tokens
$imladris token-set x-collector --reads source:x --writes x:other --tokens $tokens
$imladris token-set brave --writes web:other --tokens $tokens
$imladris token-set brave-vivobook --writes web:other --tokens $tokens
$imladris token-set web-fetcher --reads source:web --writes web:other --tokens $tokens
```

Finrod reads what the owner saved with a second, read-only token:

```bash
$imladris token-add finrod-library --access read --reads all --tokens $tokens
```

## Install the Brave extension

Install the extension on each desktop that saves pages to the Reading
List. Give each install its own write-only token. The Mac mini token is
`brave`. The Vivobook token is `brave-vivobook`.

1. On the server, create a write-only token for this machine:

   ```bash
   ~/.local/share/imladris/src/.venv/bin/imladris token-add brave-vivobook --access write --writes web:other \
     --tokens ~/.local/share/imladris/data/tokens.json
   ```

2. In `brave://extensions`, turn on Developer mode, choose **Load unpacked**,
   and select `extension/`.
3. In the extension's options, enter the Imladris URL
   (`http://<server tailnet address>:8765/mcp`), the token, and the save time
   of the newest page Imladris holds. The extension sends only pages saved
   after that time.

On Linux, a `--load-extension` flag loads the extension for that launch
only. To keep it, copy `/usr/share/applications/brave-browser.desktop` to
`~/.local/share/applications/` and add
`--load-extension=<path to extension/>` to each `Exec` line. Start Brave
from that launcher. The Vivobook uses this setup.

To check the extension, open its options page, which shows the last run and
its result, or read the server's log:

```bash
journalctl --user -u imladris | grep '"client": "brave"'
```

The extension calls Imladris when Brave starts, once a day, and when a page
is saved, even when there is nothing new to send.

## Develop

```bash
uv sync
uv run pytest
uv run ruff check src tests
```

The extension test runs `extension/background.js` in Node and is skipped when
Node is not installed.
