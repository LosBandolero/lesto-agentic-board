# 0001. Zero runtime dependencies: Python stdlib and SQLite only

- Status: Accepted (recorded 2026-11-10; in force since the first commit)
- Deciders: the owner
- Tickets: README "Zero dependencies"; TKT-62 keeps it for packaging
- **Amended by [ADR-0010](0010-database-agnostic-storage.md)** (accepted 2026-11-10). By the owner's decision, the server uses Alembic for migrations, so the **server** depends on SQLAlchemy (`>=2.0,<3`) and Alembic. The storage layer also uses SQLAlchemy **Core** (not the ORM) inside its repositories (owner, Q7). Database drivers are optional extras. The CLI, the MCP server and the web app stay dependency-free, and the backend stays Python. See ADR-0010 "Amendments".
- **Amended by [ADR-0011](0011-frontend-typescript-checking.md)** (accepted 2026-11-11) for dev tooling only. The web app is type-checked with TypeScript's `tsc --noEmit` from JSDoc and `.d.ts` files; Node 22 and one exactly pinned devDependency (`typescript`, with a lockfile) are needed for that check, in CI and by contributors who opt in. There is still no build step and no runtime dependency, and running Lesto and `bin/test` stay Node-free.

## Context

Baton runs unattended on a personal Mac for years and has to come back after power outages and OS
upgrades without anyone fixing a broken virtualenv. It is also meant to be installed by strangers
in one command. Every dependency is something to pin, audit, update and break.

## Decision

The server, MCP server, CLI and tests use only the Python 3 standard library and the `sqlite3`
module it ships. The web app is one static HTML file with no build step, no framework and no
third-party scripts. Tests run with `unittest`; UI logic is tested in macOS's built-in
JavaScriptCore (`jsc`). Concretely:

- HTTP: `http.server.ThreadingHTTPServer`, hand-written routing (`ROUTES`).
- MCP: a hand-written stdio JSON-RPC loop (`mcp_server.py`), not an SDK.
- CLI: `argparse` + `urllib.request`.

A dependency can be added only through a new ADR that shows the stdlib cannot reasonably do the job.
Dev-only tools (linters, packaging backends) are allowed if the runtime stays stdlib-only.

## Alternatives considered

- **A web framework (Flask/FastAPI) and an ORM.** Less code for routing and validation, but a
  dependency tree, an install step, and an ASGI/WSGI server to run.
- **The official MCP Python SDK.** Tracks protocol changes for us, but pulls in pydantic and others,
  and the protocol subset we use (tools over stdio) is about 40 lines.
- **A JS framework and bundler for the UI.** Better componentisation, but a build step and a
  `node_modules` tree.

## Consequences

- Install is "have Python 3"; there is nothing to break on upgrade. Packaging (TKT-62) stays simple.
- We own code that libraries would give us: routing, request parsing, body limits (TKT-54),
  security headers (TKT-56), MCP protocol changes, and later password hashing (`hashlib.scrypt`),
  token handling (`secrets`, `hmac.compare_digest`) and outbound HTTP for webhooks (`urllib`).
- `http.server` is not hardened for the open internet. Baton binds to loopback and relies on a
  reverse proxy (Tailscale today) for remote access; see ADR-0005.
- The single-file UI keeps growing (2,300 lines). Splitting it into several static files is allowed
  by this ADR; adding a build step is not.
- Linux needs a replacement for `jsc` in CI (TKT-69).
