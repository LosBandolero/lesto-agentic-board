# 0014. CI through Foreman, triggered by agents; Jenkins removed

- Status: **Accepted** (2026-12-05, software-architect, TKT-217 re-review). The owner's decisions below are in force.
- Date: 2026-12-04
- Deciders: the owner (decisions of 2026-12-04), sre-engineer (draft), software-architect (approval)
- Tickets: epic TKT-216; TKT-217 (this change), TKT-218 (what Lesto needs from Foreman)
- **Supersedes ADR-0012** (CI/CD on a local Jenkins; that record is kept in the maintainer's private archive, not
  in the public repository). Removing GitHub Actions, which 0012 also decided, stands.

## Context

Foreman is the owner's own CI server on the live laptop. The owner decided on 2026-12-04:

- Jenkins is removed from Lesto now, accepting that Linux and PostgreSQL testing stops until Foreman supports it,
  and that `bin/deploy` stops requiring a Jenkins commit status.
- There is no build on push. The agent responsible for a branch triggers its jobs through the Foreman MCP.
- Foreman is extended separately (the Foreman team's tickets).

Foreman's release 1, as read from its source and documents: steps are macOS processes run as a dedicated user,
with an allow-listed environment and no Docker; `foreman.yml` has only named steps with a command, a timeout and
JUnit reports; no commit status is posted; one executor runs one run at a time. A step can read the executor's
token (so it can forge a run's result) and can reach loopback services, the live board included. `lesto` is not
registered: Foreman has one deploy key per role, and GitHub does not accept one deploy key on two repositories.

## Decision

1. **Jenkins leaves the repository:** both Jenkinsfiles, the job helper, the CI images and the Jenkins tests.
2. **No build on push.** The agent that owns a branch pushes it, triggers `verify` with `foreman_trigger`, and
   records the run id, sha and result in the ticket (runbook: `docs/runbooks/foreman.md`, maintainer only).
3. **`foreman.yml`** defines one pipeline, `verify`: `dco`, `typecheck`, `test-py313`, `test-py310`, `wheel`.
   The commands are scripts in `ci/`, so the same checks run by hand. `dco` checks every commit after the sha
   pinned in `ci/dco-baseline`, on `main` and on a branch alike, and reads nothing from Foreman's run (TKT-220).
4. **What gates a deploy and a release.**
   - `bin/deploy --require-green <sha>` asks Foreman on this machine for the newest `verify` run of `lesto` at the
     full sha and accepts only a passed run with every required step passed with exit code 0
     (`bin/foreman_gate.py`). The token goes only to a loopback listener that runs as the owner. Every doubt
     refuses.
   - That gate is **switched off** (`RESULTS_TRUSTED = False`) while a build step can forge a result. Turning it on
     is a commit that needs all of:
     - FRM-97 (a second user for steps) and FRM-98 (a trusted verdict) both installed, and accepted by Lesto from
       real runs, a forge probe included;
     - a verdict that identifies which pipeline definition ran: `foreman.yml` comes from the commit under test and
       today's gate checks only step names, so a definition whose steps are all `run: true` would read green;
     - the software-architect's approval of the flipping commit.
   - Today's client (`/v1/status` with Foreman's agent token) is provisional. Foreman's ADR 002 (proposed, not
     accepted; TKT-218) names `foreman verdict` as the authority, so the gate may have to be rewritten, not just
     switched on.
   - Until then `bin/deploy --test-here --require-green <sha>` is the deploy: the exact sha is cloned into a new
     temp dir and the whole suite runs there on Python 3.13 and 3.10. It does not run `dco`, `typecheck` or
     `wheel`.
   - Every form is the owner's, at a terminal: he types the sha's first 12 characters. Nothing deploys through
     sudo. All other safeties stay (host and checkout, `main` only, fast-forward only, snapshot, verify,
     rollback), and the checkout is checked again right before the merge.
   - `bin/release tag` and `bin/build-release` use the Foreman gate, so **no release can be tagged or built (except
     a rehearsal) until it is trusted.** After that they also need `--accept-untested-linux-postgres`, and the tag
     message and release notes say what was not tested.
5. **Hosts.** The Jenkins jobs on both machines are disabled and their data kept
   (record and rollback: `docs/runbooks/retire-jenkins.md`, maintainer only).
6. **Registering `lesto` in Foreman is blocked** until per-repository deploy keys are delivered and installed
   (FRM-91 to FRM-93), Foreman's release 1 is accepted (FRM-73), and either steps can't reach the live board by
   any route (FRM-94, FRM-95) or the owner accepts that risk in writing.

## What is no longer covered

| Lost with Jenkins | Until |
|---|---|
| Linux tests, Python 3.10 and 3.13 | FRM-99 |
| PostgreSQL 15 and 18 tests (they skip without a server) | FRM-100 |
| Any CI run at all | `lesto` registered (FRM-96); until then agents run the checks locally |
| A commit status on GitHub, and branch protection on it | FRM-98 |
| A Deploy button | FRM-101 decides |
| The built wheel as a download | FRM-103 |
| Intel x86_64 builds | Foreman's second host |
| Parallel and independent matrix results | FRM-102 |
| Installer stages for the release zips (TKT-204, ADR-0013) | not designed for Foreman yet |

## Alternatives considered

- **Keep Jenkins until Foreman covers Lesto.** Rejected by the owner.
- **Trust Foreman's results now,** relying on the owner's approval and "only commits on `main`". Rejected as the
  default: a forged pass would be indistinguishable from a real one. `--test-here` costs minutes instead.
- **The caller states that the commit is green** (a flag, a file, a run id). Rejected: nothing the caller says is
  believed.
- **A commit status posted by an agent.** Rejected for the same reason.
- **A broader GitHub key so `lesto` can be registered at once.** Rejected: it widens what a build step could read.

## Consequences

- **Releases and release builds are paused** (rehearsals aside) until the Foreman gate is on. A release wanted
  sooner needs the owner's decision and its own change.
- A deploy takes as long as two full test runs, on the live machine, until the Foreman gate is on.
- Under `--test-here`, too, the commit under test defines its own check (`ci/test-macos` and the tests are taken
  from it): changes to them need review.
- `--accept-untested-linux-postgres` and the "macOS only" wording are revisited when Linux (FRM-99) and
  PostgreSQL (FRM-100) runs exist.
- `--test-here` runs the commit's test code as the owner. Deploying runs that commit as the owner anyway.
- The terminal approval stops unattended and accidental deploys. It is no barrier against a process that already
  runs as the owner.
- Linux and PostgreSQL regressions can reach `main` unnoticed. Anyone changing storage or packaging runs those
  tests locally where they can, and says in the ticket if they didn't.
- ADR-0011 §5 and ADR-0013's CI stages that name Jenkins are superseded by this ADR.
