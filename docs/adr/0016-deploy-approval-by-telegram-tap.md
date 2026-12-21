# 0016. Deploy approval by a Telegram tap

- Status: **Accepted** (2026-12-15); the owner approved the design that day, and the implementation on branch
  `tkt-232-remote-deploy-approval` was reviewed against it by software-architect the same day
- Date: 2026-12-15
- Deciders: software-architect, owner
- Tickets: TKT-232 (design: `docs/superpowers/specs/2026-12-15-remote-deploy-approval-design.md`, section 9)

## Context

`bin/deploy` needs the owner at a terminal. He is often on his phone and the SRE may run deploys, so nothing deploys.
The approval must not be producible by an agent running as the owner on the Mac.

## Decision

`bin/deploy --approval=telegram` sends the owner's chat a message holding the full 40-hex sha, host, a commit
summary and a 15-minute expiry, with Approve and Reject buttons. It listens with a `getUpdates` long poll only while
it waits, and accepts a single callback from the pinned owner chat id carrying this run's random nonce and the
prompt's message id, before the 15-minute deadline (wall clock, checked when the answer arrives). Any failure
refuses, before the snapshot. No webhook, no listener, no server change (the server never calls `getUpdates`). The terminal path stays and is
preferred when a terminal exists. Agents run the deploy only with this tap or at the owner's explicit by-hand
authorization.

## Alternatives

A (phone SSH terminal, no code), B (`ssh-keygen -Y` signature from a phone key), C1 (WebAuthn): see the design.
Shared secrets and TOTP are rejected: the Mac must read them.

## Consequences

- The Mac holds no secret that approves; a tap can't be forged with the bot token. Trust moves to Telegram and the
  owner's account, and he must compare the sha on the prompt.
- An agent holding the token can send look-alikes or consume the update (denial); one that edits `bin/deploy.py`, the
  approver file or the live checkout is outside what any same-account scheme can stop. Review, QA, the deploy log and
  the terminal path are the controls there.
- `lesto/notify/telegram.py` gains `getUpdates`, callback and edit calls; `bin/deploy.py` imports it from the live
  checkout after ownership checks.

## As built (2026-12-15)

The implementation matches the decision. Where it goes beyond the design text:

- The approver file is `~/.config/lesto/deploy-approver.conf` with `CHAT_ID=<positive number>` (KEY=VALUE like
  `deploy-target.conf`), and the token is read from `data/telegram-token` of the checkout `bin/deploy` runs from.
- `--approval=telegram` must be the first argument (`bin/deploy --approval=telegram --dry-run ...` is not a form;
  the other order is a usage error). The terminal path (`parse_args`, `ask_owner`, `need_terminal`) is unchanged.
- The preflight also calls `getUpdates` once (no offset, no wait, nothing consumed) so a webhook (409) refuses
  before the tests, not after. After a decision or expiry one more `getUpdates` confirms the updates seen.
- The prompt puts `sha` and the 40 hex on their own lines above the commit subjects. On a channel failure or an
  interrupt the prompt is edited to "Cancelled" (best effort).
- The Telegram module and `lesto/secrets.py` are loaded by path under a private package name after the ownership
  check of `lesto/`, `lesto/secrets.py`, `lesto/notify/` and `lesto/notify/telegram.py`, in this mode only; the
  terminal path's ownership set is unchanged.
- While it waits, failed polls (network, 5xx, a short 429) are retried every 5 s; five minutes of nothing but
  failures refuse, as do a 401, 404, 409 or a 429 asking for more than 30 s at once. It fails safe.
- The two modules are compiled from their checked source files; `__pycache__` is neither read nor written.
- After the reviews (SRE): a SIGTERM or SIGHUP while waiting cancels the prompt like Ctrl-C, and the prompt says
  when a migration or new requirements come with the deploy.
