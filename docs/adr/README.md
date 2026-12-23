# Architecture decision records

Each significant decision gets one numbered file: `NNNN-short-title.md`, with **Status**, **Context**,
**Decision**, **Alternatives** and **Consequences**. An ADR is never rewritten after it is accepted;
a later ADR supersedes it, and both say so. Owner: software-architect. How the system works today is in
[`../architecture.md`](../architecture.md).

Statuses: Proposed, Accepted, Superseded by ADR-NNNN, Deprecated.

| # | Title | Status | Date |
|---|---|---|---|
| [0001](0001-stdlib-only.md) | Zero runtime dependencies: Python stdlib and SQLite only (amended by 0010) | Accepted | 2026-11-10 (recorded; in force since the start) |
| [0002](0002-sqlite-wal-synchronous-full.md) | SQLite in WAL mode with synchronous=FULL (scoped to the SQLite backend by 0010) | Accepted | 2026-11-10 (recorded) |
| [0003](0003-bind-port-before-touching-db.md) | Bind the port before touching the database | Accepted | 2026-11-10 (recorded; TKT-5) |
| [0004](0004-agents-as-first-class-actors.md) | Agents are first-class actors, named per call with `actor` | Accepted | 2026-11-10 (recorded; TKT-33) |
| [0005](0005-one-instance-per-team.md) | Multi-user as one instance per team; no multi-tenancy | Accepted | 2026-11-10 (TKT-47) |
| [0006](0006-tokens-in-m1-accounts-in-m2.md) | API tokens in M1, user accounts in M2 | Accepted | 2026-11-10 (TKT-47) |
| [0007](0007-apache-2-license-and-dco.md) | Apache-2.0 licence with DCO sign-off, no CLA | Accepted | 2026-11-10 (TKT-53) |
| [0008](0008-rename-to-lesto.md) | Rename Baton to Lesto, keeping old names working | Accepted | 2026-11-10 (TKT-52) |
| [0009](0009-public-api-v1.md) | Public API v1 (route table in [`../api-v1.md`](../api-v1.md)) | Accepted | 2026-11-10 (TKT-103) |
| [0010](0010-database-agnostic-storage.md) | Database-agnostic storage: SQLite default, PostgreSQL in M1, SQLAlchemy Core storage layer, Alembic migrations (amends 0001, 0002) | Accepted | 2026-11-10 |
| [0011](0011-frontend-typescript-checking.md) | Type-check the web app with TypeScript's checker (JSDoc, `// @ts-check`, `.d.ts`, `tsc --noEmit`), no build step; Node is dev-only (amends 0001) | Accepted | 2026-11-11 (TKT-128) |
| 0012 | CI/CD on a local Jenkins; GitHub Actions removed. Retired: the record is kept in the maintainer's private archive, not in the public repository | Superseded by ADR-0014 | 2026-11-11 (TKT-146) |
| [0013](0013-installer-and-service-architecture.md) | Installer and service architecture: one zip per OS and architecture with a bundled Python, `install.sh`/`uninstall.sh`, a system service as a dedicated account, the `lesto setup` wizard and credentials contract | Proposed | 2026-11-17 (TKT-192, epic TKT-190) |
| [0014](0014-ci-through-foreman.md) | CI through Foreman, triggered by agents; Jenkins removed (supersedes 0012) | Accepted | 2026-12-05 (TKT-217) |
| [0015](0015-notification-outbox-consumers.md) | Notification outbox consumers: a cursor per consumer on the events outbox; Telegram owner notifications (TKT-231) | Accepted | 2026-12-15 (TKT-231) |
| [0016](0016-deploy-approval-by-telegram-tap.md) | Deploy approval by a Telegram tap (TKT-232) | Accepted | 2026-12-15 (TKT-232) |
| [0017](0017-user-accounts-sessions-and-roles.md) | User accounts, sessions and roles: local accounts, three instance-wide roles, server-side sessions (supersedes the M2 half of 0006; amends 0004, 0009 §4) | Accepted | 2026-12-16 (owner) |
| [0018](0018-public-ci-on-main-only.md) | Public CI: GitHub Actions on pushes to `main` only; everything else tested locally (amends 0014) | Accepted | 2026-12-16 |

## Template

```md
# NNNN. Title

- Status: Proposed
- Date: YYYY-MM-DD
- Deciders: ...
- Tickets: TKT-...

## Context
## Decision
## Alternatives considered
## Consequences
```
