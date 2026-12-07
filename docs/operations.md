# Operations

Complete [setup](../README.md) and run each source manually before installing
a schedule. Run commands from the repository root.

## Automated Weekly Sync

Two mechanisms cover the two sources. A launchd agent collects X bookmarks
every Sunday at 06:00. When the Mac is off at that time, or the run fails, the
agent runs it at the next login and then retries hourly, at most 6 attempts
per week. After that the job waits for the next week; run the command by hand
to retry sooner. The same agent collects the Brave reading list from the
extension's export, with its own success stamp, so a failure in one source does
not block the other. A collection run stops after 1 hour.

A small Brave extension in `extension/` exports the list through Chromium's
`chrome.readingList` API to a native messaging host, which writes
`data/state/brave-reading-list.json`. The collection reads that file, so it
needs no macOS privacy permission. Set it up once on the Mac that runs the
project:

```bash
./scripts/install-brave-extension.sh
```

Then open `brave://extensions`, turn on Developer mode, choose Load unpacked,
and select the `extension/` directory. The extension exports the list when it
loads, when Brave starts, on every change, and once a day while Brave runs.
Entries saved on other devices arrive through Brave Sync while desktop Brave is
open.

Confirm the collection before relying on the schedule:

```bash
uv run x-digest brave-sync
```

Sync the environment, then install the agents:

```bash
uv sync
./scripts/install-scheduler.sh
```

The X agent runs `x-digest sync` with the project interpreter.

Trigger the first X run immediately:

```bash
launchctl kickstart "gui/$(id -u)/com.x-digest.sync"
```

The agent writes each run's output to `data/logs/scheduler.out.log` and
`data/logs/scheduler.err.log`.

## X authorization failures

The X OAuth token lives in `state_dir/oauth2.json`, so a sync never waits on a
credential dialog. When X rejects a refresh, the sync fails and names
`uv run x-digest auth` in `data/logs/scheduler-<date>.log`.
