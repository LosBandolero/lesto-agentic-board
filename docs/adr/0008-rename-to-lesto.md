# 0008. Rename Baton to Lesto, keeping old names working

- Status: Accepted
- Date: 2026-11-10
- Deciders: the owner
- Tickets: TKT-52 (decision), TKT-98 (clearance, reservations), TKT-99 (rename in code), TKT-15 (previous rename)

## Context

"Baton" collides with a registered trademark for project-management software and is taken on PyPI,
npm and GitHub (TKT-50). Renaming is cheapest before the public launch. The previous rename,
Ticketing to Baton (TKT-15), showed what a rename touches: env vars, DB and snapshot file names, the
launchd label, the MCP server name, the CLI, docs and the iCloud mirror.

## Decision

The product, package, CLI and repository become **Lesto** (`lesto`). Following TKT-15's pattern:

- New names everywhere: `LESTO_*` env vars, `lesto` CLI and MCP server name, `com.lesto.server`
  launchd label, `lesto.db`, `lesto-*` snapshots, `lesto-latest.*` in the mirror.
- **Old names keep working**: `BATON_*` and `TICKETING_*` env vars; `baton.db` and `ticketing.db`;
  `baton-*` and `ticketing-*` snapshots in retention and recovery; the `baton` MCP server name and
  CLI as aliases for at least one release. Each fallback is covered by a test.
- Code work (TKT-99) waits for the name clearance (TKT-98).

## Alternatives considered

- **Keep Baton, or "Baton Board".** Trademark and namespace risk; rejected in TKT-52.
- **Rename after launch.** Much costlier: published packages, user configs and MCP registrations.

## Consequences

- Three generations of names now. The name lookup should live in one place: generalise `env()` to try
  `LESTO_`, then `BATON_`, then `TICKETING_`, and one list of file prefixes (`SNAP_PREFIXES`) used by
  retention, recovery and the mirror. Don't scatter fallbacks.
- **Ordering risk:** TKT-62 (package), TKT-63 (services), TKT-64 (mirror) and TKT-67 (version) all create
  new names. Done before TKT-99 they would need renaming again; done after, they ship with the final
  name. Either do TKT-99 first, or have those tickets use a single name constant from the start.
- The live instance must keep finding its data: rename migration of `data/baton.db` like
  `migrate_legacy_db`, mirror recovery accepting `baton-latest.db`, and the launchd label switch
  without two services ever running at once (ADR-0003).
- MCP registrations in users' Claude Code configs name `baton`; the docs must give the one-line change.

## Implementation note (TKT-99, 2026-11-11)

Done as decided, except the service names: the launchd label stays `com.baton.server` and the systemd unit
`baton.service` for now, so the live instance needs no reinstall; switching them is a separate, documented step.
The mirror's stale `baton-latest.*` are removed once `lesto-latest.*` are written; the old daily copies age out.
