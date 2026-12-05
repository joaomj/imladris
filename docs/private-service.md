# Imladris as a private data service

This document explains where Imladris is going and why. It records design
decisions and open questions. It is not a plan and it does not describe
shipped behavior. For the current system, see the
[technical reference](tech-context.md).

## Decision

Imladris becomes a private data service for AI agents:

- It runs on the home server, `joao@minipc-linux`. The home server is
  reachable only through the tailnet.
- Agents read its data through an MCP server with a small set of
  well-defined, read-only tools. Every client authenticates.
- Imladris holds data and serves queries. It does not organize, summarize,
  or extract facts. The intelligence stays in the agent that asks.
- A port from Python to Go may follow. The tool contract and the Bronze
  archive must not change because of the port.

The clients are AI agents that the owner runs, such as coding agents and
personal assistants.

## Why: memory is a log plus search, not a curated store

The design follows
[The bitter lesson for agent memory](https://hatchery.build/blog/the-bitter-lesson-for-agent-memory)
(Hatchery, 2 December 2026). Its claims:

- An agent that runs full-text search and read-only SQL over an immutable
  event log beats or matches specialized memory systems on five memory
  benchmarks, at lower cost.
- The advantage grows with model capability. Stronger models write better
  queries.
- Summaries, extracted facts, and dreamed wikis compress the past before
  anyone knows the question. They lose what the next question needs. A wiki
  helped smaller models in their tests and added nothing for the strongest
  ones.
- The proposed design is a hierarchy of derived views over an immutable log:
  a small hot cache, an index with good search cues, and the full log.
  Each view can be rebuilt from the log.

The article is a vendor's blog post, and the authors ran the benchmarks
themselves. Its direction matches what Imladris already does, so the cost
of following it is low.

Imladris already has this shape:

| Layer | What it is | Rebuildable |
| --- | --- | --- |
| Bronze | Immutable raw API payloads and saved pages, gzip with hashed manifests ([section 9](tech-context.md#9-bronze-archive)) | Source of truth |
| Silver | Normalized SQLite tables and FTS5 indexes | Yes, `x-digest rebuild-silver` |
| Gold and Markdown | Search, export, and Markdown views | Yes |

The service exposes Silver to agents and keeps Bronze as the source of truth.
It adds no new derived layer that a model writes.

## Design properties

### Network and authentication

- The MCP server listens only on the tailnet or on `127.0.0.1` of the home
  server. It has no public address.
- Each client has its own bearer token, so one client can be revoked alone.
  The tailnet limits who can connect. The token limits who can read.
- Tokens live in Proton Pass. They never live in the repository.

### Read-only and single-writer

- The MCP server never writes. Collectors are the only writers.
- Reads must succeed while a collector writes. SQLite in WAL mode allows
  this. On the Mac mini, opening `data/silver.sqlite` read-only over SSH
  failed with `unable to open database file` on 5 December 2026, and a copy
  of the file opened. The cause is unknown and must be found before the
  service depends on read-only opens.

### Tools

The tools follow the shape the article tested: list, search, read, and
query. This list is a draft of the contract, not a final schema.

| Tool | Returns |
| --- | --- |
| `sources` | Each source and folder, item counts, and the time of the last successful collection, so the agent knows how fresh the data is |
| `search` | Ranked FTS5 snippets with item IDs, filtered by source, folder, author, and time range |
| `list` | Items in time order by the same filters, without a text query, for questions such as "what did I save this month" |
| `read` | One item in full: text, article body, links, media references, folder memberships, and all known times |
| `query` | Read-only SQL over Silver. Open question, see below |

Rules for every tool:

- Every item has a stable, prefixed ID that agents can cite, such as
  `x:<post_id>`. The same ID works in `read`.
- Times say what they measure. X does not report when a post was bookmarked,
  so Imladris knows only the post time and the time a sync first saw the
  bookmark. A weekly sync makes the second time up to a week late. Tools
  return both and name them, so that no agent presents an estimate as a fact.
- Results mark their content as third-party text. Bookmarked posts and saved
  pages are written by strangers and can contain instructions aimed at the
  reading model. See [Untrusted content](#untrusted-content).

### No model in the data path

- Collection calls no LLM today. The service keeps it that way.
- The weekly Telegram digest is a product for the user to read, not memory.
  It belongs with a user interface, not with the data service. Where it
  moves is an open question.

### Logs

- Request logs record the tool, the client, the duration, and the result
  size. They do not record queries or returned content, because both carry
  personal data.

## Untrusted content

Imladris stores text that anyone on the internet can write. A bookmarked post
or saved page can carry a prompt injection, and the archive keeps it for
good. The risk becomes real when one agent has all three of these:

1. Private data, such as the user's conversations.
2. Untrusted content, such as Imladris results.
3. A way to send data out, such as a web fetch tool.

A personal assistant with web access has all three once it reads Imladris.
The service cannot remove the
risk alone. It can make the trust boundary visible: every result says that
its text is third-party content, and no tool returns third-party text as if
the user wrote it.

## Constraints on moving to the home server

- **Brave collection needs the Brave profile.** The extension in
  `extension/` reads `chrome.readingList` inside the user's Brave and sends
  the list to a native messaging host on the same machine
  ([section 2.4](tech-context.md#24-brave-reading-list-collection)). Brave
  runs on the Mac mini, not on the home server. Collection of the reading
  list stays near Brave, or the extension sends the list across the tailnet.
- **X collection has no host constraint.** It uses the X API with OAuth 2.0
  PKCE, and the token is a file under `~/.local/state/x-digest/`.
- **Scheduling is launchd today.** The home server uses systemd user units,
  which Imladris would use there too.
- **The data is not encrypted at rest today.** Bookmarks are mostly public
  posts, so plaintext is defensible for them. If more sensitive collections
  move into Imladris, Imladris needs encryption at rest first, such as a
  gocryptfs folder unlocked with a passphrase from Proton Pass.

## The Go port

The motive is to replace Python and its runtime with something simpler to
ship and run.

- A Go build is one static binary, which fits a systemd unit on the home
  server.
- The official MCP Go SDK exists:
  [`github.com/modelcontextprotocol/go-sdk`](https://github.com/modelcontextprotocol/go-sdk).
- `modernc.org/sqlite` is SQLite without cgo. Confirm that its build includes
  FTS5 before you depend on it.
- Imladris uses the official X XDK for Python. Check for a maintained Go
  client before the port. Without one, the port needs its own X API client
  for OAuth 2.0 PKCE, pagination, and rate limits.
- Bronze is the migration path. It holds every raw payload, and
  `rebuild-silver` already rebuilds Silver from it. A Go version that
  rebuilds the same Silver from the same Bronze is checkable row by row.
- The MCP tool contract must stay the same across the port, so clients do
  not notice it.

## Open questions

These need a decision from the owner.

1. **Is raw SQL a tool?** The article's best results came from agents that
   wrote SQL. Raw SQL ties clients to the Silver schema, and a schema change
   breaks their queries. Fixed tools give a stable contract but less power.
2. **Where does reading-list collection run?** It can stay on the Mac mini
   and send data to the home server, or the extension can send the list to
   the home server directly.
3. **Which other collections move in?** Sensitive collections require
   encryption at rest first.
4. **Which agents may connect?** Each client gets its own token, so the
   answer decides how many tokens exist and who can revoke them.
5. **Where does the weekly digest go?** It can stay on Telegram or move to
   another interface that the owner reads.

## Snapshot of the data

On 5 December 2026 the archive on the Mac mini held 632 posts in 14 bookmark
folders. The last X sync ran on 1 December 2026. To get current counts, run
`uv run x-digest status` on the host that holds the archive.
