# Using Lesto from AI agents (MCP)

Lesto ships an [MCP](https://modelcontextprotocol.io) server, so AI coding agents can read the board, create and
move tickets, comment, release and follow what the rest of the team does. It is a small **stdio** server
(`lesto mcp`, or `mcp_server.py` in a checkout). Your MCP client starts it, and it talks to a running Lesto
server over HTTP. It uses only the Python standard library, so it needs nothing beyond Python 3.

```
your MCP client ──stdio──> lesto mcp ──HTTP──> lesto serve (the board, 127.0.0.1:7777)
```

Contents: [Before you start](#before-you-start) · [Register the server](#register-the-server) ·
[Settings](#settings) · [Tokens](#tokens) · [Who did it: `actor`](#who-did-it-actor) ·
[Tool reference](#tool-reference) · [Tool annotations](#tool-annotations) ·
[Following changes: the cursor loop](#following-changes-the-cursor-loop) · [Troubleshooting](#troubleshooting)

## Before you start

1. **A running Lesto server.** From an installed package: `lesto serve` (foreground, `127.0.0.1:7777`). From a
   checkout: `bin/setup` once, then `bin/start`, or `bin/install-service` to run it as a service. Check it
   answers:
   ```bash
   curl -s http://127.0.0.1:7777/api/v1/health      # {"ok": true, "version": "...", ...}
   ```
2. **The command that starts the MCP server.** It depends on how Lesto is installed, and both run the same code:

   | You run Lesto from | Command | Arguments |
   |---|---|---|
   | a package (`pipx install lesto`, pip; see [reference.md, As an installed package](reference.md#as-an-installed-package-pipx--uvx)) or the release installer | `lesto` | `mcp` |
   | a clone of the repository (`bin/setup`, `bin/start`) | `python3` | `/path/to/lesto/mcp_server.py` (the clone's full path) |
   | uvx, nothing installed | `uvx` | `lesto mcp` |

   A clone has **no `lesto` command**: `lesto mcp` fails there with "command not found", and the client reports a
   failed connection. Use the second row wherever this guide says `lesto mcp`. The board shows the line for its
   own install under **Help › Connect an agent**.
3. **A project to work in:** `lesto project-add ABC "My project"` on the CLI, the board's **New project**, or let an agent call
   `create_project`.

GUI clients (Claude Desktop, Cursor, VS Code) often start without your shell's PATH. If they can't find
`lesto` (or `python3`), give the absolute path (`which lesto` or `which python3` shows it), as in the examples
below.

## Register the server

Every client needs the same three things: the command ([package or clone](#before-you-start): `lesto` with the
argument `mcp`, or `python3` with the clone's `mcp_server.py`), the name the server is
registered under (use `lesto`; the name sets the tool prefix agents see, e.g. `mcp__lesto__get_board`), and
optional [settings](#settings) as environment variables.

### Claude Code

Register once at user scope, so every project on the machine sees it:

```bash
# Lesto installed as a package (pipx, pip) or by the release installer:
claude mcp add --scope user lesto -e LESTO_ACTOR=claude -- lesto mcp
# Lesto run from a clone of the repository (no `lesto` command there); give the clone's full path:
claude mcp add --scope user lesto -e LESTO_ACTOR=claude -- python3 /path/to/lesto/mcp_server.py
```

Run one of the two, not both. In the clone, `python3 "$PWD/mcp_server.py"` fills the path in for you. If you
registered `-- lesto mcp` for a clone, `claude mcp list` shows `Failed to connect` for `lesto`: run
`claude mcp remove --scope user lesto`, then the second line.

Check it with `claude mcp list`, or `/mcp` inside a session. `claude mcp list` checks a server only in a folder
you have already trusted in Claude Code: there it says `lesto: ... ✔ Connected`. In a folder where you have never
run `claude` (any folder, right after a first install) it says
``Not checked (folder not trusted; run `claude` here)``. That is not an error and the registration is in place: start
`claude` in that folder once and accept the trust prompt, then run it again. `Connected` means the MCP server
started and answered; it does not check that the board is running (see [Troubleshooting](#troubleshooting)). Use
`--scope project` to write a `.mcp.json` that a team shares through the repository. Add
`-e LESTO_TOKEN_FILE=/path/to/token-file` (or `-e LESTO_TOKEN=...`) when the board requires tokens (see
[Tokens](#tokens)).

A registration made under the old name `baton` keeps working: it runs the same server, and its tools are
`mcp__baton__*`.

### Claude Desktop

Edit `claude_desktop_config.json`. On macOS it is in `~/Library/Application Support/Claude/`, on Windows in
`%APPDATA%\Claude\`. You can also open it from Settings → Developer → Edit Config. Then restart Claude Desktop.

```json
{
  "mcpServers": {
    "lesto": {
      "command": "/absolute/path/to/lesto",
      "args": ["mcp"],
      "env": { "LESTO_ACTOR": "claude-desktop" }
    }
  }
}
```

That is for a package. For a clone of the repository, here and in the Cursor and VS Code files below, the two
lines are `python3` (its absolute path, e.g. `/usr/bin/python3`) and the clone's `mcp_server.py`:

```json
      "command": "/usr/bin/python3",
      "args": ["/path/to/lesto/mcp_server.py"],
```

### Cursor

Use `~/.cursor/mcp.json` for every project, or `.cursor/mcp.json` in one repository. It has the same shape as
Claude Desktop's file:

```json
{
  "mcpServers": {
    "lesto": {
      "command": "/absolute/path/to/lesto",
      "args": ["mcp"],
      "env": { "LESTO_ACTOR": "cursor" }
    }
  }
}
```

For a clone, change `command` and `args` as shown under [Claude Desktop](#claude-desktop). Then enable `lesto` under Cursor Settings → MCP. Its tools are available to the agent in chat.

### VS Code (GitHub Copilot agent mode)

Create `.vscode/mcp.json` in the workspace, or run **MCP: Add Server** from the command palette. VS Code uses
`servers` rather than `mcpServers`:

```json
{
  "servers": {
    "lesto": {
      "type": "stdio",
      "command": "/absolute/path/to/lesto",
      "args": ["mcp"],
      "env": { "LESTO_ACTOR": "copilot" }
    }
  }
}
```

For a clone, change `command` and `args` as shown under [Claude Desktop](#claude-desktop).

### Any other stdio client

Configure a stdio server with the command `lesto` and the argument `mcp` (a package), or `python3` with
`/path/to/lesto/mcp_server.py` (a clone), plus the environment variables below. The server speaks JSON-RPC over
stdin/stdout, one message per line, and supports `initialize`, `tools/list`, `tools/call` and `ping`. You can try it
by hand:

```bash
printf '%s\n' '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"list_projects","arguments":{}}}' | lesto mcp
```

From a clone, end the line with `| python3 /path/to/lesto/mcp_server.py`.

## Settings

All settings are environment variables, set in the client's MCP configuration (`-e` for `claude mcp add`, `env` in
the JSON files). A GUI client does not read your shell profile.

| Variable | Default | What it does |
|---|---|---|
| `LESTO_URL` | `http://127.0.0.1:7777` | The Lesto server to talk to: scheme, host and port only, without `/api` |
| `LESTO_ACTOR` | `claude` | Who gets the credit for a write when the call doesn't name an `actor` |
| `LESTO_TOKEN` | none | An API token, sent as `Authorization: Bearer` (see [Tokens](#tokens)) |
| `LESTO_TOKEN_FILE` | none | A file that holds the token, used when `LESTO_TOKEN` is unset or blank: a regular file, yours, mode `600` (see [Tokens](#tokens)) |
| `LESTO_MCP_SUMMARY_OVER` | `40` | `get_board` returns a summary for boards with more tickets than this |

The pre-rename names `BATON_*` (and `TICKETING_*`) are still read. When both are set, `LESTO_*` wins.

## Tokens

**On a fresh local instance you need none.** A Lesto server bound to loopback runs **token-free** while it has no user
account: a request without a token acts as the local admin, just as the web board does. Leave `LESTO_TOKEN` unset.

**When the server requires tokens** (a user account exists, `LESTO_AUTH=accounts`, `LESTO_REQUIRE_TOKEN=1`, or any
non-loopback bind), every call without one
fails with `401`. Create a token and give it to the MCP server:

```bash
lesto token create agents --scope write              # needs an admin token, or a token-free server
lesto token create agents --scope write --local      # the first token, written straight into the database
mkdir -p -m 700 ~/.config/lesto
(umask 077; lesto token create agents --scope write --local > ~/.config/lesto/agents-token)
claude mcp add --scope user lesto -e LESTO_TOKEN_FILE="$HOME/.config/lesto/agents-token" -- lesto mcp
# from a clone of the repository, use bin/lesto above and end this line with:  -- python3 /path/to/lesto/mcp_server.py
```

If the server is not on `http://127.0.0.1:7777`, add `-e LESTO_URL=<its address>` to that command (and set
`LESTO_URL` for the CLI).

`LESTO_TOKEN_FILE` keeps the secret out of the client's configuration (`~/.claude.json`, `.mcp.json`), which
`-e LESTO_TOKEN=lsto_...` would store in clear text; never put a token in a `.mcp.json` that is committed. The file
must be a regular file (no symlink), owned by you, with mode `600` or `400`; the token is its first non-empty line.
If `LESTO_TOKEN` is also set, it wins and the file is not read. A file that can't be used never means "no token":
every tool call answers `Error: token file <path> (LESTO_TOKEN_FILE) <reason>`, without the file's content, until
it is fixed. The file is read for every request, so a rotated token needs no restart
([reference.md, Token files](reference.md#token-files-tkt-264)).

- **Scopes:** `read` can only look. `write` can create, update, move, comment, release, delete tickets and empty
  releases, and edit projects, which covers every tool. The one exception is `create_project` with a `path`: setting a project's
  local path needs `admin`, like backups, tokens and workflows, which no tool touches.
- The secret is printed **once**. Lesto stores only its hash, and the MCP server never prints, logs or returns it.
- **One token per MCP server, shared by every agent behind it.** The token's name is recorded as the
  *principal*, and `actor` still names the agent. With a service token the board shows the agent's name
  (`backend-developer`) with a small mark for the token; with a person's own token it shows the person first
  (`bob via backend-developer`). The tools answer with the same text in `author`, `actor` and `created_by`
  (comments, history, `recent_activity`, `watch_events`, `list_releases`).
- A revoked, expired or mistyped token is always `401`. It never falls back to token-free mode, even on loopback.

## Who did it: `actor`

All the agents in one session share one MCP server process, so an environment variable can't tell them apart.
Instead **every write tool takes an `actor` argument**: the agent's name, e.g. `backend-developer`. The board shows
that name and face on the change, in the activity feed and in the history. A call without `actor` (or with a
blank one) is credited to `LESTO_ACTOR`.

The write tools are `create_ticket`, `update_ticket`, `move_ticket`, `add_comment`, `release`, `delete_ticket`,
`update_project`, `rename_label` and `delete_release`.

**Agent files make names and faces richer.** If a project's `path` (set on the board or with `create_project`)
points at a repository with Claude Code agent files in `.claude/agents/*.md`, Lesto reads them:

- **Names:** an agent file that says `Your name is **Jennifer**`, or whose description starts `Jennifer — ...`,
  makes cards and the activity feed show *Jennifer* while the assignee stays `senior-developer-a`. Search matches
  both.
- **Faces:** every assignee gets a drawn portrait generated from the name. The role (`backend-developer`,
  `qa-automation-engineer`, ...) shows as a shirt colour and a corner badge. Set `look: masculine`, `feminine` or
  `neutral` in the agent file's frontmatter to choose.
- **Crew bar:** the strip under the board's title lists the project's named agents and what each is working on.
  Click one to see only their tickets.

**Tell your agents.** `lesto snippet ABC` prints a block for the project's `CLAUDE.md` (or an agent file) that
follows the project's own workflow: where new work goes, the order of the columns, releasing, comments, `actor`
and the `watch_events` loop. For a project on the default workflow it is:

<!-- lesto snippet ABC: generated by `lesto snippet`; tests/test_clients.py checks this copy -->
```md
## Status tracking
This project is tracked in Lesto (MCP server `lesto`, project key `ABC`). Its workflow (Default) is `backlog` → `in_progress` → `in_review` → `in_test` → `done` → `released`.

- New work goes to `backlog`. File bugs with `create_ticket`, `type: "bug"`, the steps to reproduce and what you expected in the description.
- When you start a ticket, move it to `in_progress`, then `in_review` and `in_test` as it moves on.
- When the work is accepted, move it to `done`.
- When the work is live, release `done` with the `release` tool (name it, e.g. `v0.2`) instead of moving tickets to `released` one by one.
- Add a short comment on every move (`move_ticket` with `comment`).
- Pass `actor` with your agent name (e.g. `actor: "backend-developer"`) on every create, move, update, comment and release, so the board credits you.
- To react to the team's moves, call `watch_events` once without `after` and keep its `next_cursor`; on each later call pass it as `after`, keep the new `next_cursor`, and repeat while `has_more` is true. If it reports `cursor_expired`, start again without `after`.
```

## Tool reference

Statuses depend on the project's workflow. The default is `backlog → in_progress → in_review → in_test → done →
released`; other workflows add, rename or drop columns (Lesto's own `TKT` project adds `blocked`, for work waiting
on something outside the code), and `get_board` lists a project's own columns. Ticket keys look like `ABC-12`.

| Tool | What it does |
|---|---|
| `list_projects` | All projects with ticket counts per status |
| `create_project` | A new project (`key`, `name`, optional `description` and local `path`) with its own board |
| `get_board` | A project's board by column. Boards over 40 tickets default to counts plus in-flight tickets; `status`, `limit` and `summary` give more |
| `list_tickets` | Search and filter a project's tickets: `status`, `type`, `assignee`, `label`, `query` (text) |
| `get_ticket` | One ticket in full, with its comments and history |
| `create_ticket` | A new ticket (defaults: backlog, task, medium), with labels, parent, `blocked_by` and `actor` |
| `update_ticket` | Change any fields and/or the status, with an optional comment |
| `move_ticket` | Move a ticket to another status, with an optional comment |
| `add_comment` | Comment on a ticket |
| `release` | Move a project's Done tickets to Released under one name (e.g. `v0.2`; default today's date) |
| `recent_activity` | Recent changes and comments, newest first, by project, actor or `since` a time: "what happened today" |
| `watch_events` | A cursor-based change feed: each change exactly once, oldest first (see [the cursor loop](#following-changes-the-cursor-loop)) |
| `delete_ticket` | **Permanently** delete a ticket made by mistake (a duplicate, a test). For real work, move it or comment instead |
| `list_comments` | A ticket's comments, oldest first, with full bodies, a page at a time (`after` = the last `next_cursor`) |
| `list_releases` | A project's releases, newest first: name, when, by whom, and their ticket keys |
| `update_project` | Rename a project, change its description, or archive it (`archived: true`). The local path is left to a person |
| `rename_label` | Rename a label across a project. Renaming onto an existing label merges them, and `to: ""` **removes** it |
| `delete_release` | Delete a release that no ticket uses (an empty one left after moving its tickets elsewhere). One still in use is refused: move its tickets off it first (`update_ticket` `release`) |

**Board chores.** The last six tools let an agent finish routine work without asking a person to click: clean up
a duplicate it created, read a long thread, find what shipped, archive a finished project, tidy labels, drop an
empty release. Each is one call to Lesto's `/api/v1`. Changing a project's workflow is deliberately not a tool: it is a decision for a person.

**Errors** come back as a tool error whose text starts with the API's stable code, e.g.
`Error: not_found: ...` or `Error: validation_failed: name can't be empty`. Agents can act on the code.

## Tool annotations

Every tool in `tools/list` carries an `annotations` object with the four MCP hints, each an explicit `true` or
`false`, so a host can tell a read from a write and warn before a delete:

```json
{"name": "delete_ticket", "annotations": {"readOnlyHint": false, "destructiveHint": true,
                                          "idempotentHint": true, "openWorldHint": false}}
```

| Tool | Read-only | Destructive | Idempotent |
|---|---|---|---|
| `list_projects` | yes | no | yes |
| `create_project` | no | no | yes |
| `get_board` | yes | no | yes |
| `list_tickets` | yes | no | yes |
| `get_ticket` | yes | no | yes |
| `create_ticket` | no | no | no |
| `update_ticket` | no | no | no |
| `move_ticket` | no | no | no |
| `add_comment` | no | no | no |
| `release` | no | no | no |
| `recent_activity` | yes | no | yes |
| `watch_events` | yes | no | yes |
| `delete_ticket` | no | **yes** | yes |
| `list_comments` | yes | no | yes |
| `list_releases` | yes | no | yes |
| `update_project` | no | **yes** | yes |
| `rename_label` | no | **yes** | no |
| `delete_release` | no | **yes** | yes |

- **Read-only** (`readOnlyHint`): the tool only reads the board. `watch_events` counts: you keep the cursor, the
  board stores nothing for it.
- **Destructive** (`destructiveHint`): the tool deletes, or overwrites something the board keeps no copy of.
  `update_project` replaces the name and description, and the old description is not kept; `rename_label` merges
  or removes a label on many tickets at once. `update_ticket` and `move_ticket` are not destructive: a ticket's
  history keeps every old value.
- **Idempotent** (`idempotentHint`): the same call again changes nothing more. It may answer with an error
  instead: a second `delete_ticket` is `not_found`, a second `create_project` with the same key a conflict.
  `update_ticket` and `move_ticket` are not idempotent, because a call with a `comment` adds that comment again.
  `rename_label` is not either: renaming a label onto its own name is recorded in the history every time.
- **Open world** (`openWorldHint`) is `false` for every tool: they talk to your Lesto board (`LESTO_URL`) and
  nothing else.

The hints describe the tools; they are not access control. What a client may do is decided by its
[token](#tokens).

## Following changes: the cursor loop

`watch_events` answers the question "what changed since I last looked?" without re-reading the board. It works
like a bookmark:

1. **First call, without `after`.** It returns no events, only `next_cursor`: the position "now". Keep it, e.g.
   in your notes for the session.
2. **Every later call:** pass the kept cursor as `after`. You get what happened since, oldest first, as compact
   events (`type`, `subject`, `actor`, `at` and a one-line `summary`), plus a **new** `next_cursor`. Keep that
   one, even when `events` is empty.
3. **While `has_more` is true, call again at once** with the new cursor. `has_more: false` means you are caught
   up. An empty page alone does not.

```text
cursor = watch_events().next_cursor                    # start: no history, just "now"
loop (e.g. at the start of each turn):
    page = watch_events(after=cursor, project="ABC")
    handle(page.events); cursor = page.next_cursor
    while page.has_more:
        page = watch_events(after=cursor, project="ABC"); handle(page.events); cursor = page.next_cursor
```

- **Filters** (`project`, `type` such as `ticket.moved,comment.created`, `subject` such as `ABC-12` or `ABC`,
  `actor`) can change from one call to the next without losing your place.
- **`cursor_expired`:** if the board was restored from a backup, old cursors stop working, and the tool says so.
  Start again without `after`, then re-read what you were watching (`get_board`, `get_ticket`) in case you missed
  something.
- For "what happened today", use `recent_activity` instead: it looks back in time, while `watch_events` only
  looks forward from your cursor.

## Troubleshooting

**"Lesto server not reachable at http://127.0.0.1:7777"**
The MCP server started, but nothing answers at `LESTO_URL`. Start Lesto (`lesto serve`, or `bin/start` in a
checkout), then check `curl -s http://127.0.0.1:7777/api/v1/health`. When Lesto runs as a service, look at its log
(`data/logs/server.log` in a checkout, `logs/server.log` in an installed package's data dir).

**Wrong `LESTO_URL`**
- Give the server's base URL only: `http://127.0.0.1:7788`, not `.../api` or `.../api/v1`. The MCP server adds
  the path itself.
- Set it in the **client's** MCP configuration. A variable exported in your shell doesn't reach a GUI client, and
  it reaches Claude Code only if it was set before Claude Code started.
- A board you reach through a reverse proxy or a tailnet name needs that full URL (`https://board.example.ts.net`),
  and usually a token (see [Tokens](#tokens)).
- `curl -s "$LESTO_URL/api/v1/health"` with the same value tells you whether the URL is right.

**Port in use**
If Lesto can't bind its port, its log says `cannot listen on 127.0.0.1:7777 (Address already in use)`, and it
exits: at once when you started it in a terminal (saying the Lesto there may already be yours, and which
`LESTO_PORT`, `LESTO_DATA_DIR` and `LESTO_URL` a second instance needs), after 60 s under launchd or systemd so
they don't restart it in a tight loop.
- See who holds the port: `lsof -nP -iTCP:7777 -sTCP:LISTEN` (macOS/Linux).
- If that is a Lesto you already run, for example as a service, use it, or [restart](operating.md#restarting) it. Don't
  start a second one: two servers on one database would split your tickets.
- To run Lesto on another port: `lesto serve --port 7788` (or `LESTO_PORT=7788`), and set
  `LESTO_URL=http://127.0.0.1:7788` for the MCP server. On any port but 7777 (or a non-loopback host) the server's
  startup line says which: `clients: export LESTO_URL=http://127.0.0.1:7788`. The clients never read the server's
  `config.env`; `LESTO_URL` is their only setting.
- `another Lesto server is using <dir> (lesto.lock is locked)` means a second server was pointed at the same data
  directory. Stop one of them, or give the second its own `LESTO_DATA_DIR` and `LESTO_PORT`.

**`401 unauthenticated` (`... set LESTO_TOKEN ...`)**
The server requires tokens and none, or an invalid, revoked or expired one, was sent. Create a token and set
`LESTO_TOKEN_FILE` (or `LESTO_TOKEN`) in the MCP configuration (see [Tokens](#tokens)). Then restart the client so
it restarts the MCP server.

**`Error: token file <path> (LESTO_TOKEN_FILE) ...`**
The file `LESTO_TOKEN_FILE` names can't be used: it does not exist, is a symlink or not a regular file, belongs to
another user, is readable by group or others (`chmod 600` it), or is empty. Fix the file; no restart is needed.

**`403 insufficient_scope`**
The token is valid but too weak, for example a `read` token used to move a ticket. Create a `write` token.

**The tools don't show up**
Restart the client after changing its MCP configuration. In Claude Code, run `claude mcp list` or `/mcp`
(``Not checked (folder not trusted; run `claude` here)`` means Claude Code has not been used in that folder yet, not
that the registration failed: see [Claude Code](#claude-code)). A GUI
client that can't find `lesto` needs the absolute path to it. If Lesto runs from a clone of the repository, there
is no `lesto` command at all: register `python3 /path/to/lesto/mcp_server.py` instead
([Before you start](#before-you-start)). Run the `printf ... | lesto mcp` line from
[Any other stdio client](#any-other-stdio-client) to see the server answer outside the client.

**Who can see the clone's path**
A board that runs from a clone sends the clone's full path (in `ui.mcp` of `GET /api/v1/meta`, for the setup
guide) only to a caller with the `read` scope. On a board without tokens every caller has implicit `admin` scope,
so anyone who can reach it, including another machine on your LAN if you opened it up, gets that path too, along
with everything else on the board. Require tokens ([Tokens](#tokens)) before you expose a board.

**Changes are credited to `claude`**
The calls don't pass `actor`. Tell each agent, in its agent file, to pass its own name as `actor` on every write
(see [Who did it](#who-did-it-actor)). To change the fallback name, set `LESTO_ACTOR`.

**`get_board` doesn't show every ticket**
Boards over 40 tickets default to a summary. Pass `summary: false`, a `status` list, or use `list_tickets`.
