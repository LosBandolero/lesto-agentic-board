# Integrating with Lesto

*Written against the v1 contract in [ADR-0009](adr/0009-public-api-v1.md) and the OpenAPI document
(`docs/api/openapi-v1.json`, served as `GET /api/v1/openapi.json`).*

**Every example here is tested.** `bin/test` runs each `sh`, `python` and CI snippet in this file as
written, against a throwaway server: recipe 4 in `tests/test_events_feed.py`, the rest in
`tests/test_integration_guide.py`. A new example without a test fails the suite.

This guide is for people who want to wire Lesto into their own tools: a CI pipeline, a chat bot, a
dashboard, or an AI agent running on another machine. It shows how to do each job. For what every
endpoint accepts and returns, see the reference at `GET /api/v1/openapi.json` (TKT-77). For how the API
may change, see the [compatibility and deprecation policy](api/deprecation-policy.md) and the
[API changelog](api/CHANGELOG.md).

**Contents**
1. [Who this is for](#1-who-this-is-for)
2. [Basics: base URL, versions, tokens](#2-basics-base-url-versions-tokens)
3. [A small Python helper](#3-a-small-python-helper)
4. [Errors](#4-errors)
5. [Lists and pagination](#5-lists-and-pagination)
6. [Safe retries with Idempotency-Key](#6-safe-retries-with-idempotency-key)
7. [The change feed](#7-the-change-feed)
8. [Recipes](#8-recipes)
9. [CI snippets: GitHub Actions and GitLab CI](#9-ci-snippets-github-actions-and-gitlab-ci)
10. [Not covered yet](#10-not-covered-yet)

## 1. Who this is for

| You are building | You want to | Read |
|---|---|---|
| **CI scripts** (GitHub Actions, GitLab CI, cron, Makefiles) | create a ticket when a build fails; move a ticket and link the deploy; release Done tickets on a tag; gate a pipeline on a ticket's status | §2, §4, §6, recipes 1–3, §9 |
| **A chat bot** (Slack, Discord, Matrix) | post to a channel when tickets are created, moved or released | §2, §4, §7, recipe 4 |
| **A dashboard** (Grafana, a spreadsheet, a status page) | show counts per status and recent activity, polling cheaply | §2, §5, recipe 5 |
| **A remote AI agent** (a cloud agent, a teammate's laptop) | read the board, pick work, move and comment, under its own name, over the network | §2, §4, recipe 6 |

## 2. Basics: base URL, versions, tokens

### Base URL

Every endpoint lives under `/api/v1` on your Lesto server, for example
`http://127.0.0.1:7777/api/v1` on the machine that runs it, or your tailnet or reverse-proxy URL from
elsewhere. The examples read two environment variables:

| Variable | Meaning |
|---|---|
| `LESTO_URL` | server root, without `/api/v1`, e.g. `https://lesto.example.ts.net` |
| `LESTO_TOKEN` | an API token (below). Leave it unset only on the server machine in token-free mode. |

Lesto's own CLI and MCP server also accept the older names `BATON_URL` and `BATON_TOKEN` when the
`LESTO_*` ones are unset. The examples here do the same. Those two clients can also read the token from a file
(`LESTO_TOKEN_FILE`, mode `600`; [reference.md, Token files](reference.md#token-files-tkt-264)); your own code
reads `LESTO_TOKEN`.

### Versions

- The major version is in the path (`/api/v1`) and changes only for breaking changes.
- The minor version comes back on every response as `API-Version: 1.x`, and as `api_version` in
  `GET /api/v1/meta`.
- Check the server with:

```sh
curl -s "$LESTO_URL/api/v1/meta"
```

### Tokens

Send a token on every request as `Authorization: Bearer <token>`. Tokens have one of three scopes:

| Scope | Allows |
|---|---|
| `read` | every GET except the admin reads |
| `write` | `read` plus creating and changing tickets, comments, labels, releases and projects |
| `admin` | `write` plus deleting projects, workflows, tokens, backups, export and a project's `path` |

Give each integration its own token, with the smallest scope that works: `read` for a dashboard or
chat bot, `write` for CI and agents. The token's name becomes the **principal** on everything it does,
so the board shows "ci-nightly" rather than a person (or the job or agent the request names in `actor`,
marked as acting through that token).

**Getting a token.** An admin creates it with Lesto's CLI, which talks to the server at `LESTO_URL`. It
needs an admin token in `LESTO_TOKEN`, or token-free mode (below) on the server machine:

```sh
lesto token create ci-nightly --scope write
```

The secret is printed **once**, alone on stdout (a note about it goes to stderr), so
`secret=$(lesto token create ...)` captures it. Store it in your CI's secret store as `LESTO_TOKEN`.
Add `--expires 2027-01-31T00:00:00Z` for a token that runs out. `lesto token list` shows tokens
without secrets; `lesto token revoke ID` revokes one, effective on the next request.

When the server requires tokens and you have none yet, make the first admin token on the server
machine with `lesto token create admin --scope admin --local`: it writes straight into that instance's
database and needs no token (see the [reference](reference.md)).

Over HTTP the same is `POST /api/v1/tokens` with `{"name": ..., "scope": ...}`. The `201` response is
the token (`id`, `name`, `scope`, `created_by`, `created_at`, `expires_at`, ...) plus `secret`, which
no other response ever shows. `GET /api/v1/tokens` lists them; `DELETE /api/v1/tokens/{id}` revokes one.

On a server with user accounts, a person makes their own tokens while signed in to the board
(`POST /api/v1/me/tokens`, any role, at most the scope of their role; a member's or viewer's token must have an
expiry, at most 366 days ahead). A script can list and revoke the tokens of
its own user with `GET /api/v1/me/tokens` and `DELETE /api/v1/me/tokens/{id}`, but it can't create one: that
answers `403 session_required`.

**Token-free mode.** When Lesto listens only on loopback, has no user account, and neither `LESTO_AUTH=accounts` nor
`LESTO_REQUIRE_TOKEN=1` is set, a request
**without** an `Authorization` header is accepted as the principal `local` with admin scope. That is
how the web UI and a local agent work out of the box. A request **with** a token is always checked: a
read token cannot write, even in token-free mode. Note that `tailscale serve` forwards from loopback,
so in token-free mode every device on your tailnet counts as `local`; create a user or set
`LESTO_REQUIRE_TOKEN=1` to stop that.

**Who did it.** Every write accepts an optional `actor`: the name of the agent or job acting through
the token (a body field on POST/PATCH/PUT, `?actor=` on DELETE). Lesto reports authorship as
`{"principal": "ci-nightly", "agent": "deploy-job", "display": "deploy-job", "service": true}`. The principal
always comes from the token; `actor` can't override it. `agent` is whatever text the client sent, so never
use it to decide who did something: that is `principal`. To show a name, use `display`. For a service token
(`service: true`, a token that belongs to no user) it is the agent's name, or the token's when no `actor`
was sent; if the agent's name is that of a user or of another service token it is `ci-nightly via alice`. For a
person (a login, or a token the person made for themselves) it is `bob via claude`: the person first.

### Shapes worth knowing

The [OpenAPI document](api/openapi-v1.json) has every field. The ones scripts most often trip on:

- A **ticket** is addressed by `key` (`TKT-12`); there are no numeric ids. `assignee`, `parent` and
  `release` are `null` when unset, never `""`.
- `labels` and `blocked_by` are **arrays** of strings, in requests and responses. A comma-separated
  string is `400 validation_failed`.
- `status` is the status id (`in_test`); `status_kind` says what it means across workflows: `waiting`,
  `active`, `finished`, `ready` (done, waiting for a release) or `released`. New kinds may appear. `created_by` is an attribution object,
  `{"principal", "agent", "display", "service"}`.
- A ticket has no embedded comments or history: read `GET /api/v1/tickets/{key}/comments` and
  `/history`.
- A **project** has `statuses` (`[{id, label, color, kind}]`), `counts` (status id to number) and
  `workflow` as `{id, name}`.

## 3. A small Python helper

The Python examples use only the standard library. Save this as `lesto.py` next to your script; the
recipes import it.

```python
"""Minimal Lesto API v1 client, standard library only."""
import json
import os
import urllib.error
import urllib.parse
import urllib.request

BASE = (os.environ.get("LESTO_URL") or os.environ.get("BATON_URL") or "http://127.0.0.1:7777").rstrip("/")
TOKEN = os.environ.get("LESTO_TOKEN") or os.environ.get("BATON_TOKEN")


class LestoError(Exception):
    """An error response. Branch on .code, never on .message."""

    def __init__(self, status, error):
        self.status = status
        self.code = error.get("code", "")
        self.message = error.get("message", "")
        self.field = error.get("field")
        self.request_id = error.get("request_id")
        super().__init__(f"HTTP {status} {self.code}: {self.message} (request {self.request_id})")


def call(method, path, body=None, params=None, idempotency_key=None, timeout=30):
    """Call /api/v1<path>. Returns the decoded JSON body, or None for 204."""
    url = f"{BASE}/api/v1{path}"
    if params:
        url += "?" + urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
    headers = {"Accept": "application/json"}
    if TOKEN:
        headers["Authorization"] = f"Bearer {TOKEN}"
    data = None
    if method in ("POST", "PATCH", "PUT"):
        data = json.dumps(body or {}).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            return json.loads(raw) if raw else None
    except urllib.error.HTTPError as e:
        try:
            error = json.loads(e.read() or b"{}").get("error") or {}
        except ValueError:
            error = {}
        raise LestoError(e.code, error) from None


def paginate(path, **params):
    """Yield every item of a list endpoint, following next_cursor. Not for /events (it takes after=, see §7)."""
    params = {k: v for k, v in params.items() if v is not None}
    while True:
        page = call("GET", path, params=params)
        yield from page["items"]
        if not page["next_cursor"]:
            return
        params["cursor"] = page["next_cursor"]
```

## 4. Errors

Every error, whatever the status, has the same body:

```json
{"error": {"code": "validation_failed", "message": "title is required",
           "field": "title",
           "details": [{"field": "title", "code": "required", "message": "title is required"}],
           "request_id": "8f3a1c2e"}}
```

- **Branch on `code`**, never on `message`. Messages are for people and may change.
- `request_id` is also in the `Request-Id` header. Quote it when you report a problem: the server log
  has the details under that id.
- New codes may appear. Handle an unknown code by its HTTP status: 4xx means fix the request, 5xx means
  retry later.

| Status | Codes | What your script should do |
|---|---|---|
| 400 | `bad_request`, `invalid_json`, `validation_failed`, `unknown_parameter`, `invalid_cursor` | Fix the request. `field` and `details` say which input is wrong. Unknown query parameters are always an error, never silently ignored. |
| 401 | `unauthenticated` | The token is missing, malformed, unknown, revoked or expired. Don't retry. |
| 403 | `insufficient_scope`, `host_not_allowed`, `origin_not_allowed`, `session_required` | The token's scope is too low (the message names the scope needed). `session_required`: only a person signed in to the board can do this (creating a token of their own), not a token. Don't retry. |
| 404 | `not_found` | The project, ticket or path doesn't exist. After a DELETE, treat it as done. |
| 405 | `method_not_allowed` | Wrong method for this path; `Allow` lists the right ones. |
| 409 | `conflict`, `already_exists`, `in_use`, `read_only`, `cycle`, `idempotency_key_reused`, `nothing_to_release`, `no_release_step`, `workflow_not_available` | A business rule refused it. Don't retry unchanged. `nothing_to_release` usually means "done, nothing to do" (recipe 3). |
| 410 | `cursor_expired` | The change-feed cursor is no longer valid (the server was restored from a backup). Resync, see §7. |
| 411, 413, 415 | `length_required`, `payload_too_large`, `unsupported_media_type` | Send JSON with `Content-Type: application/json` and a `Content-Length`, at most 1 MB. |
| 429 | `rate_limited` | Too many requests: wait `Retry-After` seconds, then send the same request again. Nothing was done. See "Rate limits" below. |
| 500, 503 | `internal_error`, `unavailable` | Retry with back-off. Use an `Idempotency-Key` on writes so a retry is safe (§6). |

With curl, `--fail-with-body` makes the exit code non-zero on an error and still prints the body; pipe
it to `jq -r .error.code` to branch in shell.

### Rate limits

The server counts requests so that one busy integration can't slow the board for everyone: per token (or
signed-in user), reads (`GET`) and writes apart, and per client address. The defaults are 1200 reads and 300
writes a minute for each token, with a burst of a tenth of that at once (120 reads, 30 writes); the server's
operator can change them.

- Over a limit you get `429` with code `rate_limited` and a `Retry-After` header in whole seconds. Nothing
  was done. Wait that long and send the same request again, with the same `Idempotency-Key` if it had one.
- Every counted response carries `RateLimit-Limit` (requests a minute), `RateLimit-Remaining` (how many the
  server takes right now) and `RateLimit-Reset` (seconds until the full burst is back). A client that makes
  many calls can slow down when `RateLimit-Remaining` gets low instead of running into the `429`.
- A script that creates many tickets in a row should expect the `429` after the first 30 writes: keep to about
  5 a second, or sleep `Retry-After` seconds whenever it sees one. With curl, `--retry 5` does that wait for you
  (curl retries a `429` and honours `Retry-After`).

`GET /api/v1/health` is never counted, and a token-free server on loopback does not limit its local caller.

## 5. Lists and pagination

Every list returns the same shape and takes the same two parameters:

```json
{"items": [ ... ], "next_cursor": "eyJ2IjoxLC..."}
```

- `limit`: 1 to 200, default 50. Anything else is `400`, never silently clamped.
- `cursor`: the `next_cursor` from the previous page. `next_cursor` is `null` exactly when there is
  nothing more.
- Keep the same filters and sort when you follow a cursor (`limit` may change). A cursor used with
  different filters gets `400 invalid_cursor`.
- Cursors are opaque: store and send them, don't build or parse them.

Ticket filters (`GET /api/v1/projects/{key}/tickets`): `status`, `type`, `priority`, `assignee`
(comma-separated, any of them; an empty item means unassigned), `label` (repeat it; all must match),
`parent` (a key or `none`), `release`, `q` (text search), `updated_since` and `created_since` (RFC 3339,
inclusive). Sorting: `sort=number` (default), `updated_at` or `position`, with `-` for descending.

curl, all open bugs, page by page:

```sh
curl -s -H "Authorization: Bearer $LESTO_TOKEN" \
  "$LESTO_URL/api/v1/projects/TKT/tickets?type=bug&status=backlog,in_progress&limit=100"
# then repeat with &cursor=<next_cursor> until next_cursor is null
```

Python:

```python
from lesto import paginate

for t in paginate("/projects/TKT/tickets", type="bug", status="backlog,in_progress", limit=100):
    print(t["key"], t["status"], t["title"])
```

Sorting by a field that changes (`updated_at`, `position`) is consistent within a page, but a ticket
edited during the scan can move across a page edge. If you need every change exactly once, use the
change feed instead of rescanning.

## 6. Safe retries with Idempotency-Key

A CI job that times out after sending a request doesn't know whether the ticket was created. Send an
`Idempotency-Key` header on POST and PATCH, and a retry with the same key and the same request returns
the original response instead of doing the work twice.

- Use a key that is **stable across retries of the same logical action** and different for different
  actions: `build-failed-<pipeline id>`, `deploy-<run id>-<ticket key>`, or a UUID you generate once
  and reuse for the retries.
- 1 to 200 printable ASCII characters. Keys belong to the token's principal and are kept 24 hours.
- A replay comes back with `Idempotent-Replayed: true` and the original status and body.
- The same key with a **different** request gets `409 idempotency_key_reused`.
- Only successful (2xx) responses are stored. If the first attempt failed, a retry runs again.
- In token-free mode every client is `local`, so two scripts that pick the same key collide. Use keys
  with a prefix of your own, or UUIDs.
- PUT and DELETE are already safe to repeat. A repeated DELETE gets `404`, which means done.

## 7. The change feed

`GET /api/v1/events` answers "what changed since I last looked", with no gaps and no duplicates. Use
it for chat bots, sync scripts and dashboards that show activity.

The loop:
1. **Start** with `GET /api/v1/events?after=now`. It returns no items, just `next_cursor`: the
   current head.
2. **Store** `next_cursor` somewhere durable (a file, a database row).
3. **Poll** `GET /api/v1/events?after=<stored cursor>`. Handle the `items` (oldest first), then
   store the new `next_cursor`. It is present even when `items` is empty. While `has_more` is
   `true`, ask again at once; when it is `false` you are caught up, so wait a few seconds. A page
   can be short, even empty, with `has_more: true`: a `type` filter (or `actor` with `project` or
   `subject`) scans at most 10,000 events per request, and `next_cursor` still moves past the ones
   that didn't match.
4. **On `410 cursor_expired`**, the server was restored from a backup and your cursor no longer means
   anything. Start again from step 1 (and, if you keep your own copy of data, re-read it).

Notes:
- The feed pages with `after` (or `before` with `order=desc`, newest first), **not** `cursor`: send
  `cursor` and you get `400 unknown_parameter`. So `paginate()` from §3 is for the other lists, not this
  one.
- Filters (`project`, `type`, `subject`, `actor`) don't affect the cursor, so you can change them and
  keep your place. `subject=ticket:TKT-12` gives one ticket's events, its comments included
  (`comment.created` has the ticket as its subject).
- Event ids look like `3f9a01c2.48213`. Treat them as opaque strings. They are unique, so deduplicate
  on `id` if you process events more than once.
- `type` takes a comma-separated list (`type=ticket.moved,ticket.created`). `actor` matches the
  principal or the agent, exactly (never the `display` text).
- An instance upgraded from before v1 starts its feed with its old history and comments, as events
  with `data.backfilled: true`. Skip those if you only want live changes.
- Long-polling and webhooks (push) come in a later release. Until then, poll.

An event:

```json
{"id": "3f9a01c2.48213", "type": "ticket.moved", "occurred_at": "2026-11-10T19:02:11Z",
 "project": "TKT", "subject": {"type": "ticket", "key": "TKT-12"},
 "actor": {"principal": "ci-nightly", "agent": "backend-developer",
           "display": "backend-developer", "service": true},
 "request_id": "8f3a1c2e",
 "data": {"from": "in_progress", "to": "in_review",
          "ticket": {"key": "TKT-12", "title": "...", "status": "in_review", "type": "story",
                     "priority": "high", "assignee": "backend-developer"}}}
```

Event types in v1: `project.created`, `project.updated`, `project.deleted`,
`project.workflow_changed`, `ticket.created`, `ticket.updated`, `ticket.moved`, `ticket.deleted`,
`comment.created`, `release.created`, `release.deleted`, `workflow.created`, `workflow.updated`,
`workflow.deleted`, `label.renamed`. New types may appear; skip the ones you don't know.

With an **admin** token the feed also carries the security events `account.user_created`,
`account.user_updated`, `account.password_reset`, `account.password_changed`, `account.token_created`,
`account.token_revoked`, `account.sessions_revoked` and `account.login_burst` (their subject is a
`user`, a `token` or, for a burst of failed logins, an `address`; `project` is null). A `read` or
`write` token never gets them, so an ordinary integration needs to do nothing. To watch for attacks:
`GET /api/v1/events?type=account.login_burst&after=<cursor>` with an admin token.

curl:

```sh
curl -s -H "Authorization: Bearer $LESTO_TOKEN" "$LESTO_URL/api/v1/events?after=now"
# {"items": [], "next_cursor": "3f9a01c2.48213", "has_more": false}
# later, with the stored next_cursor in $CURSOR:
curl -s -H "Authorization: Bearer $LESTO_TOKEN" "$LESTO_URL/api/v1/events?after=$CURSOR&project=TKT"
```

## 8. Recipes

Each recipe has a curl version and a Python version that uses `lesto.py` from §3; the shell versions
need `curl` 7.76 or later (for `--fail-with-body`), and some use `jq`. Replace `TKT` with your project
key. Status ids (`in_test`, `done`, ...) depend on the project's workflow; check them with
`GET /api/v1/projects/TKT`.

### Recipe 1: CI creates a ticket when a build fails

Scope: `write`. The key makes a retried job report once, not twice. Labels are an array.

```sh
curl -s --fail-with-body -X POST "$LESTO_URL/api/v1/projects/TKT/tickets" \
  -H "Authorization: Bearer $LESTO_TOKEN" \
  -H 'Content-Type: application/json' \
  -H "Idempotency-Key: build-failed-$PIPELINE_ID" \
  -d "{\"title\": \"Nightly build failed ($PIPELINE_ID)\", \"type\": \"bug\", \"priority\": \"high\",
       \"labels\": [\"ci\"], \"description\": \"Build log: $BUILD_URL\", \"actor\": \"ci-nightly\"}"
# 201, Location: /api/v1/tickets/TKT-123, body: the new ticket (a retry: the same 201, replayed)
```

```python
import os
from lesto import call

run = os.environ["PIPELINE_ID"]
ticket = call("POST", "/projects/TKT/tickets", {
    "title": f"Nightly build failed ({run})",
    "type": "bug",
    "priority": "high",
    "labels": ["ci"],
    "description": f"Build log: {os.environ['BUILD_URL']}",
    "actor": "ci-nightly",
}, idempotency_key=f"build-failed-{run}")
print("created", ticket["key"])
```

The key covers the request's content, not its bytes, so the curl and the Python versions above are the
same request: running one after the other with the same `PIPELINE_ID` creates one ticket.

### Recipe 2: a deploy moves a ticket and comments with the link

Scope: `write`. One PATCH does both: it moves the ticket (`status`) and adds a comment, and the feed
shows `ticket.moved` then `comment.created`. Finding the ticket key (from the branch name or commit
message) is up to your pipeline.

```sh
curl -s --fail-with-body -X PATCH "$LESTO_URL/api/v1/tickets/$TICKET" \
  -H "Authorization: Bearer $LESTO_TOKEN" \
  -H 'Content-Type: application/json' \
  -H "Idempotency-Key: deploy-$RUN_ID-$TICKET" \
  -d "{\"status\": \"in_test\", \"comment\": \"Deployed to staging: $DEPLOY_URL\", \"actor\": \"deploy\"}"
```

```python
import os
import sys
from lesto import LestoError, call

key, run, url = os.environ["TICKET"], os.environ["RUN_ID"], os.environ["DEPLOY_URL"]
try:
    t = call("PATCH", f"/tickets/{key}",
             {"status": "in_test", "comment": f"Deployed to staging: {url}", "actor": "deploy"},
             idempotency_key=f"deploy-{run}-{key}")
    print(t["key"], "is now", t["status"])
except LestoError as e:
    if e.code == "not_found":
        print(f"warning: no ticket {key}; deploy continues", file=sys.stderr)
    elif e.code == "validation_failed" and e.field == "status":
        sys.exit(f"status 'in_test' is not in this project's workflow: {e}")
    else:
        raise
```

To **gate** a pipeline on a ticket instead, read it and check `status_kind`, which works whatever the
project's workflow calls its statuses. `finished`, `ready` (done, waiting for a release) and `released`
all count as done:

```sh
kind=$(curl -s --fail-with-body -H "Authorization: Bearer $LESTO_TOKEN" \
  "$LESTO_URL/api/v1/tickets/$TICKET" | jq -r .status_kind)
case "$kind" in
  finished|ready|released) echo "$TICKET is done ($kind)" ;;
  *) echo "$TICKET is not done ($kind)"; exit 1 ;;
esac
```

### Recipe 3: release on a git tag

Scope: `write`. Moves every ticket in the project's Done column to Released under the tag's name.
Send `tickets` (an array of keys) to release only some of them.

- A new release name answers `201` with a `Location`. A name that already exists answers `200` and
  adds the tickets to it, so the job is safe to re-run.
- Nothing in Done is `409 nothing_to_release`: treat it as "nothing to do", not as a failure. Branch
  on that code, never on the status alone.
- A workflow without a release step is `409 no_release_step`; that one is a real error.
- The response is `{name, created_at, created_by, ticket_count, tickets}`, where `tickets` holds the
  keys this request released and `ticket_count` the release's total.

```sh
if out=$(curl -s --fail-with-body -X POST "$LESTO_URL/api/v1/projects/TKT/releases" \
    -H "Authorization: Bearer $LESTO_TOKEN" \
    -H 'Content-Type: application/json' \
    -H "Idempotency-Key: release-$TAG" \
    -d "{\"name\": \"$TAG\", \"comment\": \"Released in $TAG\", \"actor\": \"release-job\"}"); then
  echo "$out"   # the release and the keys it just released
elif echo "$out" | grep -q '"nothing_to_release"'; then
  echo "nothing to release for $TAG"
else
  echo "$out" >&2
  exit 1
fi
```

```python
import os
from lesto import LestoError, call

tag = os.environ["TAG"]
try:
    rel = call("POST", "/projects/TKT/releases",
               {"name": tag, "comment": f"Released in {tag}", "actor": "release-job"},
               idempotency_key=f"release-{tag}")
    print("released", ", ".join(rel["tickets"]), "as", rel["name"])
except LestoError as e:
    if e.code == "nothing_to_release":  # nothing in Done: not a failure
        print("nothing to release for", tag)
    else:
        raise
```

Within 24 hours, a re-run with the same key and body replays the first answer and releases nothing new,
even if more tickets reached Done since. After the key has expired, a re-run adds any new Done tickets
to the existing release (`200`). A `409` is never stored, so a re-run after `nothing_to_release` asks
again.

### Recipe 4: a chat bot posts ticket moves from the change feed

Scope: `read`. Polls the feed and posts one line per created, moved or released ticket to a chat
webhook (Slack and Mattermost incoming webhooks take `{"text": ...}`; adapt for others). The cursor
lives in a file so a restart picks up where it left off.

```python
import json
import os
import pathlib
import time
import urllib.request

from lesto import LestoError, call

CHAT_WEBHOOK = os.environ["CHAT_WEBHOOK_URL"]
STATE = pathlib.Path(os.environ.get("CURSOR_FILE", "lesto-cursor.txt"))


def post(text):
    req = urllib.request.Request(CHAT_WEBHOOK, data=json.dumps({"text": text}).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    urllib.request.urlopen(req, timeout=10).close()


def describe(ev):
    t, who = ev["data"].get("ticket") or {}, ev["actor"].get("display") or "someone"
    if ev["type"] == "ticket.created":
        return f"{who} created {t.get('key')}: {t.get('title')}"
    if ev["type"] == "ticket.moved":
        return f"{who} moved {t.get('key')} {ev['data']['from']} -> {ev['data']['to']}: {t.get('title')}"
    if ev["type"] == "release.created":
        return f"{who} released {ev['data'].get('name')}"
    return None  # other and unknown types: skip


def head():
    return call("GET", "/events", params={"after": "now"})["next_cursor"]


cursor = STATE.read_text().strip() if STATE.exists() else head()
while True:
    try:
        page = call("GET", "/events", params={"after": cursor, "project": "TKT", "limit": 200})
    except LestoError as e:
        if e.code == "cursor_expired":  # server restored from a backup: start again from now
            cursor = head()
            STATE.write_text(cursor)
            continue
        raise
    for ev in page["items"]:
        line = describe(ev)
        if line:
            post(line)
    cursor = page["next_cursor"]
    STATE.write_text(cursor)
    if not page["has_more"]:  # caught up; an empty page with has_more: true means "ask again now"
        time.sleep(5)
```

The curl equivalent is the two calls at the end of §7. A shell bot is possible, but storing the cursor
and handling 410 is easier in Python.

### Recipe 5: a dashboard of counts per status

Scope: `read`. The project resource carries the count per status, so one request per project is
enough; no ticket lists needed.

```sh
curl -s -H "Authorization: Bearer $LESTO_TOKEN" "$LESTO_URL/api/v1/projects/TKT" | jq .counts
# {"backlog": 41, "in_progress": 3, "in_review": 2, "in_test": 1, "done": 5, "released": 87}
```

```python
from lesto import call, paginate

for p in paginate("/projects"):
    proj = call("GET", f"/projects/{p['key']}")
    labels = {s["id"]: s["label"] for s in proj["statuses"]}
    row = ", ".join(f"{labels.get(sid, sid)}: {n}" for sid, n in proj["counts"].items())
    print(f"{p['key']:<8} {row}")
```

For a Grafana or status-page panel, poll this every minute or so. For "recent activity", read the
newest events with `GET /api/v1/events?order=desc&limit=20`. Cheap conditional polling (`304 Not
Modified`) arrives later (TKT-114).

### Recipe 6: an AI agent on another machine, with its own token

Scope: `write`. The agent runs somewhere else (a cloud agent, a teammate's laptop) and reaches Lesto
over your tailnet or a reverse proxy, with a token, under its own name.

1. Create a token named after the machine or agent (§2): `lesto token create agent-remote-1 --scope
   write`.
2. On the agent's machine, set `LESTO_URL` to the server's network URL and `LESTO_TOKEN` to the
   secret. The Lesto MCP server and CLI read the same two variables, so an MCP-based agent needs no
   other change.
3. The agent passes its role as `actor` on every write. The board then shows it as "backend-developer",
   with a small mark that says it acted through the token `agent-remote-1`
   (`{"principal": "agent-remote-1", "agent": "backend-developer", "display": "backend-developer", "service": true}`).

A plain-HTTP agent loop, picking up its next ticket (unassigned tickets have `"assignee": null`; ask
for them with `assignee=`):

```sh
# my backlog, highest board position first
key=$(curl -s --fail-with-body -H "Authorization: Bearer $LESTO_TOKEN" \
  "$LESTO_URL/api/v1/projects/TKT/tickets?assignee=backend-developer&status=backlog&sort=position&limit=1" \
  | jq -r '.items[0].key // empty')
[ -n "$key" ] || { echo "nothing in my backlog"; exit 0; }
# start it
curl -s --fail-with-body -X PATCH "$LESTO_URL/api/v1/tickets/$key" \
  -H "Authorization: Bearer $LESTO_TOKEN" -H 'Content-Type: application/json' \
  -H "Idempotency-Key: $(uuidgen)" \
  -d '{"status": "in_progress", "comment": "Starting on this.", "actor": "backend-developer"}'
```

```python
import uuid
from lesto import call

ME = "backend-developer"
page = call("GET", "/projects/TKT/tickets",
            params={"assignee": ME, "status": "backlog", "sort": "position", "limit": 1})
if page["items"]:
    key = page["items"][0]["key"]
    call("PATCH", f"/tickets/{key}",
         {"status": "in_progress", "comment": "Starting on this.", "actor": ME},
         idempotency_key=str(uuid.uuid4()))
    comments = call("GET", f"/tickets/{key}/comments")["items"]
    print(f"picked {key}, {len(comments)} comments so far")
```

Keep the UUID for retries of the same step: generate it once per action, not once per attempt.

## 9. CI snippets: GitHub Actions and GitLab CI

Store the token as a secret (`LESTO_TOKEN`) and the server URL as a variable (`LESTO_URL`). The server
must be reachable from the runner: a self-hosted runner on your tailnet, or a public reverse proxy
with `REQUIRE_TOKEN=1`.

GitHub Actions, report a failed build (recipe 1):

```yaml
  report-failure:
    needs: build
    if: failure()
    runs-on: ubuntu-latest
    steps:
      - name: Open a Lesto ticket
        env:
          LESTO_URL: ${{ vars.LESTO_URL }}
          LESTO_TOKEN: ${{ secrets.LESTO_TOKEN }}
          RUN_URL: ${{ github.server_url }}/${{ github.repository }}/actions/runs/${{ github.run_id }}
        run: |
          curl -s --fail-with-body -X POST "$LESTO_URL/api/v1/projects/TKT/tickets" \
            -H "Authorization: Bearer $LESTO_TOKEN" \
            -H 'Content-Type: application/json' \
            -H "Idempotency-Key: build-failed-${{ github.run_id }}" \
            -d "{\"title\": \"Build failed on ${{ github.ref_name }}\", \"type\": \"bug\",
                 \"description\": \"$RUN_URL\", \"actor\": \"github-actions\"}"
```

GitLab CI, release on a tag (recipe 3; the `curlimages/curl` image has no `jq`, so this greps for the
code):

```yaml
lesto-release:
  stage: deploy
  image: curlimages/curl:latest
  rules:
    - if: $CI_COMMIT_TAG
  script:
    - |
      if out=$(curl -s --fail-with-body -X POST "$LESTO_URL/api/v1/projects/TKT/releases" \
          -H "Authorization: Bearer $LESTO_TOKEN" \
          -H 'Content-Type: application/json' \
          -H "Idempotency-Key: release-$CI_COMMIT_TAG" \
          -d "{\"name\": \"$CI_COMMIT_TAG\", \"comment\": \"Released in $CI_COMMIT_TAG ($CI_PIPELINE_URL)\", \"actor\": \"gitlab-ci\"}"); then
        echo "$out"
      elif echo "$out" | grep -q '"nothing_to_release"'; then
        echo "nothing to release for $CI_COMMIT_TAG"
      else
        echo "$out" >&2
        exit 1
      fi
```

## 10. Not covered yet

These are not built yet and are out of scope for this guide until they ship:

- Webhooks (TKT-92), the push alternative to polling in recipe 4.
- `If-Match`, `ETag` and `304 Not Modified` (TKT-114), for safe concurrent edits and cheap dashboard
  polling.
- MCP over HTTP (TKT-93), so a remote agent (recipe 6) needs no local MCP server.
