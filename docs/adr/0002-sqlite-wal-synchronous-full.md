# 0002. SQLite in WAL mode with synchronous=FULL as the only store

- Status: Accepted (recorded 2026-11-10)
- Deciders: the owner
- Tickets: TKT-4 (close connections), TKT-9 (backup monitoring), TKT-10, TKT-14, TKT-15
- **Amended by [ADR-0010](0010-database-agnostic-storage.md)** (accepted 2026-11-10). These decisions apply to the **SQLite backend**, which stays the default. External databases follow ADR-0010 §6.

## Context

The production machine loses power without warning. A tracker that forgets the last move after a
power cut is worse than none: agents act on what the board says. Data is small (thousands of tickets),
and it is one process on one machine.

## Decision

1. **One SQLite file** (`data/baton.db`) holds everything. No separate server database.
2. Every connection sets `journal_mode=WAL`, `synchronous=FULL` and `foreign_keys=ON` (`connect()`).
   When an API call returns, its transaction has been fsync'd.
3. **Every connection is closed** with `contextlib.closing`; `with conn:` only commits (TKT-4).
4. **Snapshots** use the SQLite backup API into a temp file, fsync, atomic rename (`make_backup`), at
   startup, shutdown, every 10 minutes when dirty, and on demand.
5. **Retention is tiered and bounded** (`prune_backups`, about 150 files), so a burst of snapshots
   cannot evict history.
6. **Startup integrity check and auto-restore** (`recover_if_needed`): a corrupt DB is quarantined,
   and the newest healthy snapshot (local first, then the off-machine mirror) is restored.
7. An optional **off-machine mirror** (`BATON_MIRROR_DIR`) gets the latest snapshot, a JSON export,
   and daily copies.

These are on CLAUDE.md's "Must preserve" list. Any change to storage or startup must keep all of them,
with a test.

## Alternatives considered

- **PostgreSQL.** Better concurrent writes, but a second service to install, run and back up; against
  ADR-0001 and the one-command install.
- **`synchronous=NORMAL` in WAL.** Faster commits and still corruption-safe, but the last
  transactions can be lost on power failure. Rejected: losing acknowledged writes is the failure we
  are designing against.
- **Rollback journal (DELETE mode).** Readers block the writer; no benefit.
- **JSON files.** Simple, but no transactions, no integrity check, no concurrent readers.

## Consequences

- Durable writes at fsync cost: each write takes a few milliseconds on an SSD. Fine at our scale, but
  it caps write throughput, since writes are serialised (see ADR-0005 and TKT-66).
- One writer at a time is a property of SQLite, not just of our lock. Horizontal scaling of one
  instance is out of scope; scaling means more instances (ADR-0005).
- WAL needs a local filesystem with working shared memory and locks. The live DB must not sit on a
  network or synced folder (NFS, SMB, iCloud, Dropbox) or a Docker bind mount on a non-Linux host.
  Only snapshots go to synced folders. TKT-64 and TKT-65 must document and check this.
- Schema changes need a proper migration ledger with a snapshot first (TKT-68), because "restore from
  backup" is the recovery path and it has to understand older schemas.
- Snapshots are whole-file copies, so at 100k tickets each one costs real I/O, and the mirror JSON
  export grows with the data. Measure in TKT-66.
