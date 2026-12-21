# 0018. Public CI: GitHub Actions on pushes to `main` only; everything else is tested locally

- Status: **Accepted** (owner decision, 2026-12-16)
- Date: 2026-12-16
- Deciders: the owner; software-architect (recorded)
- Tickets: tickets 3 and 4 of
  the open-source release plan (`docs/superpowers/specs/2026-12-16-open-source-release-architecture.md`, maintainer notes), §6
- **Amends [ADR-0014](0014-ci-through-foreman.md)**: GitHub Actions return, for the public repository and for one
  trigger only. Foreman's role for the owner's own branches and deploys is unchanged.

## Context

Lesto becomes a public repository. Foreman (ADR-0014) runs on the laptop that holds the live board, covers macOS
only, and its results are not yet trusted. Linux and PostgreSQL have had no automated run since Jenkins was
removed. A public project also receives pull requests from strangers, and their code must never execute on that
laptop. GitHub-hosted runners solve both, but the owner wants the Actions cost kept low.

## Decision

- **One workflow, one trigger: `push` to `main`.** No `pull_request` or `pull_request_target` trigger, no other
  branches, no schedule. A test in the suite pins the trigger so it cannot widen by accident.
- **What it runs:** the suite on Linux for Python 3.10 and 3.13, each on SQLite and on PostgreSQL (a service
  container), the type check, the UI logic tests (a missing JavaScript shell fails the job), and the wheel build.
  A Docker build is added when the image exists.
- **How it runs:** `permissions: contents: read`, no secrets, actions pinned to a commit, a concurrency group that
  cancels a superseded run.
- **Before a merge, the maintainer tests locally:** `bin/test` on macOS, and the same suite on Linux and PostgreSQL
  in a throwaway VM. The result is recorded in the ticket or the pull request. QA before merge (CLAUDE.md) is
  unchanged.
- **Outside pull requests get no automatic CI.** The maintainer reads the diff first and runs it only in a
  throwaway VM with no access to live data, the tailnet or credentials: never on the host, never through Foreman.
  `CONTRIBUTING.md` says this and asks contributors to run `bin/test` themselves.
- **A red `main` is fixed or reverted before anything else is merged**, and no release is cut from a commit whose
  run is not green.

## Alternatives considered

- **Actions on pull requests too.** The usual open-source setup and the only automatic check before a merge.
  Rejected by the owner for cost.
- **Foreman for outside pull requests.** Runs strangers' code on the machine with the live board. Never.
- **No hosted CI at all.** Leaves Linux and PostgreSQL with no independent run and the public with no visible
  build status.
- **A Linux VM step inside Foreman.** Useful for the team's own branches later; it does nothing for the public
  repository and still runs on the live laptop.

## Consequences

- Breakage is found on `main` **after** the merge. The local pre-merge run is the real gate, so it has to be one
  command and cheap to run; that is ticket 4.
- Contributors get no feedback from the repository itself and wait for the maintainer. With about five maintainer
  hours a week, reviews are slow; `CONTRIBUTING.md` must set that expectation.
- No ticket, runbook or release step may assume a check on a branch or a pull request.
- Whether an Actions run on `main` may gate a release (ADR-0014 pauses releases until CI results are trusted) is
  decided with the first release ticket: hosted runners have none of the trust problem that paused Foreman's.
- macOS is not covered by the public workflow; the maintainer's local run and Foreman cover it.
