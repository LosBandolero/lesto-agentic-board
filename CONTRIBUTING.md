# Contributing

Thanks for helping with Lesto. This page covers the licence and sign-off, how to set up and test a checkout,
how work is tracked, what response to expect, and how we behave towards each other.

## Licence and sign-off (DCO, no CLA)

Lesto is licensed under the [Apache License 2.0](LICENSE) (ADR-0007). Contributions are accepted under the
same licence. There is **no Contributor License Agreement (CLA)**: you keep the copyright in your work.

Instead, every commit needs a **Developer Certificate of Origin** sign-off. Add it with `-s`:

```bash
git commit -s -m "Fix the drag-and-drop ghost on Safari"
```

That appends a line with the name and email from your git config:

```
Signed-off-by: Jane Doe <jane@example.com>
```

By adding it you certify the [Developer Certificate of Origin 1.1](https://developercertificate.org/): in
short, that you wrote the change or otherwise have the right to submit it under the project's open source
licence, and that you understand the contribution and your sign-off are public and kept permanently.
Use your real name, or the name you are publicly known by. Forgot it? `git commit --amend -s` fixes the
last commit; `git rebase --signoff main` fixes every commit on your branch.

Pull requests without a sign-off on every commit can't be merged. `bin/dco-check` checks your branch; CI checks
again on `main`, after the merge (`ci/dco`). The `Signed-off-by:` line has to match the commit's author, name and email, and has to sit
in the trailer block at the end of the message, which is where `-s` puts it. If the check fails, it prints the
commit and the commands that fix it. Merge commits aren't checked. Commits from GitHub App bots such as
Dependabot (`name[bot]` with GitHub's bot noreply address) are skipped, because a person reviews and merges
those.

## Setting up and running the tests

You need Python 3.10 or newer and git. On macOS nothing else; on Linux, `node` for the web UI logic tests
(they skip, and say so, without a JavaScript shell).

```bash
bin/setup             # creates .venv from the hash-pinned lock files (needs the network once)
bin/setup --postgres  # optional: also the PostgreSQL driver, for the Postgres tests
bin/test              # the whole suite, a few minutes
bin/test -k mirror    # only tests whose name matches
```

**On PostgreSQL** (TKT-123): point `LESTO_TEST_DATABASE_URL` at a local server and a database named
`lesto_test*`, for example a throwaway container:

```bash
docker run -d --rm --name lesto-pg -e POSTGRES_USER=lesto -e POSTGRES_PASSWORD=lesto -e POSTGRES_DB=lesto_test \
  -p 127.0.0.1:55432:5432 postgres:18.6
LESTO_TEST_DATABASE_URL=postgresql://lesto:lesto@127.0.0.1:55432/lesto_test bin/test
```

The harness rebuilds a template database (`lesto_test_tpl`) at head once per run and gives each test server
its own copy, dropped afterwards. Non-local hosts and other database names are refused. Tests tagged
`@sqlite_only` (listed in `tests/sqlite_only.txt`) skip there; the run ends with a line that counts the Postgres
tests that ran and were skipped.

- `bin/test` must pass before every push and before every merge. CI runs only on `main`, after the merge
  (see [CI](#ci)), so nobody runs it for you on a branch or a pull request.
- **Add a test with every fix or feature**, especially anything touching storage, startup or recovery.
  The suite is stdlib `unittest`: never add a test dependency. Web UI logic (card parsing, markdown, feed
  text) is tested in `tests/test_ui_logic.py`.
- Never point a test or a throwaway instance at port 7777 or at `data/`. `tests/harness.py` refuses
  `data/`, any configured `LESTO_MIRROR_DIR` (or its pre-rename `BATON_`/`TICKETING_` spelling) and, as an extra guard on macOS, the cloud-sync folder. For manual poking, set **both**
  variables: `LESTO_PORT=7799 LESTO_DB=/tmp/x/t.db python3 server.py`.
- New runtime dependencies need an ADR (ADR-0001, ADR-0010) and an Apache-2.0-compatible licence.

**What the suite covers.** Each test starts its own server on a temp dir and a random port, so the suite is
safe to run while your own instance is live. Covered: REST API and status workflow, partial-update safety, the MCP
server and CLI, kill -9 durability, corrupt or missing DB auto-restore, recovery from the mirror, fd leaks,
duplicate-instance guard, tiered retention and legacy-name migration, schema migration, releases, the activity
feed, the web page's own logic (run in macOS's built-in JavaScriptCore, or `node`/`qjs` elsewhere), bin/start's
runtime check and bin/setup (offline, on empty lock files), that the clients import nothing third-party, and that
the docs name no one's machine (`tests/test_depersonalised.py`). The package test (`tests/test_packaging.py`)
builds the wheel offline, installs it into a temp venv and runs `lesto --version`, `lesto serve` and `lesto mcp`;
it needs hatchling for the test's python, or `LESTO_TEST_BUILD_PYTHON=/path/to/python-with-hatchling`, and
otherwise skips and says so.

**Upgrades** (`tests/test_upgrade.py`, TKT-71): today's server starts on each committed database in
`tests/fixtures/releases/` (one per release, made by that release's own code, plus one at today's head schema)
and must serve the same API output, at the head revision, with no row lost and a pre-migrate snapshot. With git,
the previous release's code itself (`git archive` of the newest `vX.Y.Z` tag before HEAD) is also started on a
temp dir, seeded through its API and upgraded in place. **Cutting a release:** add its fixture with
`.venv/bin/python tests/fixtures/make_release_dbs.py --release vX.Y.Z` (a test fails until it exists); a new
schema revision adds one for the new head with `--current`.

**Type check for the web app (optional, ADR-0011).** The web app's JavaScript is type-checked with
TypeScript's `tsc --noEmit`, from JSDoc types, `// @ts-check` and the hand-written `.d.ts` files in `types/`.
There is no build step: browsers run what is in git. It needs Node 22 or newer with npm, and only for this
check: `bin/test` and running Lesto never need Node. CI runs it as the `typecheck` step.

```bash
bin/typecheck         # npm ci of the pinned typescript (package-lock.json) the first time, then tsc
```


## Tracking work

Public work is tracked in [GitHub issues](https://github.com/LosBandolero/lesto-agentic-board/issues). The
maintainer also tracks Lesto in Lesto itself, project `TKT`, on a board that is not public: you don't need access to
it, and the `TKT-123` numbers you see in code, docs and commit messages refer to it. `TKT` is on the "Lesto"
workflow: `backlog` → `in_progress` → `in_review` → `in_test` → `done` → `released`, plus `blocked` for work waiting
on something outside the code. Only QA moves a ticket to `done`.

- **Bugs and ideas:** open a GitHub issue, with the version and the steps to reproduce.
- **Pull requests:** open an issue first for anything bigger than a small fix, so we can agree on the
  approach before you spend time on it. Reference the issue in the pull request, run `bin/test` and paste the
  result: no automatic check runs on a pull request (see [CI](#ci)).
- **Security problems:** never in a public issue. See [SECURITY.md](SECURITY.md).

## What to expect from the maintainer

Lesto is maintained by one person in about five hours a week. So:

- **Reviews are slow.** Every pull request is read and tested by hand.

- Issues and pull requests are **triaged within a few days**.
- Releases come **regularly**, with notes listing what changed.
- There is **no guaranteed response time and no SLA**. A quiet week is not a no; a friendly ping after
  two weeks is welcome.

Smaller pull requests with a test and a clear "why" get reviewed fastest.

## Code of conduct

Lesto follows the [Contributor Covenant, version 2.1](https://www.contributor-covenant.org/version/2/1/code_of_conduct/).
In short: be kind, assume good intent, and keep criticism about the work, not the person. Harassment of
any kind is not tolerated. Report problems privately to the maintainer through the contact in
[SECURITY.md](SECURITY.md); reports are handled confidentially.

## CI

**CI runs only on `main`. Run the tests locally before merging.** (ADR-0018, owner decision 2026-12-16.)

- **The public repository** has one CI workflow, `.github/workflows/ci.yml`, and its only trigger is a
  push to `main`. Nothing runs for a branch or a pull request, on a schedule or by hand, so **a pull request gets no
  automatic status**. The workflow runs on Linux: the suite on Python 3.10 and 3.13, each on SQLite and on
  PostgreSQL 18 (each of those four as 4 parallel parts, to keep a run short), the DCO check, the web app's type
  check and the wheel build. Its last job, `result`, is the one to read: green only when every other job and every
  part succeeded. It has a read-only token, no secrets,
  and only `actions/checkout` and `actions/setup-python`, pinned to a commit. `tests/test_github_workflow.py`
  keeps it that way.
- **The only other workflow, `.github/workflows/publish.yml`, uploads the package** and tests nothing of a pull
  request either. It runs when the maintainer publishes a GitHub release (to PyPI) or starts it by hand (to
  TestPyPI), with PyPI's trusted publishing: no API token or secret, and `id-token: write` only on the two upload
  jobs. The same test file pins it.
- **So the tests before a merge are yours and the maintainer's.** Run the checks below on your branch and paste
  the result into the pull request, with what you ran and on what (macOS or Linux, SQLite or PostgreSQL). The maintainer reads the diff
  and runs it again before merging; code from outside is never run on the maintainer's own machine or CI server
  directly, only in a throwaway VM (`bin/pr-vm`, see [Maintainers: testing a pull request](#maintainers-testing-a-pull-request)).
- **A red `main` is fixed or reverted before anything else is merged**, and no release is cut from a commit whose
  run is not green.
- The workflow's jobs
  are guarded by the repository's name, so in a fork or a private copy they are skipped and use no Actions minutes.

To run the same checks locally:

- `bin/test --require test_ui_logic --require test_shellcheck` (fails if no JavaScript shell ran the UI logic
  tests, or if `shellcheck` is not installed and the shell lints skipped)
- PostgreSQL: `LESTO_TEST_DATABASE_URL=postgresql://…@127.0.0.1:5432/lesto_test LESTO_TEST_REQUIRE_POSTGRES=1
  bin/test` against a throwaway local database (the run fails if any Postgres test was skipped)
- the wheel: `ci/wheel`, in a clone or worktree (it rebuilds `.venv`)
- the type check: `bin/typecheck` (Node 22 and npm)
- the sign-off: `bin/dco-check` checks your branch's commits that aren't on `main`.

`bin/test --junit-xml PATH` also writes the results as JUnit XML.

`bin/test --part K/N` runs part K of N: every test file is in exactly one part, so the parts 1 to N together are
the whole suite (CI runs `--part 1/4` to `4/4` side by side). A new test file needs nothing: it lands in one of the
parts by itself. `tests/timings.txt` holds the seconds per file that keep the parts about equally long. Locally,
run the whole suite as above.

## Maintainers: testing a pull request

Nothing builds a pull request, so the maintainer's local run is the check. For a change from outside:

1. **Read the whole diff first.** What to look for is in [docs/runbooks/pr-vm.md](docs/runbooks/pr-vm.md).
2. Fetch the commit and run it **only** in the throwaway VM, never on the host with `bin/test`:

   ```bash
   bin/pr-vm prepare                         # once: builds a base Linux VM (the only step that needs the network)
   bin/pr-vm run <40-hex-sha> --i-read-the-diff
   ```

   It clones the base VM (4 CPUs, 8 GiB, no host mounts, no SSH agent), blocks the guest's outbound network and proves
   it, runs the suite on Linux on SQLite and on PostgreSQL, prints a result block to paste into the pull request, and
   deletes the clone. Requires [Lima](https://lima-vm.io/) on an Apple Silicon Mac.
3. Your own branches get the same run before they merge, and `bin/test` on macOS. `bin/pr-vm selftest` checks that
   the VM run fails on a seeded Linux-only and a seeded PostgreSQL-only failure.

What it cannot protect against (a VM escape, CPU or disk abuse, a secret in the diff, a faked result) is listed in the
runbook. The check does not replace reading the diff.

## Branch protection

A change from outside reaches `main` only when the maintainer has read and tested it. No CI status exists for a
branch or a pull request, so a branch rule cannot require one; what a rule on `main` can do is refuse force pushes
and deletion. Run `bin/test` before every push to `main`, and merge only what has passed locally.
