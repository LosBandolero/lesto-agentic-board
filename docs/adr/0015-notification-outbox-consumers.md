# 0015. Notification outbox consumers: a cursor per consumer on the events outbox

- Status: **Accepted** (2026-12-15)
- Date: 2026-12-15
- Deciders: software-architect (with database-admin for revision 0005)
- Tickets: TKT-231 (Telegram owner notifications); TKT-92 (generic webhooks) will reuse the pattern

## Context

TKT-231 sends business owners a Telegram message for three kinds of ticket event. The `events` table is the
outbox (ADR-0009 §7: kept forever, ordered by `seq`). A sender must lose nothing across a restart or a laptop
sleep, never replay history, and never slow a ticket write. TKT-92 (signed webhooks) needs the same loop with a
different destination. The design spec first spoke of a "shared delivery log" for both.

## Decision

1. **One cursor per consumer.** Each consumer row holds `cursor_seq` (the last `events.seq` it has handled). A
   consumer reads `seq > cursor` off the write path, in one reader thread started after the port bind and the
   instance lock. No FK from the cursor to `events`: events are never deleted, and `db copy` keeps seqs.
2. **Tables are recipient specific.** `people`, `person_aliases`, `person_projects` and `notification_log`
   (revision 0005) are Telegram recipients. TKT-92 reuses the **pattern and the reader/retry code**, not the
   tables: its own endpoints table (holding its cursor) and its own delivery log, in a later revision. No
   polymorphic destination table, no shared log. This supersedes the spec's "shared delivery log".
3. **The cursor advances over every event read**, matching or not, and is monotonic
   (`UPDATE ... SET cursor_seq = :n WHERE cursor_seq IS NULL OR cursor_seq < :n`). Otherwise adding an owner
   mapping later would replay old events.
4. **Atomic outcome.** After the send result is known, one `Store.write` appends the `notification_log` row
   (pruned to the newest 500 per person, in id order) and advances the cursor. No Store connection is held
   across the HTTP call. A crash duplicates at most one message and loses none.
5. **A new person starts at the head.** `create` sets `cursor_seq` to the current `MAX(events.seq)` in the insert's
   write. A disabled person's cursor stands still and moves to the head on re-enable, so re-enabling replays
   nothing. A NULL cursor is treated as "start at head", never "from zero".
6. **Failure policy.** Telegram 400/403 (the chat refuses): log `skipped_failed`, skip the event, do not block other
   people. 401/404 (token rejected), 429 (honour `retry_after`) and 5xx or network errors: retry with back-off,
   never skip, because skipping on a bad token would silently drop everything. Events older than 24 hours at
   delivery are skipped and logged `skipped_old`. `outcome` is an open set; clients tolerate new values.
7. **Secrets.** The bot token is read only from a file (`LESTO_TELEGRAM_TOKEN_FILE`) that must be mode 600; a wider
   mode refuses to start, a missing file means no sending and no cursor movement. The token never appears in
   logs, `notification_log.detail` (a short reason only; Telegram puts the token in the request path, so it is
   cut out), or API responses. Chat ids are returned only to admin scope.
8. **People are not in `/api/v1/export`** (personal data; exports get shared). Including them later is a separate
   opt-in and an API decision. `db copy` does copy all four tables.
9. **Re-keyed projects.** Events carry the project key at the time of the event and are matched through
   `projects.key`; events written under an old key are skipped. No key-history lookup (the 24 h limit makes it moot).
10. **Follow-up.** PostgreSQL and Linux were not run for TKT-231. Before relying on them:
    `LESTO_TEST_DATABASE_URL=... bin/test -k migration_0005 -k dbcopy -k pg_storage` on a throwaway server.

## Alternatives considered

- A generic webhook plus an external relay script: a second process to keep alive; routing rules outside Lesto.
- One shared `destinations` / delivery-log table for Telegram and webhooks: couples two retry and privacy models
  before the second exists. Rejected for now.
- A single global cursor: one slow or failing recipient would block the others.
- Recording a delivery only in the log and deriving position from it: pruning the log would lose the position.

## Consequences

- A second consumer (TKT-92) is a new table pair plus the same reader code, with no change to TKT-231's rules.
  The reader's cursor and log access sit behind small repo functions for that reason.
- Idle passes write nothing; a delivery costs one short write after the send.
- One message can be duplicated after a crash between send and write; that is accepted over losing one.
- Re-enabling or adding a person never sends history, even if they were off for days.
